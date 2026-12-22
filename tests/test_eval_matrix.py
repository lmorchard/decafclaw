"""Unit coverage for the multi-model matrix eval runner (#350).

``--models a,b,c`` runs the full suite once per model and produces a
combined report bundle: ``evals/results/{timestamp}-matrix/{model}/...``
plus top-level ``matrix.md`` / ``matrix.json`` with per-model pass rates
and cross-model test-level flips. The report functions in
``decafclaw.eval.matrix`` are pure; the CLI tests drive ``main()``
end-to-end with the LLM-facing pieces stubbed, following the pattern in
``tests/test_eval_repeat.py``.
"""

import json

import pytest

from decafclaw.eval import __main__ as eval_main
from decafclaw.eval.matrix import (
    build_matrix_report,
    parse_models_arg,
    render_matrix_md,
    write_matrix_artifacts,
)

# Loggers eval main() silences via setLevel(ERROR) at startup.
_SILENCED_LOGGERS = (
    "decafclaw.tools.tool_registry",
    "decafclaw.tools.confirmation",
    "decafclaw.tool_execution",
)


@pytest.fixture(autouse=True)
def restore_logging_state():
    """Undo the global logging mutations eval main() makes in-process."""
    import logging

    loggers = [logging.getLogger(name) for name in _SILENCED_LOGGERS]
    levels_before = [lg.level for lg in loggers]
    root = logging.getLogger()
    root_level_before = root.level
    yield
    for lg, level in zip(loggers, levels_before):
        lg.setLevel(level)
    root.setLevel(root_level_before)


def _bundle(statuses, model="fake-model", timestamp="2026-12-18-0101"):
    """Build one model's results bundle from (name, status) pairs."""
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


# -- parse_models_arg --


def test_parse_models_arg_splits_strips_and_dedupes():
    assert parse_models_arg("flash-a, flash-b ,flash-a") == ["flash-a", "flash-b"]
    assert parse_models_arg("solo") == ["solo"]


def test_parse_models_arg_empty_raises():
    with pytest.raises(ValueError):
        parse_models_arg("")
    with pytest.raises(ValueError):
        parse_models_arg(" , ")


# -- build_matrix_report --


def test_build_matrix_report_summaries_and_flips():
    """Per-model pass rates plus flips in both directions."""
    flash = _bundle([("shared", "pass"), ("flash-only-win", "pass")], model="flash")
    pro = _bundle([("shared", "pass"), ("flash-only-win", "fail")], model="pro")
    report = build_matrix_report({"flash": flash, "pro": pro})

    assert report["models"] == ["flash", "pro"]
    assert report["per_model"]["flash"]["passed"] == 2
    assert report["per_model"]["flash"]["pass_rate"] == pytest.approx(1.0)
    assert report["per_model"]["pro"]["passed"] == 1
    assert report["per_model"]["pro"]["pass_rate"] == pytest.approx(0.5)
    assert report["per_model"]["pro"]["total_tokens"] == 30

    assert len(report["flips"]) == 1
    flip = report["flips"][0]
    assert flip["test"] == "flash-only-win"
    assert flip["statuses"] == {"flash": "pass", "pro": "fail"}


def test_build_matrix_report_flip_in_either_direction():
    """A test that passes on model B but fails on model A is also a flip."""
    a = _bundle([("t", "fail")], model="a")
    b = _bundle([("t", "pass")], model="b")
    report = build_matrix_report({"a": a, "b": b})
    assert len(report["flips"]) == 1
    assert report["flips"][0]["statuses"] == {"a": "fail", "b": "pass"}


def test_build_matrix_report_no_flips_when_agreement():
    a = _bundle([("t", "pass"), ("u", "fail")], model="a")
    b = _bundle([("t", "pass"), ("u", "fail")], model="b")
    report = build_matrix_report({"a": a, "b": b})
    assert report["flips"] == []


def test_build_matrix_report_empty_raises():
    with pytest.raises(ValueError):
        build_matrix_report({})


# -- render_matrix_md --


def test_render_matrix_md_lists_models_and_flips():
    flash = _bundle([("shared", "pass"), ("flash-only-win", "pass")], model="flash")
    pro = _bundle([("shared", "pass"), ("flash-only-win", "fail")], model="pro")
    md = render_matrix_md(build_matrix_report({"flash": flash, "pro": pro}))
    assert "flash" in md
    assert "pro" in md
    assert "flash-only-win" in md
    # Per-model pass/fail breakdown is visible.
    assert "100.0%" in md or "1/1" in md


def test_render_matrix_md_single_model_has_no_flip_section_noise():
    md = render_matrix_md(build_matrix_report({"solo": _bundle([("t", "pass")], model="solo")}))
    assert "solo" in md
    assert "no cross-model comparison" in md


# -- write_matrix_artifacts --


def test_write_matrix_artifacts_writes_bundle_files(tmp_path):
    report = build_matrix_report({"m": _bundle([("t", "pass")], model="m")})
    md_path, json_path = write_matrix_artifacts(report, tmp_path, "2026-12-18-0101")
    assert md_path == tmp_path / "2026-12-18-0101-matrix" / "matrix.md"
    assert json_path == tmp_path / "2026-12-18-0101-matrix" / "matrix.json"
    assert md_path.read_text().startswith("# Eval matrix")
    on_disk = json.loads(json_path.read_text())
    assert on_disk["models"] == ["m"]


# -- CLI --


class _StubConfig:
    default_model = "fake-model"


def _stub_runtime(monkeypatch, statuses_per_model):
    """Replace config load, provider init, and run_eval with canned pieces.

    ``statuses_per_model`` maps model name -> (name, status) pairs. Returns
    the call log; each run_eval call appends its model argument. All matrix
    runs share one timestamp so per-model subdirectories keep bundles apart.
    """
    calls: list = []

    async def fake_run_eval(yaml_data, config, model=None, verbose=False, concurrency=4):
        calls.append(model)
        return _bundle(statuses_per_model[model], model=model), "2026-12-18-0101", model

    monkeypatch.setattr(eval_main, "load_config", lambda: _StubConfig())
    monkeypatch.setattr("decafclaw.llm.init_providers", lambda config: None)
    monkeypatch.setattr(eval_main, "run_eval", fake_run_eval)
    return calls


def test_model_and_models_are_mutually_exclusive():
    with pytest.raises(SystemExit):
        eval_main.main(["cases.yaml", "--model", "a", "--models", "a,b"])


def test_models_with_repeat_is_rejected():
    with pytest.raises(SystemExit):
        eval_main.main(["cases.yaml", "--models", "a,b", "--repeat", "3"])


def test_matrix_cli_end_to_end(monkeypatch, capsys, tmp_path):
    """--models runs the suite per model into one matrix bundle, writes
    matrix.md/matrix.json, publishes one history line per model, and exits
    1 when any model has a failure."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(
        monkeypatch,
        {
            "flash": [("shared", "pass"), ("flash-only-win", "pass")],
            "pro": [("shared", "pass"), ("flash-only-win", "fail")],
        },
    )

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml", "--models", "flash,pro"])

    assert excinfo.value.code == 1
    assert calls == ["flash", "pro"]

    out = capsys.readouterr().out
    assert "flash-only-win" in out

    bundle_root = tmp_path / "evals" / "results" / "2026-12-18-0101-matrix"
    assert (bundle_root / "flash" / "results.json").exists()
    assert (bundle_root / "pro" / "results.json").exists()
    assert (bundle_root / "matrix.md").exists()
    report = json.loads((bundle_root / "matrix.json").read_text())
    assert report["models"] == ["flash", "pro"]
    assert report["flips"][0]["test"] == "flash-only-win"

    # One history line per model run — each is a real full-suite run.
    history_lines = (tmp_path / "evals" / "history.jsonl").read_text().strip().splitlines()
    assert len(history_lines) == 2


def test_matrix_cli_all_pass_exits_zero(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(
        monkeypatch,
        {"a": [("t", "pass")], "b": [("t", "pass")]},
    )

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml", "--models", "a,b"])

    assert excinfo.value.code == 0
    assert calls == ["a", "b"]
    bundle_root = tmp_path / "evals" / "results" / "2026-12-18-0101-matrix"
    assert (bundle_root / "matrix.md").exists()


def test_matrix_single_model_still_writes_matrix_layout(monkeypatch, tmp_path):
    """--models with one model is valid and keeps the matrix layout."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cases.yaml").write_text("- name: x\n  input: y\n")
    calls = _stub_runtime(monkeypatch, {"solo": [("t", "pass")]})

    with pytest.raises(SystemExit) as excinfo:
        eval_main.main(["cases.yaml", "--models", "solo"])

    assert excinfo.value.code == 0
    assert calls == ["solo"]
    bundle = tmp_path / "evals" / "results" / "2026-12-18-0101-matrix" / "solo"
    assert (bundle / "results.json").exists()
