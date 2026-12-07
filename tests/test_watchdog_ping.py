"""Guards for the /ping canary and the external freeze watchdog (#2216).

`/ping` exists to measure event-loop availability, not readiness. It must stay
free of work — a config read or /proc scan makes its latency uninterpretable.
The watchdog must distinguish answered/refused/timed-out, and must capture
evidence before alerting.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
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
    """Only the CAPTURE verdict may call capture_evidence — guard the source
    ordering so a refactor cannot route a 404 back into the freeze path."""
    source = WATCHDOG.read_text(encoding="utf-8")
    mis_idx = source.index("if outcome == MISCONFIGURED:")
    capture_idx = source.index("evidence = capture_evidence(")
    assert mis_idx < capture_idx, "capture must not sit in the misconfigured branch"
    # The judge's CAPTURE verdict is the only writer of evidence in the loop.
    assert "verdict == CAPTURE" in source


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


# -- claim-driven expectations -------------------------------------------------
#
# Replaces the old --startup-grace tests. The grace timer guessed a duration
# the daemon knows exactly; these assert the watchdog's reading of a *stated*
# claim. judge() is pure, so every branch is exercised without the poll loop.


def _judge(wd, claim, *, probe_outcome=None, now=1000.0, **kw):
    args = dict(
        startup_deadline=30.0,
        stop_deadline=15.0,
        exit_deadline=5.0,
        stale_after=60.0,
    )
    args.update(kw)
    return wd.judge(claim, now=now, probe_outcome=probe_outcome or wd.HANG, **args)


def test_missing_claim_fails_safe_to_capture():
    """No file, unreadable, or unparseable: capture rather than assume health.
    A missed capture is worse than an extra alert."""
    wd = _load_watchdog()
    assert _judge(wd, None)[0] == wd.CAPTURE


def test_unknown_state_captures():
    wd = _load_watchdog()
    assert _judge(wd, {"state": "baffling", "t": 1000.0})[0] == wd.CAPTURE


def test_starting_tolerates_refusal_then_squawks_past_deadline():
    """A starting daemon is *expected* to refuse connections — that is the
    distinction the grace timer approximated. Past the deadline it is a hang."""
    wd = _load_watchdog()
    fresh = {"state": "starting", "t": 995.0}  # 5s in
    assert _judge(wd, fresh)[0] == wd.QUIET

    late = {"state": "starting", "t": 1000.0 - 45.0}  # 45s in, deadline 30s
    verdict, reason = _judge(wd, late)
    assert verdict == wd.SQUAWK
    assert "startup exceeded" in reason


def test_ready_with_responsive_probe_is_quiet():
    wd = _load_watchdog()
    claim = {"state": "ready", "t": 995.0}
    assert _judge(wd, claim, probe_outcome=wd.OK)[0] == wd.QUIET


def test_ready_with_silent_probe_captures():
    """The real freeze: the daemon says ready and does not answer."""
    wd = _load_watchdog()
    claim = {"state": "ready", "t": 995.0}
    verdict, reason = _judge(wd, claim, probe_outcome=wd.HANG)
    assert verdict == wd.CAPTURE
    assert "ready but probe" in reason


def test_ready_but_stale_claims_squawk():
    """Answering, but the daemon stopped announcing — itself a finding."""
    wd = _load_watchdog()
    claim = {"state": "ready", "t": 1000.0 - 120.0}
    verdict, reason = _judge(wd, claim, probe_outcome=wd.OK)
    assert verdict == wd.SQUAWK
    assert "stale" in reason


def test_stopping_squawks_when_drain_exceeds_deadline():
    """The stuck-handler case: a stop that never completes blocks an upgrade."""
    wd = _load_watchdog()
    ok_claim = {"state": "stopping", "t": 995.0}
    assert _judge(wd, ok_claim)[0] == wd.QUIET

    hung = {"state": "stopping", "t": 1000.0 - 40.0}
    verdict, reason = _judge(wd, hung)
    assert verdict == wd.SQUAWK
    assert "drain exceeded" in reason


def test_exiting_reports_stop_s_and_squawks_if_process_will_not_die():
    """A process that drained but never died is a distinct fault from a drain
    that never finished — this is what the extra claim buys."""
    wd = _load_watchdog()
    claim = {"state": "exiting", "t": 997.0, "stop_s": 1.5}
    verdict, reason = _judge(wd, claim)
    assert verdict == wd.QUIET
    assert "stop_s=1.5" in reason

    stuck = {"state": "exiting", "t": 1000.0 - 20.0, "stop_s": 0.9}
    verdict, reason = _judge(wd, stuck)
    assert verdict == wd.SQUAWK
    assert "will not die" in reason


def test_exited_is_terminal_and_quiet():
    wd = _load_watchdog()
    assert _judge(wd, {"state": "exited", "t": 999.0})[0] == wd.QUIET


@pytest.fixture
def state_log(tmp_path):
    """Write claims to a scratch state file and read them back."""
    path = tmp_path / "state.jsonl"
    return path


def test_read_claim_returns_latest_valid(state_log):
    wd = _load_watchdog()
    state_log.write_text(
        '{"state":"starting","t":1}\n{"state":"ready","t":2}\n',
        encoding="utf-8",
    )
    assert wd.read_claim(str(state_log))["state"] == "ready"


def test_read_claim_skips_torn_final_line(state_log):
    """An interrupted append leaves a partial line. It must not read as
    corruption or as absence — the prior claim is still the last word."""
    wd = _load_watchdog()
    state_log.write_text(
        '{"state":"ready","t":2}\n{"state":"stop',
        encoding="utf-8",
    )
    claim = wd.read_claim(str(state_log))
    assert claim is not None and claim["state"] == "ready"


def test_read_claim_missing_file_is_none(tmp_path):
    wd = _load_watchdog()
    assert wd.read_claim(str(tmp_path / "absent.jsonl")) is None


def test_grace_mechanism_is_gone():
    """No code path may infer a restart from timing.

    Asserted at the API level, not by grepping for the flag name: the script
    legitimately *mentions* `--startup-grace` in a comment explaining what it
    replaced, and a source-substring guard flags that comment. Checking the
    symbols is the durable form.
    """
    wd = _load_watchdog()
    assert not hasattr(wd, "suppress_as_restart")
    assert not hasattr(wd, "DEFAULT_STARTUP_GRACE")
    # The poll loop parses deadlines, never a grace window.
    args = wd.build_parser().parse_args([])
    assert not hasattr(args, "startup_grace")
    assert args.startup_deadline == wd.DEFAULT_STARTUP_DEADLINE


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


@pytest.fixture
def fake_pyspy(tmp_path, monkeypatch):
    """Put a fake `py-spy` on PATH that emits a known blocking stack.

    The capture logic must be verifiable anywhere, including CI where py-spy is
    not installed — otherwise these tests only prove "py-spy is present on this
    particular host", which is not what they are for. The fixture pins what the
    code does with a py-spy: which PID it is handed, and how the output is
    embedded. Real py-spy integration is proven separately by
    test_capture_evidence_names_the_blocking_frame.
    """
    binder = tmp_path / "bin"
    binder.mkdir()
    see_pid = tmp_path / "pid-seen.txt"
    script = binder / "py-spy"
    script.write_text(
        "#!/bin/sh\n"
        f'echo "$3" > {see_pid}\n'  # argv: dump --pid <pid>
        'echo "Process $3: /usr/bin/python"\n'
        'echo "Thread $3 (idle): \\"MainThread\\""\n'
        'echo "    Popen._try_wait (subprocess.py:2024)"\n'
        'echo "    Popen.wait (subprocess.py:1280)"\n'
        'echo "    run (subprocess.py:556)"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binder}:{os.environ.get('PATH', '')}")
    return see_pid


@pytest.mark.skipif(
    shutil.which("py-spy") is None,
    reason="py-spy not installed on this host; integration proof needs it",
)
def test_capture_evidence_names_the_blocking_frame(blocked_python, tmp_path, monkeypatch):
    """Integration proof: a real py-spy dump of a real blocked process.

    This is the end-to-end evidence that the artifact is useful — it yields the
    frame *doing* the blocking, not merely some frames. Skipped where py-spy is
    absent (CI); the logic is covered without it by the fake_pyspy tests below.
    """
    wd = _load_watchdog()
    monkeypatch.setattr(wd, "EVIDENCE_DIR", str(tmp_path))

    path = wd.capture_evidence("test.service", wd.time.time(), "forced", pid_override=blocked_python)
    assert path, "capture produced no file"
    body = Path(path).read_text(encoding="utf-8")

    assert "NOT INSTALLED" not in body, "py-spy was not found — the PATH bug is back"
    assert "Thread " in body, "no thread header in the capture"
    assert "Popen" in body or "wait" in body, f"capture does not name the blocking frame:\n{body}"
    assert "MainPID: " in body


def test_capture_embeds_pyspy_output_and_passes_the_pid(tmp_path, monkeypatch, fake_pyspy):
    """Host-independent: exercises the real code path with a stubbed py-spy.

    Asserts the two things the capture must get right — it hands py-spy the PID
    it was given, and it embeds the dump verbatim in the evidence file.
    """
    wd = _load_watchdog()
    monkeypatch.setattr(wd, "EVIDENCE_DIR", str(tmp_path))

    pid = 4242
    path = wd.capture_evidence("test.service", wd.time.time(), "forced", pid_override=pid)
    body = Path(path).read_text(encoding="utf-8")

    assert fake_pyspy.read_text().strip() == str(pid), "wrong PID handed to py-spy"
    assert "NOT INSTALLED" not in body
    assert "Popen._try_wait" in body, "py-spy output was not embedded"
    assert f"MainPID: {pid}" in body


def test_capture_reports_missing_pyspy_explicitly(tmp_path, monkeypatch):
    """Absent py-spy must say so in the artifact, not silently omit the stack —
    that exact silence is what made ten live captures worthless."""
    wd = _load_watchdog()
    monkeypatch.setattr(wd, "EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))

    path = wd.capture_evidence("test.service", wd.time.time(), "forced", pid_override=1)
    body = Path(path).read_text(encoding="utf-8")
    assert "NOT INSTALLED" in body


def test_forced_capture_cli_reports_stack_presence(tmp_path, monkeypatch, fake_pyspy):
    """--capture-pid is the on-demand prover; its exit code must be meaningful."""
    scratch = tmp_path / "evidence"
    result = subprocess.run(
        [sys.executable, str(WATCHDOG), "--capture-pid", "4242"],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(REPO_ROOT),
        env={
            **os.environ,
            "PATH": os.environ["PATH"],
            # The subprocess cannot see monkeypatch; without this the test
            # writes into the operator's real evidence directory.
            "DECAFCLAW_WATCHDOG_EVIDENCE_DIR": str(scratch),
        },
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["contains_stack"] is True, f"CLI capture lacked a stack: {payload}"
    assert result.returncode == 0
    # It wrote to scratch, not production.
    assert Path(payload["evidence"]).parent == scratch


def test_cli_capture_honours_evidence_dir_override(tmp_path):
    """Guard against tests writing production state.

    Two instances drove this: an ad-hoc --capture-pid run, then the CLI test
    above, both writing into ~/.local/state/decafclaw/watchdog. Assert the
    override is respected so the mistake cannot return silently.
    """
    scratch = tmp_path / "evidence"
    result = subprocess.run(
        [sys.executable, str(WATCHDOG), "--capture-pid", "4242"],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=str(REPO_ROOT),
        env={
            **os.environ,
            "PATH": "/nonexistent",  # no py-spy; the file is still written
            "DECAFCLAW_WATCHDOG_EVIDENCE_DIR": str(scratch),
        },
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert Path(payload["evidence"]).parent == scratch, "override ignored — writing production state"


# --- ntfy alert delivery (#watchdog-ntfy) ---------------------------------


def _load_notify_failure():
    spec = importlib.util.spec_from_file_location(
        "notify_failure", REPO_ROOT / "scripts" / "notify_failure.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


CHANNEL = {
    "enabled": True,
    "server_url": "https://ntfy.example.com",
    "topic": "test-topic",
    "access_token": "tk_test",
}


def test_publish_posts_json_to_server_root(monkeypatch):
    """ntfy's JSON API wants the server root, not {server}/{topic} — posting
    JSON to the topic path renders the body as a literal string blob with no
    title or priority. This gotcha bit the systemd notifier once already."""
    nf = _load_notify_failure()
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["data"] = json.loads(request.data.decode("utf-8"))
        seen["auth"] = request.headers.get("Authorization")
        seen["content_type"] = request.headers.get("Content-type")

        import io

        return io.BytesIO(b"{}")

    monkeypatch.setattr(nf.urllib.request, "urlopen", fake_urlopen)
    assert nf.publish(CHANNEL, "t", "m", priority=4, tags=["x"]) is True
    assert seen["url"] == "https://ntfy.example.com/", (
        f"must publish to server root, got {seen['url']}"
    )
    assert seen["data"]["topic"] == "test-topic"
    assert seen["data"]["title"] == "t"
    assert seen["data"]["message"] == "m"
    assert seen["data"]["priority"] == 4
    assert seen["data"]["tags"] == ["x"]
    assert seen["auth"] == "Bearer tk_test"


def test_publish_fails_open_on_http_error(monkeypatch, capsys):
    """A rejected publish never raises; the caller's evidence already exists."""
    nf = _load_notify_failure()

    def fake_urlopen(request, timeout=None):
        raise nf.urllib.error.HTTPError("u", 403, "forbidden", {}, None)

    monkeypatch.setattr(nf.urllib.request, "urlopen", fake_urlopen)
    assert nf.publish(CHANNEL, "t", "m") is False


def test_publish_fails_open_when_unreachable(monkeypatch):
    nf = _load_notify_failure()

    def fake_urlopen(request, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr(nf.urllib.request, "urlopen", fake_urlopen)
    assert nf.publish(CHANNEL, "t", "m") is False


def test_publish_raises_on_malformed_channel():
    """A missing key is a wiring bug, not a delivery failure — silence would
    leave the operator believing an alert went out when it never could."""
    nf = _load_notify_failure()
    with pytest.raises(KeyError):
        nf.publish({"server_url": "https://x", "topic": "t"}, "t", "m")


def test_watchdog_notify_publishes_ntfy_and_keeps_journal(monkeypatch, capsys):
    """The full alert path: journal line (evidence path rides in it), then an
    ntfy publish through the shared channel config, then notify-send."""
    wd = _load_watchdog()
    nf = _load_notify_failure()
    seen = {}

    def fake_load(config_path):
        seen["config_path"] = config_path
        return dict(CHANNEL)

    def fake_publish(channel, title, message, **kwargs):
        seen["title"] = title
        seen["message"] = message
        seen["tags"] = kwargs.get("tags")
        return True

    monkeypatch.setattr(nf, "_load_ntfy_config", fake_load)
    monkeypatch.setattr(nf, "publish", fake_publish)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(wd, "notify_failure", nf)

    wd.notify("DecafClaw not responding", "3 misses. Evidence: /tmp/e.txt")

    assert seen["config_path"] == nf.DEFAULT_CONFIG
    assert seen["title"] == "DecafClaw not responding"
    assert "Evidence: /tmp/e.txt" in seen["message"]
    assert seen["tags"] == ["rotating_light"]
    err = capsys.readouterr().err
    assert "ALERT: DecafClaw not responding" in err, "journal line must survive"


def test_watchdog_notify_fails_open_without_ntfy_config(monkeypatch, capsys, tmp_path):
    """No ntfy config (or unreachable server) must degrade to journal-only —
    one failure must never become two."""
    wd = _load_watchdog()
    nf = _load_notify_failure()

    def boom(config_path):
        raise SystemExit("ntfy channel is not enabled; nothing to publish to")

    monkeypatch.setattr(nf, "_load_ntfy_config", boom)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(wd, "notify_failure", nf)

    wd.notify("DecafClaw not responding", "3 misses")
    err = capsys.readouterr().err
    assert "ALERT: DecafClaw not responding" in err, "journal-only alert must still fire"
    assert "ntfy alert skipped" in err
