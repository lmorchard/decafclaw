"""Out-of-band agent asides — the "Reverse BTW" channel (#2150).

An aside is a brief, non-intrusive observation the agent raises *after* a
turn settles, delivered out-of-band to the UI instead of being injected into
the active conversation. Asides never touch the conversation's message
history or JSONL archive; they live in their own append-only JSONL store
under ``workspace/asides.jsonl`` and are resolved by the user through the
bounded 1-turn contract:

- **Dismiss** — the aside quietly evaporates (``status="dismissed"``).
- **Micro-commit** — a one-line answer is recorded (``status="answered"``).
  The answer runs through the bounded 1-turn evaluator/executor in
  :mod:`decafclaw.aside_actions` (#2667): an instruction carries out a
  vault/journal action (indexed via the standard vault helpers), while a
  plain factual reply — or any execution failure — journals cleanly into the
  agent's daily vault journal. The aside closes either way.
- **Fork** — a dedicated session is created (``status="forked"``) with the
  origin context as its kickoff topic, leaving the primary conversation
  untouched.

Storage mirrors :mod:`decafclaw.improvement_inbox`: appends are a single
locked ``os.write`` on an ``O_APPEND`` descriptor; status changes read,
transform, and atomically replace the file while preserving unrelated
lines. Malformed lines are tolerated on read.

The :class:`RateGate` enforces the anti-annoyance governors: a minimum
interval between asides, a rolling daily cap, and a manual snooze persisted
beside the store so the REST API and the observer extension share one
state. All clocks are injectable for tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ASIDES_FILENAME = "asides.jsonl"
SNOOZE_FILENAME = "asides_snooze.json"
EMISSIONS_FILENAME = "asides_emissions.json"

#: Lifecycle states of an aside record. ``stashed`` and ``evaporated`` close
#: ambient ember records (#2153): stashed journals the connection, evaporated
#: means navigation moved on before the user clicked. Turn-settled asides also
#: auto-tuck as ``tucked`` when their origin conversation takes enough
#: subsequent turns without a click, or when they age out (#2669).
ASIDE_STATUSES = ("pending", "dismissed", "answered", "forked", "stashed", "evaporated", "tucked")

#: Auto-tuck retention defaults (#2669), shared by the observer extension and
#: the ``GET /api/asides`` fallback sweep so both agree on one policy. ``0``
#: or less disables the corresponding rule.
DEFAULT_TUCK_AFTER_TURNS = 2
DEFAULT_TUCK_AFTER_SECONDS = 86400.0

#: One process can run several conversation turns at once; this lock keeps
# appends and rewrites from interleaving within the process.
_APPEND_LOCK = threading.Lock()

_DAY_SECONDS = 86400.0


def asides_path(config: Any) -> Path:
    """Return the asides JSONL path under the agent-writable workspace."""
    return Path(config.workspace_path) / ASIDES_FILENAME


def snooze_path(config: Any) -> Path:
    """Return the snooze-state path beside the asides store."""
    return Path(config.workspace_path) / SNOOZE_FILENAME


def emissions_path(config: Any) -> Path:
    """Return the emissions-history path beside the asides store."""
    return Path(config.workspace_path) / EMISSIONS_FILENAME


def make_aside_id(now: datetime | None = None, *, suffix: str | None = None) -> str:
    """Build an ``asid_YYYYMMDD_HHMMSS_xxxx`` id (UTC, like the data contract)."""
    now = now or datetime.now(timezone.utc)
    if suffix is None:
        seed = f"{now.isoformat()}:{os.getpid()}:{time.time_ns()}"
        suffix = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:4]
    return f"asid_{now.strftime('%Y%m%d_%H%M%S')}_{suffix}"


def utc_timestamp(now: datetime | None = None) -> str:
    """ISO-8601 UTC timestamp with a trailing ``Z``, second resolution."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_aside(
    *,
    origin_conv_id: str,
    topic: str,
    prompt: str,
    now: datetime | None = None,
    aside_id: str | None = None,
) -> dict[str, Any]:
    """Build a record matching the #2150 data contract.

    The structured fields the UI needs are ``id``, ``topic``, ``prompt``,
    ``origin_conv_id``, and ``created_at``; resolution fields
    (``status``, ``resolved_at``, ``answer``, ``fork_conv_id``) start empty.
    ``ignored_turns`` is the persisted auto-tuck counter (#2669): each
    settled interactive turn in the origin conversation increments it.
    """
    return {
        "id": aside_id or make_aside_id(now),
        "topic": topic,
        "prompt": prompt,
        "origin_conv_id": origin_conv_id,
        "created_at": utc_timestamp(now),
        "status": "pending",
        "resolved_at": None,
        "answer": None,
        "fork_conv_id": None,
        "ignored_turns": 0,
    }


def _serialize(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False) + "\n"


def append_aside(config: Any, aside: dict[str, Any], *, path: Path | None = None) -> Path:
    """Append one aside record without ever leaving a partial line."""
    target = Path(path) if path is not None else asides_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _serialize(aside).encode("utf-8")

    with _APPEND_LOCK:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            written = 0
            while written < len(payload):
                written += os.write(fd, payload[written:])
        finally:
            os.close(fd)
    return target


def _read_raw_lines(target: Path) -> list[str]:
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return text.splitlines()


def read_asides(config: Any, *, path: Path | None = None) -> list[dict[str, Any]]:
    """Read every aside record, skipping (and logging) malformed lines."""
    target = Path(path) if path is not None else asides_path(config)
    records: list[dict[str, Any]] = []
    for lineno, line in enumerate(_read_raw_lines(target), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as e:
            log.warning("Skipping malformed asides line %d in %s: %s", lineno, target, e)
            continue
        if isinstance(record, dict):
            records.append(record)
        else:
            log.warning("Skipping non-object asides line %d in %s", lineno, target)
    return records


def _rewrite_atomic(target: Path, lines: list[str]) -> None:
    """Replace the store with ``lines`` through a temp file plus ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".asides.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def resolve_aside(
    config: Any,
    aside_id: str,
    status: str,
    *,
    extra: dict[str, Any] | None = None,
    now: datetime | None = None,
    path: Path | None = None,
    from_statuses: tuple[str, ...] = ("pending",),
) -> dict[str, Any] | None:
    """Close an aside by setting ``status`` plus resolution fields.

    Returns the updated record, or ``None`` when no record carries
    ``aside_id``. Unrelated and malformed lines are written back verbatim.

    ``from_statuses`` lists the statuses the record may transition from
    (default: only ``pending``). The web history view (#2670) passes
    ``("pending", "tucked", "dismissed")`` so tucked/dismissed asides stay
    actionable retroactively; terminal statuses (``answered``, ``forked``,
    ``stashed``, ``evaporated``) are never revisitable, keeping the
    re-answer / re-fork idempotence guard of #2150 intact.
    """
    if status not in ASIDE_STATUSES:
        raise ValueError(f"unknown aside status: {status}")
    target = Path(path) if path is not None else asides_path(config)
    stamp = utc_timestamp(now)

    with _APPEND_LOCK:
        raw_lines = _read_raw_lines(target)
        if not raw_lines:
            return None

        updated: dict[str, Any] | None = None
        out_lines: list[str] = []
        for line in raw_lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                out_lines.append(line)
                continue
            if not isinstance(record, dict) or record.get("id") != aside_id:
                out_lines.append(line)
                continue
            if record.get("status") not in from_statuses:
                # Not an openable state — ignore to remain idempotent and
                # prevent re-answering / re-forking (#2150 review).
                return None
            record["status"] = status
            record["resolved_at"] = stamp
            if extra:
                record.update(extra)
            updated = record
            out_lines.append(json.dumps(record, ensure_ascii=False))

        if updated is None:
            return None
        _rewrite_atomic(target, out_lines)
    return updated


def get_aside(config: Any, aside_id: str, *, path: Path | None = None) -> dict[str, Any] | None:
    """Return the record with ``aside_id``, or ``None``."""
    for record in read_asides(config, path=path):
        if record.get("id") == aside_id:
            return record
    return None


# -- Auto-tuck of ignored asides (#2669) ------------------------------------------


def _observer_option(config: Any, key: str) -> Any:
    """Read an ``aside_observer`` option from ``config.extensions``.

    Mirrors the ``(cfg.type or name)`` scan of :func:`config._load_extensions`
    so the REST sweep and the observer share one policy; dict-shaped or
    missing entries fall through to the module defaults.
    """
    extensions = getattr(config, "extensions", None)
    if not isinstance(extensions, dict):
        return None
    for name, entry in extensions.items():
        if isinstance(entry, dict):
            entry_type, options = entry.get("type"), entry.get("options")
        else:
            entry_type, options = getattr(entry, "type", None), getattr(entry, "options", None)
        if (entry_type or name) != "aside_observer":
            continue
        if isinstance(options, dict) and key in options:
            return options[key]
    return None


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _created_epoch(record: dict[str, Any]) -> float | None:
    """Parse a record's ``created_at`` to epoch seconds, or ``None``."""
    raw = record.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _age_tuck_due(record: dict[str, Any], epoch: float, tuck_after_seconds: float) -> bool:
    """True when the record's parseable age reached the retention bound."""
    if tuck_after_seconds <= 0:
        return False
    created = _created_epoch(record)
    return created is not None and epoch - created >= tuck_after_seconds


def _charge_ignored_turn(
    record: dict[str, Any], conv_id: str | None, interactive: bool, tuck_after_turns: int
) -> str | None:
    """Count one settled turn against a pending record (#2669 turn rule).

    Returns ``"turns"`` when the counter reached the threshold, ``"counter"``
    when only the persisted counter moved, or ``None`` when the record is not
    this conversation's business (empty ids, other conversation, non-interactive
    turn, or a disabled rule).
    """
    if not interactive or not conv_id or tuck_after_turns <= 0:
        return None
    origin = str(record.get("origin_conv_id") or "")
    if not origin or origin != conv_id:
        return None
    record["ignored_turns"] = min(_coerce_int(record.get("ignored_turns"), 0) + 1, tuck_after_turns)
    return "turns" if record["ignored_turns"] >= tuck_after_turns else "counter"


def tuck_ignored_asides(
    config: Any,
    *,
    conv_id: str | None = None,
    interactive: bool = False,
    now: float | None = None,
    path: Path | None = None,
    tuck_after_turns: int | None = None,
    tuck_after_seconds: float | None = None,
) -> list[dict[str, Any]]:
    """Tuck pending asides the user has moved past (#2669).

    Two independent retention rules; ``0`` or less disables a rule:

    - **Age**: a pending aside at least ``tuck_after_seconds`` old (default
      24 h) is tucked. Evaluated on every sweep, including the lazy
      ``GET /api/asides`` fallback that works when no further turns occur or
      the observer is disabled.
    - **Turns**: while ``interactive`` and ``conv_id`` equals the aside's
      non-empty ``origin_conv_id``, each settled turn increments the record's
      persisted ``ignored_turns`` counter (legacy-missing reads as 0, clamped
      at the threshold); the aside is tucked when the counter reaches
      ``tuck_after_turns`` (default 2).

    A manual snooze pauses retention: the sweep is a no-op (returns ``[]``,
    writes nothing) while the snooze deadline is in the future. Under
    ``_APPEND_LOCK`` the store is read once and rewritten atomically at most
    once, only when a counter or status changed. Returns the records that
    transitioned to ``tucked`` — counter-only changes are persisted but not
    returned. Never deletes: the JSONL record remains reachable via
    ``GET /api/asides?status=all``.
    """
    if tuck_after_turns is None:
        tuck_after_turns = _coerce_int(_observer_option(config, "tuck_after_turns"), DEFAULT_TUCK_AFTER_TURNS)
    if tuck_after_seconds is None:
        tuck_after_seconds = _coerce_float(_observer_option(config, "tuck_after_seconds"), DEFAULT_TUCK_AFTER_SECONDS)
    epoch = time.time() if now is None else float(now)
    if read_snooze(config) > epoch:
        return []
    target = Path(path) if path is not None else asides_path(config)
    stamp = utc_timestamp(datetime.fromtimestamp(epoch, tz=timezone.utc))

    with _APPEND_LOCK:
        out_lines: list[str] = []
        transitioned: list[dict[str, Any]] = []
        changed = False
        for line in _read_raw_lines(target):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                out_lines.append(line)
                continue
            if not isinstance(record, dict) or record.get("status") != "pending":
                # Malformed, unrelated, or already resolved: byte-for-byte.
                out_lines.append(line)
                continue
            reason = "age" if _age_tuck_due(record, epoch, tuck_after_seconds) else None
            if reason is None:
                charged = _charge_ignored_turn(record, conv_id, interactive, tuck_after_turns)
                if charged is not None:
                    changed = True
                    if charged == "turns":
                        reason = "turns"
            if reason is None:
                out_lines.append(json.dumps(record, ensure_ascii=False))
                continue
            record["status"] = "tucked"
            record["resolved_at"] = stamp
            record["tuck_reason"] = reason
            changed = True
            transitioned.append(record)
            out_lines.append(json.dumps(record, ensure_ascii=False))
        if changed:
            _rewrite_atomic(target, out_lines)
        return transitioned


# -- Snooze --------------------------------------------------------------------


def write_snooze(config: Any, seconds: float, *, path: Path | None = None, now: float | None = None) -> float:
    """Persist a manual snooze; return the snooze-until epoch seconds."""
    seconds = max(0.0, float(seconds))
    target = Path(path) if path is not None else snooze_path(config)
    until = (time.time() if now is None else float(now)) + seconds
    payload = {"snooze_until": until, "snooze_seconds": seconds, "set_at": utc_timestamp()}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return until


def read_snooze(config: Any, *, path: Path | None = None) -> float:
    """Return the snooze-until epoch seconds, or 0.0 when absent/unreadable."""
    target = Path(path) if path is not None else snooze_path(config)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return 0.0
    until = payload.get("snooze_until") if isinstance(payload, dict) else None
    try:
        return float(until) if until is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


# -- Rate limiting ---------------------------------------------------------------


class RateGate:
    """Strict governors for aside emission (#2150 acceptance criterion 5).

    - at most one aside per ``min_interval_seconds`` (default 30 minutes),
    - at most ``max_per_day`` asides in any rolling 24-hour window
      (``max_per_day <= 0`` means unlimited),
    - silenced while a manual snooze (persisted beside the store) is active,
    - emission timestamps persisted to ``emissions_file`` across restarts.

    The clock is injectable so tests never sleep; the snooze file uses
    wall-clock epoch seconds and is shared with the REST API.
    """

    def __init__(
        self,
        *,
        min_interval_seconds: float = 1800.0,
        max_per_day: int = 3,
        clock=time.time,
        snooze_file: Path | None = None,
        emissions_file: Path | None = None,
    ):
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.max_per_day = int(max_per_day)
        self._clock = clock
        self._snooze_file = snooze_file
        self._emissions_file = emissions_file
        self._emissions: list[float] = self._load_emissions()

    def _load_emissions(self) -> list[float]:
        if self._emissions_file is None:
            return []
        try:
            data = json.loads(self._emissions_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [float(x) for x in data if isinstance(x, (int, float))]
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError, TypeError):
            pass
        return []

    def _save_emissions(self) -> None:
        if self._emissions_file is None:
            return
        try:
            self._emissions_file.parent.mkdir(parents=True, exist_ok=True)
            self._emissions_file.write_text(json.dumps(self._emissions) + "\n", encoding="utf-8")
        except OSError as e:
            log.warning("Failed to save asides emissions: %s", e)

    def snoozed_until(self) -> float:
        if self._snooze_file is None:
            return 0.0
        return read_snooze(None, path=self._snooze_file)

    def is_snoozed(self) -> bool:
        return self.snoozed_until() > self._clock()

    def _recent(self, now: float) -> list[float]:
        if self._emissions_file is not None:
            self._emissions = self._load_emissions()
        recent = [t for t in self._emissions if now - t < _DAY_SECONDS]
        if len(recent) != len(self._emissions):
            self._emissions = recent
            self._save_emissions()
        return recent

    def allowed(self) -> bool:
        """True when an aside may be emitted right now."""
        if self.is_snoozed():
            return False
        now = self._clock()
        recent = self._recent(now)
        if self.max_per_day > 0 and len(recent) >= self.max_per_day:
            return False
        if recent and now - max(recent) < self.min_interval_seconds:
            return False
        return True

    def record_emit(self) -> None:
        """Record an emission so the interval and daily caps engage."""
        now = self._clock()
        if self._emissions_file is not None:
            self._emissions = self._load_emissions()
        self._emissions.append(now)
        self._save_emissions()


# -- Resolution side effects ----------------------------------------------------


def record_aside_answer(config: Any, aside: dict[str, Any], answer: str) -> bool:
    """Write the micro-commit answer into today's vault journal entry.

    Best-effort: a vault write failure is logged, never raised — the aside
    record itself (status ``answered``) is the durable close.
    """
    try:
        now = datetime.now()
        journal_dir = config.vault_agent_journal_dir / str(now.year)
        journal_dir.mkdir(parents=True, exist_ok=True)
        filepath = journal_dir / f"{now:%Y-%m-%d}.md"
        topic = str(aside.get("topic") or "").strip()
        entry = f"\n## {now:%Y-%m-%d %H:%M}\n\n- **tags:** aside, answered\n\n"
        if topic:
            entry += f"**Aside:** {topic}\n\n"
        entry += f"{answer.strip()}\n"
        with open(filepath, "a", encoding="utf-8") as fh:
            fh.write(entry)
        return True
    except Exception as e:  # noqa: BLE001 - journal write is best-effort
        log.warning("Aside answer journal write failed: %s", e)
        return False


async def publish_aside_event(event_bus: Any, event_type: str, **fields: Any) -> bool:
    """Publish an aside event onto the bus; fail open, return success."""
    if event_bus is None:
        return False
    try:
        await event_bus.publish({"type": event_type, **fields})
        return True
    except Exception as e:  # noqa: BLE001 - an aside push must never raise
        log.warning("Failed to publish aside event %s: %s", event_type, e)
        return False
