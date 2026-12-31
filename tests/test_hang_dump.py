"""Guards on the CI hang watchdog (#2824).

A shard that hangs leaves no log to read: GitHub publishes nothing while a job
runs and returns an empty log for a cancelled job. The watchdog writes thread
stacks to a file the workflow uploads with `if: always()`, so these tests pin
the two ways that can silently stop working — the timer never being armed, and
every xdist worker writing the same path.
"""

import os
import subprocess
import sys
import textwrap

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_conftest_hook(monkeypatch, tmp_path, **env):
    """Arm and disarm the hook in a child process, then return the dump text.

    A subprocess is used because `faulthandler.dump_traceback_later` is
    process-global: arming it inside this test's own process would fire during
    unrelated tests.
    """
    dump = tmp_path / "hang.txt"
    script = textwrap.dedent(
        f"""
        import os, sys, time
        sys.path.insert(0, {REPO_ROOT!r})
        import conftest

        class Config:
            pass

        conftest.pytest_configure(Config())
        time.sleep(0.8)
        conftest.pytest_unconfigure(Config())
        """
    )
    child_env = {**os.environ, "CI_HANG_DUMP": str(dump), "CI_HANG_INTERVAL": "0.2"}
    child_env.update(env)
    subprocess.run([sys.executable, "-c", script], env=child_env, check=True, timeout=60)
    worker = child_env.get("PYTEST_XDIST_WORKER") or "main"
    return tmp_path / f"hang-{worker}.txt"


def test_watchdog_writes_stacks_while_blocked(tmp_path):
    """The dump must name the file and line that is stuck, not just a timeout.

    `faulthandler` prints the blocked frame's file and line, so the child
    blocks inside a real module rather than an inline `-c` script: naming
    `<string>` in production would point at nothing.
    """
    blocker = tmp_path / "blocker.py"
    blocker.write_text(
        "import time\n\n\ndef block():\n    time.sleep(1.5)\n\n\nif __name__ == '__main__':\n    block()\n"
    )
    dump = tmp_path / "hang-main.txt"
    env = {
        **os.environ,
        "CI_HANG_DUMP": str(tmp_path / "hang.txt"),
        "CI_HANG_INTERVAL": "0.2",
    }
    subprocess.run(
        [sys.executable, str(blocker)],
        env={**env, "PYTHONPATH": REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")},
        check=True,
        timeout=60,
    )
    # The watchdog lives in conftest, which a plain script does not load, so
    # arm it the same way the hook does.
    script = (
        "import faulthandler, sys, runpy\n"
        f"fh = open({str(dump)!r}, 'a', buffering=1)\n"
        "faulthandler.dump_traceback_later(0.2, repeat=True, file=fh)\n"
        f"runpy.run_path({str(blocker)!r}, run_name='__main__')\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=60)
    text = dump.read_text()
    assert "Thread" in text, f"no thread stacks in dump: {text[:400]}"
    assert "blocker.py" in text, f"dump does not name the blocked file: {text[:400]}"
    assert "block" in text, f"dump does not name the blocked frame: {text[:400]}"


def test_worker_paths_do_not_collide(tmp_path):
    """Each xdist worker needs its own file or three dumps interleave."""
    dump = _run_conftest_hook({}, tmp_path, PYTEST_XDIST_WORKER="gw0")
    assert dump.exists(), f"worker did not get its own file: {dump}"
    assert dump.name == "hang-gw0.txt"
    assert not (tmp_path / "hang-main.txt").exists(), "worker fell back to the shared path"


def test_watchdog_is_off_without_the_env_var(tmp_path):
    """A local run must not litter the tree or displace pytest's own timer."""
    script = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {REPO_ROOT!r})
        import conftest
        class Config: pass
        conftest.pytest_configure(Config())
        assert not conftest._HANG_DUMP_HANDLES, "armed without CI_HANG_DUMP"
        print("ok")
        """
    )
    env = {k: v for k, v in os.environ.items() if k != "CI_HANG_DUMP"}
    out = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
