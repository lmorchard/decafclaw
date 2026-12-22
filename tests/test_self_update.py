"""Tests for human-only self-update module (#981).

Guarded update logic wrapping git pull, uv sync, and systemctl restart.
Includes the load-bearing import-boundary test.
"""

from __future__ import annotations

import pathlib
import re
from unittest.mock import MagicMock

import pytest

from decafclaw.self_update import (
    UpdateResult,
    find_repo_dir,
    get_busy_conversations,
    perform_self_update,
)


def test_no_agent_side_update_imports():
    """self_update.py must not be reachable from tools/ or skills/ — the
    load-bearing 'agent cannot update itself' guarantee."""
    root = pathlib.Path(__file__).resolve().parent.parent / "src" / "decafclaw"
    import_line_re = re.compile(r"^\s*(import|from)\s+.*\bself_update\b", re.MULTILINE)
    offenders = []
    for sub in ("tools", "skills"):
        for py in (root / sub).rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            if import_line_re.search(text):
                offenders.append(str(py))
    assert not offenders, f"self_update.py imported by agent-side code: {offenders}"


def test_find_repo_dir(tmp_path):
    # Within repo checkout
    repo = find_repo_dir()
    assert repo is not None
    assert (repo / ".git").exists()

    # Outside repo checkout
    outside = tmp_path / "not_a_repo"
    outside.mkdir()
    assert find_repo_dir(outside) is None


def test_get_busy_conversations():
    # Manager is None
    assert get_busy_conversations(None) == []

    # Mock manager with idle and busy states
    manager = MagicMock()
    idle_state = MagicMock(busy=False, agent_task=None)
    busy_state = MagicMock(busy=True, agent_task=None)
    task = MagicMock()
    task.done.return_value = False
    task_busy_state = MagicMock(busy=False, agent_task=task)

    manager._conversations = {
        "conv-idle": idle_state,
        "conv-busy-1": busy_state,
        "conv-busy-2": task_busy_state,
    }

    index = MagicMock()
    conv1 = MagicMock(title="Tackle Issue")
    index.get.side_effect = lambda cid: conv1 if cid == "conv-busy-1" else None

    busy = get_busy_conversations(manager, index)
    assert len(busy) == 2
    assert "'Tackle Issue' (conv-bus)" in busy
    assert "conv-bus" in busy


@pytest.mark.asyncio
async def test_refuses_when_active_turns_present(tmp_path):
    manager = MagicMock()
    manager._conversations = {"c1": MagicMock(busy=True, agent_task=None)}

    runner_called = False

    async def fake_runner(cmd, cwd=None, env=None):
        nonlocal runner_called
        runner_called = True
        return 0, "", ""

    res = await perform_self_update(
        manager=manager,
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert not res.ok
    assert "active turn(s)" in res.message
    assert not runner_called


@pytest.mark.asyncio
async def test_aborts_when_working_tree_dirty(tmp_path):
    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, " M src/decafclaw/agent.py\n", ""
        return 0, "", ""

    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert not res.ok
    assert "working tree is dirty" in res.message


@pytest.mark.asyncio
async def test_aborts_when_no_upstream_branch(tmp_path):
    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 1, "", "fatal: no upstream configured"
        return 0, "", ""

    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert not res.ok
    assert "no deploy branch" in res.message


@pytest.mark.asyncio
async def test_aborts_when_branch_diverged(tmp_path):
    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "origin/main", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 1, "", ""
        return 0, "", ""

    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert not res.ok
    assert "diverged" in res.message


@pytest.mark.asyncio
async def test_already_up_to_date(tmp_path):
    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "origin/main", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 0, "", ""
        if cmd[:2] == ["git", "log"]:
            return 0, "", ""
        return 0, "", ""

    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert res.ok
    assert "already up to date" in res.message.lower()


@pytest.mark.asyncio
async def test_shows_incoming_commits_when_unconfirmed(tmp_path):
    incoming = "abc1234 feat: add cool feature\ndef5678 fix: resolve bug"

    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            if cmd[2] == "--verify":
                return 0, "", ""
            return 0, "origin/production\n", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 0, "", ""
        if cmd[:2] == ["git", "log"]:
            return 0, incoming, ""
        return 0, "", ""

    res = await perform_self_update(
        confirmed=False,
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )
    assert res.ok
    assert not res.restarted
    assert "Incoming commits from origin/production:" in res.message
    assert incoming in res.message
    assert "automated deploy" in res.message
    assert "/update confirm" in res.message


def _upstream_fallback_runner(overrides=None):
    """Fake runner for a checkout without origin/production (#2806).

    ``git rev-parse --verify origin/production`` fails, so the candidate falls
    back to ``@{u}``, which resolves to ``origin/main``.
    """
    overrides = overrides or {}

    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            return 1, "", ""  # origin/production absent
        if cmd[:2] == ["git", "rev-parse"]:
            assert cmd[2:] == ["--abbrev-ref", "--symbolic-full-name", "@{u}"], cmd
            return 0, "origin/main\n", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return overrides.get("merge_base", (0, "", ""))
        if cmd[:2] == ["git", "log"]:
            return overrides.get("log", (0, "abc1234 feat: something\n", ""))
        return 0, "", ""

    return fake_runner


@pytest.mark.asyncio
async def test_incoming_message_shows_resolved_upstream_not_placeholder(tmp_path):
    """#2806: the preview must name the resolved upstream branch, not @{u}."""
    res = await perform_self_update(
        confirmed=False,
        repo_dir=tmp_path,
        cmd_runner=_upstream_fallback_runner(),
    )
    assert res.ok
    assert "Incoming commits from origin/main:" in res.message
    assert "@{u}" not in res.message


@pytest.mark.asyncio
async def test_up_to_date_message_shows_resolved_upstream_not_placeholder(tmp_path):
    """#2806: 'already up to date' must name the resolved upstream branch."""
    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=_upstream_fallback_runner(overrides={"log": (0, "", "")}),
    )
    assert res.ok
    assert "already up to date with origin/main" in res.message.lower()
    assert "@{u}" not in res.message


@pytest.mark.asyncio
async def test_diverged_message_shows_resolved_upstream_not_placeholder(tmp_path):
    """#2806: the diverged error must name the resolved upstream branch."""
    res = await perform_self_update(
        repo_dir=tmp_path,
        cmd_runner=_upstream_fallback_runner(
            overrides={"merge_base": (1, "", ""), "log": (0, "abc1234 feat: something\n", "")}
        ),
    )
    assert not res.ok
    assert "diverged from origin/main" in res.message
    assert "@{u}" not in res.message


@pytest.mark.asyncio
async def test_confirm_starts_deploy_unit_without_inline_pull(tmp_path):
    executed = []

    async def fake_runner(cmd, cwd=None, env=None):
        executed.append(cmd)
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "origin/production", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 0, "", ""
        if cmd[:2] == ["git", "log"]:
            return 0, "abc1234 feat", ""
        return 0, "", ""

    res = await perform_self_update(
        confirmed=True,
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )

    assert res.ok
    assert res.restarted
    assert "Deploy started" in res.message
    assert ["systemctl", "--user", "start", "--no-block", "decafclaw-deploy.service"] in executed
    assert ["git", "pull", "--ff-only"] not in executed
    assert ["uv", "sync"] not in executed
    assert ["systemctl", "--user", "restart", "--no-block", "decafclaw"] not in executed


@pytest.mark.asyncio
async def test_confirm_reports_deploy_unit_start_failure(tmp_path):
    async def fake_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "origin/production", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 0, "", ""
        if cmd[:2] == ["git", "log"]:
            return 0, "abc1234 feat", ""
        if cmd[:3] == ["systemctl", "--user", "start"]:
            return 1, "", "Failed to connect to bus"
        return 0, "", ""

    res = await perform_self_update(
        confirmed=True,
        repo_dir=tmp_path,
        cmd_runner=fake_runner,
    )

    assert not res.ok
    assert "deploy service" in res.message


@pytest.mark.asyncio
async def test_confirm_saves_and_cleans_up_restart_wake(tmp_path, config):
    from decafclaw.restart_wake import new_restart_wake

    wake = new_restart_wake(conv_id="conv-1", reason="test", transport="web")
    wake_path = config.agent_path / "restart_wakes" / "conv-1.json"

    async def ok_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "origin/production", ""
        if cmd[:2] == ["git", "fetch"]:
            return 0, "", ""
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return 0, "", ""
        if cmd[:2] == ["git", "log"]:
            return 0, "abc1234 feat", ""
        return 0, "", ""

    res = await perform_self_update(
        confirmed=True,
        repo_dir=tmp_path,
        cmd_runner=ok_runner,
        config=config,
        wake=wake,
    )
    assert res.ok
    assert wake_path.exists()

    wake_path.unlink()

    async def failing_runner(cmd, cwd=None, env=None):
        if cmd[:3] == ["systemctl", "--user", "start"]:
            return 1, "", "Failed to connect to bus"
        return await ok_runner(cmd, cwd, env)

    res = await perform_self_update(
        confirmed=True,
        repo_dir=tmp_path,
        cmd_runner=failing_runner,
        config=config,
        wake=wake,
    )
    assert not res.ok
    assert not wake_path.exists()
