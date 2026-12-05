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
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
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
def status_server():
    """Factory: start a server answering `status` on any path, return its URL."""
    servers: list[HTTPServer] = []

    def _serve(status: int) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":false}')

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/ping"

    yield _serve
    for server in servers:
        server.shutdown()


def test_404_is_misconfigured_not_a_hang(status_server):
    """#2234: a 404 is a fast reply, so it says nothing about loop availability.

    Treating it as a miss inverted the canary's own signal and wrote four false
    freeze captures on first deploy.
    """
    wd = _load_watchdog()
    outcome, detail, elapsed = wd.probe(status_server(404), timeout=2.0)
    assert outcome == wd.MISCONFIGURED
    assert "404" in detail
    # The reply was immediate — the loop was demonstrably alive.
    assert elapsed < 1.0


def test_500_is_also_misconfigured_not_a_hang(status_server):
    """A raised handler is a fast reply too; it does not indicate a blocked loop."""
    wd = _load_watchdog()
    outcome, detail, _elapsed = wd.probe(status_server(500), timeout=2.0)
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
