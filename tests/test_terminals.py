import asyncio
import dataclasses
import os
import time

import pytest

from decafclaw.config import load_config
from decafclaw.terminals import (
    WRITE_FAILED,
    WRITE_OK,
    WRITE_REFUSED,
    TerminalRegistry,
    TerminalSession,
    default_terminal_target,
)


def _session(**kw) -> TerminalSession:
    base = dict(
        conv_id="c1",
        tab_id="canvas_1",
        session_id="s1",
        cwd="/tmp",
        shell="/bin/sh",
        pid=123,
        fd=9,
        buffer=bytearray(),
        attached=set(),
        viewports={},
    )
    base.update(kw)
    return TerminalSession(**base)


def test_ring_buffer_caps_from_front():
    cfg = dataclasses.replace(load_config())
    cfg = dataclasses.replace(cfg, terminal=dataclasses.replace(cfg.terminal, buffer_bytes=8))
    reg = TerminalRegistry(cfg)
    s = _session()
    reg._handle_output(s, b"12345")
    reg._handle_output(s, b"6789")  # total 9 bytes → cap 8 → drop 1 from front
    assert bytes(s.buffer) == b"23456789"


@pytest.mark.asyncio
async def test_broadcast_fans_out_and_drops_failing_sink():
    reg = TerminalRegistry(load_config())
    s = _session()
    good = []

    async def good_sink(chunk):
        good.append(chunk)

    async def bad_sink(chunk):
        raise RuntimeError("client gone")

    s.attached.add(good_sink)
    s.attached.add(bad_sink)
    reg._handle_output(s, b"hello")
    await asyncio.sleep(0)  # let broadcast task run
    assert good == [b"hello"]
    assert bad_sink not in s.attached  # failing sink removed


@pytest.mark.asyncio
async def test_attach_replays_retained_output():
    reg = TerminalRegistry(load_config())
    s = _session(buffer=bytearray(b"earlier output\n"))
    got = []

    async def sink(chunk):
        got.append(chunk)

    await reg.attach(s, sink, lambda m: asyncio.sleep(0))
    assert got == [b"earlier output\n"]


@pytest.mark.asyncio
async def test_attach_replay_is_exactly_once_when_a_chunk_arrives_mid_send():
    """The bug in #2838: the route attached, then read the buffer. A chunk
    arriving in that gap went out as a live chunk *and* inside the replay, so
    the client rendered it twice. The chunk here is emitted from inside the
    replay send, which is the same window."""
    reg = TerminalRegistry(load_config())
    s = _session(buffer=bytearray(b"old"))
    got = []

    async def sink(chunk):
        got.append(chunk)
        await asyncio.sleep(0)
        if len(got) == 1:
            reg._handle_output(s, b"new")  # PTY reader fires during the replay

    await reg.attach(s, sink, lambda m: asyncio.sleep(0))
    for _ in range(50):
        if b"".join(got) == b"oldnew":
            break
        await asyncio.sleep(0.01)
    assert b"".join(got) == b"oldnew"


@pytest.mark.asyncio
async def test_attach_twice_from_the_same_sink_does_not_replay_twice():
    reg = TerminalRegistry(load_config())
    s = _session(buffer=bytearray(b"once"))
    got = []

    async def sink(chunk):
        got.append(chunk)

    await reg.attach(s, sink, lambda m: asyncio.sleep(0))
    await reg.attach(s, sink, lambda m: asyncio.sleep(0))
    assert got == [b"once"]


@pytest.mark.asyncio
async def test_attach_replay_failure_drops_only_that_viewer():
    reg = TerminalRegistry(load_config())
    s = _session(buffer=bytearray(b"tail"))

    async def failing(chunk):
        raise RuntimeError("socket already closed")

    await reg.attach(s, failing, lambda m: asyncio.sleep(0))
    assert failing not in s.attached
    assert id(failing) not in reg._json_sinks.get(id(s), {})


@pytest.mark.asyncio
async def test_eof_notify_reports_exited_reason():
    """EOF on the PTY means the shell itself exited — `reason: "exited"`.

    The client keys off `reason` to decide whether to auto-close the canvas
    tab: an `exited` session leaves its final output on screen (you may want
    to read it), while a `no_session` tombstone from the WS route closes
    itself. Without the discriminator both arrive as `session_ended` with a
    null exit status and are indistinguishable.
    """
    reg = TerminalRegistry(load_config())
    # A real fd we own: `_on_eof` closes session.fd, and the shared helper's
    # placeholder fd=9 is a live descriptor belonging to the test runner.
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    s = _session(fd=read_fd)
    seen = []

    async def sink(obj):
        seen.append(obj)

    reg._sessions[(s.conv_id, s.tab_id)] = s
    reg._json_sinks[id(s)] = {"conn": sink}
    # pid 123 is not our child, so waitpid raises and exit_status falls to -1;
    # the reason field is what this test is about.
    await reg._on_eof(s)

    assert seen == [{"type": "session_ended", "reason": "exited", "exit_status": -1, "state": "stopped"}]


def test_viewport_min_computation():
    reg = TerminalRegistry(load_config())
    s = _session(viewports={"a": (120, 40), "b": (80, 24)})
    assert reg._min_viewport(s) == (80, 24)


def test_count_for_conv():
    reg = TerminalRegistry(load_config())
    reg._sessions[("c1", "canvas_1")] = _session()
    reg._sessions[("c1", "canvas_2")] = _session(tab_id="canvas_2")
    reg._sessions[("c2", "canvas_1")] = _session(conv_id="c2")
    assert reg.count_for_conv("c1") == 2
    assert reg.count_for_conv("c2") == 1


# ---------------------------------------------------------------------------
# Visor get-or-spawn (issue #2172)
# ---------------------------------------------------------------------------


def test_default_terminal_target_prefers_config_overrides():
    cfg = dataclasses.replace(
        load_config(),
        terminal=dataclasses.replace(
            load_config().terminal,
            default_cwd="/srv/app",
            shell_override="/bin/zsh",
        ),
    )
    cwd, shell = default_terminal_target(cfg)
    assert cwd == "/srv/app"
    assert shell == "/bin/zsh"


def test_default_terminal_target_falls_back(monkeypatch):
    cfg = dataclasses.replace(
        load_config(),
        terminal=dataclasses.replace(load_config().terminal, default_cwd=None, shell_override=None),
    )
    monkeypatch.setenv("SHELL", "/bin/fish")
    cwd, shell = default_terminal_target(cfg)
    assert cwd == str(cfg.workspace_path)
    assert shell == "/bin/fish"
    monkeypatch.delenv("SHELL", raising=False)
    _, shell = default_terminal_target(cfg)
    assert shell == "/bin/sh"


@pytest.mark.asyncio
async def test_ensure_returns_existing_session_without_spawning(monkeypatch):
    reg = TerminalRegistry(load_config())
    s = _session(tab_id="visor")
    reg._sessions[("c1", "visor")] = s
    spawned = []

    async def fake_spawn(conv_id, tab_id, session_id, cwd, shell):
        spawned.append((conv_id, tab_id))
        return s

    monkeypatch.setattr(reg, "spawn", fake_spawn)
    out = await reg.ensure("c1", "visor", "/tmp", "/bin/sh")
    assert out is s
    assert spawned == []


@pytest.mark.asyncio
async def test_ensure_spawns_with_given_target_when_missing(monkeypatch):
    reg = TerminalRegistry(load_config())
    calls = []

    async def fake_spawn(conv_id, tab_id, session_id, cwd, shell):
        calls.append((conv_id, tab_id, cwd, shell))
        s = _session(tab_id=tab_id)
        reg._sessions[(conv_id, tab_id)] = s
        return s

    monkeypatch.setattr(reg, "spawn", fake_spawn)
    out = await reg.ensure("c1", "visor", "/tmp", "/bin/bash")
    assert out is not None
    assert out.tab_id == "visor"
    assert calls == [("c1", "visor", "/tmp", "/bin/bash")]


@pytest.mark.asyncio
async def test_ensure_respects_per_conv_session_cap(monkeypatch):
    cfg = dataclasses.replace(
        load_config(),
        terminal=dataclasses.replace(load_config().terminal, max_sessions_per_conv=1),
    )
    reg = TerminalRegistry(cfg)
    reg._sessions[("c1", "canvas_1")] = _session()  # cap already reached
    spawned = []

    async def fake_spawn(conv_id, tab_id, session_id, cwd, shell):
        spawned.append((conv_id, tab_id))
        return _session(tab_id=tab_id)

    monkeypatch.setattr(reg, "spawn", fake_spawn)
    out = await reg.ensure("c1", "visor", "/tmp", "/bin/sh")
    assert out is None
    assert spawned == []


@pytest.mark.asyncio
async def test_ensure_spawn_failure_returns_none(monkeypatch):
    reg = TerminalRegistry(load_config())

    async def boom(conv_id, tab_id, session_id, cwd, shell):
        raise OSError("fork failed")

    monkeypatch.setattr(reg, "spawn", boom)
    out = await reg.ensure("c1", "visor", "/tmp", "/bin/sh")
    assert out is None


# The spawn path deliberately keeps Python 3.13's forkpty DeprecationWarning
# visible in production (terminals.py:71-73) — this fork is safe (chdir+execvpe
# only between fork and exec). Exempt it per-site rather than suite-wide so an
# unaudited forkpty elsewhere still dirties the suite. #638
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
@pytest.mark.asyncio
async def test_ensure_real_spawn_is_get_or_spawn():
    """Two concurrent-style ensures for the same visor key must return ONE
    live PTY, not fork two shells (the registry lock serializes them)."""
    reg = TerminalRegistry(load_config())
    first = await reg.ensure("c1", "visor", "/tmp", "/bin/cat")
    assert first is not None
    second = await reg.ensure("c1", "visor", "/tmp", "/bin/cat")
    assert second is first
    assert first.pid > 0
    await reg.kill(first, grace=0.1)
    reg._sessions.pop(("c1", "visor"), None)


# The spawn path deliberately keeps Python 3.13's forkpty DeprecationWarning
# visible in production (terminals.py:71-73) — this fork is safe (chdir+execvpe
# only between fork and exec). Exempt it per-site rather than suite-wide so an
# unaudited forkpty elsewhere still dirties the suite. #638
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
@pytest.mark.asyncio
async def test_real_pty_echo_and_cleanup():
    reg = TerminalRegistry(load_config())
    out = bytearray()

    async def sink(chunk):
        out.extend(chunk)

    # /bin/echo (not $SHELL) — fast, no rc-file noise
    s = await reg.spawn("c1", "canvas_1", "s1", cwd="/tmp", shell="/bin/echo")
    await reg.attach(s, sink, lambda m: asyncio.sleep(0))
    # echo with no args prints a newline then exits → reader hits EOF
    for _ in range(200):
        if s.exit_status is not None:
            break
        await asyncio.sleep(0.01)
    assert s.exit_status == 0
    # Retained after exit so a reconnecting viewer can read the output
    # (#2839); the entry is dropped when the retention window lapses.
    assert reg.get("c1", "canvas_1") is s
    assert s.expiry is not None
    await reg.kill_sessions_for_conv("c1")


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
async def test_stopped_shell_replays_final_output_and_reports_exit():
    """#2839: after the shell exits, a reconnecting viewer gets the retained
    output and then a `session_ended` frame carrying the exit status."""
    reg = TerminalRegistry(load_config())
    s = await reg.spawn("c1", "canvas_1", "s1", cwd="/tmp", shell="/bin/echo")
    for _ in range(200):
        if s.exit_status is not None:
            break
        await asyncio.sleep(0.01)
    assert s.exit_status == 0
    assert reg.get("c1", "canvas_1") is s  # retained, not dropped

    out = bytearray()
    ended = []

    async def sink(chunk):
        out.extend(chunk)

    async def send_json(msg):
        ended.append(msg)

    await reg.attach(s, sink, send_json)
    assert bytes(out) == b"\r\n"  # PTY translates the newline to CRLF
    assert ended == [{"type": "session_ended", "reason": "exited", "exit_status": 0, "state": "stopped"}]


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
async def test_restart_replaces_a_stopped_session():
    """#2839: restart hands back a fresh PTY under the same key."""
    reg = TerminalRegistry(load_config())
    old = await reg.spawn("c1", "canvas_1", "s1", cwd="/tmp", shell="/bin/echo")
    for _ in range(200):
        if old.exit_status is not None:
            break
        await asyncio.sleep(0.01)

    new = await reg.restart("c1", "canvas_1", "/tmp", "/bin/sh")
    assert new is not old
    assert new.pid != old.pid
    assert new.exit_status is None
    assert reg.get("c1", "canvas_1") is new
    await reg.kill(new, grace=0.1)


@pytest.mark.asyncio
async def test_retention_expiry_discards_the_entry_and_its_timer():
    """#2839: a retained session is dropped once the window lapses."""
    cfg = dataclasses.replace(load_config())
    cfg = dataclasses.replace(cfg, terminal=dataclasses.replace(cfg.terminal, stopped_retention_seconds=0.05))
    reg = TerminalRegistry(cfg)
    s = _session(exit_status=0)
    reg._sessions[("c1", "canvas_1")] = s
    reg._schedule_expiry(s)
    assert s.expiry is not None

    await asyncio.sleep(0.2)
    assert reg.get("c1", "canvas_1") is None
    assert s.expiry is None


@pytest.mark.asyncio
async def test_kill_sessions_for_conv_cancels_the_retention_timer():
    """#2839: closing a chat must not leave a timer behind."""
    reg = TerminalRegistry(load_config())
    s = _session(exit_status=0)
    reg._sessions[("c1", "canvas_1")] = s
    reg._schedule_expiry(s)
    handle = s.expiry

    await reg.kill_sessions_for_conv("c1")
    assert reg.get("c1", "canvas_1") is None
    assert handle.cancelled()


@pytest.mark.asyncio
async def test_shutdown_all_kills_and_clears(monkeypatch):
    reg = TerminalRegistry(load_config())
    killed = []

    async def fake_kill(session, grace=1.0):
        killed.append(session.tab_id)

    monkeypatch.setattr(reg, "kill", fake_kill)
    reg._sessions[("c1", "canvas_1")] = _session()
    reg._sessions[("c1", "canvas_2")] = _session(tab_id="canvas_2")
    await reg.shutdown_all()
    assert sorted(killed) == ["canvas_1", "canvas_2"]
    assert reg._sessions == {}


@pytest.mark.asyncio
async def test_kill_sessions_for_conv(monkeypatch):
    reg = TerminalRegistry(load_config())
    killed = []

    async def fake_kill(session, grace=1.0):
        killed.append((session.conv_id, session.tab_id))

    monkeypatch.setattr(reg, "kill", fake_kill)
    reg._sessions[("c1", "canvas_1")] = _session()
    reg._sessions[("c1", "canvas_2")] = _session(tab_id="canvas_2")
    reg._sessions[("c2", "canvas_1")] = _session(conv_id="c2")
    await reg.kill_sessions_for_conv("c1")
    assert sorted(killed) == [("c1", "canvas_1"), ("c1", "canvas_2")]
    assert list(reg._sessions.keys()) == [("c2", "canvas_1")]


def test_no_agent_side_imports():
    """terminals.py must not be reachable from tools/ or skills/ — the
    load-bearing 'agent cannot touch terminals' guarantee."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent / "src" / "decafclaw"
    # Catches every realistic import spelling: "import decafclaw.terminals",
    # "from decafclaw.terminals import X", "from decafclaw import terminals",
    # "from .terminals import X", "from ..terminals import X".
    import_line_re = re.compile(r"^\s*(import|from)\s+.*\bterminals\b", re.MULTILINE)
    offenders = []
    for sub in ("tools", "skills"):
        for py in (root / sub).rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            if import_line_re.search(text):
                offenders.append(str(py))
    assert not offenders, f"terminals.py imported by agent-side code: {offenders}"


# ---------------------------------------------------------------------------
# C4 — the object reachable from agent-side code cannot touch a PTY
# ---------------------------------------------------------------------------


def test_agent_terminal_handle_exposes_no_pty_access():
    """C4: Agent-facing terminal handle SHALL expose ONLY get/kill, NOT pty access."""
    # The criterion specifies that the SYSTEM (not a specific import path) SHALL
    # expose to agent tools an object with get/kill but no PTY-access methods.
    # This test verifies that whatever handle is made available to tools (e.g.,
    # via canvas_tools when it needs to kill sessions on close_tab/clear) satisfies
    # the contract.
    #
    # The implementation may choose to:
    # - Provide a restricted façade class (AgentTerminalHandle)
    # - Pass the registry but document/enforce that tools only use get/kill
    # - Create a protocol/interface that tools import
    #
    # This test will look for the expected interface where tools would find it.

    # Try to import what should be the agent-facing handle.
    # The exact import path will be determined during implementation, but the
    # test expects SOME importable object that tools can use.
    try:
        # Attempt 1: Look for an explicit AgentTerminalHandle class
        from decafclaw.terminals import AgentTerminalHandle

        handle = AgentTerminalHandle()
    except (ImportError, AttributeError):
        # Attempt 2: Maybe there's a factory function
        try:
            from decafclaw.terminals import get_agent_terminal_handle

            handle = get_agent_terminal_handle()
        except (ImportError, AttributeError):
            # Implementation doesn't exist yet - fail with clear guidance
            pytest.fail(
                "C4 criterion not met: No agent-facing terminal handle found. "
                "Expected one of:\n"
                "  - from decafclaw.terminals import AgentTerminalHandle\n"
                "  - from decafclaw.terminals import get_agent_terminal_handle\n"
                "This test verifies the handle exposes ONLY get/kill, NOT PTY methods."
            )

    # Verify the handle HAS the required safe methods
    assert hasattr(handle, "get") and callable(handle.get), "Agent terminal handle must provide callable 'get' method"
    assert hasattr(handle, "kill") and callable(handle.kill), (
        "Agent terminal handle must provide callable 'kill' method"
    )

    # Verify the handle does NOT expose forbidden PTY-access methods.
    # `ensure` belongs on the list too: it is spawn-equivalent (it forks a
    # shell when the key is missing), so the agent-facing handle must not
    # grow it even though it is not raw PTY access.
    forbidden = ["spawn", "attach", "detach", "write_input", "set_viewport", "shutdown_all", "ensure"]
    exposed = []
    for method_name in forbidden:
        if hasattr(handle, method_name):
            exposed.append(method_name)

    assert not exposed, f"Agent terminal handle must NOT expose PTY-access methods, but found: {exposed}"


# ---------------------------------------------------------------------------
# Progress state (issue #2840)
# ---------------------------------------------------------------------------


def test_state_is_pure_over_recorded_progress():
    """working / running / stopped from last_output_at, with the boundary
    exact: a chunk exactly `working_window` old is no longer working."""
    s = _session(working_window=2.0, last_output_at=100.0)
    assert s.state(now=100.0) == "working"
    assert s.state(now=101.9) == "working"
    assert s.state(now=102.0) == "running"  # boundary: elapsed == window
    assert s.state(now=500.0) == "running"
    # exit_status wins over any recent output
    s.exit_status = 0
    assert s.state(now=100.0) == "stopped"


def test_state_without_any_output_is_running():
    """A session that never produced a byte is alive and quiet, not working."""
    s = _session()
    assert s.last_output_at is None
    assert s.state(now=1e9) == "running"


def test_state_reads_the_wall_clock_by_default():
    """No injected clock: the method uses time.monotonic, so a chunk stamped
    now is working and one stamped long ago is not."""
    s = _session(working_window=60.0, last_output_at=time.monotonic())
    assert s.state() == "working"
    s.last_output_at = time.monotonic() - 3600.0
    assert s.state() == "running"


def test_working_window_default_comes_from_config_and_dataclass():
    """The documented key exists with the documented default, and the session
    default matches it so a hand-built session behaves like a spawned one."""
    assert load_config().terminal.working_window_seconds == 2.0
    cfg = dataclasses.replace(
        load_config(),
        terminal=dataclasses.replace(load_config().terminal, working_window_seconds=7.5),
    )
    assert cfg.terminal.working_window_seconds == 7.5
    assert _session().working_window == 2.0


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:.*use of forkpty.*:DeprecationWarning")
async def test_spawned_session_records_output_progress():
    """End to end through spawn: a fresh session has no progress, and once the
    PTY delivers a byte last_output_at is set."""
    reg = TerminalRegistry(load_config())
    s = await reg.spawn("c1", "canvas_1", "s1", cwd="/tmp", shell="/bin/echo")
    assert s.last_output_at is None
    for _ in range(200):
        if s.last_output_at is not None or s.exit_status is not None:
            break
        await asyncio.sleep(0.01)
    assert s.last_output_at is not None
    # The process may already have exited, which is "stopped" and also correct;
    # the claim under test is that output was recorded.
    assert s.state() in {"working", "stopped"}


# ---------------------------------------------------------------------------
# One writer per PTY (issue #2841)
# ---------------------------------------------------------------------------


class _FdDouble:
    """Records writes so a refusal can be told apart from a real write."""

    def __init__(self, fail=False):
        self.writes = []
        self.fail = fail

    def write(self, fd, data):
        if self.fail:
            raise OSError("boom")
        self.writes.append(bytes(data))
        return len(data)


def _writer():
    async def _bytes(_chunk):  # noqa: ARG001
        return None

    async def _json(_msg):  # noqa: ARG001
        return None

    return _bytes, _json


@pytest.mark.asyncio
async def test_second_viewer_cannot_write_to_the_pty():
    """The first attacher owns input; a later one is read-only, and its bytes
    never reach the fd."""
    fd = _FdDouble()
    reg = TerminalRegistry(load_config(), os_module=fd)
    s = _session()
    first_b, first_j = _writer()
    second_b, second_j = _writer()
    await reg.attach(s, first_b, first_j)
    await reg.attach(s, second_b, second_j)

    assert await reg.write_input(s, second_b, b"stolen\n") == WRITE_REFUSED
    assert fd.writes == []
    # ...while the owner's input goes through.
    assert await reg.write_input(s, first_b, b"mine\n") == WRITE_OK
    assert fd.writes == [b"mine\n"]


@pytest.mark.asyncio
async def test_owner_handover_promotes_the_longest_attached_viewer():
    """When the owner detaches, the viewer that has been attached longest takes
    the pen; a viewer that attached later still cannot write."""
    fd = _FdDouble()
    reg = TerminalRegistry(load_config(), os_module=fd)
    s = _session()
    owner_b, owner_j = _writer()
    second_b, second_j = _writer()
    third_b, third_j = _writer()
    await reg.attach(s, owner_b, owner_j)
    await reg.attach(s, second_b, second_j)
    await reg.attach(s, third_b, third_j)

    await reg.detach(s, owner_b)

    assert s.owner is second_b
    assert await reg.write_input(s, third_b, b"later\n") == WRITE_REFUSED
    assert await reg.write_input(s, second_b, b"promoted\n") == WRITE_OK
    assert fd.writes == [b"promoted\n"]


@pytest.mark.asyncio
async def test_no_owner_means_no_writer():
    """A session nobody has attached to accepts no input: there is no writer,
    so every sender is refused rather than silently writing."""
    fd = _FdDouble()
    reg = TerminalRegistry(load_config(), os_module=fd)
    b, j = _writer()
    assert await reg.write_input(_session(), b, b"x") == WRITE_REFUSED
    assert fd.writes == []


@pytest.mark.asyncio
async def test_dropped_owner_passes_the_pen_and_failed_write_is_reported():
    """A failing live send drops the viewer through the same path as detach, so
    ownership cannot leak; and an fd error is WRITE_FAILED, not a refusal."""
    reg = TerminalRegistry(load_config())
    s = _session()
    bad_b, bad_j = _writer()
    good_b, good_j = _writer()

    async def failing(_chunk):
        raise RuntimeError("socket gone")

    await reg.attach(s, failing, bad_j)
    await reg.attach(s, good_b, good_j)
    assert s.owner is failing
    await reg._send(s, failing, b"chunk")
    assert s.owner is good_b  # pen followed the surviving viewer
    assert failing not in s.attached

    fd = _FdDouble(fail=True)
    reg2 = TerminalRegistry(load_config(), os_module=fd)
    s2 = _session()
    b2, j2 = _writer()
    await reg2.attach(s2, b2, j2)
    assert await reg2.write_input(s2, b2, b"x") == WRITE_FAILED
