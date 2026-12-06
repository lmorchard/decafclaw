#!/usr/bin/env python3
"""Watchdog for a wedged DecafClaw daemon.

Polls the unauthenticated `/ping` canary and, after consecutive misses, records
evidence *before* alerting. `/ping` does no work, so a slow reply means the
event loop is blocked rather than busy — which is what #2216 looked like for
hours before we could name it.

Why a separate process: the thing being watched cannot witness its own freeze.
A watchdog running inside the daemon would stall alongside it. This script
imports nothing from decafclaw and only needs the stdlib.

Ordering matters. Evidence is written before any notification is attempted: a
wedged daemon may be SIGKILLed by TimeoutStopSec while a notification is still
in flight, and that is when the captured state matters most.

Run via: decafclaw-watchdog.service (see deploy/), or manually:
    python scripts/watchdog.py --once-for-test

Exit codes: 0 healthy, 1 freeze detected (after capturing), 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_URL = "http://127.0.0.1:18880/ping"
DEFAULT_INTERVAL = 2.0
DEFAULT_MISSES = 3
DEFAULT_TIMEOUT = 2.0
# Deadlines for claims decafclaw announces about itself. The daemon states
# which transition it is in; the watchdog holds the expectation for it. These
# replace the earlier --startup-grace timer, which guessed a duration the
# daemon knows exactly. See docs/specs/state-jsonl.md.
#
# Generous on purpose: a deadline catches a *hung* transition, not an SLO.
# A missed hang is worse than a loose bound. Both observed populations are
# recorded by the daemon (startup_s, stop_s), so these tighten with data.
DEFAULT_STARTUP_DEADLINE = 30.0
DEFAULT_STOP_DEADLINE = 15.0
DEFAULT_EXIT_DEADLINE = 5.0
DEFAULT_STALE_AFTER = 60.0
# Overridable so tests — and anyone re-running a capture deliberately — do not
# write into the operator's real evidence directory. The CLI test spawns this
# script as a subprocess, where monkeypatch cannot reach it; without an env
# override the suite writes production state (observed: three junk captures
# from a single test run, on top of two from an earlier ad-hoc run).
EVIDENCE_DIR = os.environ.get(
    "DECAFCLAW_WATCHDOG_EVIDENCE_DIR",
    os.path.expanduser("~/.local/state/decafclaw/watchdog"),
)
# The channel decafclaw announces on. Same override the producer honours.
STATE_FILE = os.environ.get(
    "DECAFCLAW_STATE_FILE",
    os.path.expanduser("~/.local/state/decafclaw/state.jsonl"),
)


#: Claims that describe what the daemon is *doing*. `alive` is deliberately not
#: one: it is a liveness signal that keeps arriving, and treating it as the
#: current state made `judge` see an unknown state and capture on every healthy
#: daemon. Found by replaying the live file rather than by the unit tests, which
#: had not yet mixed the two claim kinds in one file.
LIFECYCLE_STATES = frozenset({"starting", "ready", "stopping", "exiting", "exited"})


def read_claim(path: str | None = None) -> dict | None:
    """The most recent lifecycle claim, or None.

    Reads backwards because the interesting line is the last one, and the file
    can be up to the 1 MB cap. A torn final line is *expected* — an append can
    be interrupted — so it is skipped rather than treated as corruption; a
    claim older than a torn line is still the daemon's last word.

    Heartbeats are skipped: they say the daemon is alive, not what it is doing,
    and the two are read separately (`read_heartbeat_age`).
    """
    target = path or STATE_FILE
    try:
        with open(target, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            # 8 KB comfortably holds the last few claims without loading the cap.
            block = min(size, 8192)
            handle.seek(size - block)
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None

    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            claim = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn or partial line; try the one before it
        if isinstance(claim, dict) and claim.get("state") in LIFECYCLE_STATES:
            return claim
    return None


# Watchdog verdicts. A claim becomes a check, not a description.
QUIET = "quiet"  # expectation satisfied; nothing to report
SQUAWK = "squawk"  # a transition violated its deadline
CAPTURE = "capture"  # unknown or wedged; record evidence


def judge(
    claim: dict | None,
    *,
    now: float,
    probe_outcome: str,
    startup_deadline: float,
    stop_deadline: float,
    exit_deadline: float,
    stale_after: float,
    heartbeat_age: float | None = None,
) -> tuple[str, str]:
    """Decide what the daemon's announced state implies. Pure.

    Keeping this a function of values rather than of live system state is what
    makes every branch testable without driving the poll loop — the loop itself
    was untestable, which is how a hang got into the suite once already.

    `heartbeat_age` is seconds since the last `alive` claim, separate from the
    current lifecycle claim's age. They are different questions: the lifecycle
    claim says *what* the daemon is doing and is expected to sit unchanged for
    as long as that phase lasts; the heartbeat says whether it is still alive
    and is expected to keep arriving. Conflating them made staleness fire on
    any healthy daemon older than the threshold, because `ready` is announced
    once and never again — observed live at 427s on a perfectly healthy
    process.
    """
    if claim is None:
        # No claim at all. Fail safe: capture rather than assume health.
        return CAPTURE, "no state claim"

    state = claim.get("state")
    t = claim.get("t")
    age = (now - t) if isinstance(t, (int, float)) else None

    if state == "starting":
        if age is not None and age > startup_deadline:
            return SQUAWK, f"startup exceeded {startup_deadline:g}s (still starting after {age:.1f}s)"
        return QUIET, f"starting ({age:.1f}s)" if age is not None else "starting"

    if state == "ready":
        if probe_outcome != OK:
            return CAPTURE, f"ready but probe says {probe_outcome}"
        # Answering, so the loop is alive — but is the daemon still announcing?
        # Only the heartbeat can say; the lifecycle claim's age cannot.
        if heartbeat_age is not None and heartbeat_age > stale_after:
            return SQUAWK, f"no heartbeat for {heartbeat_age:.1f}s (>{stale_after:g}s); process may be wedged"
        return QUIET, "ready"

    if state == "stopping":
        if age is not None and age > stop_deadline:
            return SQUAWK, f"drain exceeded {stop_deadline:g}s (still stopping after {age:.1f}s)"
        return QUIET, "stopping"

    if state == "exiting":
        if age is not None and age > exit_deadline:
            return SQUAWK, (
                f"process will not die: {age:.1f}s past drain (>{exit_deadline:g}s); stop_s={claim.get('stop_s')}"
            )
        return QUIET, f"exiting (stop_s={claim.get('stop_s')})"

    if state == "exited":
        return QUIET, "exited"

    return CAPTURE, f"unknown state {state!r}"


def read_heartbeat_age(path: str | None = None, now: float | None = None) -> float | None:
    """Seconds since the most recent `alive` claim, or None if there is none.

    Scans the tail rather than tracking positions: the file is capped, the
    heartbeat is near the end, and a stateless read is what lets the watchdog
    restart without carrying state. A daemon that has never heartbeated (older
    build) returns None, which `judge` treats as "cannot say" rather than
    "stale" — fail safe in the direction of not crying wolf on a version skew.
    """
    target = path or STATE_FILE
    try:
        with open(target, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            block = min(size, 65536)
            handle.seek(size - block)
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None

    current = now if now is not None else time.time()
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("state") == "alive":
            t = record.get("t")
            if isinstance(t, (int, float)):
                return current - t
            return None
        # A lifecycle claim after the last alive is fine; keep looking back.
    return None


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# Probe outcomes.
#
# The distinction that matters is not "good reply / bad reply" but *why*: a
# 404 is a fast reply, so classifying it as a miss inverted the canary's own
# signal and produced false freeze captures on first deploy (#2234). Only a
# refusal or a timeout means the process is gone or the loop is blocked.
OK = "ok"
HANG = "hang"  # refused or timed out: the freeze path
MISCONFIGURED = "misconfigured"  # answered, but not 200: wrong URL or stale build


def probe(url: str, timeout: float) -> tuple[str, str, float]:
    """One canary request.

    Returns (outcome, detail, elapsed). Keeps answered/refused/timed-out
    distinct, and separates a non-200 *reply* from a missing one: the first is
    a configuration fault, the second is the freeze this exists to catch.
    """
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
            elapsed = time.monotonic() - started
            if response.status == 200 and body.strip():
                return OK, f"HTTP {response.status}", elapsed
            return MISCONFIGURED, f"HTTP {response.status}", elapsed
    except urllib.error.HTTPError as exc:
        # A status was returned promptly; the loop is alive.
        return MISCONFIGURED, f"HTTP {exc.code}", time.monotonic() - started
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        kind = "refused" if "refused" in str(reason).lower() else "unreachable"
        return HANG, f"{kind}: {reason}", time.monotonic() - started
    except (TimeoutError, OSError) as exc:
        return HANG, f"timeout after {timeout}s: {exc}", time.monotonic() - started


def _children(pid: int) -> list[int]:
    """Direct children of pid, from /proc. Missing or unreadable is empty."""
    kids: list[int] = []
    try:
        for task in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{task}/children", encoding="ascii") as handle:
                kids.extend(int(tok) for tok in handle.read().split())
    except (OSError, ValueError):
        pass
    return kids


def _is_python(pid: int) -> bool:
    try:
        return "python" in os.readlink(f"/proc/{pid}/exe").lower()
    except OSError:
        return False


def find_main_pid(unit: str) -> int | None:
    """The Python PID to hand to py-spy.

    MainPID is not necessarily Python: `decafclaw.service` runs
    `uv run --extra memory decafclaw`, so systemd's MainPID is the *uv* wrapper
    and the interpreter is its child. py-spy dump against the wrapper fails with
    "Failed to find python version from target process" — verified on the live
    host — so resolving the child is what makes stack capture work at all.
    """
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        pid = int(out)
    except (subprocess.SubprocessError, ValueError):
        return None
    if pid <= 0:
        return None
    if _is_python(pid):
        return pid
    # Walk down a few levels; uv may interpose a shim before the interpreter.
    frontier, seen = [pid], {pid}
    for _depth in range(4):
        nxt: list[int] = []
        for candidate in frontier:
            for kid in _children(candidate):
                if kid in seen:
                    continue
                seen.add(kid)
                if _is_python(kid):
                    return kid
                nxt.append(kid)
        if not nxt:
            break
        frontier = nxt
    return pid  # no interpreter found; let py-spy report the failure


def unit_uptime(unit: str) -> float | None:
    """Seconds since the unit last entered `active`, or None if unknown.

    Retained for `--once` diagnostics. The grace mechanism it once served is
    gone: a restart is now a stated `starting`/`stopping` claim rather than a
    duration to guess, so nothing in the poll loop consults this.
    """
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "ActiveEnterTimestampMonotonic", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        entered_us = int(out)
    except (subprocess.SubprocessError, ValueError):
        return None
    if entered_us <= 0:
        return None  # never entered active, or not a timestamp
    return max(0.0, time.clock_gettime(time.CLOCK_MONOTONIC) - entered_us / 1_000_000)


def capture_evidence(unit: str, first_miss: float, detail: str, pid_override: int | None = None) -> str:
    """Record what we can while the target is still wedged. Never raises.

    `pid_override` exists so the capture path can be exercised against a known
    hung process on demand (see --capture-pid). Every live capture before this
    was written was a restart artifact that contained no stack: the artifact had
    never once been proven good, because nothing could force the path to run.
    """
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    path = os.path.join(EVIDENCE_DIR, f"freeze-{utc_stamp()}.txt")
    chunks: list[str] = [
        "DecafClaw freeze evidence",
        f"unit: {unit}",
        f"first miss: {datetime.fromtimestamp(first_miss, timezone.utc).isoformat()}",
        f"last probe: {detail}",
        "",
    ]

    pid = pid_override if pid_override is not None else find_main_pid(unit)
    chunks.append(f"MainPID: {pid}")

    # py-spy dumps a running Python's stack WITHOUT stopping it. This is the
    # piece that names the blocking call outright instead of making you infer
    # it from log timing gaps, as #2216 required.
    pyspy = shutil.which("py-spy")
    if pid and pyspy:
        try:
            dump = subprocess.run(
                [pyspy, "dump", "--pid", str(pid)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            chunks += ["", "--- py-spy dump ---", dump.stdout or dump.stderr]
        except (subprocess.SubprocessError, OSError) as exc:
            chunks += ["", f"--- py-spy failed: {exc} ---"]
    elif pid:
        chunks += [
            "",
            "--- py-spy NOT INSTALLED: no stack capture available ---",
            "Install py-spy to capture the blocking frame automatically.",
        ]

    # Journal window: from shortly before the first miss to now.
    try:
        since = datetime.fromtimestamp(first_miss - 10, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        journal = subprocess.run(
            ["journalctl", "--user", "-u", unit, "--since", since, "--no-pager", "-o", "short-precise"],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        chunks += ["", f"--- journal since {since} (last 400 lines) ---"]
        chunks += (journal.stdout or journal.stderr).splitlines()[-400:]
    except (subprocess.SubprocessError, OSError) as exc:
        # OSError too: journalctl absent means FileNotFoundError, and a capture
        # that raises while recording a failure loses everything it gathered.
        chunks += ["", f"--- journal capture failed: {exc} ---"]

    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(chunks) + "\n")
    except OSError:
        return ""
    return path


def notify(title: str, body: str) -> None:
    """Best-effort operator alert. Never raises; evidence already exists."""
    try:
        subprocess.run(
            ["notify-send", title, body],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    print(f"ALERT: {title} — {body}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    """The argument parser, separate from main() so tests can inspect it.

    A test that must parse arguments to prove a flag is gone should not have to
    drive the poll loop to do it.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("DECAFCLAW_PING_URL", DEFAULT_URL))
    parser.add_argument("--unit", default="decafclaw.service")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument(
        "--misses", type=int, default=DEFAULT_MISSES, help="consecutive misses before declaring a freeze"
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--startup-deadline", type=float, default=DEFAULT_STARTUP_DEADLINE)
    parser.add_argument("--stop-deadline", type=float, default=DEFAULT_STOP_DEADLINE)
    parser.add_argument("--exit-deadline", type=float, default=DEFAULT_EXIT_DEADLINE)
    parser.add_argument("--stale-after", type=float, default=DEFAULT_STALE_AFTER)
    parser.add_argument("--state-file", default=STATE_FILE, help="the channel decafclaw announces on")
    parser.add_argument("--once", action="store_true", help="single probe, report, exit (for testing)")
    parser.add_argument(
        "--capture-pid",
        type=int,
        default=None,
        help="force one capture against this PID and exit (proves the capture path works)",
    )
    parser.add_argument("--dry-run", action="store_true", help="never capture or alert; report what would happen")
    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.capture_pid is not None:
        # Force the evidence path on demand. Without this the path only runs
        # during a real freeze, which is why the artifact went unproven through
        # four separate bugs (missing PATH, wrong PID, and others).
        path = capture_evidence(
            args.unit,
            time.time(),
            f"FORCED CAPTURE via --capture-pid {args.capture_pid}",
            pid_override=args.capture_pid,
        )
        has_stack = False
        if path:
            try:
                with open(path, encoding="utf-8") as handle:
                    body = handle.read()
                has_stack = "Thread " in body or 'File "' in body
            except OSError:
                pass
        print(json.dumps({"evidence": path, "contains_stack": has_stack}))
        return 0 if (path and has_stack) else 1

    if args.once:
        outcome, detail, elapsed = probe(args.url, args.timeout)
        print(
            json.dumps(
                {"ok": outcome == OK, "outcome": outcome, "detail": detail, "elapsed_ms": round(elapsed * 1000, 1)}
            )
        )
        return 0 if outcome == OK else 1

    consecutive = 0
    first_miss = 0.0
    last_detail = ""
    # Report a misconfigured canary once, and again only when it changes.
    # It is a standing condition, not a per-poll event; repeating it every
    # interval is the noise this replaces (#2234).
    last_misconfigured: str | None = None
    while True:
        outcome, detail, _elapsed = probe(args.url, args.timeout)

        if outcome == MISCONFIGURED:
            if detail != last_misconfigured:
                message = (
                    f"canary misconfigured: /ping answered {detail} — the endpoint is "
                    f"missing or served by a build that predates it. Not a freeze; "
                    f"no evidence captured."
                )
                if args.dry_run:
                    print(f"DRY RUN: {message}", flush=True)
                else:
                    notify("DecafClaw canary misconfigured", message)
                last_misconfigured = detail
            # Deliberately does not touch the freeze counters: a fast non-200
            # reply says nothing about loop availability either way.
            consecutive = 0
            first_miss = 0.0
            time.sleep(args.interval)
            continue

        if outcome == OK:
            if last_misconfigured is not None:
                print(f"canary restored ({detail})", flush=True)
                last_misconfigured = None
            if consecutive >= args.misses:
                print(f"recovered after {consecutive} miss(es)", flush=True)
            consecutive = 0
            first_miss = 0.0
            time.sleep(args.interval)
            continue

        # outcome == HANG. What it means depends on what the daemon says it is
        # doing: a `starting` daemon is expected to refuse connections, a
        # `stopping` one is expected to go away. The claim decides, not a
        # guessed duration — that is the whole point of the channel.
        claim = read_claim(args.state_file)
        verdict, reason = judge(
            claim,
            now=time.time(),
            probe_outcome=outcome,
            startup_deadline=args.startup_deadline,
            stop_deadline=args.stop_deadline,
            exit_deadline=args.exit_deadline,
            stale_after=args.stale_after,
            heartbeat_age=read_heartbeat_age(args.state_file),
        )

        if verdict == QUIET:
            if consecutive > 0:
                print(f"miss during {reason} — expected, not a freeze", flush=True)
            consecutive = 0
            first_miss = 0.0
            time.sleep(args.interval)
            continue

        if verdict == SQUAWK:
            if consecutive == 0:  # report once per transition, not per poll
                message = f"{reason} ({detail})"
                if args.dry_run:
                    print(f"DRY RUN: would squawk: {message}", flush=True)
                else:
                    notify("DecafClaw transition hung", message)
            consecutive = 0
            first_miss = 0.0
            time.sleep(args.interval)
            continue

        # verdict == CAPTURE: the only path that writes evidence.
        if consecutive == 0:
            first_miss = time.time()
        consecutive += 1
        last_detail = f"{detail} — {reason}"
        if consecutive >= args.misses:
            if args.dry_run:
                print(f"DRY RUN: would capture evidence ({last_detail})", flush=True)
            else:
                evidence = capture_evidence(args.unit, first_miss, last_detail)
                notify(
                    "DecafClaw not responding",
                    f"{consecutive} consecutive /ping misses ({last_detail}). Evidence: {evidence or 'capture failed'}",
                )
            consecutive = 0  # re-arm; don't spam a persistent wedge
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)
