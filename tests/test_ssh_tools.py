"""Native SSH tool tests (#1750)."""

import asyncio
import os
import sys
from pathlib import Path

import pytest

from decafclaw.media import EndTurnConfirm, ToolResult
from decafclaw.ssh_rules import decide, format_rule, load_rules, validate_rule
from decafclaw.tools import ssh_tools


def test_ssh_config_hosts_reads_concrete_aliases(tmp_path):
    config = tmp_path / "config"
    config.write_text("# comment\nHost sandbox edge-*\n  HostName 10.0.0.1\nHost 192.168.1.5\nHost !blocked alias2\n")
    assert ssh_tools._ssh_config_hosts(config) == {"sandbox", "192.168.1.5", "alias2"}


def test_host_allowed_rejects_raw_ip_and_unknown():
    assert ssh_tools._host_allowed("sandbox", {"sandbox"}) is True
    assert ssh_tools._host_allowed("192.168.1.5", {"192.168.1.5"}) is False
    assert ssh_tools._host_allowed("unknown", {"sandbox"}) is False


@pytest.mark.asyncio
async def test_unlisted_host_returns_confirmation(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    result = await ssh_tools.tool_ssh_exec(ctx, "raw-host", "uptime")
    assert isinstance(result.end_turn, EndTurnConfirm)
    assert "not a concrete alias" in result.text
    assert result.data["error"] == "unlisted_host"


@pytest.mark.asyncio
async def test_exec_runs_and_returns_structured_output(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: {"sandbox"})
    calls = []

    async def fake_run(args, timeout):
        calls.append((args, timeout))
        return 0, "hello\n", "", False

    monkeypatch.setattr(ssh_tools, "_run_process", fake_run)
    result = await ssh_tools.tool_ssh_exec(ctx, "sandbox", "echo hello")
    assert result.data == {"host": "sandbox", "exit_code": 0, "stdout": "hello\n", "stderr": ""}
    assert "hello" in result.text
    assert calls[0][0][:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]


@pytest.mark.asyncio
async def test_exec_nonzero_and_timeout(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: {"sandbox"})

    async def failing(args, timeout):
        return 2, "", "permission denied", False

    monkeypatch.setattr(ssh_tools, "_run_process", failing)
    failed = await ssh_tools.tool_ssh_exec(ctx, "sandbox", "false")
    assert failed.data["exit_code"] == 2
    assert "[error: ssh exited 2" in failed.text

    async def slow(args, timeout):
        return None, "", "timed out after 1s", True

    monkeypatch.setattr(ssh_tools, "_run_process", slow)
    timed = await ssh_tools.tool_ssh_exec(ctx, "sandbox", "sleep 10", timeout=1)
    assert timed.data["timed_out"] is True
    assert "timed out" in timed.text


@pytest.mark.asyncio
async def test_copy_requires_workspace_local_path(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: {"sandbox"})
    result = await ssh_tools.tool_ssh_copy(ctx, "sandbox", "/etc/passwd", "/tmp/passwd")
    assert "inside the workspace" in result.text


@pytest.mark.asyncio
async def test_copy_up_and_down(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: {"sandbox"})
    local = Path(ctx.config.workspace_path) / "file.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("x")
    calls = []

    async def fake_run(args, timeout):
        calls.append(args)
        return 0, "", "", False

    monkeypatch.setattr(ssh_tools, "_run_process", fake_run)
    up = await ssh_tools.tool_ssh_copy(ctx, "sandbox", "file.txt", "/tmp/file.txt", "up")
    assert up.data["direction"] == "up"
    assert calls[0][-2].endswith("file.txt")
    assert calls[0][-1] == "sandbox:/tmp/file.txt"

    down = await ssh_tools.tool_ssh_copy(ctx, "sandbox", "file.txt", "/tmp/file.txt", "down")
    assert down.data["direction"] == "down"
    assert calls[1][-2] == "sandbox:/tmp/file.txt"


def _write_rules(config, lines):
    path = config.agent_path / "ssh_rules.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def test_rulebook_loads_and_deny_wins(config):
    _write_rules(
        config,
        [
            '{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}',
            '{"tool": "ssh_exec", "host": "edge-*", "action": "deny"}',
            '{"tool": "*", "host": "edge-*", "action": "allow"}',
            '{"tool": "ssh_exec", "host": "sandbox", "action": "ask"}',
            "not json",
            '{"tool": "ssh_exec", "host": "bad", "action": "nope"}',
        ],
    )
    rules = load_rules(config)
    assert len(rules) == 4
    assert decide(config, "ssh_exec", "scavenger-1") == "allow"
    assert decide(config, "ssh_exec", "edge-1") == "deny"
    assert decide(config, "ssh_exec", "sandbox") == "ask"
    assert decide(config, "ssh_copy", "edge-1") == "allow"
    assert decide(config, "ssh_exec", "unknown") is None


@pytest.mark.asyncio
async def test_rule_allow_unlisted_host_executes(ctx, monkeypatch):
    _write_rules(ctx.config, ['{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}'])
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    calls = []

    async def fake_run(args, timeout):
        calls.append(args)
        return 0, "ok", "", False

    monkeypatch.setattr(ssh_tools, "_run_process", fake_run)
    result = await ssh_tools.tool_ssh_exec(ctx, "scavenger-1", "uptime")
    assert not isinstance(result.end_turn, EndTurnConfirm)
    assert result.data["exit_code"] == 0
    assert calls


@pytest.mark.asyncio
async def test_rule_deny_refuses_exec_and_copy(ctx, monkeypatch):
    _write_rules(ctx.config, ['{"tool": "*", "host": "edge-*", "action": "deny"}'])
    exec_result = await ssh_tools.tool_ssh_exec(ctx, "edge-1", "uptime")
    assert "denied by the SSH rulebook" in exec_result.text
    copy_result = await ssh_tools.tool_ssh_copy(ctx, "edge-1", "file.txt", "/tmp/file.txt")
    assert "denied by the SSH rulebook" in copy_result.text


def test_validate_and_format_rule():
    rule = validate_rule("ssh_exec", "scavenger-*", "allow")
    assert rule.tool == "ssh_exec"
    assert format_rule(rule) == '{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}'
    for args in [
        ("nope", "h", "allow"),
        ("ssh_exec", "", "allow"),
        ("ssh_exec", "a b", "allow"),
        ("ssh_exec", "h", "nope"),
    ]:
        with pytest.raises(ValueError):
            validate_rule(*args)


def _seed_rules(ctx, lines):
    path = ctx.config.agent_path / "ssh_rules.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


@pytest.mark.asyncio
async def test_rule_list_reports_valid_and_malformed(ctx):
    _seed_rules(
        ctx,
        [
            '{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}',
            "not json",
            '{"tool": "ssh_copy", "host": "edge-*", "action": "deny"}',
        ],
    )
    result = await ssh_tools.tool_ssh_rule_list(ctx)
    assert len(result.data["rules"]) == 2
    assert len(result.data["malformed"]) == 1
    assert "1 malformed" in result.text


@pytest.mark.asyncio
async def test_rule_add_rejects_invalid_and_duplicate(ctx, monkeypatch):
    writes = []

    async def fake_write(ctx, lines):
        writes.append(lines)
        return ToolResult(text="wrote")

    monkeypatch.setattr(ssh_tools, "_write_rule_lines", fake_write)
    invalid = await ssh_tools.tool_ssh_rule_add(ctx, "ssh_exec", "h", "nope")
    assert invalid.data["error"] == "invalid_rule"
    assert writes == []

    _seed_rules(ctx, ['{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}'])
    duplicate = await ssh_tools.tool_ssh_rule_add(ctx, "ssh_exec", "scavenger-*", "allow")
    assert duplicate.data["error"] == "duplicate_rule"
    assert writes == []

    added = await ssh_tools.tool_ssh_rule_add(ctx, "ssh_exec", "scavenger-*", "deny")
    assert added.text == "wrote"
    assert writes[-1][-1] == '{"tool": "ssh_exec", "host": "scavenger-*", "action": "deny"}'


@pytest.mark.asyncio
async def test_rule_remove_preserves_unrelated_and_malformed(ctx, monkeypatch):
    _seed_rules(
        ctx,
        [
            '{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}',
            "not json",
            '{"tool": "ssh_exec", "host": "edge-*", "action": "deny"}',
        ],
    )
    writes = []

    async def fake_write(ctx, lines):
        writes.append(lines)
        return ToolResult(text="wrote")

    monkeypatch.setattr(ssh_tools, "_write_rule_lines", fake_write)
    result = await ssh_tools.tool_ssh_rule_remove(ctx, "ssh_exec", "scavenger-*", "allow")
    assert result.text == "wrote"
    assert writes[-1] == [
        "not json",
        '{"tool": "ssh_exec", "host": "edge-*", "action": "deny"}',
    ]

    missing = await ssh_tools.tool_ssh_rule_remove(ctx, "ssh_exec", "missing")
    assert missing.data["error"] == "not_found"


# ---------------------------------------------------------------------------
# Background execution (#2171)
# ---------------------------------------------------------------------------


def _fake_ssh_bin(tmp_path, monkeypatch, *, slow=False):
    """Put a fake ``ssh`` on PATH so background jobs never touch the network."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    body = "#!/bin/sh\n"
    if slow:
        body += "sleep 30\n"
    body += 'echo "fake-ssh $*"\nexit 0\n'
    script.write_text(body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    return bin_dir


def _job_manager(ctx):
    from decafclaw.skills.background.tools import get_job_manager

    return get_job_manager(ctx)


@pytest.mark.asyncio
async def test_background_start_denied_by_rule(ctx):
    _write_rules(ctx.config, ['{"tool": "ssh_background_start", "host": "edge-*", "action": "deny"}'])
    result = await ssh_tools.tool_ssh_background_start(ctx, "edge-1", "uptime")
    assert "denied by the SSH rulebook" in result.text
    assert result.data["error"] == "ssh_rule_denied"


@pytest.mark.asyncio
async def test_background_start_unlisted_host_returns_confirmation(ctx, monkeypatch):
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    result = await ssh_tools.tool_ssh_background_start(ctx, "raw-host", "uptime")
    assert isinstance(result.end_turn, EndTurnConfirm)
    assert result.data["error"] == "unlisted_host"


@pytest.mark.asyncio
async def test_background_start_runs_ssh_and_status_reads_output(ctx, monkeypatch, tmp_path):
    _write_rules(ctx.config, ['{"tool": "ssh_background_start", "host": "scavenger-*", "action": "allow"}'])
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    Path(ctx.config.workspace_path).mkdir(parents=True, exist_ok=True)
    _fake_ssh_bin(tmp_path, monkeypatch)

    result = await ssh_tools.tool_ssh_background_start(ctx, "scavenger-1", "echo hello")
    assert result.data["host"] == "scavenger-1"
    assert result.data["kind"] == "ssh"

    manager = _job_manager(ctx)
    job = manager.get(result.data["job_id"])
    assert job is not None
    assert job.kind == "ssh"
    assert "BatchMode=yes" in job.command
    await job.reader_task

    status = await ssh_tools.tool_ssh_background_status(ctx, result.data["job_id"])
    assert status.data["status"] == "completed"
    assert "fake-ssh" in status.data["stdout"]

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_background_status_and_stop_manage_running_ssh_job(ctx, monkeypatch, tmp_path):
    _write_rules(ctx.config, ['{"tool": "ssh_background_start", "host": "scavenger-*", "action": "allow"}'])
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    Path(ctx.config.workspace_path).mkdir(parents=True, exist_ok=True)
    _fake_ssh_bin(tmp_path, monkeypatch, slow=True)

    result = await ssh_tools.tool_ssh_background_start(ctx, "scavenger-1", "sleep 30")
    job_id = result.data["job_id"]
    manager = _job_manager(ctx)
    job = manager.get(job_id)
    assert job is not None

    running = await ssh_tools.tool_ssh_background_status(ctx, job_id)
    assert running.data["status"] == "running"

    stopped = await ssh_tools.tool_ssh_background_stop(ctx, job_id)
    assert stopped.data["status"] == "stopped"

    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_ssh_background_job_visible_to_skill_loaded_shell_tools(ctx, monkeypatch, tmp_path):
    """#2271: a job started via ssh_background_start is visible to the
    skill-loaded shell_background_* tools — the job registry is shared by
    every module object, including the fresh one activation imports."""
    from decafclaw.skills import find_skill, index_skills
    from decafclaw.tools.skill_tools import (
        SkillActivationResult,
        _shutdownable_modules,
        activate_skill_internal,
    )

    _write_rules(ctx.config, ['{"tool": "ssh_background_start", "host": "scavenger-*", "action": "allow"}'])
    monkeypatch.setattr(ssh_tools, "_ssh_config_hosts", lambda: set())
    Path(ctx.config.workspace_path).mkdir(parents=True, exist_ok=True)
    _fake_ssh_bin(tmp_path, monkeypatch, slow=True)

    info = find_skill(index_skills(ctx.config.discovered_skills), "background")
    assert info is not None
    result = await activate_skill_internal(ctx, info)
    assert not isinstance(result, SkillActivationResult), f"activation failed: {result}"
    skill_mod = sys.modules["decafclaw_skill_background"]

    started = await ssh_tools.tool_ssh_background_start(ctx, "scavenger-1", "sleep 30")
    job_id = started.data["job_id"]
    try:
        listing = await skill_mod.TOOLS["shell_background_list"](ctx)
        assert job_id in [job["job_id"] for job in listing.data["jobs"]]

        running = await skill_mod.TOOLS["shell_background_status"](ctx, job_id)
        assert running.data["status"] == "running"

        stopped = await skill_mod.TOOLS["shell_background_stop"](ctx, job_id)
        assert stopped.data["status"] == "stopped"
    finally:
        _shutdownable_modules.pop(id(skill_mod), None)
        await _job_manager(ctx).cleanup_all()


@pytest.mark.asyncio
async def test_background_list_only_lists_ssh_jobs(ctx):
    workspace = str(ctx.config.workspace_path)
    Path(workspace).mkdir(parents=True, exist_ok=True)
    manager = _job_manager(ctx)
    shell_job = await manager.start("true", cwd=workspace, kind="shell")
    ssh_job = await manager.start("true", cwd=workspace, kind="ssh")
    await shell_job.reader_task
    await ssh_job.reader_task

    result = await ssh_tools.tool_ssh_background_list(ctx)
    job_ids = [item["job_id"] for item in result.data["jobs"]]
    assert ssh_job.job_id in job_ids
    assert shell_job.job_id not in job_ids

    await manager.cleanup_all()


def test_validate_rule_accepts_background_tool():
    rule = validate_rule("ssh_background_start", "scavenger-*", "allow")
    assert rule.tool == "ssh_background_start"


def test_ssh_tools_opt_out_of_default_watchdog(ctx):
    from decafclaw.tools.dispatch import _resolve_tool_timeout

    assert _resolve_tool_timeout(ctx, "ssh_exec") is None
    assert _resolve_tool_timeout(ctx, "ssh_background_status") is None


def test_background_status_schema_lists_job_status_values():
    from decafclaw.skills.background.tools import JobStatus

    definition = next(d for d in ssh_tools.SSH_TOOL_DEFINITIONS if d["function"]["name"] == "ssh_background_status")
    expected = "/".join(status.value for status in JobStatus)
    assert f"Returns {expected} status" in definition["function"]["description"]


# ---------------------------------------------------------------------------
# #2212 — pre-dispatch journaling for ssh jobs (shared manager)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ssh_background_status_unknown_after_restart(ctx):
    """ssh jobs journal through the shared manager too: after a simulated
    daemon restart, ssh_background_status reports unknown — not 'not found'
    (#2212)."""
    from decafclaw.skills.background.tools import JobStatus, _kill_process, _managers

    workspace = str(ctx.config.workspace_path)
    Path(workspace).mkdir(parents=True, exist_ok=True)
    manager = _job_manager(ctx)
    job = await manager.start(
        "sleep 30",
        cwd=workspace,
        config=ctx.config,
        conv_id=ctx.conv_id,
        kind="ssh",
    )
    job_id = job.job_id

    # Simulate the daemon dying: cancel the reader (no finalize, no terminal
    # record), kill the process, drop the in-memory registry.
    if job.reader_task is not None and not job.reader_task.done():
        job.reader_task.cancel()
        try:
            await job.reader_task
        except asyncio.CancelledError:
            pass
    await _kill_process(job.process)
    manager.jobs.clear()
    _managers.pop(ctx.conv_id, None)

    status = await ssh_tools.tool_ssh_background_status(ctx, job_id)

    assert "not found" not in status.text
    assert status.data["status"] == JobStatus.UNKNOWN
    assert "daemon restarted or crashed" in status.text


@pytest.mark.asyncio
async def test_ssh_background_list_surfaces_unresolved_intents(ctx):
    """After manager eviction, ssh_background_list shows unresolved ssh
    intents as unknown and does not leak shell-kind intents into the ssh
    listing (#2212)."""
    from decafclaw.skills.background.tools import JobStatus

    workspace = str(ctx.config.workspace_path)
    Path(workspace).mkdir(parents=True, exist_ok=True)
    manager = _job_manager(ctx)
    ssh_job = await manager.start("sleep 30", cwd=workspace, config=ctx.config, conv_id=ctx.conv_id, kind="ssh")
    shell_job = await manager.start("sleep 30", cwd=workspace, config=ctx.config, conv_id=ctx.conv_id)
    ssh_id, shell_id = ssh_job.job_id, shell_job.job_id

    # Evict everything: both jobs become archive-only records.
    from decafclaw.skills.background.tools import _kill_process

    for job in (ssh_job, shell_job):
        if job.reader_task is not None and not job.reader_task.done():
            job.reader_task.cancel()
            try:
                await job.reader_task
            except asyncio.CancelledError:
                pass
        await _kill_process(job.process)
    manager.jobs.clear()

    listing = await ssh_tools.tool_ssh_background_list(ctx)

    ids = [entry["job_id"] for entry in listing.data["jobs"]]
    assert ssh_id in ids
    assert shell_id not in ids
    entry = next(e for e in listing.data["jobs"] if e["job_id"] == ssh_id)
    assert entry["status"] == JobStatus.UNKNOWN
    assert "unknown" in listing.text


@pytest.mark.asyncio
async def test_ssh_status_schema_includes_unknown(ctx):
    """The ssh_background_status schema lists every JobStatus wire value,
    including unknown (#2212)."""
    from decafclaw.skills.background.tools import JobStatus

    definition = next(d for d in ssh_tools.SSH_TOOL_DEFINITIONS if d["function"]["name"] == "ssh_background_status")
    expected = "/".join(status.value for status in JobStatus)
    assert f"Returns {expected} status" in definition["function"]["description"]
    assert JobStatus.UNKNOWN.value in expected
