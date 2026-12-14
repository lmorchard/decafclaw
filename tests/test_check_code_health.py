"""Guards for the code-size and complexity ratchet (#2442).

Core modules grew into multi-thousand-line files (`shell_tools.py` at ~3,900
lines) because nothing in `make check` objected: new features appended to
already oversized files instead of extracting cohesive modules. The ratchet
enforces per-file line caps and per-function cyclomatic-complexity caps for
new files, and a checked-in baseline manifest ratchets legacy oversized
files down: they may shrink or stay equal, never grow.

These tests protect the invariants the gate exists for:

- It passes on the committed tree (baseline is accurate, `make check` green).
- A new file over the line cap fails; one exactly at the cap passes.
- A new file with an over-complex function fails (branches, bool chains,
  ternaries, and comprehension filters all count).
- A baselined file that grows past its recorded baseline fails; one that
  shrinks passes and is reminded to tighten the baseline.
- Exemptions are explicit manifest entries and skip the file.
- `--update-baseline` ratchets entries down and removes them when a file
  drops under the caps; it refuses to raise an entry or baseline a new
  oversized file (that would defeat the gate).
- It stays wired into `make check`, and CI runs `make check`.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = REPO_ROOT / "Makefile"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_code_health.py"


def run_check(*args: object) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(CHECK_SCRIPT)] + [str(a) for a in args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=REPO_ROOT)


def write_manifest(
    tmp_path: Path,
    *,
    line_cap: int = 100,
    cc_cap: int = 5,
    baseline: dict | None = None,
    exemptions: dict | None = None,
) -> Path:
    manifest = {
        "line_cap": line_cap,
        "cc_cap": cc_cap,
        "baseline": baseline or {},
        "exemptions": exemptions or {},
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


def write_lines_file(path: Path, n_lines: int) -> Path:
    """A file of exactly `n_lines` comment-only lines (parses, no functions)."""
    path.write_text("\n".join(f"# line {i}" for i in range(n_lines)) + "\n", encoding="utf-8")
    return path


def test_gate_passes_on_committed_tree():
    result = run_check()  # no args -> every Python file under the scan roots
    assert result.returncode == 0, result.stdout + result.stderr


def test_new_file_over_line_cap_fails(tmp_path: Path):
    manifest = write_manifest(tmp_path)
    big = write_lines_file(tmp_path / "big.py", 101)
    result = run_check(big, "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "big.py" in result.stderr
    assert "line cap" in result.stderr


def test_new_file_at_line_cap_passes(tmp_path: Path):
    manifest = write_manifest(tmp_path)
    exact = write_lines_file(tmp_path / "exact.py", 100)
    result = run_check(exact, "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr


def test_new_file_over_complexity_cap_fails(tmp_path: Path):
    manifest = write_manifest(tmp_path)
    branchy = tmp_path / "branchy.py"
    branchy.write_text(
        "def classify(a, b, c):\n"
        "    if a:\n"
        "        pass\n"
        "    if b:\n"
        "        pass\n"
        "    if c:\n"
        "        pass\n"
        "    for _ in range(3):\n"
        "        pass\n"
        "    while False:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError:\n"
        "        pass\n"
        "    return None\n",
        encoding="utf-8",
    )
    result = run_check(branchy, "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "classify" in result.stderr
    assert "complexity" in result.stderr


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        # BoolOp chains: each extra operand is a decision.
        ("def f(a, b, c, d, e, g):\n    return a and b and c and d and e and g\n", "bool"),
        # Ternary counts as one branch.
        ("def f(a, b):\n    return a if b else not a\n", "ternary"),
        # Comprehension filters count.
        ("def f(xs):\n    return [x for x in xs if x and not x]\n", "comprehension"),
    ],
)
def test_complexity_counts_boolops_ternaries_comprehensions(tmp_path: Path, body: str, needle: str):
    """A function whose only branches are boolops/ternary/comprehension still trips the cap."""
    manifest = write_manifest(tmp_path, cc_cap=1)
    mod = tmp_path / "mod.py"
    mod.write_text(body, encoding="utf-8")
    result = run_check(mod, "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr.lower()


def test_ratchet_growth_past_baseline_fails(tmp_path: Path):
    """A baselined file may not grow beyond its recorded line count."""
    baselined = write_lines_file(tmp_path / "legacy.py", 80)
    manifest = write_manifest(tmp_path, baseline={str(baselined): {"lines": 80}})
    write_lines_file(tmp_path / "legacy.py", 85)  # grew past the ratchet
    result = run_check(tmp_path / "legacy.py", "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "baseline" in result.stderr


def test_ratchet_allows_growth_up_to_baseline_above_cap(tmp_path: Path):
    """A legacy file over the global cap is held at its baseline, not the cap."""
    baselined = write_lines_file(tmp_path / "legacy.py", 150)
    manifest = write_manifest(tmp_path, line_cap=50, baseline={str(baselined): {"lines": 150}})
    write_lines_file(tmp_path / "legacy.py", 120)  # over the cap, under the baseline
    result = run_check(tmp_path / "legacy.py", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ratchet_shrink_passes_with_tighten_reminder(tmp_path: Path):
    """Shrinking below the caps passes and reminds the author to tighten the baseline."""
    baselined = write_lines_file(tmp_path / "legacy.py", 150)
    manifest = write_manifest(tmp_path, line_cap=100, baseline={str(baselined): {"lines": 150}})
    write_lines_file(tmp_path / "legacy.py", 60)  # now under the cap
    result = run_check(tmp_path / "legacy.py", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "update-baseline" in combined or "tighten" in combined.lower()


def test_exemption_skips_file(tmp_path: Path):
    generated = write_lines_file(tmp_path / "generated.py", 500)
    manifest = write_manifest(tmp_path, exemptions={str(generated): "generated output; do not hand-edit"})
    result = run_check(generated, "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr


def test_update_baseline_ratchets_down(tmp_path: Path):
    legacy = write_lines_file(tmp_path / "legacy.py", 150)
    manifest = write_manifest(tmp_path, line_cap=100, baseline={str(legacy): {"lines": 150}})
    result = run_check(legacy, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert updated["baseline"][str(legacy)]["lines"] == 150
    # Grow by one line: the ratchet now fails.
    write_lines_file(tmp_path / "legacy.py", 151)
    result = run_check(legacy, "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    # Shrink below the entry: update rewrites the entry down, then removal.
    write_lines_file(tmp_path / "legacy.py", 120)
    result = run_check(legacy, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert updated["baseline"][str(legacy)]["lines"] == 120
    write_lines_file(tmp_path / "legacy.py", 90)  # under the 100-line cap
    result = run_check(legacy, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert str(legacy) not in updated["baseline"]


def test_update_baseline_scoped_keeps_untouched_entries(tmp_path: Path):
    """Scoped --update-baseline merges: only the files it is given may change.

    PR #2509 review finding: update_baseline() rebuilt the whole baseline map
    from the invocation's paths alone, so `check_code_health.py <file-a>
    --update-baseline` silently dropped every other entry — and _plan_entry
    then refuses to re-add a dropped entry, bricking the gate until the JSON
    is hand-edited or reverted via git.
    """
    legacy_a = write_lines_file(tmp_path / "legacy_a.py", 150)
    legacy_b = write_lines_file(tmp_path / "legacy_b.py", 200)
    manifest = write_manifest(
        tmp_path, line_cap=100, baseline={str(legacy_a): {"lines": 150}, str(legacy_b): {"lines": 200}}
    )

    # Scoped invocation on a file that dropped under the caps: its entry is
    # dropped, and the untouched file's entry must survive verbatim.
    write_lines_file(tmp_path / "legacy_a.py", 90)
    result = run_check(legacy_a, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert str(legacy_a) not in updated["baseline"]
    assert updated["baseline"][str(legacy_b)] == {"lines": 200}

    # The surviving entry still ratchets: growing legacy_b fails.
    write_lines_file(tmp_path / "legacy_b.py", 201)
    result = run_check(legacy_b, "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr

    # Scoped invocation on a file that only shrank: its entry tightens and
    # the other entry is untouched.
    write_lines_file(tmp_path / "legacy_b.py", 180)
    result = run_check(legacy_b, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 0, result.stdout + result.stderr
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert updated["baseline"][str(legacy_b)] == {"lines": 180}


def test_update_baseline_refuses_to_raise_entry(tmp_path: Path):
    legacy = write_lines_file(tmp_path / "legacy.py", 130)
    manifest = write_manifest(tmp_path, line_cap=100, baseline={str(legacy): {"lines": 100}})
    result = run_check(legacy, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "shrink" in result.stderr.lower()


def test_update_baseline_refuses_new_oversized_file(tmp_path: Path):
    """Baselining a brand-new oversized file would defeat the gate."""
    fresh = write_lines_file(tmp_path / "fresh.py", 300)
    manifest = write_manifest(tmp_path)
    result = run_check(fresh, "--update-baseline", "--baseline", manifest)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "exempt" in result.stderr.lower() or "refactor" in result.stderr.lower()


def test_unparseable_file_fails(tmp_path: Path):
    broken = tmp_path / "broken.py"
    broken.write_text("def f(:\n", encoding="utf-8")
    manifest = write_manifest(tmp_path)
    result = run_check(broken, "--baseline", manifest)
    assert result.returncode == 1
    assert "parse" in result.stderr.lower()


def test_makefile_wires_gate_into_check():
    """The gate must be a prerequisite of `check`, so CI (which runs
    `make check`) gates it."""
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^check:\s*(.*)$", line)
        if match:
            assert "check-code-health" in match.group(1), (
                "`check` no longer depends on check-code-health — the ratchet would run nowhere. Re-add it (see #2442)."
            )
            return
    raise AssertionError("no `check:` target found in the Makefile")


def test_ci_runs_make_check():
    """CI must invoke `make check` so the composed gate actually runs on PRs."""
    assert "make check" in CI_WORKFLOW.read_text(encoding="utf-8")
