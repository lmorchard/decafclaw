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
EVIDENCE_DIR = os.path.expanduser("~/.local/state/decafclaw/watchdog")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def probe(url: str, timeout: float) -> tuple[bool, str, float]:
    """One canary request.

    Returns (ok, detail, elapsed). Distinguishes the three outcomes that matter:
    answered (loop alive), refused (process gone), timed out (loop blocked or
    process wedged). Collapsing them loses the diagnosis.
    """
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
            elapsed = time.monotonic() - started
            if response.status == 200 and body.strip():
                return True, f"HTTP {response.status}", elapsed
            return False, f"HTTP {response.status}", elapsed
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}", time.monotonic() - started
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        kind = "refused" if "refused" in str(reason).lower() else "unreachable"
        return False, f"{kind}: {reason}", time.monotonic() - started
    except (TimeoutError, OSError) as exc:
        return False, f"timeout after {timeout}s: {exc}", time.monotonic() - started


def find_main_pid(unit: str) -> int | None:
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        pid = int(out)
        return pid if pid > 0 else None
    except (subprocess.SubprocessError, ValueError):
        return None


def capture_evidence(unit: str, first_miss: float, detail: str) -> str:
    """Record what we can while the daemon is still wedged. Never raises."""
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    path = os.path.join(EVIDENCE_DIR, f"freeze-{utc_stamp()}.txt")
    chunks: list[str] = [
        "DecafClaw freeze evidence",
        f"unit: {unit}",
        f"first miss: {datetime.fromtimestamp(first_miss, timezone.utc).isoformat()}",
        f"last probe: {detail}",
        "",
    ]

    pid = find_main_pid(unit)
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
        except subprocess.SubprocessError as exc:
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
    except subprocess.SubprocessError as exc:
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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("DECAFCLAW_PING_URL", DEFAULT_URL))
    parser.add_argument("--unit", default="decafclaw.service")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    parser.add_argument(
        "--misses", type=int, default=DEFAULT_MISSES, help="consecutive misses before declaring a freeze"
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--once", action="store_true", help="single probe, report, exit (for testing)")
    parser.add_argument("--dry-run", action="store_true", help="never capture or alert; report what would happen")
    args = parser.parse_args(argv)

    if args.once:
        ok, detail, elapsed = probe(args.url, args.timeout)
        print(json.dumps({"ok": ok, "detail": detail, "elapsed_ms": round(elapsed * 1000, 1)}))
        return 0 if ok else 1

    consecutive = 0
    first_miss = 0.0
    last_detail = ""
    while True:
        ok, detail, _elapsed = probe(args.url, args.timeout)
        if ok:
            if consecutive >= args.misses:
                print(f"recovered after {consecutive} miss(es)", flush=True)
            consecutive = 0
            first_miss = 0.0
        else:
            if consecutive == 0:
                first_miss = time.time()
            consecutive += 1
            last_detail = detail
            if consecutive >= args.misses:
                if args.dry_run:
                    print(f"DRY RUN: would capture evidence ({last_detail})", flush=True)
                else:
                    evidence = capture_evidence(args.unit, first_miss, last_detail)
                    notify(
                        "DecafClaw not responding",
                        f"{consecutive} consecutive /ping misses ({last_detail}). "
                        f"Evidence: {evidence or 'capture failed'}",
                    )
                consecutive = 0  # re-arm; don't spam a persistent wedge
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)
