"""Rolling event buffer — calm telemetry for out-of-band signals (#2166).

External events (CI builds, Grafana alerts, Kopia backups, pushes to main)
arrive through a lightweight append-only JSONL log at
``workspace/events.ndjson`` instead of triggering reactive LLM turns.
External scripts emit via ``decafclaw event emit``; daemon hooks use the
:func:`emit_event` Python API. Events never start a turn on their own: the
mise collector (:func:`decafclaw.mise.probe_events`) rolls recent unhandled
events into the ``mise.json`` snapshot so scheduled passes weigh them calmly
alongside regular backlog work.

Storage mirrors :mod:`decafclaw.improvement_inbox` and :mod:`decafclaw.asides`:
appends are a single locked ``os.write`` on an ``O_APPEND`` descriptor, and
retention rewrites the file through a temporary sibling plus ``os.replace``
when the trailing window is exceeded, so disk growth stays bounded
(:data:`BUFFER_LIMIT`). Malformed lines are tolerated on read: they are
logged and skipped, never deleted.

The lock's guarantee is in-process: it serializes this module's appends and
rewrites. It does not coordinate with another process that opens its own
``O_APPEND`` descriptor: an append made by such a process after a rewrite
read the file can still be lost by the ``os.replace`` (same documented
limitation as the improvement inbox).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import os
import secrets
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

log = logging.getLogger(__name__)

EVENTS_FILENAME = "events.ndjson"

#: Trailing-window retention: the buffer keeps at most this many events, so
#: disk growth is bounded no matter how chatty the producers are.
BUFFER_LIMIT = 200

#: How many recent events the mise collector rolls into ``mise.json``.
RECENT_EVENTS_LIMIT = 20

#: Event types the project standardizes on. Emitters may use any other
#: non-empty type string; these are conventions, not an allowlist.
STANDARD_EVENT_TYPES = (
    "ci.failed",
    "ci.passed",
    "backup.failed",
    "backup.completed",
    "alert.firing",
    "alert.resolved",
    "stage.completed",
    "stage.failed",
    "merge.conflict",
)

#: Standard types that mean "something is wrong right now". The mise probe
#: counts these toward ``attention_count`` and flips the section to ripe.
ATTENTION_EVENT_TYPES = frozenset(
    {
        "ci.failed",
        "backup.failed",
        "alert.firing",
        "stage.failed",
        "merge.conflict",
    }
)

# One process can run several conversation turns at once. O_APPEND keeps
# cross-process appends from overwriting bytes, and this lock keeps a single
# process from interleaving multi-byte writes (and from racing a rewrite).
_APPEND_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def events_ndjson_path(config: Any) -> Path:
    """Return the rolling event buffer path under the agent-writable workspace."""
    return Path(config.workspace_path) / EVENTS_FILENAME


def _make_event_id(now: datetime | None = None) -> str:
    """Build an ``evt_YYYYMMDD_HHMMSS_xxxx`` id (UTC, like the data contract)."""
    now = now or datetime.now(timezone.utc)
    seed = f"{now.isoformat()}:{os.getpid()}:{secrets.token_hex(8)}"
    suffix = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:4]
    return f"evt_{now.strftime('%Y%m%d_%H%M%S')}_{suffix}"


@dataclass
class BufferedEvent:
    """One lightweight telemetry record in the rolling buffer."""

    event_id: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    source: str = ""
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        # asdict picks up future fields automatically — no hand-maintained
        # key list to drift.
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "BufferedEvent":
        # Forward/backward compat: unknown keys are ignored on read, missing
        # keys fall back to dataclass defaults, and a non-dict payload is
        # normalized instead of raising.
        field_names = {f.name for f in dataclasses.fields(cls)}
        kwargs = {key: value for key, value in d.items() if key in field_names}
        kwargs.setdefault("event_id", "")
        kwargs.setdefault("event_type", "")
        if not isinstance(kwargs.get("payload"), dict):
            kwargs["payload"] = {}
        return cls(**kwargs)


def emit_event(
    config: Any,
    event_type: str,
    *,
    payload: Mapping[str, Any] | None = None,
    source: str = "",
    now: datetime | None = None,
) -> BufferedEvent:
    """Append one event to the rolling buffer (the internal daemon-hook API).

    Synchronous and provider-free by design: emitting costs one file append
    and zero LLM calls. The buffer is trimmed to :data:`BUFFER_LIMIT`
    trailing events when the window is exceeded.
    """
    if not isinstance(event_type, str) or not event_type.strip():
        raise ValueError("event_type must be a non-empty string")
    event_type = event_type.strip()
    if payload is None:
        payload = {}
    elif not isinstance(payload, Mapping):
        raise ValueError(f"payload must be a mapping (JSON object), got {type(payload).__name__}")
    event = BufferedEvent(
        event_id=_make_event_id(now),
        event_type=event_type,
        payload=dict(payload),
        source=source,
        created_at=(now or datetime.now(timezone.utc)).isoformat(),
    )
    _append_and_trim(events_ndjson_path(config), event)
    return event


def _append_and_trim(path: Path, event: BufferedEvent) -> None:
    line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _APPEND_LOCK:
        payload = line.encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            written = 0
            while written < len(payload):
                written += os.write(fd, payload[written:])
        finally:
            os.close(fd)
        _trim_to_limit(path)


def _trim_to_limit(path: Path) -> None:
    """Rewrite the buffer with only the trailing :data:`BUFFER_LIMIT` lines."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        log.warning("event buffer: failed to read %s for trim: %s", path, exc)
        return
    if len(lines) <= BUFFER_LIMIT:
        return
    kept = lines[-BUFFER_LIMIT:]
    fd, tmp_name = tempfile.mkstemp(prefix=".events.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for line in kept:
                fh.write(line)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def read_events(config: Any, *, limit: int | None = None) -> list[BufferedEvent]:
    """Read buffered events oldest-first; malformed lines are skipped.

    ``limit`` returns only the newest N events. A missing buffer file is
    normal (nothing emitted yet) and yields an empty list.
    """
    path = events_ndjson_path(config)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("event buffer: failed to read %s: %s", path, exc)
        return []
    events: list[BufferedEvent] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            log.warning("Skipping malformed event buffer line %d in %s: %s", lineno, path, exc)
            continue
        if not isinstance(record, dict):
            log.warning("Skipping non-object event buffer line %d in %s", lineno, path)
            continue
        events.append(BufferedEvent.from_dict(record))
    if limit is not None:
        events = events[max(0, len(events) - limit) :] if limit > 0 else []
    return events


# ---------------------------------------------------------------------------
# CLI: decafclaw event emit <event_type> [--payload JSON]
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw event",
        description="Emit lightweight telemetry events into the rolling buffer (no LLM calls).",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    emit = subparsers.add_parser("emit", help="Append an event to the rolling buffer.")
    emit.add_argument("event_type", help=f"Event type, e.g. one of {', '.join(STANDARD_EVENT_TYPES)}.")
    emit.add_argument(
        "--payload",
        default=None,
        metavar="JSON",
        help="JSON object payload, e.g. '{\"run\": 42}'.",
    )
    emit.add_argument("--source", default="cli", help="Who emitted the event (default: cli).")

    recent = subparsers.add_parser("recent", help="Print the most recent buffered events.")
    recent.add_argument("--limit", type=int, default=RECENT_EVENTS_LIMIT, help="How many events to show.")
    recent.add_argument("--json", action="store_true", help="Print a JSON array on stdout.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for ``decafclaw event``."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)

    from .config import load_config

    config = load_config()

    if args.command == "emit":
        payload: dict[str, Any] = {}
        if args.payload:
            try:
                parsed = json.loads(args.payload)
            except json.JSONDecodeError as exc:
                print(f"[error: --payload is not valid JSON: {exc}]", flush=True)
                return 2
            if not isinstance(parsed, dict):
                print("[error: --payload must be a JSON object]", flush=True)
                return 2
            payload = parsed
        try:
            event = emit_event(config, args.event_type, payload=payload, source=args.source)
        except ValueError as exc:
            print(f"[error: {exc}]", flush=True)
            return 2
        print(f"event {event.event_id} recorded: {event.event_type}", flush=True)
        return 0

    events = read_events(config, limit=args.limit)
    if args.json:
        print(json.dumps([event.to_dict() for event in events], ensure_ascii=False))
    else:
        for event in events:
            payload_text = json.dumps(event.payload, ensure_ascii=False) if event.payload else ""
            suffix = f"  {payload_text}" if payload_text else ""
            print(f"{event.created_at}  {event.event_type}{suffix}", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - module CLI convenience
    raise SystemExit(main())
