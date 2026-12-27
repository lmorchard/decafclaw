"""In-memory PTY terminal sessions for the web UI (human-only, agent has no access).

NOT imported by anything under decafclaw/tools/ or decafclaw/skills/ — enforced
by tests/test_terminals.py::test_no_agent_side_imports.
"""

import asyncio
import fcntl
import logging
import os
import pty
import signal
import struct
import termios
import time
import uuid
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

_READ_CHUNK = 64 * 1024

# Outcomes of TerminalRegistry.write_input (#2841). A string rather than a bool
# so the route can tell "you are a read-only viewer" apart from "the write
# failed", and say so, instead of both reading as a failure.
WRITE_OK = "ok"
WRITE_REFUSED = "refused"
WRITE_FAILED = "failed"

# Stable tab id for the visor terminal pane (issue #2172): the Quake-style
# drop-down shell in the web UI connects to /ws/terminal/{conv_id}/visor and
# the registry get-or-spawns the session behind it, so hide/reveal toggles
# (and even a server restart) never orphan or duplicate the shell. Canvas
# tab ids use the `canvas_N` counter format, so this name cannot collide.
VISOR_TAB_ID = "visor"


@dataclass
class TerminalSession:
    conv_id: str
    tab_id: str
    session_id: str
    cwd: str
    shell: str
    pid: int
    fd: int
    buffer: bytearray = field(default_factory=bytearray)
    attached: set = field(default_factory=set)
    viewports: dict = field(default_factory=dict)
    exit_status: int | None = None
    # Stopped-but-retained state (#2839): ended_at is set when the shell
    # exits, and expiry holds the loop handle that discards the entry once
    # terminal.stopped_retention_seconds elapses.
    ended_at: float | None = None
    expiry: asyncio.TimerHandle | None = None
    # Progress (#2840): monotonic time of the last byte the PTY delivered, and
    # the window inside which such a byte makes the session "working". The
    # window is stored per session because the dataclass has no config.
    last_output_at: float | None = None
    working_window: float = 2.0
    # One writer per PTY (#2841). Several viewers may attach — two browser tabs,
    # the visor plus a canvas tab — but only `owner` may type: two input streams
    # into one shell interleave, and nothing would be able to refuse the second.
    # `attach_order` records when each viewer attached so ownership can pass to
    # the longest-attached one when the owner leaves.
    owner: object | None = None
    attach_order: dict = field(default_factory=dict)
    attach_seq: int = 0

    @property
    def stopped(self) -> bool:
        return self.exit_status is not None

    def state(self, now: float | None = None) -> str:
        """`working`, `running` or `stopped`, from recorded progress (#2840).

        `working` means the PTY delivered bytes within `working_window`, which
        is the only progress signal we have: nothing here reads the child's CPU
        or process tree, so a command that is alive and quiet reads as
        `running` exactly like a bare prompt does. `now` is injected so tests
        can drive the boundary without sleeping.
        """
        if self.exit_status is not None:
            return "stopped"
        at = self.last_output_at
        if at is not None:
            current = time.monotonic() if now is None else now
            if current - at < self.working_window:
                return "working"
        return "running"


class TerminalRegistry:
    def __init__(self, config, *, loop=None, os_module=os, pty_module=pty):
        self._config = config
        self._loop = loop
        self._os = os_module
        self._pty = pty_module
        self._sessions: dict[tuple[str, str], TerminalSession] = {}
        self._lock = asyncio.Lock()
        # WS-json senders keyed by session, for control frames (size_changed,
        # session_ended). Parallel to session.attached (raw-byte senders).
        self._json_sinks: dict[int, dict] = {}
        self._tasks: set = set()

    # -- lookup --------------------------------------------------------------
    def get(self, conv_id, tab_id):
        return self._sessions.get((conv_id, tab_id))

    def count_for_conv(self, conv_id) -> int:
        return sum(1 for (c, _t) in self._sessions if c == conv_id)

    def _spawn_task(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # -- spawn ---------------------------------------------------------------
    async def spawn(self, conv_id, tab_id, session_id, cwd, shell) -> TerminalSession:
        loop = self._loop or asyncio.get_running_loop()
        # pty.fork() is the portable way to get a child in its OWN session with
        # the PTY as its controlling terminal (login_tty: setsid + TIOCSCTTY) —
        # required for job control and for killpg() to tear down the shell tree
        # without touching the server. posix_spawn(setsid=True) is not available
        # on all platforms (NotImplementedError on Linux/CI), so we fork.
        # Forking a multi-threaded interpreter emits a DeprecationWarning; per
        # project decision we do NOT suppress it (it is ignored by Python's
        # default warning filter in normal runs). Build env in the parent so the
        # child only chdir + execvpe between fork and exec.
        env = dict(self._os.environ)
        env["TERM"] = "xterm-256color"
        # Tell shells/themes the true color depth and background so they stop
        # probing for it during foreground commands (#1476).
        env["COLORTERM"] = "truecolor"
        env["COLORFGBG"] = "15;0"
        pid, fd = self._pty.fork()
        if pid == 0:  # child
            try:
                self._os.chdir(cwd)
            except OSError:
                pass
            try:
                self._os.execvpe(shell, [shell], env)
            except OSError:
                self._os._exit(127)  # exec failed — do not fall back into async code
        session = TerminalSession(
            conv_id=conv_id,
            tab_id=tab_id,
            session_id=session_id,
            cwd=cwd,
            shell=shell,
            pid=pid,
            fd=fd,
            working_window=float(self._config.terminal.working_window_seconds),
        )
        self._sessions[(conv_id, tab_id)] = session
        self._json_sinks[id(session)] = {}
        loop.add_reader(fd, self._on_readable, session)
        log.info("terminal spawned conv=%s tab=%s pid=%s cwd=%s shell=%s", conv_id, tab_id, pid, cwd, shell)
        return session

    async def ensure(self, conv_id: str, tab_id: str, cwd: str, shell: str) -> TerminalSession | None:
        """Get-or-spawn for a stable session key, under the registry lock.

        The visor pane (``VISOR_TAB_ID``) uses this so concurrent attaches
        cannot double-spawn and hide/reveal toggles reuse one shell. Returns
        ``None`` when the per-conversation cap is reached or the fork fails —
        callers decide how to surface that (the WS route sends the
        ``no_session`` frame either way).
        """
        async with self._lock:
            session = self._sessions.get((conv_id, tab_id))
            if session is not None and session.stopped:
                # A retained stopped shell is replaced rather than handed
                # back: the caller is a fresh connection expecting a live
                # PTY, and mixing two transcripts would be a lie (#2839).
                if session.expiry is not None:
                    session.expiry.cancel()
                    session.expiry = None
                self._sessions.pop((conv_id, tab_id), None)
                self._json_sinks.pop(id(session), None)
                log.info(
                    "terminal ensure replacing stopped conv=%s tab=%s exit=%s",
                    conv_id,
                    tab_id,
                    session.exit_status,
                )
                session = None
            if session is not None:
                return session
            if self.count_for_conv(conv_id) >= self._config.terminal.max_sessions_per_conv:
                log.info("terminal ensure refused conv=%s tab=%s: session cap reached", conv_id, tab_id)
                return None
            try:
                return await self.spawn(conv_id, tab_id, uuid.uuid4().hex, cwd, shell)
            except (OSError, RuntimeError, ValueError) as exc:
                log.warning("terminal ensure spawn failed conv=%s tab=%s: %s", conv_id, tab_id, exc)
                return None

    # -- output --------------------------------------------------------------
    def _on_readable(self, session):
        try:
            chunk = self._os.read(session.fd, _READ_CHUNK)
        except OSError:
            chunk = b""  # EIO on Linux when child exits → treat as EOF
        if not chunk:
            loop = asyncio.get_running_loop()
            # Remove the reader synchronously, before scheduling _on_eof, so
            # the level-triggered selector can't dispatch a second EOF
            # callback while the coroutine is still pending.
            try:
                loop.remove_reader(session.fd)
            except (OSError, ValueError):
                pass
            self._spawn_task(self._on_eof(session))
            return
        self._handle_output(session, chunk)

    def _handle_output(self, session, chunk: bytes):
        # Record progress before forwarding (#2840): a viewer that reads the
        # state right after this chunk must already see "working".
        session.last_output_at = time.monotonic()
        session.buffer.extend(chunk)
        cap = self._config.terminal.buffer_bytes
        if len(session.buffer) > cap:
            del session.buffer[: len(session.buffer) - cap]
        for sink in list(session.attached):
            self._spawn_task(self._send(session, sink, chunk))

    async def _send(self, session, sink, chunk):
        try:
            await sink(chunk)
        except Exception as exc:  # slow/broken client — drop it, never stall others
            log.debug("terminal sink drop conv=%s: %s", session.conv_id, exc)
            self._drop_viewer(session, sink)

    def _drop_viewer(self, session, sink):
        """Forget one viewer everywhere, passing the pen if it held it (#2841).

        Called from three places — an explicit detach, a failed replay, and a
        failing live send — so ownership cannot leak to a viewer that is gone.
        """
        session.attached.discard(sink)
        session.attach_order.pop(id(sink), None)
        self._json_sinks.get(id(session), {}).pop(id(sink), None)
        if session.owner is not sink:
            return
        session.owner = None
        remaining = [s for s in session.attached if id(s) in session.attach_order]
        if remaining:
            session.owner = min(remaining, key=lambda s: session.attach_order[id(s)])
            log.debug(
                "terminal owner passed conv=%s tab=%s to the longest-attached viewer",
                session.conv_id,
                session.tab_id,
            )

    async def _on_eof(self, session):
        loop = asyncio.get_running_loop()
        try:
            loop.remove_reader(session.fd)
        except (OSError, ValueError):
            pass
        try:
            _pid, status = await asyncio.to_thread(self._os.waitpid, session.pid, 0)
            session.exit_status = os.waitstatus_to_exitcode(status)
        except (ChildProcessError, OSError):
            if session.exit_status is None:
                session.exit_status = -1
        # Retention state is completed before the exit is announced: a viewer
        # that attaches in response to `session_ended` must already find the
        # entry stopped *and* scheduled, or it would miss the announcement
        # (#2839).
        session.ended_at = loop.time()
        self._schedule_expiry(session)

        # reason="exited": the shell itself is gone, but its final output is
        # still on the client's screen and worth reading — the widget keeps
        # the canvas tab open. Contrast the WS route's "no_session", which
        # means the tab outlived the server that owned the PTY and is a
        # tombstone the client closes on sight.
        for send_json in list(self._json_sinks.get(id(session), {}).values()):
            try:
                await send_json(
                    {
                        "type": "session_ended",
                        "reason": "exited",
                        "exit_status": session.exit_status,
                        "state": session.state(),
                    }
                )
            except Exception as exc:
                log.debug("terminal ended-notify drop: %s", exc)
        try:
            self._os.close(session.fd)
        except OSError:
            pass
        log.info("terminal exited conv=%s tab=%s exit=%s", session.conv_id, session.tab_id, session.exit_status)

    def _schedule_expiry(self, session):
        """Discard a retained session after ``stopped_retention_seconds``."""
        if session.expiry is not None:
            session.expiry.cancel()
            session.expiry = None
        delay = self._config.terminal.stopped_retention_seconds
        if delay <= 0:
            self._discard_stopped(session)
            return
        loop = asyncio.get_running_loop()
        session.expiry = loop.call_later(delay, self._discard_stopped, session)

    def _discard_stopped(self, session):
        session.expiry = None
        key = (session.conv_id, session.tab_id)
        if self._sessions.get(key) is session:
            self._sessions.pop(key, None)
        self._json_sinks.pop(id(session), None)
        log.info(
            "terminal retention expired conv=%s tab=%s exit=%s",
            session.conv_id,
            session.tab_id,
            session.exit_status,
        )

    async def restart(self, conv_id, tab_id, cwd, shell):
        """Replace a stopped session with a fresh shell under the same key.

        The old PTY is already closed and its output stays readable only
        until the retention window ends, so this clears the entry rather
        than mixing two transcripts (#2839).
        """
        async with self._lock:
            old = self._sessions.get((conv_id, tab_id))
            if old is not None:
                if not old.stopped:
                    return old  # live shell: nothing to restart
                if old.expiry is not None:
                    old.expiry.cancel()
                    old.expiry = None
                self._sessions.pop((conv_id, tab_id), None)
                self._json_sinks.pop(id(old), None)
                log.info("terminal restart conv=%s tab=%s replacing exit=%s", conv_id, tab_id, old.exit_status)
            return await self.spawn(conv_id, tab_id, uuid.uuid4().hex, cwd, shell)

    # -- attach / detach -----------------------------------------------------
    async def attach(self, session, send_bytes, send_json):
        """Register a viewer and replay the retained output (#2838).

        The snapshot and the registration happen in one synchronous block: the
        PTY reader is a selector callback, so it cannot append between them.
        Registering first and snapshotting later — what the WS route did before
        this — let a chunk that arrived in that gap reach the client twice,
        once as a live chunk and again inside the replay.
        """
        if send_bytes in session.attached:
            return  # idempotent: a re-attaching sink gets no second replay
        replay = bytes(session.buffer)
        session.attached.add(send_bytes)
        session.attach_seq += 1
        session.attach_order[id(send_bytes)] = session.attach_seq
        self._json_sinks.setdefault(id(session), {})[id(send_bytes)] = send_json
        if session.owner is None:
            # First attacher types; every later one is read-only (#2841).
            session.owner = send_bytes
        if replay:
            try:
                await send_bytes(replay)
            except Exception as exc:  # same rule as _send: drop the one viewer
                log.debug("terminal replay drop conv=%s: %s", session.conv_id, exc)
                self._drop_viewer(session, send_bytes)
                return
        if session.stopped:
            # The retained output is now on screen; tell the viewer the shell
            # is gone and with what status, so it can offer a restart (#2839).
            try:
                await send_json(
                    {
                        "type": "session_ended",
                        "reason": "exited",
                        "exit_status": session.exit_status,
                        "state": session.state(),
                    }
                )
            except Exception as exc:
                log.debug("terminal stopped-notify drop conv=%s: %s", session.conv_id, exc)

    async def detach(self, session, send_bytes):
        self._drop_viewer(session, send_bytes)

    # -- input / resize ------------------------------------------------------
    async def write_input(self, session, sender, data: bytes) -> str:
        """Write input, but only from the session's owner (#2841).

        Returns one of WRITE_OK, WRITE_REFUSED (this viewer is read-only) or
        WRITE_FAILED (the fd write raised). The caller reports the outcome, so a
        second viewer learns it is read-only instead of silently losing keys.
        """
        if session.owner is not sender:
            log.debug(
                "terminal input refused conv=%s tab=%s: not the writer",
                session.conv_id,
                session.tab_id,
            )
            return WRITE_REFUSED
        try:
            self._os.write(session.fd, data)
        except OSError as exc:
            log.debug("terminal write drop conv=%s: %s", session.conv_id, exc)
            return WRITE_FAILED
        return WRITE_OK

    def _min_viewport(self, session):
        if not session.viewports:
            return None
        cols = min(c for c, _r in session.viewports.values())
        rows = min(r for _c, r in session.viewports.values())
        return cols, rows

    async def set_viewport(self, session, key, cols, rows):
        session.viewports[key] = (cols, rows)
        self._apply_size(session)

    async def drop_viewport(self, session, key):
        session.viewports.pop(key, None)
        self._apply_size(session)

    def _apply_size(self, session):
        size = self._min_viewport(session)
        if not size:
            return
        cols, rows = size
        try:
            fcntl.ioctl(session.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError as exc:
            log.debug("terminal resize drop conv=%s: %s", session.conv_id, exc)

    # -- kill / shutdown -----------------------------------------------------
    async def kill(self, session, grace=1.0):
        try:
            pgid = self._os.getpgid(session.pid)
            self._os.killpg(pgid, signal.SIGHUP)
        except (OSError, ProcessLookupError):
            return
        await asyncio.sleep(grace)
        try:
            self._os.killpg(pgid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass

    def _cancel_expiry(self, session):
        if session.expiry is not None:
            session.expiry.cancel()
            session.expiry = None

    async def shutdown_all(self):
        for session in list(self._sessions.values()):
            self._cancel_expiry(session)
            if not session.stopped:
                await self.kill(session, grace=0.2)
        self._sessions.clear()
        self._json_sinks.clear()

    async def kill_sessions_for_conv(self, conv_id):
        for key, session in list(self._sessions.items()):
            if key[0] == conv_id:
                self._cancel_expiry(session)
                if not session.stopped:
                    await self.kill(session, grace=0.2)
                self._sessions.pop(key, None)
                self._json_sinks.pop(id(session), None)


def default_terminal_target(config):
    """Resolve the default ``(cwd, shell)`` pair for human-opened terminals.

    Mirrors the ``/terminal`` command's no-argument defaults: ``default_cwd``
    (falling back to the agent workspace) and ``shell_override`` (falling
    back to ``$SHELL`` then ``/bin/sh``). Shared by the ``/terminal`` command
    handler and the visor's get-or-spawn route (issue #2172).
    """
    tcfg = config.terminal
    cwd = tcfg.default_cwd or str(config.workspace_path)
    shell = tcfg.shell_override or os.environ.get("SHELL") or "/bin/sh"
    return cwd, shell


class AgentTerminalHandle:
    """Restricted terminal registry interface for agent tools.

    Exposes only get() and kill() methods. The agent cannot spawn,
    attach to, write to, or read from terminals.
    """

    def __init__(self, registry: TerminalRegistry | None = None):
        self._registry = registry

    def get(self, conv_id: str, tab_id: str):
        """Get a terminal session by conversation and tab ID."""
        if self._registry is None:
            return None
        return self._registry.get(conv_id, tab_id)

    async def kill(self, session, grace: float = 1.0):
        """Kill a terminal session.

        Args:
            session: TerminalSession to kill
            grace: Grace period in seconds before SIGKILL
        """
        if self._registry is not None:
            await self._registry.kill(session, grace=grace)
