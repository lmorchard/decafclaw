"""Tests for the git-essentials contrib skill's read-only Git probe tools.

Each test builds a real throwaway Git repository under ``tmp_path`` so the
tools run against actual ``git`` output rather than mocked subprocesses.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

_THIS_DIR = Path(__file__).parent
_TOOLS_SPEC = importlib.util.spec_from_file_location("decafclaw_contrib_git_essentials", _THIS_DIR / "tools.py")
assert _TOOLS_SPEC is not None and _TOOLS_SPEC.loader is not None
git_essentials = importlib.util.module_from_spec(_TOOLS_SPEC)
sys.modules["decafclaw_contrib_git_essentials"] = git_essentials
_TOOLS_SPEC.loader.exec_module(git_essentials)


def make_ctx(workspace: Path):
    return SimpleNamespace(config=SimpleNamespace(workspace_path=workspace))


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=Test User", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main", ".")
    return path


def commit(repo: Path, name: str, content: str, message: str) -> Path:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "-q", "--no-verify", "-m", message)
    return target


def test_tool_registration_and_skill_frontmatter():
    assert set(git_essentials.TOOLS) == {"git_status", "git_diff", "git_log"}
    tool_names = {definition["function"]["name"] for definition in git_essentials.TOOL_DEFINITIONS}
    assert tool_names == set(git_essentials.TOOLS)

    text = (_THIS_DIR / "SKILL.md").read_text()
    _, frontmatter, _ = text.split("---", 2)
    meta = yaml.safe_load(frontmatter)
    assert meta["name"] == "git-essentials"
    assert meta["description"]
    allowed = meta.get("allowed-tools", "")
    if isinstance(allowed, str):
        allowed = [entry.strip() for entry in allowed.split(",")]
    assert set(allowed) == {"git_status", "git_diff", "git_log"}


async def test_git_status_dirty_workspace(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "tracked.txt", "original\n", "initial")
    # Staged: a new file added to the index.
    commit(workspace, "staged.txt", "staged\n", "add staged file")
    git(workspace, "reset", "-q", "--soft", "HEAD~1")  # keep it staged, not committed
    # Unstaged: modify a tracked file without staging.
    (workspace / "tracked.txt").write_text("modified\n")
    # Untracked: a brand-new file.
    (workspace / "untracked.txt").write_text("fresh\n")

    result = await git_essentials.git_status(make_ctx(workspace))

    data = result.data
    assert data["branch"] == "main"
    assert data["clean"] is False
    assert data["staged"] == ["staged.txt"]
    assert data["unstaged"] == ["tracked.txt"]
    assert data["untracked"] == ["untracked.txt"]


async def test_git_status_clean_workspace(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "tracked.txt", "original\n", "initial")

    result = await git_essentials.git_status(make_ctx(workspace))

    data = result.data
    assert data["branch"] == "main"
    assert data["clean"] is True
    assert data["staged"] == []
    assert data["unstaged"] == []
    assert data["untracked"] == []
    # No upstream configured: ahead/behind are unknown, not zero.
    assert data["ahead"] is None
    assert data["behind"] is None


async def test_git_status_ahead_behind(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(workspace, "remote", "add", "origin", str(remote))
    commit(workspace, "tracked.txt", "original\n", "initial")
    git(workspace, "push", "-q", "-u", "origin", "main")

    # A local-only commit makes the branch ahead.
    commit(workspace, "tracked.txt", "ahead\n", "ahead by one")
    result = await git_essentials.git_status(make_ctx(workspace))
    assert result.data["ahead"] == 1
    assert result.data["behind"] == 0

    # Another clone advances the remote; after a fetch the branch is behind.
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(remote), str(clone))
    commit(clone, "tracked.txt", "behind\n", "remote advances")
    git(clone, "push", "-q", "origin", "main")
    git(workspace, "fetch", "-q", "origin")

    result = await git_essentials.git_status(make_ctx(workspace))
    assert result.data["ahead"] == 1
    assert result.data["behind"] == 1


async def test_git_status_path_outside_workspace_errors(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    ctx = make_ctx(workspace)

    result = await git_essentials.git_status(ctx, path="../outside")

    assert result.text.startswith("[error:")
    assert "outside" in result.text


async def test_git_status_outside_git_repo_errors(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = await git_essentials.git_status(make_ctx(workspace))

    assert result.text.startswith("[error:")


async def test_git_diff_returns_unified_diff_without_textconv(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    # Assign a diff driver so textconv actually fires on plain `git diff`.
    commit(workspace, ".gitattributes", "*.txt diff=txt\n", "enable textconv driver")
    commit(workspace, "doc.txt", "alpha\nbeta\n", "initial")
    (workspace / "doc.txt").write_text("alpha\nbeta-modified\n")
    # A textconv that would poison output if it ran.
    git(workspace, "config", "diff.txt.textconv", "echo TEXTCONV_POISON")

    # Sanity: the plain command would run the filter.
    plain = subprocess.run(["git", "diff", "--", "doc.txt"], cwd=workspace, capture_output=True, text=True, check=True)
    assert "TEXTCONV_POISON" in plain.stdout

    result = await git_essentials.git_diff(make_ctx(workspace))

    assert "TEXTCONV_POISON" not in result.text
    assert "+beta-modified" in result.text
    assert "-beta\n" in result.text
    assert result.data["path"] == "."


async def test_git_diff_staged_and_file_filter(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "a.txt", "a1\n", "initial")
    commit(workspace, "b.txt", "b1\n", "second")
    (workspace / "a.txt").write_text("a2\n")
    git(workspace, "add", "a.txt")
    (workspace / "b.txt").write_text("b2\n")

    unstaged = await git_essentials.git_diff(make_ctx(workspace))
    assert "+b2" in unstaged.text
    assert "a2" not in unstaged.text

    staged = await git_essentials.git_diff(make_ctx(workspace), staged=True)
    assert "+a2" in staged.text
    assert "b2" not in staged.text

    filtered = await git_essentials.git_diff(make_ctx(workspace), file="a.txt")
    assert filtered.text == "(no changes)"

    filtered_staged = await git_essentials.git_diff(make_ctx(workspace), staged=True, file="a.txt")
    assert "+a2" in filtered_staged.text


async def test_git_diff_file_outside_workspace_errors(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "a.txt", "a1\n", "initial")

    result = await git_essentials.git_diff(make_ctx(workspace), file="../secret.txt")

    assert result.text.startswith("[error:")
    assert "outside" in result.text


async def test_git_log_returns_requested_commits(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "one.txt", "1\n", "first commit")
    commit(workspace, "two.txt", "2\n", "second commit")
    commit(workspace, "three.txt", "3\n", "third commit")

    result = await git_essentials.git_log(make_ctx(workspace), limit=2)

    commits = result.data["commits"]
    assert len(commits) == 2
    assert result.data["count"] == 2
    # Newest first.
    assert commits[0]["subject"] == "third commit"
    assert commits[1]["subject"] == "second commit"
    for entry in commits:
        assert len(entry["hash"]) == 40
        assert entry["author"] == "Test User"
        assert entry["date"]


async def test_git_log_default_limit(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    for index in range(7):
        commit(workspace, f"f{index}.txt", f"{index}\n", f"commit {index}")

    result = await git_essentials.git_log(make_ctx(workspace))

    assert len(result.data["commits"]) == 5


async def test_git_log_rejects_non_positive_limit(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    commit(workspace, "one.txt", "1\n", "first commit")

    result = await git_essentials.git_log(make_ctx(workspace), limit=0)

    assert result.text.startswith("[error:")


async def test_git_log_path_outside_workspace_errors(tmp_path):
    workspace = init_repo(tmp_path / "workspace")
    ctx = make_ctx(workspace)

    result = await git_essentials.git_log(ctx, path=str(tmp_path))

    assert result.text.startswith("[error:")
    assert "outside" in result.text
