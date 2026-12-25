#!/usr/bin/env python3
"""Split the tracked pytest corpus into balanced shards for CI.

The three pytest-shard-* jobs in .github/workflows/ci.yml each ask this
script for their slice of the test files:

    uv run python scripts/ci_shard.py --shard 1 --of 3

Assignment is deterministic longest-processing-time (LPT) bin packing over
per-file cost estimates in ci_shard_weights.json (seconds, measured from a
full ``pytest --durations=0`` run with the CI marker filter
``-m "not integration and not browser"`` so browser/integration tests —
which the shard jobs deselect — do not inflate their files' weights).
Files missing from the weights file get DEFAULT_WEIGHT; the weights are a
balancing heuristic, not a correctness gate. The partition itself (every
tracked test file in exactly one shard) is what tests/test_ci_shard.py
guards.

To refresh weights after large suite changes: run the full suite with
``--durations=0`` under the CI marker filter, sum seconds per file, and
keep files costing >= 1.0s in ci_shard_weights.json.
"""

import argparse
import json
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WEIGHTS_PATH = REPO_ROOT / "scripts" / "ci_shard_weights.json"
DEFAULT_WEIGHT = 0.5


def _is_test_file(name: str) -> bool:
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def tracked_test_files() -> list[str]:
    """Every tracked test file under the collection roots, sorted.

    Mirrors what pytest collects from ``testpaths`` (tests/, contrib/);
    test_pytest_collection.py guards that the roots cover all tracked
    test files, so git ls-files here and there stay in agreement.
    """
    out = subprocess.run(
        ["git", "ls-files", "--", "tests", "contrib"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return sorted(f for f in out if _is_test_file(pathlib.PurePosixPath(f).name))


def load_weights() -> dict[str, float]:
    if not WEIGHTS_PATH.exists():
        print(f"ci_shard: no weights file at {WEIGHTS_PATH}; using uniform defaults", file=sys.stderr)
        return {}
    data = json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))
    return {key: float(value) for key, value in data.items()}


def assign_shards(files: list[str], weights: dict[str, float], of: int) -> list[list[str]]:
    """Deterministic LPT packing: heaviest files first, each to the
    least-loaded shard (ties break by shard index)."""

    def cost(file: str) -> float:
        return weights.get(file, DEFAULT_WEIGHT)

    shards: list[list[str]] = [[] for _ in range(of)]
    loads = [0.0] * of
    for file in sorted(files, key=lambda f: (-cost(f), f)):
        target = min(range(of), key=lambda i: (loads[i], i))
        shards[target].append(file)
        loads[target] += cost(file)
    return shards


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print one CI shard's test files, space-separated.")
    parser.add_argument("--shard", type=int, required=True, help="1-based shard number")
    parser.add_argument("--of", type=int, required=True, help="total number of shards")
    args = parser.parse_args(argv)
    if args.of < 1 or not 1 <= args.shard <= args.of:
        parser.error(f"--shard must be in 1..{args.of}, got {args.shard}")

    files = tracked_test_files()
    if not files:
        print("ci_shard: no tracked test files found (run from a git checkout)", file=sys.stderr)
        return 1

    weights = load_weights()
    shards = assign_shards(files, weights, args.of)
    selected = shards[args.shard - 1]
    if not selected:
        print(f"ci_shard: shard {args.shard}/{args.of} selected no files", file=sys.stderr)
        return 1

    loads = [sum(weights.get(f, DEFAULT_WEIGHT) for f in shard) for shard in shards]
    balance = ", ".join(f"shard {i + 1}: {len(shard)} files/{loads[i]:.0f}s" for i, shard in enumerate(shards))
    print(f"ci_shard: {balance}", file=sys.stderr)
    print(" ".join(selected))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
