"""Guards for the /ping canary and the external freeze watchdog (#2216).

`/ping` exists to measure event-loop availability, not readiness. It must stay
free of work — a config read or /proc scan makes its latency uninterpretable.
The watchdog must distinguish answered/refused/timed-out, and must capture
evidence before alerting.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG = REPO_ROOT / "scripts" / "watchdog.py"


def _load_watchdog():
    spec = importlib.util.spec_from_file_location("watchdog", WATCHDOG)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_ping_route_is_unauthenticated_and_cheap():
    """The canary must not sit behind auth: an auth lookup is work, and its
    latency would no longer isolate the event loop."""
    source = (REPO_ROOT / "src" / "decafclaw" / "http_server.py").read_text(encoding="utf-8")
    assert 'APIRoute("/ping", ping' in source
    ping_idx = source.index("async def ping(")
    body = source[ping_idx : source.index("async def metrics_endpoint", ping_idx)]
    # No work in the handler body.
    for forbidden in ("get_health_data", "collect_static", "open(", "get_sampler"):
        assert forbidden not in body, f"ping() must stay free of work, found {forbidden}"


def test_watchdog_probe_reports_refused_as_hang():
    """Connection refused means the process is gone — a freeze-path outcome."""
    wd = _load_watchdog()
    outcome, detail, _elapsed = wd.probe("http://127.0.0.1:1/ping", timeout=2.0)
    assert outcome == wd.HANG
    assert "refused" in detail or "unreachable" in detail


def test_watchdog_probe_reports_timeout_as_hang():
    wd = _load_watchdog()
    # Non-routable address: times out rather than refusing.
    outcome, detail, _elapsed = wd.probe("http://10.255.255.1:18880/ping", timeout=0.5)
    assert outcome == wd.HANG
    assert "timeout" in detail or "unreachable" in detail


@pytest.fixture
def status_error(monkeypatch):
    """Make urlopen raise HTTPError with a given status.

    Stub, not a real socket: an earlier version started a live HTTPServer in a
    thread, which passed locally in 3.6s but correlated with two CI runs whose
    Test step never completed. probe() is a pure classification over urlopen's
    outcomes, so stubbing the boundary tests the logic directly and cannot hang
    a runner, leak a bound port, or interfere with xdist workers.
    """

    def _raise(status: int):
        wd = _load_watchdog()

        def fake_urlopen(url, timeout=None):
            raise wd.urllib.error.HTTPError(url, status, "err", {}, None)

        monkeypatch.setattr(wd.urllib.request, "urlopen", fake_urlopen)
        return wd

    return _raise


def test_404_is_misconfigured_not_a_hang(status_error):
    """#2234: a 404 is a fast reply, so it says nothing about loop availability.

    Treating it as a miss inverted the canary's own signal and wrote four false
    freeze captures on first deploy.
    """
    wd = status_error(404)
    outcome, detail, _elapsed = wd.probe("http://x/ping", timeout=2.0)
    assert outcome == wd.MISCONFIGURED
    assert "404" in detail


def test_500_is_also_misconfigured_not_a_hang(status_error):
    """A raised handler is a fast reply too; it does not indicate a blocked loop."""
    wd = status_error(500)
    outcome, detail, _elapsed = wd.probe("http://x/ping", timeout=2.0)
    assert outcome == wd.MISCONFIGURED
    assert "500" in detail


def test_misconfigured_canary_never_captures_evidence():
    """Only the HANG path may call capture_evidence — guard the source ordering
    so a future refactor cannot route a 404 back into the freeze path."""
    source = WATCHDOG.read_text(encoding="utf-8")
    mis_idx = source.index("if outcome == MISCONFIGURED:")
    hang_idx = source.index("# outcome == HANG: the only path that captures evidence.")
    capture_idx = source.index("evidence = capture_evidence(")
    assert mis_idx < hang_idx < capture_idx, "capture must sit inside the HANG branch only"


def test_watchdog_once_mode_exits_nonzero_when_down():
    result = subprocess.run(
        [sys.executable, str(WATCHDOG), "--once", "--url", "http://127.0.0.1:1/ping"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert '"ok": false' in result.stdout.replace("False", "false")


def test_watchdog_captures_before_alerting():
    """Evidence must be written before any notification is attempted: a wedged
    daemon can be SIGKILLed while a notification is still in flight."""
    source = WATCHDOG.read_text(encoding="utf-8")
    capture_idx = source.index("evidence = capture_evidence(")
    # rindex: the call site in main() is the last occurrence. index() would
    # match `def notify(` or the paren inside the definition line.
    notify_idx = source.rindex("notify(")
    assert capture_idx < notify_idx, "capture_evidence must run before notify"


def test_find_pid_resolves_python_child_not_uv_wrapper(monkeypatch):
    """`uv run` makes systemd's MainPID the uv wrapper, not Python.

    Verified on the live host: `py-spy dump --pid <MainPID>` fails with
    "Failed to find python version from target process", while the child
    interpreter dumps fine. Capturing the wrapper would mean a freeze with no
    stack, so find_main_pid must walk to the interpreter.
    """
    wd = _load_watchdog()

    def fake_run(cmd, **kwargs):
        class R:
            stdout = "100\n"

        return R()

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    # 100 = uv wrapper (not python), 200 = its python child.
    monkeypatch.setattr(wd, "_is_python", lambda pid: pid == 200)
    monkeypatch.setattr(wd, "_children", lambda pid: [200] if pid == 100 else [])

    assert wd.find_main_pid("decafclaw.service") == 200


def test_find_pid_falls_back_to_mainpid_when_no_python_found(monkeypatch):
    """No interpreter found: return MainPID and let py-spy report the failure,
    rather than silently returning None and capturing nothing."""
    wd = _load_watchdog()

    def fake_run(cmd, **kwargs):
        class R:
            stdout = "100\n"

        return R()

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    monkeypatch.setattr(wd, "_is_python", lambda pid: False)
    monkeypatch.setattr(wd, "_children", lambda pid: [])

    assert wd.find_main_pid("decafclaw.service") == 100


def test_unit_uptime_parses_monotonic_timestamp(monkeypatch):
    """Uptime comes from ActiveEnterTimestampMonotonic, not the wall clock, so
    an NTP step or suspend cannot make a fresh restart look long-lived."""
    wd = _load_watchdog()
    now = wd.time.clock_gettime(wd.time.CLOCK_MONOTONIC)
    entered_us = int((now - 5.0) * 1_000_000)  # entered active 5s ago

    def fake_run(cmd, **kwargs):
        class R:
            stdout = f"{entered_us}\n"

        return R()

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    assert wd.unit_uptime("decafclaw.service") == pytest.approx(5.0, abs=0.01)


def test_unit_uptime_returns_none_when_never_active(monkeypatch):
    """0 means never entered active; report unknown rather than a bogus uptime
    that would either suppress a real freeze or fire on a stopped unit."""
    wd = _load_watchdog()

    def fake_run(cmd, **kwargs):
        class R:
            stdout = "0\n"

        return R()

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    assert wd.unit_uptime("decafclaw.service") is None


def test_restart_grace_suppresses_capture_and_real_freeze_still_captures():
    """A restart produces refused/timeout for seconds, which by probe outcome
    alone is indistinguishable from a freeze — every /update wrote a capture
    and fired an alert. The suppression decision must be pure so it can be
    tested without driving the poll loop.
    """
    wd = _load_watchdog()

    # Fresh restart (3s after entering active): suppress.
    assert wd.suppress_as_restart(3.0, grace=20.0) is True
    # Long-lived (10min): a non-answering process is genuinely wedged.
    assert wd.suppress_as_restart(600.0, grace=20.0) is False
    # Just past the boundary.
    assert wd.suppress_as_restart(20.0, grace=20.0) is False
    # Unknown uptime must NOT suppress: better to capture a possible freeze
    # than to silently drop it because systemd could not be queried.
    assert wd.suppress_as_restart(None, grace=20.0) is False
    # Grace disabled by configuration.
    assert wd.suppress_as_restart(1.0, grace=0.0) is False


@pytest.fixture
def blocked_python():
    """A live Python process genuinely BLOCKED in a syscall — a real wedge.

    Not an idle sleeper. An idle process dumps as `(idle)` with a bare
    `<module>` frame, which is what a healthy daemon looks like too; a fixture
    like that passes a "there are frames" assertion while proving nothing.
    This blocks in subprocess.run, the same shape as #2216.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import subprocess; subprocess.run(['sleep', '300'])"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(0.8)  # let it reach the blocking call
        yield proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_capture_evidence_names_the_blocking_frame(blocked_python, tmp_path, monkeypatch):
    """The deliverable is the evidence file, and it must name the blocking call.

    Ten live captures were restart artifacts with no stack at all. An earlier
    version of this test used an idle sleeper and asserted merely that frames
    existed — which an idle process satisfies, proving nothing. What matters is
    that a genuinely blocked process shows the frame that is blocking it, the
    way #2216 needed.
    """
    wd = _load_watchdog()
    monkeypatch.setattr(wd, "EVIDENCE_DIR", str(tmp_path))

    path = wd.capture_evidence("test.service", wd.time.time(), "forced", pid_override=blocked_python)
    assert path, "capture produced no file"
    body = Path(path).read_text(encoding="utf-8")

    assert "NOT INSTALLED" not in body, "py-spy was not found — the PATH bug is back"
    assert "Thread " in body, "no thread header in the capture"
    # The blocking frame, by name. This is what a 3am reader needs.
    assert "Popen" in body or "wait" in body, f"capture does not name the blocking frame:\n{body}"
    assert "MainPID: " in body


def test_forced_capture_cli_exits_zero_when_stack_captured(blocked_python):
    """--capture-pid is the on-demand prover; its exit code must be meaningful."""
    result = subprocess.run(
        [sys.executable, str(WATCHDOG), "--capture-pid", str(blocked_python)],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(REPO_ROOT),
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["contains_stack"] is True, f"CLI capture lacked a stack: {payload}"
    assert result.returncode == 0
