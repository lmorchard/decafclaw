"""CLI entry point for the eval runner.

Usage: uv run python -m decafclaw.eval <file_or_dir> [options]
"""

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

import yaml

from ..config import load_config
from .history import HISTORY_PATH, append_run, build_run_record, read_history, render_table
from .inventory import build_inventory, render_json
from .inventory import render_table as render_inventory_table
from .matrix import build_matrix_report, parse_models_arg, render_matrix_md, write_matrix_artifacts
from .reflect import reflect_on_failure
from .repeat import analyze_repeats, render_noise_report, write_noise_artifact
from .runner import run_eval


def _run_iteration(
    *,
    iteration: int,
    repeat: int,
    all_cases: list[dict],
    config,
    sources: list[str],
    judge_model: str,
    model: str | None,
    verbose: bool,
    concurrency: int,
    max_waste_rate: float | None,
    matrix_mode: bool = False,
    bundle_timestamp: str | None = None,
) -> tuple[dict, bool, bool, str]:
    """Run one suite iteration end-to-end: eval, bundle, reflection, history,
    summary print, waste-rate check.

    Returns ``(results, failed, waste_over, timestamp)``. Extracted from
    ``main`` so the iteration mechanics stay out of the CLI's complexity
    budget (``check_code_health``). In ``matrix_mode`` the bundle lands in
    ``{timestamp}-matrix/{model}/`` (``bundle_timestamp`` pins the timestamp
    shared by every model's bundle) and failure reflections are skipped —
    N models would multiply judge calls, as in repeat mode.
    """
    results, timestamp, effective_model = asyncio.run(
        run_eval(all_cases, config, model=model, verbose=verbose, concurrency=concurrency)
    )

    # Create result bundle. Iterations inside the same minute share a
    # timestamp, so the iteration index keeps repeat-mode bundles from
    # colliding on top of each other.
    safe_model = effective_model.replace("/", "-")
    if matrix_mode:
        bundle_dir = Path("evals/results") / f"{bundle_timestamp or timestamp}-matrix" / safe_model
    else:
        bundle_suffix = f"-iter{iteration}" if repeat > 1 else ""
        bundle_dir = Path("evals/results") / f"{timestamp}-{safe_model}{bundle_suffix}"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    # Run reflections for failures — single-run mode only. N iterations
    # would multiply judge calls by N, and repeat mode's deliverable is
    # the flip report, not per-failure essays (#650). Matrix mode skips
    # them for the same reason (#350).
    if repeat == 1 and not matrix_mode:
        failed_tests = [(j, t) for j, t in enumerate(results["tests"]) if t["status"] == "fail"]
        if failed_tests:
            print(f"\nReflecting on {len(failed_tests)} failure(s)...")
            reflect_dir = bundle_dir / "reflections"
            for j, test_result in failed_tests:
                test_case = all_cases[j]
                ref_path = asyncio.run(reflect_on_failure(config, test_case, test_result, judge_model, reflect_dir))
                if ref_path:
                    test_result["reflection_file"] = f"reflections/{ref_path}"

    # Save results
    results["source"] = ", ".join(sources)
    results["judge_model"] = judge_model
    with open(bundle_dir / "results.json", "w") as f:
        json.dump(results, f, indent=2)

    # Append per-run summary to evals/history.jsonl (committed to git) so
    # pass-rate trends are visible across runs without re-running. Repeat
    # mode appends one line per iteration: each is a real full-suite run,
    # and their spread is itself the noise floor made visible in trends.
    s = results["summary"]
    record = build_run_record(
        timestamp=timestamp,
        model=effective_model,
        judge_model=judge_model,
        sources=sources,
        test_results=results["tests"],
        cases=all_cases,
        duration_sec=s["duration_sec"],
        total_tokens=s["total_tokens"],
    )
    try:
        append_run(record)
    except OSError as exc:
        # Don't fail the eval run if history write hits a filesystem issue.
        print(f"warning: could not append to {HISTORY_PATH}: {exc}", file=sys.stderr)

    # Print summary
    if matrix_mode:
        print(
            f"  [{effective_model}] {s['passed']}/{s['total']} passed, {s['failed']} failed "
            f"({s['duration_sec']}s, {s['total_tokens']} tokens) -> {bundle_dir}/"
        )
    elif repeat == 1:
        print(
            f"\n{s['total']} tests, {s['passed']} passed, {s['failed']} failed "
            f"({s['duration_sec']}s, {s['total_tokens']} tokens)"
        )
        print(f"Results: {bundle_dir}/")
        print(f"History: {HISTORY_PATH} (use `make eval-history` to view the trend)\n")
    else:
        print(
            f"  [{iteration}/{repeat}] {s['passed']}/{s['total']} passed, {s['failed']} failed "
            f"({s['duration_sec']}s, {s['total_tokens']} tokens) -> {bundle_dir}/"
        )

    # Wasted-turn threshold (#2285): report-only by default; a configured
    # --max-waste-rate turns an over-threshold aggregate rate into a failure.
    waste_over = False
    if max_waste_rate is not None:
        rate = (s.get("wasted_turn_audit") or {}).get("waste_rate", 0.0)
        if rate > max_waste_rate:
            waste_over = True
            print(f"error: wasted-turn rate {rate * 100:.1f}% exceeds --max-waste-rate {max_waste_rate * 100:.1f}%")

    return results, s["failed"] > 0, waste_over, timestamp


def _run_eval_iterations(
    repeat: int | None,
    all_cases: list[dict],
    config,
    sources: list[str],
    judge_model: str,
    model: str | None,
    verbose: bool,
    concurrency: int,
    max_waste_rate: float | None,
) -> tuple[bool, bool]:
    """Run the suite ``repeat`` times (default 1) and return
    ``(any_failed, waste_over)``.

    Holds the iteration loop, the noise-floor report, and the history/bundle
    bookkeeping so ``main`` stays inside the code-health complexity budget
    (``check_code_health``).
    """
    n = repeat or 1
    if n > 1:
        print(f"Repeat mode: {n} iterations under one fixed config — failure reflections are skipped.\n")

    iteration_bundles: list[dict] = []
    any_failed = False
    waste_over = False
    first_timestamp = ""

    for i in range(n):
        results, failed, iter_waste, timestamp = _run_iteration(
            iteration=i + 1,
            repeat=n,
            all_cases=all_cases,
            config=config,
            sources=sources,
            judge_model=judge_model,
            model=model,
            verbose=verbose,
            concurrency=concurrency,
            max_waste_rate=max_waste_rate,
        )
        if not first_timestamp:
            first_timestamp = timestamp
        any_failed = any_failed or failed
        waste_over = waste_over or iter_waste
        iteration_bundles.append(results)

    if n > 1:
        analysis = analyze_repeats(iteration_bundles)
        print()
        print(render_noise_report(analysis))
        try:
            artifact = write_noise_artifact(analysis, Path("evals/results"), first_timestamp)
            print(f"Noise-floor artifact: {artifact}")
        except OSError as exc:
            print(f"warning: could not write noise-floor artifact: {exc}", file=sys.stderr)
        print(f"History: {HISTORY_PATH} (use `make eval-history` to view the trend)\n")

    return any_failed, waste_over


def _run_matrix_models(
    models: list[str],
    all_cases: list[dict],
    config,
    sources: list[str],
    judge_model: str,
    verbose: bool,
    concurrency: int,
    max_waste_rate: float | None,
) -> tuple[bool, bool]:
    """Run the full suite once per model and write the combined matrix
    report (#350). Models run sequentially — each is a full-suite pass with
    its own concurrency budget. Every model's bundle shares one timestamp
    under ``evals/results/{timestamp}-matrix/{model}/``; the top-level
    ``matrix.md`` / ``matrix.json`` summarize per-model pass rates and the
    tests that flip between models. Returns ``(any_failed, waste_over)``.
    """
    print(f"Matrix mode: {len(models)} models — {', '.join(models)}\n")
    # One timestamp shared by every model's bundle. The first run supplies
    # it (like repeat mode takes the first iteration's), so bundles from
    # runs that straddle a minute boundary still land in one matrix dir.
    timestamp = ""

    per_model: dict[str, dict] = {}
    any_failed = False
    waste_over = False
    for model in models:
        results, failed, iter_waste, run_ts = _run_iteration(
            iteration=1,
            repeat=1,
            all_cases=all_cases,
            config=config,
            sources=sources,
            judge_model=judge_model,
            model=model,
            verbose=verbose,
            concurrency=concurrency,
            max_waste_rate=max_waste_rate,
            matrix_mode=True,
            bundle_timestamp=timestamp or None,
        )
        if not timestamp:
            timestamp = run_ts
        per_model[results["model"]] = results
        any_failed = any_failed or failed
        waste_over = waste_over or iter_waste

    report = build_matrix_report(per_model)
    try:
        md_path, _json_path = write_matrix_artifacts(report, Path("evals/results"), timestamp)
        print(f"\nMatrix bundle: {md_path.parent}/ (matrix.md, matrix.json)")
    except OSError as exc:
        print(f"warning: could not write matrix report: {exc}", file=sys.stderr)
    print()
    print(render_matrix_md(report))
    print(f"History: {HISTORY_PATH} (use `make eval-history` to view the trend)\n")

    return any_failed, waste_over


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="DecafClaw eval runner — test prompts and tools with real LLM calls")
    parser.add_argument("path", nargs="?", help="YAML file or directory of YAML files")
    model_group = parser.add_mutually_exclusive_group()
    model_group.add_argument("--model", help="Override LLM model")
    model_group.add_argument(
        "--models",
        help="Comma-separated list of models: runs the full suite per model and writes a combined "
        "matrix report under evals/results/{timestamp}-matrix/ (#350)",
    )
    parser.add_argument("--judge-model", help="Model for failure reflection (default: same as --model)")
    parser.add_argument(
        "--verbose", action="store_true", help="Show a truncated response snippet (first 200 chars) per test"
    )
    parser.add_argument("--concurrency", type=int, default=4, help="Max concurrent tests (default: 4)")
    parser.add_argument(
        "--history", action="store_true", help="Print the eval-run history table and exit (no eval run)"
    )
    parser.add_argument(
        "--history-limit", type=int, default=20, help="With --history, show this many most-recent runs (default: 20)"
    )
    parser.add_argument(
        "--inventory",
        action="store_true",
        help="Print the generated eval-suite inventory and exit (no eval run; default path: evals/)",
    )
    parser.add_argument(
        "--json", action="store_true", help="With --inventory, emit stable machine-readable JSON instead of a table"
    )
    parser.add_argument(
        "--max-waste-rate",
        type=float,
        default=None,
        help="Exit 1 if the aggregate wasted-turn rate exceeds this fraction (0-1). "
        "Default: the wasted-turn audit is report-only and never fails the run.",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=None,
        metavar="N",
        help="Run the suite N times under one fixed config and report per-case flip rates "
        "(the noise floor, #650). Failure reflections are skipped in repeat mode.",
    )
    args = parser.parse_args(argv)

    if args.json and not args.inventory:
        parser.error("--json requires --inventory")

    if args.max_waste_rate is not None and not (0.0 <= args.max_waste_rate <= 1.0):
        parser.error("--max-waste-rate must be a fraction between 0 and 1")

    if args.repeat is not None and args.repeat < 1:
        parser.error("--repeat must be >= 1")

    matrix_models: list[str] = []
    if args.models:
        try:
            matrix_models = parse_models_arg(args.models)
        except ValueError:
            parser.error("--models must be a non-empty comma-separated list of model names")
    if matrix_models and args.repeat is not None:
        parser.error("--models cannot be combined with --repeat")

    # --inventory is read-only reporting derived from the YAML, git, and
    # history at read time; it never writes and is not part of `make check`.
    if args.inventory:
        root = Path(args.path) if args.path else Path("evals")
        suites = build_inventory(root)
        if args.json:
            sys.stdout.write(render_json(suites))
        else:
            sys.stdout.write(render_inventory_table(suites))
        sys.exit(0)

    # --history reads evals/history.jsonl and prints the trend table; no eval run.
    if args.history:
        records = read_history()
        print(render_table(records, limit=args.history_limit))
        sys.exit(0)

    if not args.path:
        parser.error("the following arguments are required: path (or use --history / --inventory)")

    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    )

    # Silence three loggers that fire on every LLM call in eval context but
    # are noise rather than signal here. The silenced messages remain
    # WARNING-level (or higher) in production where they carry useful
    # information.
    #   - tool_registry "Critical tool set exceeds budget" — the
    #     token-budget warning fires per `_build_tool_list`; informational
    #     ("Critical tools are included anyway"). There is no count cap
    #     anymore (#1692), so this is the only overflow record.
    #   - tools.confirmation "No ConversationManager" — evals never wire one
    #     up; the legacy event-bus path is the intended eval behavior.
    #   - tool_execution "widget registry is not initialized" — evals don't
    #     render widgets; stripping is the intended eval behavior.
    for name in (
        "decafclaw.tools.tool_registry",
        "decafclaw.tools.confirmation",
        "decafclaw.tool_execution",
    ):
        logging.getLogger(name).setLevel(logging.ERROR)

    # Load test cases
    path = Path(args.path)
    if path.is_dir():
        yaml_files = sorted(path.glob("*.yaml"))
    else:
        yaml_files = [path]

    all_cases = []
    sources = []
    for yf in yaml_files:
        with open(yf) as f:
            cases = yaml.safe_load(f)
        if isinstance(cases, list):
            all_cases.extend(cases)
            sources.append(str(yf))

    if not all_cases:
        print("No test cases found.")
        sys.exit(1)

    config = load_config()

    # Initialize provider registry
    from ..llm import init_providers

    init_providers(config)

    # Resolve model: check model_configs first, then fall back to raw name
    model_name = args.model or config.default_model or config.llm.model
    judge_model = args.judge_model or (matrix_models[0] if matrix_models else model_name)

    if matrix_models:
        print(f"\ndecafclaw eval — matrix [{', '.join(matrix_models)}] — {args.path}\n")
        any_failed, waste_over = _run_matrix_models(
            matrix_models,
            all_cases,
            config,
            sources,
            judge_model,
            args.verbose,
            args.concurrency,
            args.max_waste_rate,
        )
    else:
        print(f"\ndecafclaw eval — {model_name} — {args.path}\n")
        any_failed, waste_over = _run_eval_iterations(
            args.repeat,
            all_cases,
            config,
            sources,
            judge_model,
            args.model,
            args.verbose,
            args.concurrency,
            args.max_waste_rate,
        )

    sys.exit(1 if (any_failed or waste_over) else 0)


if __name__ == "__main__":
    main()
