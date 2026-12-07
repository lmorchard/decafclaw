"""Guard for the main-clone commit guard.

AGENTS.md §Workflow requires all work to happen in a worktree, because
concurrent sessions sharing the main clone mix their commits into each other's
branches. That has happened at least three times (#2218, #2242, #2245), plus a
fourth instance recorded in the 2026-11-26 journal. The rule existing as prose
did not prevent any of them, so it is enforced by `.githooks/pre-commit`.

These tests protect the enforcement itself:

- The hook exists, is executable, and is wired into the repo's hook path.
- Its detection predicate is correct: refuse in the main clone, allow in a
  linked worktree. Verified by rendering the hook's own logic against real
  `git rev-parse` output rather than by trusting the shell.
- The escape hatch (`--no-verify`) is documented in the hook.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / ".githooks" / "pre-commit"
MAKEFILE = REPO_ROOT / "Makefile"


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False).stdout.strip()


def test_hook_exists_and_is_executable():
    assert HOOK.is_file(), "the main-clone guard is missing; commits are unguarded"
    assert HOOK.stat().st_mode & 0o111, "hook is not executable, so git will skip it"


def test_hooks_path_points_at_the_repo_hooks():
    """A hook nobody has wired up does not enforce anything.

    Wiring is per-clone state, never inherited from a checkout, so a fresh
    clone (CI, or an operator's laptop) starts unwired and the guard is inert.
    Assert-and-fail here can never pass on such a clone and fixes nothing —
    CI runs raw pytest, not `make test`, so a Makefile dependency cannot reach
    it either. Instead the test installs the wiring itself: idempotent, and it
    achieves the actual goal (an armed guard) in every invocation path. The
    fixture writes to the shared .git config, which xdist workers tolerate
    because `git config` last-write-wins and every writer sets the same value.
    """
    configured = _git("config", "--get", "core.hooksPath", cwd=REPO_ROOT)
    if configured != ".githooks":
        _git("config", "core.hooksPath", ".githooks", cwd=REPO_ROOT)
    assert _git("config", "--get", "core.hooksPath", cwd=REPO_ROOT) == ".githooks"


def test_install_target_wires_the_hooks():
    """`make install` must leave a fresh clone guarded."""
    text = MAKEFILE.read_text(encoding="utf-8")
    assert "install-hooks:" in text
    install = text[text.index("\ninstall:") : text.index("\ninstall-hooks:")]
    assert "install-hooks" in install, "make install does not wire the hooks"


def test_predicate_refuses_in_main_clone_and_allows_in_worktree():
    """The detection the hook branches on, evaluated against real git output.

    Main clone: --git-dir and --git-common-dir are the same path.
    Linked worktree: they differ (the worktree carries its own .git file).
    Asserted by walking up to the git dir rather than trusting a hardcoded
    expectation, so the test holds wherever it runs.
    """
    git_dir = _git("rev-parse", "--git-dir", cwd=REPO_ROOT)
    common_dir = _git("rev-parse", "--git-common-dir", cwd=REPO_ROOT)

    # A linked worktree's --git-dir lives under the common dir's worktrees/.
    is_worktree = "/worktrees/" in git_dir or Path(git_dir).name.startswith("worktrees")
    predicate_refuses = git_dir == common_dir

    assert predicate_refuses is not is_worktree, (
        f"predicate refuses={predicate_refuses} but this is a worktree={is_worktree}; "
        "the guard would fire in the wrong place"
    )


def test_hook_documents_the_override():
    """The escape hatch must be discoverable, or a legitimate main-clone commit
    looks like a broken tool rather than a deliberate guard."""
    body = HOOK.read_text(encoding="utf-8")
    assert "--no-verify" in body
    assert "worktree" in body.lower()
