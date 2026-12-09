"""Guards for the ``opencode-dev`` worker recipe (ghflow-worker image).

Two failures made a remote delivery session unable to finish its git work
(issue #2113):

1. The image set a git credential helper but no committer identity, so the
   first ``git commit`` died with "unable to auto-detect email address".
2. Scavenger clones are routinely shallow (``git clone --depth 1``), and
   ghflow's ``worktree ensure`` then cannot merge ``origin/main``: it aborts
   with "refusing to merge unrelated histories" and ref fetches fail with
   "Not a valid object name origin/<branch>".

A bare ``git fetch`` in a shallow repo stays shallow, so the image installs a
system-wide ``post-checkout`` hook that deepens the checkout on creation.

These tests read the Dockerfile for the pinned config *and* run the same
config against real git in a throwaway repo, so a change that removes or
neuters the behavior fails here rather than on a remote delivery.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from contrib.skills.scavenger import scavenger as sc

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


def _recipe_body() -> str:
    resolved = sc.resolve_recipe("opencode-dev", "")
    assert resolved is not None, "opencode-dev recipe is not reachable"
    return Path(resolved[0]).read_text(encoding="utf-8")


def _strip_comments(body: str) -> str:
    """Return the Dockerfile with continuation lines joined and comment lines dropped.

    A whole-file substring search also matches the explanatory header, so it
    would pass even with the directives removed. Match the code only.
    """
    joined = re.sub(r"\\\n\s*", " ", body)
    return "\n".join(line for line in joined.splitlines() if not line.lstrip().startswith("#"))


def _run_git(*args: str, cwd: Path | None, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)


def _git_env(tmp_path: Path, system_config: Path) -> dict[str, str]:
    """An isolated git environment: no user identity, hooks path from the system config."""
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_SYSTEM": str(system_config),
            "GIT_CONFIG_GLOBAL": os.devnull,  # ignore the operator's ~/.gitconfig
            "GIT_CONFIG_NOSYSTEM": "",  # clear: we point SYSTEM at our file
            "HOME": str(tmp_path / "home"),
        }
    )
    # Drop any identity the caller's environment would otherwise leak in, so the
    # only source of user.name/user.email is the system config under test.
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        env.pop(key, None)
    (tmp_path / "home").mkdir(exist_ok=True)
    return env


# --- Dockerfile pins ---------------------------------------------------------


def test_opencode_dev_sets_a_committer_identity() -> None:
    """A commit inside the worker needs user.name/user.email, or delivery dies at commit."""
    code = _strip_comments(_recipe_body())
    assert "git config --system user.name" in code
    assert "git config --system user.email" in code
    # The name and email follow the MokaGnome GitHub-attributed identity.
    assert "GH_USERNAME:-MokaGnome" in code
    assert "me+mokagnome@lmorchard.com" in code


def test_opencode_dev_deepens_shallow_checkouts_via_a_hook() -> None:
    """The image must unshallow checkouts via init.templateDir without shadowing repo hooks."""
    code = _strip_comments(_recipe_body())
    assert "init.templateDir" in code
    assert "core.hooksPath" not in code
    assert "post-checkout" in code
    assert "git fetch --unshallow" in code
    # Safe directory so git trusts the bind-mounted checkout regardless of owner.
    assert "safe.directory" in code


def test_opencode_dev_declares_flex_and_gemini_models_under_otari() -> None:
    """The otari provider block must declare the two newer models (#2337).

    A worker asked for `deepseek-v4.1-flash-1017-flex` or `gemini-3.8-flash`
    got "model not found" because the baked opencode.json only knew the two
    original models.
    """
    code = _strip_comments(_recipe_body())
    # The otari block precedes the portia-llamacpp block in the printf body.
    otari_block = code.split('"portia-llamacpp"')[0]
    assert '"id": "deepseek/deepseek-v4.1-flash-1017-flex"' in otari_block
    assert '"id": "google/gemini-3.8-flash"' in otari_block
    # The originally declared models stay declared.
    assert '"id": "deepseek/deepseek-v4.1-flash-1017"' in otari_block
    assert '"id": "deepseek/deepseek-v4-pro"' in otari_block


# --- Behavior against real git ----------------------------------------------


def _upstream_repo(tmp_path: Path, env: dict[str, str]) -> Path:
    """A small origin with several commits on main, for the shallow-clone check."""
    bare = tmp_path / "upstream.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, env=env)
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, env=env)
    (seed / "a.txt").write_text("a\n", encoding="utf-8")
    _run_git("add", "a.txt", cwd=seed, env=env)
    _run_git("-c", "user.name=s", "-c", "user.email=s@x", "commit", "-qm", "c1", cwd=seed, env=env)
    for i in range(2, 6):
        (seed / "a.txt").write_text(f"{i}\n", encoding="utf-8")
        _run_git("-c", "user.name=s", "-c", "user.email=s@x", "commit", "-qam", f"c{i}", cwd=seed, env=env)
    _run_git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=seed, env=env)
    return bare


def _is_shallow(repo: Path, env: dict[str, str]) -> bool:
    return _run_git("rev-parse", "--is-shallow-repository", cwd=repo, env=env).stdout.strip() == "true"


def test_hook_deepens_a_depth_one_clone(tmp_path: Path) -> None:
    """The documented failure: a ``--depth 1`` clone that cannot merge main.

    With the image's hook seeded via ``init.templateDir``, the clone comes out
    complete, so ``git rev-list --count`` sees full history and repo-local hooks
    still execute normally.
    """
    template_dir = tmp_path / "git-templates"
    hooks = template_dir / "hooks"
    hooks.mkdir(parents=True)
    hook = hooks / "post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        'if [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" = "true" ]; then\n'
        "    git fetch --unshallow --tags --quiet >/dev/null 2>&1 || true\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    system = tmp_path / "gitconfig-system"
    system.write_text(f"[init]\n\ttemplateDir = {template_dir}\n", encoding="utf-8")
    env = _git_env(tmp_path, system)

    bare = _upstream_repo(tmp_path, env)

    # Baseline: an environment WITHOUT the hook config, to prove --depth 1 is shallow.
    empty_templates = tmp_path / "empty-templates"
    empty_templates.mkdir()
    baseline_system = tmp_path / "gitconfig-system-baseline"
    baseline_system.write_text("[user]\n\tname = M\n", encoding="utf-8")
    baseline_env = _git_env(tmp_path, baseline_system)
    baseline_env["GIT_CONFIG_NOSYSTEM"] = "1"
    baseline_env["GIT_TEMPLATE_DIR"] = str(empty_templates)
    plain = tmp_path / "plain"
    subprocess.run(["git", "clone", "-q", "--depth", "1", bare.as_uri(), str(plain)], check=True, env=baseline_env)
    assert _is_shallow(plain, baseline_env), "sanity: a plain --depth 1 clone is shallow"

    hooked = tmp_path / "hooked"
    subprocess.run(["git", "clone", "-q", "--depth", "1", bare.as_uri(), str(hooked)], check=True, env=env)
    assert not _is_shallow(hooked, env), "post-checkout hook should deepen the clone"
    count = _run_git("rev-list", "--count", "HEAD", cwd=hooked, env=env).stdout.strip()
    assert int(count) >= 5, f"expected full history after unshallow, got {count} commits"

    # A repo-local pre-commit hook must still run (init.templateDir does not shadow .git/hooks).
    marker = hooked / "ran-local-hook"
    pre_commit = hooked / ".git" / "hooks" / "pre-commit"
    pre_commit.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    (hooked / "b.txt").write_text("b\n", encoding="utf-8")
    _run_git("add", "b.txt", cwd=hooked, env=env)
    res = _run_git("-c", "user.name=M", "-c", "user.email=m@x", "commit", "-qm", "local hook", cwd=hooked, env=env)
    assert res.returncode == 0, res.stderr
    assert marker.exists(), "repo-local pre-commit hook was shadowed"


def test_system_identity_lets_a_commit_succeed(tmp_path: Path) -> None:
    """With only the Dockerfile's system identity, a commit must not fail on email detection."""
    system = tmp_path / "gitconfig-system"
    system.write_text(
        "[user]\n\tname = MokaGnome\n\temail = me+mokagnome@lmorchard.com\n",
        encoding="utf-8",
    )
    env = _git_env(tmp_path, system)

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    _run_git("add", "f.txt", cwd=repo, env=env)
    res = _run_git("commit", "-qm", "c", cwd=repo, env=env)
    assert res.returncode == 0, f"commit failed without identity config: {res.stderr}"

    ident = _run_git("log", "-1", "--format=%an <%ae>", cwd=repo, env=env).stdout.strip()
    assert ident == "MokaGnome <me+mokagnome@lmorchard.com>"
