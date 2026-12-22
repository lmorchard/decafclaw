"""Multi-model matrix runs: combined report across models (#350).

``--models a,b,c`` runs the full eval suite once per model so models that
fail differently are visible at a glance (#17's lesson: iterating tool
descriptions moved the pass rate 1/6 → 5/6, and different models fail
differently). Each model gets its own bundle directory under
``evals/results/{timestamp}-matrix/{model}/``; a top-level ``matrix.md``
and ``matrix.json`` summarize per-model pass rates and the tests that flip
between models.

The report functions here are pure — they take the per-model results
bundles ``run_eval`` returns and produce the numbers — so the comparison
math is unit-testable without any LLM calls (``tests/test_eval_matrix.py``).
"""

import json
from pathlib import Path


def parse_models_arg(value: str) -> list[str]:
    """Parse a comma-separated ``--models`` value into an ordered, deduped list.

    Raises ``ValueError`` when nothing remains after stripping — an empty
    list would silently mean "no run at all".
    """
    models: list[str] = []
    for part in value.split(","):
        name = part.strip()
        if name and name not in models:
            models.append(name)
    if not models:
        raise ValueError("empty --models list")
    return models


def build_matrix_report(per_model: dict[str, dict]) -> dict:
    """Build the combined matrix report from per-model ``run_eval`` bundles.

    ``per_model`` maps model name -> results dict (each carrying ``tests``
    and ``summary``). Returns a dict with:

    - ``models``: model names in run order.
    - ``per_model``: per-model ``total`` / ``passed`` / ``failed`` /
      ``pass_rate`` / ``duration_sec`` / ``total_tokens``.
    - ``flips``: tests whose status disagrees across models, as
      ``{test, statuses: {model: status}}`` — the cross-model diff view
      ("passed on flash but failed on pro" and vice versa). Test names are
      reported in first-seen order.

    Raises ``ValueError`` when there are no models.
    """
    if not per_model:
        raise ValueError("build_matrix_report: need at least one model")

    models = list(per_model)
    summary: dict[str, dict] = {}
    for model, bundle in per_model.items():
        s = bundle["summary"]
        total = s["total"]
        summary[model] = {
            "total": total,
            "passed": s["passed"],
            "failed": s["failed"],
            "pass_rate": round(s["passed"] / total, 3) if total else 0.0,
            "duration_sec": s["duration_sec"],
            "total_tokens": s["total_tokens"],
        }

    statuses: dict[str, dict[str, str]] = {
        model: {t["name"]: t["status"] for t in bundle["tests"]} for model, bundle in per_model.items()
    }

    names: list[str] = []
    seen: set[str] = set()
    for model in models:
        for t in per_model[model]["tests"]:
            if t["name"] not in seen:
                seen.add(t["name"])
                names.append(t["name"])

    flips: list[dict] = []
    for name in names:
        row = {model: statuses[model].get(name, "missing") for model in models}
        if len(set(row.values())) > 1:
            flips.append({"test": name, "statuses": row})

    return {"models": models, "per_model": summary, "flips": flips}


def render_matrix_md(report: dict) -> str:
    """Render the human-readable combined report (``matrix.md`` body)."""
    lines: list[str] = ["# Eval matrix report", ""]
    lines.append("| model | passed | failed | total | pass rate | tokens |")
    lines.append("|---|---|---|---|---|---|")
    for model in report["models"]:
        s = report["per_model"][model]
        lines.append(
            f"| {model} | {s['passed']} | {s['failed']} | {s['total']} "
            f"| {s['pass_rate'] * 100:.1f}% | {s['total_tokens']} |"
        )
    lines.append("")

    flips = report["flips"]
    if len(report["models"]) < 2:
        lines.append("Single-model run — no cross-model comparison.")
    elif not flips:
        lines.append("No cross-model flips — every test agreed across all models.")
    else:
        lines.append(f"Cross-model flips ({len(flips)}) — tests whose outcome disagrees:")
        for flip in flips:
            parts = ", ".join(f"{model}={status}" for model, status in flip["statuses"].items())
            lines.append(f"- `{flip['test']}`: {parts}")
    lines.append("")
    return "\n".join(lines)


def write_matrix_artifacts(report: dict, results_dir: Path, timestamp: str) -> tuple[Path, Path]:
    """Persist the combined report under ``{results_dir}/{timestamp}-matrix/``.

    Writes ``matrix.md`` (rendered report) and ``matrix.json`` (the report
    dict) and returns ``(md_path, json_path)``. An ``OSError`` from the
    filesystem is the caller's to handle (history-style report-only
    degradation).
    """
    matrix_dir = results_dir / f"{timestamp}-matrix"
    matrix_dir.mkdir(parents=True, exist_ok=True)
    md_path = matrix_dir / "matrix.md"
    json_path = matrix_dir / "matrix.json"
    md_path.write_text(render_matrix_md(report))
    json_path.write_text(json.dumps(report, indent=2) + "\n")
    return md_path, json_path
