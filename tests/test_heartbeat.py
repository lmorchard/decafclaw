"""Tests for heartbeat — parsing, interval, section logic, cycle runner, and timer."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.heartbeat import (
    build_section_prompt,
    load_heartbeat_sections,
    parse_interval,
    run_heartbeat_cycle,
    run_heartbeat_timer,
)
from decafclaw.media import ToolResult

# -- interval parsing tests --


def test_parse_interval_minutes():
    assert parse_interval("30m") == 1800


def test_parse_interval_hours():
    assert parse_interval("1h") == 3600


def test_parse_interval_hours_and_minutes():
    assert parse_interval("1h30m") == 5400


def test_parse_interval_plain_seconds():
    assert parse_interval("90") == 90


def test_parse_interval_empty():
    assert parse_interval("") is None


def test_parse_interval_zero():
    assert parse_interval("0") is None


def test_parse_interval_invalid():
    assert parse_interval("garbage") is None


def test_parse_interval_whitespace():
    assert parse_interval("  30m  ") == 1800


# -- section parsing tests --


def test_load_sections_admin_only(config):
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## Check status\n\nLook at the thing.\n")

    sections = load_heartbeat_sections(config)
    assert len(sections) == 1
    assert sections[0]["title"] == "Check status"
    assert "Look at the thing" in sections[0]["body"]


def test_load_sections_workspace_only(config):
    ws_path = config.workspace_path / "HEARTBEAT.md"
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    ws_path.write_text("## Agent task\n\nDo the thing.\n")

    sections = load_heartbeat_sections(config)
    assert len(sections) == 1
    assert sections[0]["title"] == "Agent task"


def test_load_sections_merged(config):
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## Admin task\n\nAdmin stuff.\n")

    ws_path = config.workspace_path / "HEARTBEAT.md"
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    ws_path.write_text("## Agent task\n\nAgent stuff.\n")

    sections = load_heartbeat_sections(config)
    assert len(sections) == 2
    assert sections[0]["title"] == "Admin task"
    assert sections[1]["title"] == "Agent task"


def test_load_sections_missing_files(config):
    sections = load_heartbeat_sections(config)
    assert sections == []


def test_load_sections_content_before_header(config):
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("Do this checklist item.\n\n## Also this\n\nMore stuff.\n")

    sections = load_heartbeat_sections(config)
    assert len(sections) == 2
    assert sections[0]["title"] == "General"
    assert "checklist item" in sections[0]["body"]
    assert sections[1]["title"] == "Also this"


def test_load_sections_multiple(config):
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## First\n\nOne.\n\n## Second\n\nTwo.\n\n## Third\n\nThree.\n")

    sections = load_heartbeat_sections(config)
    assert len(sections) == 3
    assert [s["title"] for s in sections] == ["First", "Second", "Third"]


def test_load_sections_empty_file(config):
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("")

    sections = load_heartbeat_sections(config)
    assert sections == []


# -- prompt building tests --


def test_build_section_prompt_titled():
    section = {"title": "Check status", "body": "Look at the thing."}
    prompt = build_section_prompt(section)
    assert "scheduled heartbeat check" in prompt
    # Both preamble branches preserve HEARTBEAT_OK (#362). Heartbeat keeps
    # it as the bare-token "nothing to report" signal; the scheduled-task
    # branch requires narrative AND keeps it as a leading quiet-cycle
    # marker. This test covers the heartbeat branch.
    assert "HEARTBEAT_OK" in prompt
    assert "## Check status" in prompt
    assert "Look at the thing." in prompt


def test_build_section_prompt_general():
    section = {"title": "General", "body": "Do the checklist."}
    prompt = build_section_prompt(section)
    assert "## General" not in prompt
    assert "Do the checklist." in prompt
    # Heartbeat path preserves the bare-token "nothing to report" wording.
    # See #362 for why the scheduled-task path differs (narrative + marker).
    assert "HEARTBEAT_OK" in prompt


# -- cycle runner tests --


@pytest.mark.asyncio
async def test_run_heartbeat_cycle(config):
    """Runs sections and collects results."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    # Write a HEARTBEAT.md with two sections
    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## Task one\n\nDo thing one.\n\n## Task two\n\nDo thing two.\n")

    mock_agent = AsyncMock(
        side_effect=[
            ToolResult(text="Result one"),
            ToolResult(text="HEARTBEAT_OK nothing to report"),
        ]
    )
    bus = EventBus()
    manager = ConversationManager(config, bus)

    with patch("decafclaw.agent.run_agent_turn", mock_agent):
        results = await run_heartbeat_cycle(config, bus, manager)

    assert len(results) == 2
    assert results[0]["title"] == "Task one"
    assert results[0]["response"] == "Result one"
    assert results[0]["is_ok"] is False
    assert results[1]["title"] == "Task two"
    assert results[1]["is_ok"] is True


@pytest.mark.asyncio
async def test_run_heartbeat_cycle_empty(config):
    """No HEARTBEAT.md files returns empty list."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    bus = EventBus()
    manager = ConversationManager(config, bus)
    results = await run_heartbeat_cycle(config, bus, manager)
    assert results == []


@pytest.mark.asyncio
async def test_run_heartbeat_cycle_section_failure(config):
    """A failing section doesn't stop subsequent sections."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## Fails\n\nBoom.\n\n## Works\n\nOK.\n")

    call_count = 0

    async def flaky_agent(ctx, prompt, history, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("section exploded")
        return ToolResult(text="HEARTBEAT_OK")

    bus = EventBus()
    manager = ConversationManager(config, bus)

    with patch("decafclaw.agent.run_agent_turn", flaky_agent):
        results = await run_heartbeat_cycle(config, bus, manager)

    assert len(results) == 2
    assert "[error:" in results[0]["response"]
    assert results[1]["is_ok"] is True


@pytest.mark.asyncio
async def test_run_heartbeat_cycle_isolated_history(config):
    """Each section gets its own empty history."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## A\n\nTask A.\n\n## B\n\nTask B.\n")

    histories_seen = []

    async def capture_agent(ctx, prompt, history, **kwargs):
        histories_seen.append(list(history))  # snapshot
        return ToolResult(text="HEARTBEAT_OK")

    bus = EventBus()
    manager = ConversationManager(config, bus)

    with patch("decafclaw.agent.run_agent_turn", capture_agent):
        await run_heartbeat_cycle(config, bus, manager)

    assert len(histories_seen) == 2
    assert histories_seen[0] == []
    assert histories_seen[1] == []


# -- routing tests --


@pytest.mark.asyncio
async def test_run_section_turn_routes_through_manager(config, monkeypatch):
    """run_section_turn routes through ConversationManager with the right TurnKind."""
    from decafclaw.conversation_manager import ConversationManager, TurnKind
    from decafclaw.events import EventBus
    from decafclaw.heartbeat import run_section_turn

    bus = EventBus()
    manager = ConversationManager(config, bus)
    seen = []

    orig_enqueue = manager.enqueue_turn

    async def spy_enqueue(conv_id, *, kind, prompt, **kwargs):
        seen.append({"conv_id": conv_id, "kind": kind, "prompt": prompt[:40]})
        return await orig_enqueue(conv_id, kind=kind, prompt=prompt, **kwargs)

    monkeypatch.setattr(manager, "enqueue_turn", spy_enqueue)

    async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
        return ToolResult(text="HEARTBEAT_OK")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    section = {"title": "General", "body": "Do nothing.", "source": "workspace"}
    result = await run_section_turn(config, bus, manager, section, "T", 0)

    assert len(seen) == 1
    assert seen[0]["conv_id"] == "heartbeat-T-0"
    assert seen[0]["kind"] is TurnKind.HEARTBEAT_SECTION
    assert result["is_ok"] is True
    assert result["context_id"] is None


# -- timer tests --


@pytest.mark.asyncio
async def test_timer_disabled(config):
    """Timer returns immediately when interval is disabled."""
    config.heartbeat.interval = ""
    shutdown = asyncio.Event()
    # Should return immediately, not block
    await asyncio.wait_for(
        run_heartbeat_timer(config, None, None, shutdown),
        timeout=1.0,
    )


@pytest.mark.asyncio
async def test_timer_fires_callback(config):
    """Timer fires on_results callback after interval."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    config.heartbeat.interval = "1"  # 1 second

    admin_path = config.agent_path / "HEARTBEAT.md"
    admin_path.parent.mkdir(parents=True, exist_ok=True)
    admin_path.write_text("## Quick check\n\nSay hello.\n")

    results_received = []

    async def capture_results(results):
        results_received.append(results)

    shutdown = asyncio.Event()

    async def stop_after_one():
        # Wait for one result, then shut down
        while not results_received:
            await asyncio.sleep(0.1)
        shutdown.set()

    import decafclaw.heartbeat as hb

    original_poll = hb._POLL_INTERVAL
    hb._POLL_INTERVAL = 0.5  # fast polling for tests

    bus = EventBus()
    manager = ConversationManager(config, bus)

    try:
        with patch("decafclaw.agent.run_agent_turn", AsyncMock(return_value=ToolResult(text="HEARTBEAT_OK"))):
            await asyncio.gather(
                run_heartbeat_timer(config, bus, manager, shutdown, on_results=capture_results),
                stop_after_one(),
            )
    finally:
        hb._POLL_INTERVAL = original_poll

    assert len(results_received) == 1
    assert results_received[0][0]["is_ok"] is True


# -- heartbeat_tools tests --


@pytest.mark.asyncio
async def test_tool_heartbeat_trigger_without_manager_returns_error(config):
    """heartbeat_trigger returns an error when ctx has no manager."""
    from decafclaw.context import Context
    from decafclaw.events import EventBus
    from decafclaw.tools.heartbeat_tools import tool_heartbeat_trigger

    bus = EventBus()
    ctx = Context(config=config, event_bus=bus)
    ctx.manager = None

    result = await tool_heartbeat_trigger(ctx)
    text = result.text if hasattr(result, "text") else str(result)
    assert "error" in text.lower()
    assert "manager" in text.lower()


@pytest.mark.asyncio
async def test_timer_respects_shutdown(config):
    """Timer stops when shutdown event is set."""
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    config.heartbeat.interval = "300"  # 5 minutes — would block without shutdown
    shutdown = asyncio.Event()

    # Signal shutdown after a short delay
    async def signal_shutdown():
        await asyncio.sleep(0.1)
        shutdown.set()

    import decafclaw.heartbeat as hb

    original_poll = hb._POLL_INTERVAL
    hb._POLL_INTERVAL = 0.5

    bus = EventBus()
    manager = ConversationManager(config, bus)

    try:
        await asyncio.gather(
            run_heartbeat_timer(config, bus, manager, shutdown),
            signal_shutdown(),
        )
    finally:
        hb._POLL_INTERVAL = original_poll


@pytest.mark.asyncio
async def test_heartbeat_tool_restrictions(ctx, config, tmp_path):
    # CRITERION: WHEN a heartbeat section or schedule defines tool allowlists or blocklists in frontmatter, THEN the system SHALL enforce them during heartbeat execution.
    from decafclaw.heartbeat import _split_sections

    text = """## Section 1
---
allowed-tools: [vault_read, shell]
---
Do something.

## Section 2
---
disallowed-tools: [shell]
---
Do another thing.
"""
    sections = _split_sections(text)
    assert len(sections) == 2
    assert sections[0]["allowed_tools"] == ["vault_read", "shell"]
    assert sections[1]["disallowed_tools"] == ["shell"]

    # In run_heartbeat_turn, Context.for_task is called.
    # We will simulate this by checking that the arguments are parsed
    # and passed to the child context or applied to ctx.tools.allowed / disallowed
    from decafclaw.tools import execute_tool

    # Section 1: allowed_tools
    ctx.tools.allowed = set(sections[0]["allowed_tools"])
    res = await execute_tool(ctx, "workspace_write", {})
    assert "not available in this context" in res.text

    # Section 2: disallowed_tools
    ctx.tools.allowed = None
    ctx.tools.disallowed = set(sections[1]["disallowed_tools"])
    res = await execute_tool(ctx, "shell", {})
    assert "blocked by this context's allowlist/blocklist" in res.text

    # Test schedule parsing of disallowed-tools
    from decafclaw.schedules import ScheduleTask, discover_schedules

    schedule_file = config.agent_path / "schedules" / "test_sched.md"
    schedule_file.parent.mkdir(parents=True, exist_ok=True)
    schedule_file.write_text("""---
name: test_sched
schedule: "0 0 * * *"
disallowed-tools: [workspace_write]
---
Do something.
""")
    from decafclaw.config import Config

    tasks = discover_schedules(config)
    task = next(t for t in tasks if t.name == "test_sched")
    assert task.disallowed_tools == ["workspace_write"]

    # Assert enforcement via context setup
    ctx.tools.allowed = None
    ctx.tools.disallowed = set(task.disallowed_tools)
    res_sched = await execute_tool(ctx, "workspace_write", {})
    assert "blocked by this context" in res_sched.text
