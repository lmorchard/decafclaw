"""Deterministic lifecycle and readiness policy tests for MCP client (#1148)."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw import mcp_client
from decafclaw.context import Context
from decafclaw.events import EventBus
from decafclaw.mcp_client import (
    ConnState,
    MCPConnectionError,
    MCPReadinessError,
    MCPRegistry,
    MCPServerConfig,
    MCPServerState,
    MCPTimeoutError,
    _namespace_tool,
    init_mcp,
    parse_mcp_tool_name,
    shutdown_mcp,
)
from decafclaw.media import ToolResult
from decafclaw.schedules import ScheduleTask, parse_schedule_file, run_schedule_task
from decafclaw.tool_definitions import collect_all_tool_defs, refresh_dynamic_tools


def _make_fake_tool(name: str, description: str = "A tool"):
    tool = MagicMock()
    tool.name = name
    tool.description = description
    tool.inputSchema = {"type": "object", "properties": {}}
    return tool


def _make_mock_session(tools=None):
    session = AsyncMock()
    tools_result = MagicMock()
    tools_result.tools = tools or []
    session.list_tools = AsyncMock(return_value=tools_result)
    session.server_capabilities = MagicMock(resources=None, prompts=None)
    return session


# -- parse_mcp_tool_name -------------------------------------------------------


def test_parse_mcp_tool_name_well_formed():
    """Parse inverts namespace: the server segment is the normalized form,
    not the original MCP server name (callers needing it look up via the
    registry)."""
    namespaced = _namespace_tool("my-server", "get_data")
    assert parse_mcp_tool_name(namespaced) == ("my_server", "get_data")


def test_parse_mcp_tool_name_non_mcp():
    assert parse_mcp_tool_name("think") is None
    assert parse_mcp_tool_name("shell") is None


def test_parse_mcp_tool_name_missing_tool():
    assert parse_mcp_tool_name("mcp__") is None
    assert parse_mcp_tool_name("mcp__server") is None
    assert parse_mcp_tool_name("mcp____tool") is None


@pytest.mark.asyncio
async def test_connecting_and_ready_states_and_events():
    """Connecting server is tracked as connecting and not visible in tools until ready."""
    bus = EventBus()
    events = []

    async def on_event(ev):
        events.append(ev)

    bus.subscribe(on_event)

    proceed_event = asyncio.Event()
    mock_session = _make_mock_session([_make_fake_tool("echo_tool")])

    registry = MCPRegistry(event_bus=bus)

    async def slow_connect(exit_stack, cfg, message_handler=None):
        await proceed_event.wait()
        return mock_session

    registry._connect_stdio = slow_connect

    cfg = MCPServerConfig(name="slow-srv", type="stdio", command="dummy")
    task = registry.start_connect_server(cfg)

    # Allow event loop to start the task and publish connecting event
    await asyncio.sleep(0)

    state = registry.servers["slow-srv"]
    assert state.status == ConnState.CONNECTING
    assert not state.is_ready
    # Tools should remain hidden while connecting
    assert "mcp__slow_srv__echo_tool" not in registry.get_tools()
    assert len(registry.get_tool_definitions()) == 0

    assert any(e.get("type") == "mcp_server_connecting" and e.get("server") == "slow-srv" for e in events)
    assert not any(e.get("type") == "mcp_server_connected" for e in events)

    # Let connection finish
    proceed_event.set()
    await task

    assert state.status == ConnState.CONNECTED
    assert state.is_ready
    assert "mcp__slow_srv__echo_tool" in registry.get_tools()
    assert len(registry.get_tool_definitions()) == 1
    assert any(e.get("type") == "mcp_server_connected" and e.get("server") == "slow-srv" for e in events)
    await registry.disconnect_server("slow-srv")


@pytest.mark.asyncio
async def test_failed_connection_state_and_events():
    """Failed connection records error, sets status, publishes failure, and preserves healthy servers."""
    bus = EventBus()
    events = []

    async def on_event(ev):
        events.append(ev)

    bus.subscribe(on_event)

    registry = MCPRegistry(event_bus=bus)
    good_session = _make_mock_session([_make_fake_tool("good_tool")])

    async def mock_connect(exit_stack, cfg, message_handler=None):
        if cfg.name == "bad-srv":
            raise RuntimeError("handshake rejected")
        return good_session

    registry._connect_stdio = mock_connect

    good_cfg = MCPServerConfig(name="good-srv", type="stdio", command="good")
    bad_cfg = MCPServerConfig(name="bad-srv", type="stdio", command="bad")

    await registry.connect_all([good_cfg, bad_cfg], wait=True)

    assert registry.servers["good-srv"].status == ConnState.CONNECTED
    assert registry.servers["bad-srv"].status == ConnState.FAILED
    assert "handshake rejected" in (registry.servers["bad-srv"].error or "")

    # Healthy server tools are accessible; failed are not
    assert "mcp__good_srv__good_tool" in registry.get_tools()
    assert any(
        e.get("type") == "mcp_server_failed"
        and e.get("server") == "bad-srv"
        and "handshake rejected" in e.get("error", "")
        for e in events
    )
    await registry.disconnect_all()


@pytest.mark.asyncio
async def test_canceled_connection_clean_drain():
    """Cancelling in-flight connection drains cleanly and cleans exit stack without leaking."""
    registry = MCPRegistry()
    never_ready = asyncio.Event()
    cleanup_called = False

    class MockExitStack:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            nonlocal cleanup_called
            cleanup_called = True

    async def slow_connect(exit_stack, cfg, message_handler=None):
        await never_ready.wait()
        return _make_mock_session()

    registry._connect_stdio = slow_connect

    cfg = MCPServerConfig(name="hang-srv", type="stdio", command="dummy")
    task = registry.start_connect_server(cfg)
    await asyncio.sleep(0)

    # Replace exit stack with our spy to verify cleanup on cancel
    state = registry.servers["hang-srv"]
    state._exit_stack = MockExitStack()

    await registry.disconnect_server("hang-srv")

    await asyncio.wait_for(task, timeout=1)
    assert task.done()
    assert cleanup_called
    assert state.status == ConnState.DISCONNECTED


@pytest.mark.asyncio
async def test_wait_for_server_immediate_when_connected():
    """wait_for_server returns True immediately if already connected."""
    registry = MCPRegistry()
    registry.servers["srv"] = MCPServerState(
        config=MCPServerConfig(name="srv", type="stdio"),
        status=ConnState.CONNECTED,
    )
    registry.servers["srv"].settled_event.set()

    assert await registry.wait_for_server("srv", timeout=1.0) is True


@pytest.mark.asyncio
async def test_wait_for_server_waits_for_connecting():
    """wait_for_server waits until connecting server settles without fixed sleep."""
    registry = MCPRegistry()
    connect_gate = asyncio.Event()
    mock_session = _make_mock_session([_make_fake_tool("t1")])

    async def gated_connect(exit_stack, cfg, message_handler=None):
        await connect_gate.wait()
        return mock_session

    registry._connect_stdio = gated_connect

    cfg = MCPServerConfig(name="srv", type="stdio")
    task = registry.start_connect_server(cfg)
    await asyncio.sleep(0)

    waiter = asyncio.create_task(registry.wait_for_server("srv", timeout=2.0))
    await asyncio.sleep(0)
    assert not waiter.done()

    # Trigger connection completion
    connect_gate.set()
    result = await waiter
    assert result is True
    await task


@pytest.mark.asyncio
async def test_wait_for_server_fails_on_connection_error():
    """wait_for_server raises MCPConnectionError when server fails."""
    registry = MCPRegistry()

    async def fail_connect(exit_stack, cfg, message_handler=None):
        raise ConnectionRefusedError("remote port closed")

    registry._connect_stdio = fail_connect

    cfg = MCPServerConfig(name="broken", type="stdio")
    registry.start_connect_server(cfg)

    with pytest.raises(MCPConnectionError) as exc_info:
        await registry.wait_for_server("broken", timeout=2.0)
    assert "remote port closed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_wait_for_server_fails_on_timeout():
    """wait_for_server raises MCPTimeoutError on deadline expiration."""
    registry = MCPRegistry()
    gate = asyncio.Event()

    async def hanging_connect(exit_stack, cfg, message_handler=None):
        await gate.wait()
        return _make_mock_session()

    registry._connect_stdio = hanging_connect

    cfg = MCPServerConfig(name="slow", type="stdio")
    registry.start_connect_server(cfg)

    with pytest.raises(MCPTimeoutError) as exc_info:
        await registry.wait_for_server("slow", timeout=0.01)
    assert "timed out waiting" in str(exc_info.value)
    await registry.disconnect_all()


@pytest.mark.asyncio
async def test_wait_for_server_unconfigured():
    """wait_for_server raises MCPReadinessError when server is not configured."""
    registry = MCPRegistry()
    with pytest.raises(MCPReadinessError) as exc_info:
        await registry.wait_for_server("nonexistent")
    assert "not configured" in str(exc_info.value)


@pytest.mark.asyncio
async def test_wait_for_servers_multiple_and_unrelated_slow_server():
    """wait_for_servers only waits for declared dependencies, ignoring unrelated slow servers."""
    registry = MCPRegistry()
    slow_gate = asyncio.Event()
    fast_session = _make_mock_session([_make_fake_tool("fast_tool")])

    async def mock_connect(exit_stack, cfg, message_handler=None):
        if cfg.name == "slow-unrelated":
            await slow_gate.wait()
            return _make_mock_session()
        return fast_session

    registry._connect_stdio = mock_connect

    fast_cfg = MCPServerConfig(name="dep-srv", type="stdio")
    slow_cfg = MCPServerConfig(name="slow-unrelated", type="stdio")

    registry.start_connect_server(fast_cfg)
    registry.start_connect_server(slow_cfg)

    # Waiting for only dep-srv finishes immediately without waiting for slow-unrelated
    res = await registry.wait_for_servers(["dep-srv"], timeout=2.0)
    assert res == {"dep-srv": True}
    assert registry.servers["slow-unrelated"].status == ConnState.CONNECTING

    await registry.disconnect_all()


@pytest.mark.asyncio
async def test_disconnect_all_cancels_and_drains_in_flight_tasks():
    """disconnect_all cancels and drains all active connection tasks."""
    registry = MCPRegistry()
    gate = asyncio.Event()

    async def hanging_connect(exit_stack, cfg, message_handler=None):
        await gate.wait()
        return _make_mock_session()

    registry._connect_stdio = hanging_connect

    t1 = registry.start_connect_server(MCPServerConfig(name="srv1", type="stdio"))
    t2 = registry.start_connect_server(MCPServerConfig(name="srv2", type="stdio"))
    await asyncio.sleep(0)

    assert len(registry._connection_tasks) == 2
    await registry.disconnect_all()

    assert t1.cancelled() or t1.done()
    assert t2.cancelled() or t2.done()
    assert len(registry._connection_tasks) == 0
    assert registry._closed is True


@pytest.mark.asyncio
async def test_reload_drains_old_registry_tasks(ctx, monkeypatch):
    """Reloading MCP servers cancels and drains previous generation tasks."""
    from decafclaw import mcp_client
    from decafclaw.skills.mcp.tools import _restart

    gate = asyncio.Event()
    old_registry = MCPRegistry()

    async def hanging_connect(exit_stack, cfg, message_handler=None):
        await gate.wait()
        return _make_mock_session()

    old_registry._connect_stdio = hanging_connect
    t_old = old_registry.start_connect_server(MCPServerConfig(name="old-srv", type="stdio"))
    monkeypatch.setattr(mcp_client, "_registry", old_registry)
    await asyncio.sleep(0)

    # Monkeypatch load_mcp_config to return a new config
    new_cfg = MCPServerConfig(name="new-srv", type="stdio")
    monkeypatch.setattr(mcp_client, "load_mcp_config", lambda cfg: [new_cfg])

    # Monkeypatch MCPRegistry._connect_stdio on newly created instances
    new_session = _make_mock_session([_make_fake_tool("new_tool")])
    monkeypatch.setattr(MCPRegistry, "_connect_stdio", AsyncMock(return_value=new_session))

    res = await _restart(ctx, old_registry, server_name="")

    assert "reloaded" in str(res)
    assert t_old.cancelled() or t_old.done()
    assert old_registry._closed is True
    assert mcp_client.get_registry() is not old_registry
    assert "new-srv" in mcp_client.get_registry().servers

    await mcp_client.shutdown_mcp()


@pytest.mark.asyncio
async def test_safe_turn_boundary_freezes_and_reconciles(ctx, monkeypatch):
    """Tool availability freezes during a turn and reconciles at turn start."""
    from decafclaw import mcp_client

    registry = MCPRegistry()

    registry.servers["srv_a"] = MCPServerState(
        config=MCPServerConfig(name="srv_a", type="stdio"),
        status=ConnState.CONNECTED,
        tool_definitions=[{"function": {"name": "mcp__srv_a__tool_a"}}],
    )
    registry.servers["srv_b"] = MCPServerState(
        config=MCPServerConfig(name="srv_b", type="stdio"),
        status=ConnState.CONNECTING,
    )
    monkeypatch.setattr(mcp_client, "_registry", registry)

    # Turn 1 starts: safe turn boundary reconciles tools
    refresh_dynamic_tools(ctx)
    defs_turn1 = collect_all_tool_defs(ctx)
    names_turn1 = {d["function"]["name"] for d in defs_turn1}
    assert "mcp__srv_a__tool_a" in names_turn1
    assert "mcp__srv_b__tool_b" not in names_turn1

    # Freeze tools as TurnRunner does during a turn
    ctx.tools.mcp_frozen = True

    # Mid-turn: srv_b finishes connecting in background
    registry.servers["srv_b"].status = ConnState.CONNECTED
    registry.servers["srv_b"].tool_definitions = [{"function": {"name": "mcp__srv_b__tool_b"}}]

    # Mid-turn dynamic refresh during iteration
    refresh_dynamic_tools(ctx)
    defs_mid_turn = collect_all_tool_defs(ctx)
    names_mid = {d["function"]["name"] for d in defs_mid_turn}
    # srv_b tools MUST NOT appear mid-turn
    assert "mcp__srv_b__tool_b" not in names_mid

    # Turn ends: unfreeze
    ctx.tools.mcp_frozen = False

    # Turn 2 starts: safe turn boundary reconciles tools
    refresh_dynamic_tools(ctx)
    defs_turn2 = collect_all_tool_defs(ctx)
    names_turn2 = {d["function"]["name"] for d in defs_turn2}
    # srv_b tools are now registered for the next eligible turn!
    assert "mcp__srv_b__tool_b" in names_turn2


@pytest.mark.asyncio
async def test_schedule_task_required_servers(ctx, tmp_path, monkeypatch):
    """Scheduled tasks wait for required servers and fail explicitly on deadline/failure."""
    from decafclaw import mcp_client

    registry = MCPRegistry()
    mock_session = _make_mock_session([_make_fake_tool("db_tool")])
    db_gate = asyncio.Event()

    async def mock_connect(exit_stack, cfg, message_handler=None):
        if cfg.name == "db":
            await db_gate.wait()
            return mock_session
        raise RuntimeError("failed server")

    registry._connect_stdio = mock_connect
    registry.start_connect_server(MCPServerConfig(name="db", type="stdio"))
    registry.start_connect_server(MCPServerConfig(name="bad", type="stdio"))
    monkeypatch.setattr(mcp_client, "_registry", registry)

    # 1. Task requiring "bad" fails with explicit error
    bad_task = ScheduleTask(
        name="task_bad",
        schedule="* * * * *",
        body="do something",
        source="admin",
        path=tmp_path / "task_bad.md",
        required_servers=["bad"],
        server_timeout=1.0,
    )
    dummy_manager = MagicMock()
    res_bad = await run_schedule_task(ctx.config, ctx.event_bus, dummy_manager, bad_task)
    assert res_bad["is_ok"] is False
    assert "failed to connect" in res_bad["response"]

    # 2. Task requiring "db" times out if gate is not set
    timeout_task = ScheduleTask(
        name="task_timeout",
        schedule="* * * * *",
        body="do something",
        source="admin",
        path=tmp_path / "task_timeout.md",
        required_servers=["db"],
        server_timeout=0.01,
    )
    res_timeout = await run_schedule_task(ctx.config, ctx.event_bus, dummy_manager, timeout_task)
    assert res_timeout["is_ok"] is False
    assert "timed out waiting" in res_timeout["response"]

    # 3. Task requiring "db" succeeds when gate is set
    db_gate.set()
    ok_task = ScheduleTask(
        name="task_ok",
        schedule="* * * * *",
        body="do something",
        source="admin",
        path=tmp_path / "task_ok.md",
        required_servers=["db"],
        server_timeout=2.0,
    )
    dummy_future = asyncio.Future()
    dummy_future.set_result(MagicMock(text="HEARTBEAT_OK", termination_reason=None))
    dummy_manager.enqueue_turn = AsyncMock(return_value=dummy_future)

    res_ok = await run_schedule_task(ctx.config, ctx.event_bus, dummy_manager, ok_task)
    assert res_ok["is_ok"] is True
    assert res_ok["response"] == "HEARTBEAT_OK"
    await registry.disconnect_all()


def test_parse_schedule_file_required_servers(tmp_path):
    """parse_schedule_file parses required-servers and server-timeout."""
    sched_file = tmp_path / "backup.md"
    sched_file.write_text(
        "---\n"
        "schedule: '0 0 * * *'\n"
        "required-servers:\n"
        "  - db\n"
        "  - storage\n"
        "server-timeout: 15\n"
        "---\n"
        "Run database backup.\n"
    )

    task = parse_schedule_file(sched_file)
    assert task is not None
    assert task.required_servers == ["db", "storage"]
    assert task.server_timeout == 15.0
    assert not task.unknown_keys


@pytest.mark.asyncio
async def test_reconcile_before_freeze_keeps_mcp_tools_frozen(ctx, monkeypatch):
    """reconcile_mcp_tools populates definitions before freeze, preventing mid-turn alteration."""
    from decafclaw import mcp_client
    from decafclaw.tool_definitions import reconcile_mcp_tools

    registry = MCPRegistry()
    registry.servers["srv_early"] = MCPServerState(
        config=MCPServerConfig(name="srv_early", type="stdio"),
        status=ConnState.CONNECTED,
        tool_definitions=[{"function": {"name": "mcp__srv_early__tool1"}}],
    )
    registry.servers["srv_late"] = MCPServerState(
        config=MCPServerConfig(name="srv_late", type="stdio"),
        status=ConnState.CONNECTING,
    )
    monkeypatch.setattr(mcp_client, "_registry", registry)

    # Turn boundary: unfreeze, reconcile, freeze
    ctx.tools.mcp_frozen = False
    reconcile_mcp_tools(ctx)
    ctx.tools.mcp_frozen = True

    assert ctx.tools.mcp_definitions is not None
    assert len(ctx.tools.mcp_definitions) == 1
    assert ctx.tools.mcp_definitions[0]["function"]["name"] == "mcp__srv_early__tool1"

    # Mid-turn: late server completes
    registry.servers["srv_late"].status = ConnState.CONNECTED
    registry.servers["srv_late"].tool_definitions = [{"function": {"name": "mcp__srv_late__tool2"}}]

    # Calling reconcile mid-turn does not alter the frozen definitions
    reconcile_mcp_tools(ctx)
    assert len(ctx.tools.mcp_definitions) == 1
    assert ctx.tools.mcp_definitions[0]["function"]["name"] == "mcp__srv_early__tool1"

    # Turn ends: unfreeze and reconcile for next turn
    ctx.tools.mcp_frozen = False
    reconcile_mcp_tools(ctx)
    assert len(ctx.tools.mcp_definitions) == 2


@pytest.mark.asyncio
async def test_unknown_server_type_cleanly_exits_exit_stack():
    """Unknown server type fails cleanly and cleans up exit stack."""
    registry = MCPRegistry()
    cleanup_called = False

    class MockExitStack:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_val, exc_tb):
            nonlocal cleanup_called
            cleanup_called = True

    cfg = MCPServerConfig(name="odd", type="custom_proto")
    state = MCPServerState(config=cfg, status=ConnState.CONNECTING, _exit_stack=MockExitStack())
    registry.servers["odd"] = state

    await registry.connect_server(cfg)

    assert state.status == ConnState.FAILED
    assert "unknown server type" in (state.error or "")
    assert state.settled_event.is_set()
    assert state._exit_stack is None


@pytest.mark.asyncio
async def test_closed_registry_early_exit():
    """connect_server on closed registry sets disconnected status and settled_event."""
    registry = MCPRegistry()
    registry._closed = True

    cfg = MCPServerConfig(name="closed_srv", type="stdio")
    state = MCPServerState(config=cfg, status=ConnState.CONNECTING)
    registry.servers["closed_srv"] = state

    await registry.connect_server(cfg)

    assert state.status == ConnState.DISCONNECTED
    assert state.settled_event.is_set()


@pytest.mark.asyncio
async def test_replacing_in_flight_connection_drains_without_clearing_replacement_exit_stack():
    """Replacing in-flight connection cancels old attempt without clobbering replacement's exit stack."""
    registry = MCPRegistry()
    gate1 = asyncio.Event()
    gate2 = asyncio.Event()
    cleanup1 = False
    cleanup2 = False

    async def record_cleanup1():
        nonlocal cleanup1
        cleanup1 = True

    async def record_cleanup2():
        nonlocal cleanup2
        cleanup2 = True

    stack2_ref = None
    attempt = 0

    async def mock_connect(exit_stack, cfg, message_handler=None):
        nonlocal stack2_ref, attempt
        if cfg.name == "replace_srv":
            attempt += 1
            if attempt == 1:
                exit_stack.push_async_callback(record_cleanup1)
                await gate1.wait()
            else:
                stack2_ref = exit_stack
                exit_stack.push_async_callback(record_cleanup2)
                await gate2.wait()
        return _make_mock_session([_make_fake_tool("t")])

    registry._connect_stdio = mock_connect

    cfg = MCPServerConfig(name="replace_srv", type="stdio")
    t1 = registry.start_connect_server(cfg)
    await asyncio.sleep(0)

    state = registry.servers["replace_srv"]

    # Start replacement while t1 is still pending
    t2 = registry.start_connect_server(cfg)
    await asyncio.sleep(0)

    # Verify t1 settles after the old owner task is cancelled and drained
    await asyncio.wait_for(t1, timeout=1)
    assert t1.done()

    # Finish replacement
    gate1.set()
    gate2.set()
    await t2

    assert cleanup1 is True
    assert cleanup2 is False  # Replacement exit stack should NOT be torn down on success
    assert state._exit_stack is stack2_ref
    assert state.status == ConnState.CONNECTED
    await registry.disconnect_server("replace_srv")


@pytest.mark.asyncio
async def test_single_server_restart_cancels_previous_and_reconnects(ctx, monkeypatch):
    """Restarting a single server cancels any in-flight task and starts a replacement connection."""
    from decafclaw import mcp_client
    from decafclaw.skills.mcp.tools import _restart

    registry = MCPRegistry()
    gate = asyncio.Event()
    mock_session = _make_mock_session([_make_fake_tool("tool_x")])

    async def slow_connect(exit_stack, cfg, message_handler=None):
        await gate.wait()
        return mock_session

    registry._connect_stdio = slow_connect
    cfg = MCPServerConfig(name="restart_me", type="stdio")
    t_old = registry.start_connect_server(cfg)
    monkeypatch.setattr(mcp_client, "_registry", registry)
    await asyncio.sleep(0)

    res = await _restart(ctx, registry, server_name="restart_me")
    assert "restarting" in str(res)
    await asyncio.wait_for(t_old, timeout=1)
    assert t_old.done()
    assert "restart_me" in registry._connection_tasks
    owner_task = registry._connection_tasks["restart_me"]
    assert owner_task is not t_old

    gate.set()
    state = registry.servers["restart_me"]
    await asyncio.wait_for(state.settled_event.wait(), timeout=1)
    assert state.status == ConnState.CONNECTED
    await registry.disconnect_server("restart_me")


@pytest.mark.asyncio
async def test_cross_task_disconnect_anyio_cancel_scope_safety():
    """Disconnecting from another task closes AnyIO scopes in their owning task (#2263)."""
    import anyio

    registry = MCPRegistry()
    cleanup_task = None

    async def connect_with_anyio_scope(exit_stack, cfg, message_handler=None):
        nonlocal cleanup_task
        scope = anyio.CancelScope()
        exit_stack.enter_context(scope)
        cleanup_task = asyncio.current_task()
        return _make_mock_session()

    registry._connect_stdio = connect_with_anyio_scope
    cfg = MCPServerConfig(name="anyio_srv", type="stdio")

    t = registry.start_connect_server(cfg)
    await registry.wait_for_server("anyio_srv")
    assert registry.servers["anyio_srv"].status == ConnState.CONNECTED

    # Disconnect from a separate task (as a tool call does)
    async def external_disconnect():
        await registry.disconnect_server("anyio_srv")

    disconnect_task = asyncio.create_task(external_disconnect())
    await disconnect_task
    await asyncio.wait_for(t, timeout=1)

    assert registry.servers["anyio_srv"].status == ConnState.DISCONNECTED
    assert t.done()
    # The exit stack was closed by the connection task, not the disconnecting
    # task, so anyio never needed a cross-task cancel-scope exit.
    assert cleanup_task is not asyncio.current_task()


def _write_mcp_servers(config, servers: dict):
    config.agent_path.mkdir(parents=True, exist_ok=True)
    (config.agent_path / "mcp_servers.json").write_text(json.dumps({"mcpServers": servers}))


def test_enabled_defaults_true_and_false_is_loaded(config):
    """Omitted enabled means True; an explicit false survives load (#2263)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "on-srv": {"type": "stdio", "command": "on"},
            "off-srv": {"type": "stdio", "command": "off", "enabled": False},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["on-srv"].enabled is True
    assert configs["off-srv"].enabled is False


def test_required_defaults_false_and_true_is_loaded(config):
    """An MCP server is an external resource (#2385): it only gains deploy-gate
    authority by declaring ``required: true``. Omitted means not required, so a
    newly added server can never silently roll back a release."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "undeclared-srv": {"type": "stdio", "command": "a"},
            "gated-srv": {"type": "stdio", "command": "b", "required": True},
            "opt-out-srv": {"type": "stdio", "command": "c", "required": False},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["undeclared-srv"].required is False
    assert configs["gated-srv"].required is True
    assert configs["opt-out-srv"].required is False


def test_non_bool_required_fails_closed(config):
    """A typo must not grant gate authority: a non-bool ``required`` reads as
    not required, never as truthy (#2385)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "stringy-srv": {"type": "stdio", "command": "a", "required": "yes"},
            "nullish-srv": {"type": "stdio", "command": "b", "required": None},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["stringy-srv"].required is False
    assert configs["nullish-srv"].required is False


def test_mode_defaults_always_and_on_demand_is_loaded(config):
    """Omitted mode means "always"; ``mode: "on_demand"`` opts the server's
    tools out of the active payload until the conversation asks (#2381)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "plain-srv": {"type": "stdio", "command": "a"},
            "lazy-srv": {"type": "stdio", "command": "b", "mode": "on_demand"},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["plain-srv"].mode == "always"
    assert configs["lazy-srv"].mode == "on_demand"


def test_unknown_mode_falls_back_to_always(config, caplog):
    """A typo'd mode must not break loading: warn and keep tools eager (#2381)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {"typo-srv": {"type": "stdio", "command": "a", "mode": "On-Demand!"}},
    )
    with caplog.at_level("WARNING"):
        configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["typo-srv"].mode == "always"
    assert "unknown mode" in caplog.text


def test_default_suppressed_maps_to_on_demand_and_fails_closed(config):
    """``default_suppressed: true`` is the equivalent of ``mode: "on_demand"``;
    a non-bool value fails closed to not-suppressed (#2381)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "hidden-srv": {"type": "stdio", "command": "a", "default_suppressed": True},
            "shown-srv": {"type": "stdio", "command": "b", "default_suppressed": False},
            "weird-srv": {"type": "stdio", "command": "c", "default_suppressed": "yes"},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["hidden-srv"].mode == "on_demand"
    assert configs["shown-srv"].mode == "always"
    assert configs["weird-srv"].mode == "always"


def test_description_loaded_and_non_string_ignored(config):
    """The one-line description feeds the <mcp_catalog> block; a non-string
    value is ignored rather than crashing the load (#2381)."""
    from decafclaw.mcp_client import load_mcp_config

    _write_mcp_servers(
        config,
        {
            "desc-srv": {"type": "stdio", "command": "a", "description": "Browser automation"},
            "bad-srv": {"type": "stdio", "command": "b", "description": 42},
        },
    )
    configs = {cfg.name: cfg for cfg in load_mcp_config(config)}
    assert configs["desc-srv"].description == "Browser automation"
    assert configs["bad-srv"].description == ""


@pytest.mark.asyncio
async def test_start_connect_all_skips_disabled_and_reports_disabled(config):
    """Disabled entries are listed as disabled and never handed to a transport."""
    registry = MCPRegistry()
    connects = []

    async def mock_connect(exit_stack, cfg, message_handler=None):
        connects.append(cfg.name)
        return _make_mock_session([_make_fake_tool("t")])

    registry._connect_stdio = mock_connect
    cfg = MCPServerConfig(name="off-srv", type="stdio", command="off", enabled=False)

    await registry.connect_all([cfg], wait=True)

    assert connects == []
    assert registry.servers["off-srv"].status == ConnState.DISABLED
    assert registry.get_tool_definitions() == []


@pytest.mark.asyncio
async def test_live_disable_persists_and_disconnects_then_enable_reconnects(config):
    """Global toggle writes mcp_servers.json and applies without restart (#2263)."""
    from decafclaw.mcp_client import load_mcp_config, set_server_enabled_live

    _write_mcp_servers(
        config,
        {
            "live-srv": {
                "type": "stdio",
                "command": "dummy",
                "env": {"TOKEN": "${LIVE_TOKEN}"},
            }
        },
    )
    cfg = load_mcp_config(config)[0]
    registry = MCPRegistry()
    registry._connect_stdio = AsyncMock(return_value=_make_mock_session([_make_fake_tool("t1")]))

    registry.start_connect_server(cfg)
    await registry.wait_for_server("live-srv")
    state = registry.servers["live-srv"]
    assert state.status == ConnState.CONNECTED
    assert "mcp__live_srv__t1" in registry.get_tools()

    await set_server_enabled_live(config, registry, "live-srv", False)

    raw = json.loads((config.agent_path / "mcp_servers.json").read_text())
    assert raw["mcpServers"]["live-srv"]["enabled"] is False
    assert raw["mcpServers"]["live-srv"]["env"] == {"TOKEN": "${LIVE_TOKEN}"}
    assert state.status == ConnState.DISABLED
    assert state.session is None
    assert registry.get_tools() == {}
    assert await registry._maybe_reconnect("live-srv") is False

    await set_server_enabled_live(config, registry, "live-srv", True)
    await asyncio.wait_for(state.settled_event.wait(), timeout=1)
    assert state.status == ConnState.CONNECTED
    assert "mcp__live_srv__t1" in registry.get_tools()
    await registry.disconnect_server("live-srv")


# -- Tool caller error branches (#1333) -----------------------------------------


def _make_caller(status=ConnState.CONNECTED, session=None, retry_count=0):
    """Build a registry with one server in the given state; return (registry, caller)."""
    registry = MCPRegistry()
    cfg = MCPServerConfig(name="srv", type="stdio")
    state = MCPServerState(config=cfg, status=status, session=session, retry_count=retry_count)
    registry.servers["srv"] = state
    return registry, registry._make_tool_caller("srv", "mytool", 10)


@pytest.mark.asyncio
async def test_call_tool_server_unavailable_returns_tool_result():
    """A failed server past its retry budget returns a ToolResult, not a bare string."""
    registry, caller = _make_caller(status=ConnState.FAILED, retry_count=3)

    result = await caller({})

    assert isinstance(result, ToolResult)
    assert result.text == "[error: MCP server srv is not available]"


@pytest.mark.asyncio
async def test_call_tool_no_active_session_returns_tool_result():
    """A connected server whose session was cleared returns a ToolResult, not a bare string."""
    registry, caller = _make_caller(status=ConnState.CONNECTED, session=None)

    result = await caller({})

    assert isinstance(result, ToolResult)
    assert result.text == "[error: MCP server srv has no active session]"


@pytest.mark.asyncio
async def test_call_tool_timeout_returns_tool_result():
    """A tool call that exceeds its timeout returns a ToolResult, not a bare string."""
    never = asyncio.Event()

    async def hang(*args, **kwargs):
        await never.wait()

    session = MagicMock()
    session.call_tool = hang
    registry, caller = _make_caller(status=ConnState.CONNECTED, session=session)

    result = await caller({})

    assert isinstance(result, ToolResult)
    assert "timed out" in result.text


@pytest.mark.asyncio
async def test_call_tool_exception_returns_tool_result():
    """A tool call that raises returns a ToolResult and marks the server failed."""

    async def boom(*args, **kwargs):
        raise ValueError("boom")

    session = MagicMock()
    session.call_tool = boom
    registry, caller = _make_caller(status=ConnState.CONNECTED, session=session)

    result = await caller({})

    assert isinstance(result, ToolResult)
    assert "failed" in result.text
    assert "boom" in result.text
    assert registry.servers["srv"].status == ConnState.FAILED


# -- Closed-schema pre-dispatch rejection (#2439) --------------------------------


def _make_schema_caller(schema):
    """Build a registry with one connected server; return (session, caller)."""
    registry = MCPRegistry()
    cfg = MCPServerConfig(name="srv", type="stdio")
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=MagicMock())
    state = MCPServerState(config=cfg, status=ConnState.CONNECTED, session=session)
    registry.servers["srv"] = state
    caller = registry._make_tool_caller("srv", "mytool", 10, schema)
    return session, caller


@pytest.mark.asyncio
async def test_missing_required_argument_rejected_without_rpc():
    """A missing required argument is refused locally, before any MCP RPC."""
    session, caller = _make_schema_caller(
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
    )

    result = await caller({})

    assert isinstance(result, ToolResult)
    assert result.text.startswith("[error:")
    assert "query" in result.text
    session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_required_names_enum_choices():
    """A missing required field whose schema declares ``enum`` lists the choices."""
    session, caller = _make_schema_caller(
        {
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["markdown", "text"]}},
            "required": ["mode"],
        }
    )

    result = await caller({})

    assert "markdown" in result.text
    assert "text" in result.text
    session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_undeclared_key_rejected_on_closed_schema_without_rpc():
    """An undeclared key on ``additionalProperties: false`` is refused locally."""
    session, caller = _make_schema_caller(
        {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "additionalProperties": False,
        }
    )

    result = await caller({"query": "x", "quesry": "y"})

    assert isinstance(result, ToolResult)
    assert result.text.startswith("[error:")
    assert "quesry" in result.text  # names the unknown key
    assert "query" in result.text and "limit" in result.text  # and the valid properties
    session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_schema_passes_through_untouched():
    """A schema without ``additionalProperties: false`` issues the RPC as-is."""
    session, caller = _make_schema_caller({"type": "object", "properties": {"query": {"type": "string"}}})

    await caller({"query": "x", "extra": "y"})

    session.call_tool.assert_awaited_once_with("mytool", {"query": "x", "extra": "y"})


@pytest.mark.asyncio
async def test_root_combinators_bypass_closed_check():
    """Open root combinators (anyOf/oneOf/allOf/$ref/patternProperties) stay untouched."""
    for root in (
        {"anyOf": [{"type": "object"}, {"type": "string"}], "additionalProperties": False},
        {"oneOf": [{"type": "object"}], "additionalProperties": False},
        {"allOf": [{"type": "object"}], "additionalProperties": False},
        {"$ref": "#/definitions/foo"},
        {"patternProperties": {"^x": {}}, "additionalProperties": False},
    ):
        session, caller = _make_schema_caller(root)
        await caller({"whatever": 1})
        session.call_tool.assert_awaited_once_with("mytool", {"whatever": 1})


@pytest.mark.asyncio
async def test_registered_callers_carry_schema_validation():
    """The registry wires each discovered tool's JSON Schema into its caller (#2439)."""
    registry = MCPRegistry()
    cfg = MCPServerConfig(name="srv", type="stdio")
    tool = MagicMock()
    tool.name = "mytool"
    tool.description = "d"
    tool.inputSchema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }
    session = _make_mock_session([tool])
    session.call_tool = AsyncMock(return_value=MagicMock())
    state = MCPServerState(config=cfg, status=ConnState.CONNECTED, session=session)
    registry.servers["srv"] = state

    await registry.refresh_tools("srv")

    caller = registry.servers["srv"].tools[_namespace_tool("srv", "mytool")]
    result = await caller({})

    assert "query" in result.text
    session.call_tool.assert_not_awaited()


# -- Retry budget recovery (#2023) ----------------------------------------------


@pytest.mark.asyncio
async def test_successful_call_resets_retry_count():
    """A successful call clears the failure count so the budget is consecutive, not lifetime.

    ``retry_count`` used to reset only on a successful *connect*, making it a
    process-lifetime quota: three transient failures spread over hours would
    permanently retire a server that had been healthy for the rest of the day.
    """
    session = MagicMock()
    session.call_tool = AsyncMock(return_value=MagicMock())
    registry, caller = _make_caller(status=ConnState.CONNECTED, session=session)
    registry.servers["srv"].retry_count = 2

    await caller({})

    assert registry.servers["srv"].retry_count == 0


@pytest.mark.asyncio
async def test_exhausted_budget_still_attempts_after_cooldown(monkeypatch):
    """An exhausted retry budget must not be permanent. After a cooldown, retry again.

    Filing this as a lifetime quota meant a server that failed three times over
    a morning stayed dead all afternoon while being perfectly healthy since.
    """
    registry, caller = _make_caller(status=ConnState.FAILED, retry_count=99)
    state = registry.servers["srv"]

    # Pretend the last retry was long enough ago to be outside the window.
    #
    # Relative to now, not 0.0: `time.monotonic()` is time since boot, so a
    # literal 0.0 reads as "ancient" on a long-lived host and as "just now" on
    # a freshly booted CI runner (where monotonic is only seconds). That made
    # this test pass locally and fail in CI.
    state.last_retry_time = time.monotonic() - (mcp_client._RETRY_WINDOW_S + 1)

    attempts = []

    async def fake_connect_server(config, generation=None):
        attempts.append(config)
        new = registry.servers["srv"]
        new.status = ConnState.CONNECTED
        new.retry_count = 0
        new.session = MagicMock()

    async def fake_disconnect(name):
        return None

    monkeypatch.setattr(registry, "connect_server", fake_connect_server)
    monkeypatch.setattr(registry, "disconnect_server", fake_disconnect)

    ok = await registry._maybe_reconnect("srv")

    assert attempts, "expected a reconnect attempt despite the exhausted count"
    assert ok is True
    assert registry.servers["srv"].retry_count == 0


@pytest.mark.asyncio
async def test_reprobe_failed_recovers_server_without_a_tool_call():
    """A FAILED server recovers on a re-probe, with no tool call to trigger it.

    This is the second half of #2023: `_maybe_reconnect` used to be reachable
    only from the tool caller. A failed server exposes no tools, so no caller
    path existed -- the connection could come back and nothing would ever look.
    """
    registry, _caller = _make_caller(status=ConnState.FAILED, retry_count=1)
    registry.servers["srv"].last_retry_time = time.monotonic() - (mcp_client._RETRY_WINDOW_S + 1)

    async def fake_connect_server(config, generation=None):
        state = registry.servers["srv"]
        state.status = ConnState.CONNECTED
        state.retry_count = 0
        state.session = MagicMock()

    registry.connect_server = fake_connect_server
    registry.disconnect_server = AsyncMock()

    recovered = await registry.reprobe_failed()

    assert recovered == ["srv"]
    assert registry.servers["srv"].status == ConnState.CONNECTED


@pytest.mark.asyncio
async def test_reprobe_failed_ignores_connected_servers():
    """Re-probing must not disturb servers that are already healthy."""
    registry, _caller = _make_caller(status=ConnState.CONNECTED, session=MagicMock())
    registry.connect_server = AsyncMock()

    recovered = await registry.reprobe_failed()

    assert recovered == []
    registry.connect_server.assert_not_awaited()


@pytest.mark.asyncio
async def test_reprobe_failed_survives_a_raising_connect():
    """One bad server must not abort the re-probe of the others."""
    registry, _caller = _make_caller(status=ConnState.FAILED, retry_count=0)
    registry.servers["srv"].last_retry_time = time.monotonic() - (mcp_client._RETRY_WINDOW_S + 1)
    registry.disconnect_server = AsyncMock()
    registry.connect_server = AsyncMock(side_effect=RuntimeError("boom"))

    recovered = await registry.reprobe_failed()

    assert recovered == []


def test_start_reprobe_failed_skips_when_nothing_is_failed():
    """The per-turn hook must be free when every server is healthy."""
    registry, _caller = _make_caller(status=ConnState.CONNECTED, session=MagicMock())

    assert registry.start_reprobe_failed() is None
