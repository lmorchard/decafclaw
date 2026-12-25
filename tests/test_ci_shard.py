"""Guards on scripts/ci_shard.py, the CI pytest sharding helper.

The shard jobs in .github/workflows/ci.yml split the suite by asking
ci_shard.py for per-shard file lists. If that partition is ever wrong —
a file in two shards (double work, flaky contention) or none (silently
untested in CI) — the failure is invisible until something regresses
unnoticed. These tests pin the partition invariants against the real
tracked-file universe.
"""

import importlib.util
import json
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "ci_shard.py"
WEIGHTS = REPO_ROOT / "scripts" / "ci_shard_weights.json"


def _load_ci_shard():
    spec = importlib.util.spec_from_file_location("ci_shard", SCRIPT)
    assert spec is not None and spec.loader is not None, f"cannot load {SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_tracked_test_file_lands_in_exactly_one_shard():
    ci_shard = _load_ci_shard()
    files = ci_shard.tracked_test_files()
    assert files, "expected tracked test files to exist"
    shards = ci_shard.assign_shards(files, ci_shard.load_weights(), of=3)
    assert len(shards) == 3
    assigned = [f for shard in shards for f in shard]
    assert len(assigned) == len(set(assigned)), "a test file was assigned to more than one shard"
    assert set(assigned) == set(files), "shards do not cover every tracked test file"
    assert all(shard for shard in shards), "a shard selected no files"


def test_weights_file_is_valid_if_present():
    if not WEIGHTS.exists():
        return
    data = json.loads(WEIGHTS.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    for key, value in data.items():
        assert isinstance(key, str) and key, f"bad weights key: {key!r}"
        assert isinstance(value, (int, float)) and value > 0, f"bad weight for {key}: {value!r}"


def test_cli_rejects_out_of_range_shard():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--shard", "4", "--of", "3"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0, f"expected failure for out-of-range shard, got:\n{result.stdout}"


def test_cli_prints_one_shard_of_files():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--shard", "2", "--of", "3"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected a single line of files, got {len(lines)}"
    files = lines[0].split()
    assert files and all(f.endswith(".py") for f in files)
    for path in files:
        assert (REPO_ROOT / path).is_file(), f"shard listed a missing file: {path}"
