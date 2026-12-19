"""Multi-iteration repeat runner: noise-floor measurement for the eval suite (#650).

A case can flip pass/fail run-to-run under an *identical* config because
LLM sampling is nondeterministic. Without a measured baseline flip rate, a
config sweep cannot tell "this knob broke 3 cases" from "3 cases were going
to flip anyway". ``--repeat N`` runs the suite N times against one fixed
config and reports, per case, whether its outcome is deterministic or a
coin flip, plus the aggregate discordance rate attributable to
nondeterminism alone.

The analysis functions here are pure — they take the per-iteration results
bundles ``run_eval`` returns and produce the numbers — so the measurement
math is unit-testable without any LLM calls (``tests/test_eval_repeat.py``).
"""

import json
from collections import Counter
from pathlib import Path


def analyze_repeats(bundles: list[dict]) -> dict:
    """Analyze per-case outcomes across N identical-config suite runs.

    ``bundles`` is one ``run_eval`` results dict per iteration; each carries
    a ``tests`` list in case order. Cases are matched by position, which is
    the only stable key (names may repeat; order cannot, ``run_eval``
    preserves YAML order).

    Returns a dict with:

    - ``iterations`` / ``cases``: per-case ``name``, ``passed``, ``total``,
      ``flip_rate`` (fraction of iteration *pairs* that disagree), and
      ``classification`` (``stable-pass`` / ``stable-fail`` / ``flaky``).
    - ``aggregate``: pooled ``discordant_pairs`` / ``total_pairs`` /
      ``flip_rate`` — the noise floor a future sweep must exceed to count
      as signal.
    - ``counts``: how many cases landed in each classification.

    Raises ``ValueError`` when there are no iterations, a bundle lacks
    ``tests``, or iterations disagree on case count (a partial run would
    silently skew the floor).
    """
    if not bundles:
        raise ValueError("analyze_repeats: need at least one iteration")

    per_iteration: list[list[dict]] = []
    for i, bundle in enumerate(bundles):
        tests = bundle.get("tests")
        if not isinstance(tests, list):
            raise ValueError(f"analyze_repeats: iteration {i + 1} has no 'tests' list")
        per_iteration.append(tests)

    expected = len(per_iteration[0])
    for i, tests in enumerate(per_iteration):
        if len(tests) != expected:
            raise ValueError(
                f"analyze_repeats: iteration {i + 1} returned {len(tests)} results, "
                f"expected {expected} — every iteration must run the same case list"
            )

    cases: list[dict] = []
    discordant_total = 0
    pairs_total = 0
    counts: Counter = Counter()

    for idx in range(expected):
        name = per_iteration[0][idx].get("name", f"<case {idx + 1}>")
        passed = sum(1 for tests in per_iteration if tests[idx].get("status") == "pass")
        total = len(per_iteration)
        total_pairs = total * (total - 1) // 2
        discordant = passed * (total - passed)
        flip_rate = discordant / total_pairs if total_pairs else 0.0
        if total_pairs and discordant:
            classification = "flaky"
        elif passed == total:
            classification = "stable-pass"
        else:
            classification = "stable-fail"
        cases.append(
            {
                "name": name,
                "passed": passed,
                "total": total,
                "flip_rate": flip_rate,
                "classification": classification,
            }
        )
        discordant_total += discordant
        pairs_total += total_pairs
        counts[classification] += 1

    return {
        "iterations": len(per_iteration),
        "model": bundles[0].get("model"),
        "cases": cases,
        "aggregate": {
            "discordant_pairs": discordant_total,
            "total_pairs": pairs_total,
            "flip_rate": discordant_total / pairs_total if pairs_total else 0.0,
        },
        "counts": {
            "stable-pass": counts.get("stable-pass", 0),
            "stable-fail": counts.get("stable-fail", 0),
            "flaky": counts.get("flaky", 0),
        },
    }


def render_noise_report(analysis: dict) -> str:
    """Render the human-readable noise-floor report.

    Lists every flaky case (with its pairwise flip rate) and every
    deterministic failure — the latter so a consistently-failing case is
    not mistaken for noise — and states the aggregate discordance rate
    that any future config comparison must exceed to count as signal.
    """
    agg = analysis["aggregate"]
    cases = analysis["cases"]
    flaky = [c for c in cases if c["classification"] == "flaky"]
    stable_fail = [c for c in cases if c["classification"] == "stable-fail"]
    stable_pass = sum(1 for c in cases if c["classification"] == "stable-pass")

    lines: list[str] = []
    lines.append(f"Noise floor — {analysis['iterations']} iterations × {len(cases)} cases")
    if agg["total_pairs"]:
        lines.append(
            f"Aggregate discordance: {agg['flip_rate']:.1%} "
            f"({agg['discordant_pairs']} of {agg['total_pairs']} case-pairs discordant)"
        )
    else:
        lines.append("Aggregate discordance: n/a (fewer than 2 iterations)")
    lines.append(
        f"Stable: {stable_pass + len(stable_fail)} ({stable_pass} pass, {len(stable_fail)} fail) | Flaky: {len(flaky)}"
    )
    lines.append("")

    if flaky:
        lines.append("Flaky cases (outcome disagrees between runs under identical config):")
        lines.append(f"  {'case':<44} {'pass/iter':>10}  {'flip rate':>9}")
        for c in sorted(flaky, key=lambda c: (-c["flip_rate"], c["name"])):
            lines.append(f"  {c['name'][:44]:<44} {c['passed']:>5} / {c['total']:<4} {c['flip_rate']:>9.1%}")
    else:
        lines.append("All cases were deterministic across iterations.")

    if stable_fail:
        lines.append("")
        lines.append("Deterministic failures (fail every iteration — real failures, not noise):")
        for c in sorted(stable_fail, key=lambda c: c["name"]):
            lines.append(f"  - {c['name']}")

    return "\n".join(lines) + "\n"


def write_noise_artifact(analysis: dict, results_dir: Path, timestamp: str) -> Path:
    """Persist the analysis as JSON beside the per-iteration bundles.

    The artifact is what a future sweep mode (#650 Part 3) reads to judge
    whether a config difference exceeds the nondeterminism floor. Named
    like the bundles (``{timestamp}-{model}-…``) so runs don't overwrite
    each other. Returns the written path; an ``OSError`` from the
    filesystem is the caller's to handle (history-style report-only
    degradation).
    """
    model = (analysis.get("model") or "unknown").replace("/", "-")
    path = results_dir / f"noise-floor-{timestamp}-{model}-x{analysis['iterations']}.json"
    path.write_text(json.dumps(analysis, indent=2) + "\n")
    return path
