"""Tests for the in-container worker guard that stops the remote worker when
the controller's exec stream closes (decafclaw #2411).

The container engine does not signal an exec'd process when the exec stream
closes: a worker whose controller died was orphaned and kept writing to GitHub
for about 40 minutes with no live controller. The fix runs the worker under a
guard inside the container that terminates it when the stream's stdin hits EOF
(only a live controller holds that end open), and the adapter holds a live
stdin pipe so the EOF only arrives when the adapter process dies.

These tests exercise the guard script itself, the adapter's liveness pipe, and
the full controller -> adapter -> (fake ssh) -> (fake engine) -> guard ->
worker chain with a real process kill.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger.runners import opencode_scavenger_runner as runner

REPO_ROOT = Path(runner.__file__).resolve().parents[4]

# The container's /bin/sh is dash, which rejects bash extensions like `read -u`
# (the watcher would error instantly and kill the worker at once). Exercise the
# guard under dash whenever it is installed, alongside whatever /bin/sh is.
_DASH = shutil.which("dash")
_SHELLS = ["/bin/sh", "dash"]

FAKE_SSH = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stand-in for ssh: run the remote script locally, inheriting the streams."""
    import os
    import sys

    os.execvpe("/bin/sh", ["/bin/sh", "-c", sys.argv[-1]], dict(os.environ))
''')

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stand-in for podman/docker: run the exec'd command locally with the -e env."""
    import os
    import sys

    args = sys.argv[1:]
    env = dict(os.environ)
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "exec":
            i += 1
        elif arg == "-e" and i + 1 < len(args):
            key, sep, val = args[i + 1].partition("=")
            if sep and key:
                env[key] = val
            i += 2
        elif arg.startswith("-"):
            i += 1
        else:
            break
    # The first positional is the container name; everything after it is the command.
    os.execvpe(args[i + 1], args[i + 1:], env)
''')

FAKE_OPENCODE = textwrap.dedent('''\
    #!/usr/bin/env python3
    """Stand-in for the container's opencode worker (guard tests).

    Records its pid, emits one streaming event, then idles until signalled
    (default) or exits 0 immediately (FAKE_WORKER_MODE=exit).
    """
    import os
    import sys
    import time

    pidfile = os.environ.get("FAKE_WORKER_PIDFILE")
    if pidfile:
        # Publish atomically: a reader that sees the pidfile must also see the
        # full pid. A plain open()/write()/close() leaves the file visible but
        # empty between creation and the buffered flush, and a loaded runner
        # can read "" there and report a live worker as dead.
        tmp = pidfile + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        os.replace(tmp, pidfile)
    events = os.environ.get("FAKE_WORKER_EVENTS")
    if events:
        with open(events, "a", encoding="utf-8") as fh:
            fh.write('{"type": "step_start"}\\n')
    print('{"type": "step_start"}', flush=True)
    if os.environ.get("FAKE_WORKER_MODE") == "exit":
        sys.exit(0)
    while True:
        time.sleep(0.05)
''')


class _BrokenStdout:
    """Stands in for a controller stdout whose reader is gone."""

    def write(self, _text):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


def _wait_until(predicate, timeout=20.0, interval=0.02):
    """Poll ``predicate`` until truthy or the deadline passes. Never a fixed sleep."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _pid_alive(pidfile: Path) -> bool:
    """True when the pid recorded in ``pidfile`` names a live process."""
    try:
        pid = int(pidfile.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_if_alive(pidfile: Path):
    try:
        pid = int(pidfile.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass


def _tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8").splitlines()[-lines:])
    except OSError:
        return "<no stderr captured>"


def _write_fake_bin(tmp_path, monkeypatch):
    """Put fake ssh/podman/opencode executables on PATH for this test."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    for name, source in (("ssh", FAKE_SSH), ("podman", FAKE_PODMAN), ("opencode", FAKE_OPENCODE)):
        script = bin_dir / name
        script.write_text(source, encoding="utf-8")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _lease_and_fleet(tmp_path):
    leases = tmp_path / "leases.json"
    leases.write_text(
        json.dumps({"guard-test": {"host": "my-host", "container_name": "scavenger-env-guard-test"}}),
        encoding="utf-8",
    )
    fleet = tmp_path / "fleet.json"
    fleet.write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "name": "my-host",
                        "ssh_alias": "scavenger-my-host",
                        "container": {"engine": "podman"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return leases, fleet


@pytest.mark.parametrize("shell", _SHELLS)
def test_guard_terminates_worker_when_stdin_hits_eof(tmp_path, monkeypatch, shell):
    """The exec stream's stdin closing (controller death) must kill the worker.

    This is the mechanism the issue prescribes: a wrapper that reads the exec
    stdin and kills the child at end of file. Runs under every installed POSIX
    shell — the container's /bin/sh is dash, which is stricter than the bash
    macOS dev machines may have as /bin/sh (#2411).
    """
    if shell == "dash" and not _DASH:
        pytest.skip("dash not installed")
    _write_fake_bin(tmp_path, monkeypatch)
    pidfile = tmp_path / "worker.pid"
    script = runner.build_worker_guard_script("opencode run --auto")
    env = {**os.environ, "TMPDIR": str(tmp_path), "FAKE_WORKER_PIDFILE": str(pidfile)}
    stdin_r, stdin_w = os.pipe()
    proc = subprocess.Popen(
        [shell, "-c", script],
        stdin=stdin_r,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(stdin_r)
    try:
        assert _wait_until(pidfile.exists), "fake worker never started"
        os.close(stdin_w)  # the controller's stream closes: EOF on stdin
        assert proc.wait(timeout=20) != 0, "guard exited successfully after killing the worker"
        assert _wait_until(lambda: not _pid_alive(pidfile)), "worker survived the stdin EOF"
        log = tmp_path / runner.WORKER_GUARD_LOG_NAME
        assert log.is_file(), "guard did not record the termination reason"
        text = log.read_text(encoding="utf-8")
        assert "terminated" in text
        assert "EOF" in text
    finally:
        proc.kill()
        proc.wait()
        for fd in (stdin_r, stdin_w):
            try:
                os.close(fd)
            except OSError:
                pass
        _kill_if_alive(pidfile)


def test_guard_lets_worker_finish_while_stream_stays_open(tmp_path, monkeypatch):
    """A live controller holds stdin open: a worker that finishes on its own
    must exit with its own status and no termination record (#2411)."""
    _write_fake_bin(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WORKER_MODE", "exit")
    pidfile = tmp_path / "worker.pid"
    script = runner.build_worker_guard_script("opencode run --auto")
    env = {**os.environ, "TMPDIR": str(tmp_path), "FAKE_WORKER_PIDFILE": str(pidfile)}
    stdin_r, stdin_w = os.pipe()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", script],
        stdin=stdin_r,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(stdin_r)
    try:
        assert _wait_until(pidfile.exists), "fake worker never started"
        assert proc.wait(timeout=20) == 0, "guard did not propagate the worker's exit status"
        assert not _pid_alive(pidfile)
        assert not (tmp_path / runner.WORKER_GUARD_LOG_NAME).exists(), "false termination record"
    finally:
        proc.kill()
        proc.wait()
        for fd in (stdin_r, stdin_w):
            try:
                os.close(fd)
            except OSError:
                pass
        _kill_if_alive(pidfile)


def test_worker_exits_when_controller_process_is_killed(tmp_path, monkeypatch):
    """Acceptance: kill the controller and the worker process exits, so no
    branch and no PR can appear after controller death (#2411).

    The controller is a real process running ``run_remote_opencode`` against
    fake ssh/engine/opencode executables; SIGKILL on it closes the stdin pipe
    write end the way a dead controller does.
    """
    _write_fake_bin(tmp_path, monkeypatch)
    leases, fleet = _lease_and_fleet(tmp_path)
    pidfile = tmp_path / "worker.pid"
    events = tmp_path / "events.jsonl"
    session_dir = tmp_path / "session-tree"
    child_env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in ("GH_TOKEN", "GITHUB_TOKEN", "GHFLOW_SESSION_DIR", "GHFLOW_NOTES_DIR", "SCAVENGER_ENV_ID", "TMPDIR")
    }
    child_env.update(
        {
            "GH_TOKEN": "kill-test-token",
            "OPENAI_API_KEY": "kill-test-key",
            "FAKE_WORKER_PIDFILE": str(pidfile),
            "FAKE_WORKER_EVENTS": str(events),
            "GHFLOW_SESSION_DIR": str(session_dir),
        }
    )
    missing = tmp_path / "missing.json"
    child_code = textwrap.dedent(
        f"""
        import sys
        from pathlib import Path

        sys.path.insert(0, {str(REPO_ROOT)!r})
        from contrib.skills.scavenger import scavenger as sc

        sc.ENV_VARS_FILE = {str(tmp_path / "absent-store.json")!r}
        from contrib.skills.scavenger.runners.opencode_scavenger_runner import run_remote_opencode

        code = run_remote_opencode(
            ["run", "--auto", "--format", "json", "overnight burndown"],
            env_id="guard-test",
            leases_file=Path({str(leases)!r}),
            fleet_file=Path({str(fleet)!r}),
            config_path=Path({str(missing)!r}),
        )
        sys.exit(code)
        """
    )
    stderr_log = tmp_path / "controller-stderr.log"
    with open(stderr_log, "w", encoding="utf-8") as errfh:
        child = subprocess.Popen(
            [sys.executable, "-c", child_code],
            env=child_env,
            stdout=subprocess.DEVNULL,
            stderr=errfh,
        )
    try:
        assert _wait_until(pidfile.exists), f"fake worker never started; controller stderr: {_tail(stderr_log)}"
        # A live controller keeps the worker alive: the pipe must not EOF early.
        assert _pid_alive(pidfile), "worker died before the controller was killed"
        child.kill()  # controller death: the kernel closes its stdin pipe write end
        child.wait(timeout=10)
        assert _wait_until(lambda: not _pid_alive(pidfile)), "worker survived controller death"
        log = session_dir / runner.WORKER_GUARD_LOG_NAME
        assert log.is_file(), "guard did not record the termination reason in the session tree"
        text = log.read_text(encoding="utf-8")
        assert "terminated" in text
        assert "EOF" in text
        assert events.is_file(), "the exec chain never delivered an event"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        _kill_if_alive(pidfile)


def test_broken_controller_stdout_closes_stdin_and_terminates_worker(tmp_path, monkeypatch):
    """When the controller's stdout dies, the adapter closes the stdin pipe
    instead of crashing, and the guard terminates the worker (#2411)."""
    _write_fake_bin(tmp_path, monkeypatch)
    leases, fleet = _lease_and_fleet(tmp_path)
    pidfile = tmp_path / "worker.pid"
    session_dir = tmp_path / "session-tree"
    monkeypatch.setenv("GH_TOKEN", "broken-pipe-token")
    monkeypatch.setenv("OPENAI_API_KEY", "broken-pipe-key")
    monkeypatch.setenv("GHFLOW_SESSION_DIR", str(session_dir))
    monkeypatch.setattr(sys, "stdout", _BrokenStdout())

    code = runner.run_remote_opencode(
        ["run", "--auto", "hello"],
        env_id="guard-test",
        leases_file=leases,
        fleet_file=fleet,
        config_path=tmp_path / "missing.json",
    )

    assert code == 130, "adapter did not report the interrupted exit status"
    assert _wait_until(lambda: not _pid_alive(pidfile)), "worker survived the broken controller stdout"
    log = session_dir / runner.WORKER_GUARD_LOG_NAME
    assert log.is_file(), "guard did not record the termination reason"
    assert "terminated" in log.read_text(encoding="utf-8")
    _kill_if_alive(pidfile)


def test_run_remote_opencode_holds_a_live_stdin_pipe(tmp_path):
    """The adapter must hand ssh a stdin it holds open: EOF on the stream then
    means the adapter (and its controller) is gone (#2411)."""
    leases, fleet = _lease_and_fleet(tmp_path)
    captured = {}
    fake_proc = MagicMock()
    fake_proc.stdout = []
    fake_proc.returncode = 0
    fake_proc.wait.return_value = 0

    def popen_spy(cmd, **kwargs):
        captured["stdin"] = kwargs.get("stdin")
        return fake_proc

    with patch("subprocess.Popen", side_effect=popen_spy):
        code = runner.run_remote_opencode(
            ["run", "hi"],
            env_id="guard-test",
            leases_file=leases,
            fleet_file=fleet,
            config_path=tmp_path / "missing.json",
        )

    assert code == 0
    stdin_fd = captured["stdin"]
    assert isinstance(stdin_fd, int), "ssh did not receive a pipe descriptor for stdin"
    assert stdin_fd != subprocess.DEVNULL, "ssh stdin regressed to DEVNULL: EOF would fire at once"


def test_build_exec_command_runs_worker_under_the_guard():
    """The container command wraps the worker in the stdin-EOF guard, keeping
    the environment forwarding intact (#2411)."""
    args = ["run", "hello world", "--auto"]
    cmd = runner.build_exec_command("podman", "scavenger-env-test", args, {"KEY1": "val1"})

    assert cmd[:3] == ["podman", "exec", "-i"]
    assert "KEY1=val1" in cmd
    assert "scavenger-env-test" in cmd
    assert cmd[-3:-1] == ["sh", "-c"]
    script = cmd[-1]
    assert "opencode run 'hello world' --auto" in script
    # The guard's load-bearing pieces: worker backgrounded, stdin watched,
    # child killed at EOF, reason recorded.
    assert "child=$!" in script
    assert "read -r" in script
    assert 'kill "$child"' in script
    assert runner.WORKER_GUARD_LOG_NAME in script
    # POSIX-only reading: `read -u` is a bash extension the container's dash
    # rejects, and an errored watcher would kill the worker instantly (#2411).
    assert "read -u" not in script
    assert "<&3" in script, "watcher stdin must come from the dup'd stream fd, not /dev/null"
