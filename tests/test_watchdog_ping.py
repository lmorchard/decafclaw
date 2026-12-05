"""Guards for the /ping canary and the external freeze watchdog (#2216).

`/ping` exists to measure event-loop availability, not readiness. It must stay
free of work — a config read or /proc scan makes its latency uninterpretable.
The watchdog must distinguish answered/refused/timed-out, and must capture
evidence before alerting.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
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


def test_watchdog_probe_reports_refused_distinctly():
    """Connection refused means the process is gone; a timeout means it is
    wedged. Collapsing them would send the operator to the wrong page."""
    wd = _load_watchdog()
    ok, detail, _elapsed = wd.probe("http://127.0.0.1:1/ping", timeout=2.0)
    assert ok is False
    assert "refused" in detail or "unreachable" in detail


def test_watchdog_probe_reports_timeout_distinctly():
    wd = _load_watchdog()
    # Non-routable address: times out rather than refusing.
    ok, detail, _elapsed = wd.probe("http://10.255.255.1:18880/ping", timeout=0.5)
    assert ok is False
    assert "timeout" in detail or "unreachable" in detail


def test_watchdog_once_mode_exits_nonzero_when_down(capsys):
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
