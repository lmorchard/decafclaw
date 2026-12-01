#!/usr/bin/env python3
"""Render and install the decafclaw systemd unit with a matching stop budget.

``deploy/decafclaw.service`` carries a ``TimeoutStopSec`` placeholder. The
budget is derived from the same ``RESTART_ON_IDLE_MAX_WAIT_SEC`` setting the
``Runner`` binds into ``RestartCoordinator`` (#1800), so a restart that drains
for up to that many seconds still fits inside the stop budget and systemd never
escalates to SIGKILL in the middle of a graceful drain.

Modes:

    print    print the rendered unit to stdout (no writes)
    install  render the template to ``~/.config/systemd/user/decafclaw.service``
             and run ``systemctl --user daemon-reload``
    check    compare the installed unit's ``TimeoutStopSec`` against the
             budget the current configuration demands; exit non-zero when it
             is too small or still unrendered
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from decafclaw.stop_budget import (  # noqa: E402
    SHUTDOWN_DRAIN_GRACE_SECONDS,
    installed_timeout_stop,
    render_unit_file,
)

TEMPLATE = REPO_ROOT / "deploy" / "decafclaw.service"
DEFAULT_SERVICE = "decafclaw.service"


def unit_path(name: str) -> Path:
    """Path of a user unit, honouring XDG_CONFIG_HOME like systemd does."""
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "systemd" / "user" / name


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render and install the decafclaw systemd unit with a matching stop budget."
    )
    parser.add_argument("mode", choices=("print", "install", "check"))
    parser.add_argument("--template", default=str(TEMPLATE), help="unit template to render")
    parser.add_argument("--service", default=DEFAULT_SERVICE, help="unit file name (default: decafclaw.service)")
    parser.add_argument("--unit", default=None, help="installed unit path (default: the XDG user unit dir)")
    parser.add_argument("--systemctl", default="systemctl", help="systemctl binary (tests pass a stub)")
    args = parser.parse_args(argv)

    template = Path(args.template)
    if not template.exists():
        print(f"error: template not found: {template}", file=sys.stderr)
        return 2
    try:
        result = render_unit_file(str(template), dict(os.environ))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.mode == "print":
        sys.stdout.write(result.rendered)
        return 0

    path = Path(args.unit) if args.unit else unit_path(args.service)

    if args.mode == "check":
        if not path.exists():
            print(f"error: no installed unit at {path}", file=sys.stderr)
            return 2
        installed = installed_timeout_stop(path.read_text())
        needed = result.seconds
        if installed is None or installed < needed:
            shown = "unset" if installed is None else f"{installed}s"
            print(
                f"error: {path} has TimeoutStopSec={shown}; the configured drain needs "
                f"at least {needed}s (RESTART_ON_IDLE_MAX_WAIT_SEC="
                f"{result.max_wait_seconds:g} + {SHUTDOWN_DRAIN_GRACE_SECONDS:g}s shutdown "
                f"headroom). Run `python3 scripts/install-systemd-unit.py install`.",
                file=sys.stderr,
            )
            return 1
        print(f"ok: {path} TimeoutStopSec={installed}s >= {needed}s needed")
        return 0

    # install
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result.rendered)
    print(f"installed {path} (TimeoutStopSec={result.seconds})")

    completed = subprocess.run([args.systemctl, "--user", "daemon-reload"])
    if completed.returncode != 0:
        print(f"error: {args.systemctl} --user daemon-reload failed", file=sys.stderr)
        return 1
    print("daemon-reload ok; restart the service to pick up the new budget:")
    print("  systemctl --user restart decafclaw")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
