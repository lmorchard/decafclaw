"""Unit coverage for the eval repeat runner and noise-floor measurement (#650).

``--repeat N`` runs the suite N times under one fixed config so per-case
pass/fail flips caused by LLM nondeterminism can be measured before any
config sweep tries to interpret them. The analysis functions in
``decafclaw.eval.repeat`` are pure; the CLI tests drive ``main()``
end-to-end with the LLM-facing pieces stubbed, following the pattern in
``tests/test_eval_tool_choice_cli.py``.
"""

import json
import logging

import pytest

from decafclaw.eval import __main__ as eval_main
from decafclaw.eval.repeat import analyze_repeats, render_noise_report

# Loggers eval main() silences via setLevel(ERROR) at startup.
_SILENCED_LOGGERS = (
    "decafclaw.tools.tool_registry",
    "decafclaw.tools.confirmation",
    "decafclaw.tool_execution",
)


@pytest.fixture(autouse=True)
def restore_logging_state():
    """Undo the global logging mutations eval main() makes in-process.

    ``main()`` calls ``logging.basicConfig`` and raises the level of three
    loggers to ERROR so eval output stays quiet. Those mutations persist
    for the life of the xdist worker, so without this restore every later
    test in the worker that asserts on ``caplog`` for those loggers sees
    an empty capture (CI failure on #650: test_process_tool_media.py).
    """
    loggers = [logging.getLogger(name) for name in _SILENCED_LOGGERS]
    levels_before = [lg.level for lg in loggers]
    root = logging.getLogger()
    root_level_before = root.level
    yield
    for lg, level in zip(loggers, levels_before):
        lg.setLevel(level)
    root.setLevel(root_level_before)


# One iteration's worth of results: (name, status) pairs in case order.
_FLIP_STATUSES = [
    ("always-pass", "pass"),
    ("always-fail", "fail"),
    ("coin-flip", "pass"),
]
_FLIP_STATUSES_ALT = [
    ("always-pass", "pass"),
    ("always-fail", "fail"),
    ("coin-flip", "fail"),
]


def _bundle(statuses, timestamp="2026-12-18-0101", model="fake-model"):
    """Build one iteration's results bundle from (name, status) pairs."""
    tests = [
        {
            "name": name,
            "status": status,
            "duration_sec": 1.0,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "tool_calls": 0,
            "response": "x",
        }
        for name, status in statuses
    ]
    passed = sum(1 for _, s in statuses if s == "pass")
    return {
        "timestamp": timestamp,
        "model": model,
        "tests": tests,
        "summary": {
            "total": len(tests),
            "passed": passed,
            "failed": len(tests) - passed,
            "duration_sec": float(len(tests)),
            "total_tokens": 15 * len(tests),
            "wasted_turn_audit": {
                "wasted_turns": 0,
                "total_turns": 0,
                "waste_rate": 0.0,
                "cases_flagged": 0,
                "cases_audited": 0,
                "offending_tools": {},
            },
        },
    }


# -- analyze_repeats: classification and flip-rate math --


def test_classification_and_pairwise_flip_rates():
    """4 iterations: coin-flip passes 2 of 4 → pairwise discordance 4/6."""
    bundles = [
        _bundle(_FLIP_STATUSES),
        _bundle(_FLIP_STATUSES_ALT),
        _bundle(_FLIP_STATUSES),
        _bundle(_FLIP_STATUSES_ALT),
    ]
    analysis = analyze_repeats(bundles)
    assert analysis["iterations"] == 4
    by_name = {c["name"]: c for c in analysis["cases"]}
    assert by_name["always-pass"]["classification"] == "stable-pass"
    assert by_name["always-fail"]["classification"] == "stable-fail"
    flip = by_name["coin-flip"]
    assert flip["classification"] == "flaky"
    assert flip["passed"] == 2
    assert flip["total"] == 4
    # C(4,2)=6 pairs; k*(N-k)=2*2=4 discordant pairs.
    assert flip["flip_rate"] == pytest.approx(2 / 3)
    # Pooled across the 3 cases: 4 discordant of 18 total pairs.
    assert analysis["aggregate"]["discordant_pairs"] == 4
    assert analysis["aggregate"]["total_pairs"] == 18
    assert analysis["aggregate"]["flip_rate"] == pytest.approx(4 / 18)
    assert analysis["counts"] == {"stable-pass": 1, "stable-fail": 1, "flaky": 1}


def test_single_iteration_is_all_stable():
    """One iteration cannot produce flips: total_pairs is 0, rate 0.0."""
    analysis = analyze_repeats([_bundle([("a", "pass"), ("b", "fail")])])
    assert analysis["iterations"] == 1
    by_name = {c["name"]: c for c in analysis["cases"]}
    assert by_name["a"]["classification"] == "stable-pass"
    assert by_name["b"]["classification"] == "stable-fail"
    assert analysis["aggregate"]["total_pairs"] == 0
    assert analysis["aggregate"]["flip_rate"] == 0.0
    assert analysis["counts"] == {"stable-pass": 1, "stable-fail": 1, "flaky": 0}


def test_all_deterministic_has_zero_discordance():
    bundles = [_bundle([("a", "pass")]) for _ in range(3)]
    analysis = analyze_repeats(bundles)
    assert analysis["aggregate"]["discordant_pairs"] == 0
    assert analysis["aggregate"]["flip_rate"] == 0.0
    assert analysis["counts"]["flaky"] == 0


def test_mismatched_iteration_lengths_raise():
    bundles = [_bundle([("a", "pass")]), _bundle([("a", "pass"), ("b", "fail")])]
    with pytest.raises(ValueError, match="iteration 2"):
        analyze_repeats(bundles)


def test_missing_tests_key_raises():
    bundle = _bundle([("a", "pass")])
    del bundle["tests"]
    with pytest.raises(ValueError, match="tests"):
        analyze_repeats([bundle])


def test_no_iterations_raises():
    with pytest.raises(ValueError, match="at least one"):
        analyze_repeats([])


# -- render_noise_report --


def test_render_lists_flaky_cases_and_aggregate():
    bundles = [
        _bundle(_FLIP_STATUSES),
        _bundle(_FLIP_STATUSES_ALT),
        _bundle(_FLIP_STATUSES),
        _bundle(_FLIP_STATUSES_ALT),
    ]
    report = render_noise_report(analyze_repeats(bundles))
    assert "coin-flip" in report
    assert "66.7%" in report
    assert "discordant" in report
    # Deterministic failures are called out separately from noise.
    assert "always-fail" in report


def test_render_all_deterministic_says_so():
    bundles = [_bundle([("a", "pass")]) for _ in range(3)]
    report = render_noise_report(analyze_repeats(bundles))
    assert "deterministic" in report
    assert "Flaky: 0" in report


# -- CLI wiring --


class _StubConfig:
    default_model = "fake-model"


def _stub_runtime(monkeypatch, statuses_per_iteration):
    """Replace config load, provider init, and run_eval with canned pieces.

    Returns the call log; each run_eval call appends its model argument.
    All iterations share one timestamp so bundle-directory suffixing is
    what keeps them from colliding.
    """
    calls: list = []

    async def fake_run_eval(yaml_data, config, model=None, verbose=False, concurrency=4):
        idx = len(calls)
        calls.append(model)
        statuses = statuses_per_iteration[idx % len(statuses_per_iteration)]
        return _bundle(statuses), "2026-12-18-0101", "fake-model"

    monkeypatch.setattr(eval_main, "load_config", lambda: _StubConfig())
    monkeypatch.setattr("decafclaw.llm.init_providers", lambda config: None)
    monkeypatch.setattr(eval_main, "run_eval", fake_run_eval)
    return calls


def test_repeat_zero_is_rejected():
    with pytest.raises(SystemExit):
        eval_main.main(["cases.yaml", "--repeat", "0"])


def test_repeat_negative_is_rejected():
    with pytest.raises(SystemExit):
        eval_main.main(["cases.yaml", "--repeat", "-1"])


def test_repeat_requires_a_value():
    with pytest.raises(SystemExit):
        eval_main.main(["cases.yaml", "--repeat"])


def test_repeat_cli_end_to_end(monkeypatch, capsys, tmp_path):
    """--repeat 4 runs the suite 4×, keeps the bundles apart, publishes
    one history line per iteration, and prints the noise-floor report."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(monkeypatch, [_FLIP_STATUSES, _FLIP_STATUSES_ALT])

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml", "--repeat", "4"])

    # always-fail fails in every iteration → nonzero exit, as in single mode.
    assert excinfo.value.code == 1
    assert len(calls) == 4

    out = capsys.readouterr().out
    assert "coin-flip" in out
    assert "66.7%" in out

    # One history line per iteration, no suffix needed there.
    history_lines = (tmp_path / "evals" / "history.jsonl").read_text().strip().splitlines()
    assert len(history_lines) == 4

    # Iteration bundles stay distinct despite the shared timestamp.
    results_dir = tmp_path / "evals" / "results"
    for i in (1, 2, 3, 4):
        bundle = results_dir / f"2026-12-18-0101-fake-model-iter{i}"
        assert (bundle / "results.json").exists(), bundle

    # The machine-readable artifact matches the printed report.
    artifact = results_dir / "noise-floor-2026-12-18-0101-fake-model-x4.json"
    assert artifact.exists()
    analysis = json.loads(artifact.read_text())
    assert analysis["aggregate"]["flip_rate"] == pytest.approx(4 / 18)


def test_repeat_one_is_plain_single_mode(monkeypatch, capsys, tmp_path):
    """--repeat 1 must behave exactly like no flag: unsuffixed bundle,
    one history line, no noise report."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(monkeypatch, [[("a", "pass")]])

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml", "--repeat", "1"])

    assert excinfo.value.code == 0
    assert len(calls) == 1
    out = capsys.readouterr().out
    assert "Noise floor" not in out
    bundle = tmp_path / "evals" / "results" / "2026-12-18-0101-fake-model"
    assert (bundle / "results.json").exists()
    history_lines = (tmp_path / "evals" / "history.jsonl").read_text().strip().splitlines()
    assert len(history_lines) == 1


def test_no_repeat_flag_is_single_mode(monkeypatch, tmp_path):
    """Baseline: omitting --repeat keeps the historical single-run path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(monkeypatch, [[("a", "pass")]])

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml"])

    assert excinfo.value.code == 0
    assert len(calls) == 1
    assert (tmp_path / "evals" / "results" / "2026-12-18-0101-fake-model" / "results.json").exists()
