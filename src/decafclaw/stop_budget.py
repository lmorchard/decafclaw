"""Derive the systemd stop budget from the on-idle restart drain (#1800).

``RestartCoordinator`` waits up to ``restart.on_idle_max_wait_sec`` (default
120s) for active turns to settle before a restart forces shutdown. The runner
then drains whatever is still running before the process exits. The systemd
unit's ``TimeoutStopSec`` must cover both, or systemd SIGKILLs the drain
halfway through and the journal reports ``Result=timeout`` / ``status=9/KILL``
for what was a normal graceful restart.

Both the config and the unit resolve through one knob, so the two cannot
drift:

    TimeoutStopSec = restart.on_idle_max_wait_sec
                     + SHUTDOWN_DRAIN_GRACE_SECONDS

The template in ``deploy/decafclaw.service`` carries a placeholder rather than
a literal, and the installer renders it with the resolved config value. When
the same file is installed without rendering (originally by ``setup-vm.sh``),
it falls back to the defaults, which still satisfy the bound.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# The drain default lives next to the coordinator that performs the drain;
# config_types.RestartConfig reuses it so config and installer cannot drift.
from .restart import DEFAULT_MAX_WAIT_SECONDS

ENV_VAR = "RESTART_ON_IDLE_MAX_WAIT_SEC"

# Headroom on top of the drain for the shutdown that follows the coordinator's
# wait: cancelling the drain task, stopping transports, MCP children, and
# background jobs. The post-shutdown interpreter teardown is bounded separately
# (#1799) and happens after "Shutdown complete".
SHUTDOWN_DRAIN_GRACE_SECONDS = 30.0

# Placeholder the unit template carries where the literal seconds belong.
TIMEOUT_STOP_PLACEHOLDER = "${DECAFCLAW_TIMEOUT_STOP_SEC}"

_PLACEHOLDER_RE = re.compile(r"^\s*TimeoutStopSec=" + re.escape(TIMEOUT_STOP_PLACEHOLDER) + r"\s*$", re.MULTILINE)
_TIMEOUT_STOP_RE = re.compile(r"^\s*TimeoutStopSec=(.+)$", re.MULTILINE)


def resolve_max_wait_seconds(env: dict[str, str] | None = None) -> float:
    """Resolve the on-idle drain budget the way ``load_config`` does.

    Precedence: ``RESTART_ON_IDLE_MAX_WAIT_SEC`` env var > dataclass default.
    ``config.json`` cannot reach this function (it is also used by an installer
    that has no agent data dir), so the env var is the deployment knob for
    hosts that want a longer or shorter drain.
    """
    environ = os.environ if env is None else env
    raw = environ.get(ENV_VAR)
    if raw is None or raw.strip() == "":
        return DEFAULT_MAX_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MAX_WAIT_SECONDS
    if value <= 0:
        return DEFAULT_MAX_WAIT_SECONDS
    return value


def timeout_stop_seconds(max_wait_seconds: float | None = None) -> int:
    """Stop budget in whole seconds: the drain plus shutdown headroom."""
    if max_wait_seconds is None:
        max_wait_seconds = resolve_max_wait_seconds()
    # Round up so the budget never lands below the drain.
    total = float(max_wait_seconds) + SHUTDOWN_DRAIN_GRACE_SECONDS
    return int(total) if total == int(total) else int(total) + 1


def render_unit(template: str, seconds: int | None = None) -> str:
    """Replace the template's TimeoutStopSec placeholder with a literal.

    Raises ``ValueError`` when the template has no placeholder — a unit that
    silently kept whatever literal it had would be exactly the drift this
    guards against.
    """
    if seconds is None:
        seconds = timeout_stop_seconds()
    if not _PLACEHOLDER_RE.search(template):
        raise ValueError(f"unit template has no 'TimeoutStopSec={TIMEOUT_STOP_PLACEHOLDER}' line")
    return _PLACEHOLDER_RE.sub(f"TimeoutStopSec={seconds}", template)


@dataclass
class UnitRenderResult:
    template: str
    rendered: str
    seconds: int
    max_wait_seconds: float
    missing: list[str] = field(default_factory=list)


def render_unit_file(path: str, env: dict[str, str] | None = None) -> UnitRenderResult:
    """Render a unit template from disk using the environment's setting."""
    with open(path, encoding="utf-8") as fh:
        template = fh.read()
    max_wait = resolve_max_wait_seconds(env)
    seconds = timeout_stop_seconds(max_wait)
    return UnitRenderResult(
        template=template,
        rendered=render_unit(template, seconds),
        seconds=seconds,
        max_wait_seconds=max_wait,
    )


def installed_timeout_stop(unit_text: str) -> int | None:
    """Return the literal ``TimeoutStopSec`` value of an installed unit.

    ``None`` when the unit sets no stop timeout (systemd default: infinity),
    when the value is not a plain number of seconds, or when the template's
    placeholder survived rendering (systemd would warn and fall back to its
    default — exactly the silent drift this reports against).
    """
    match = _TIMEOUT_STOP_RE.search(unit_text)
    if match is None:
        return None
    raw = match.group(1).strip()
    if raw == TIMEOUT_STOP_PLACEHOLDER:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None
