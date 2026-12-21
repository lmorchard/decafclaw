"""External triggers (#2734): named definitions, a durable delivery queue,
and a run audit log.

An external trigger is a named definition bound to a conversation — either an
existing ``conv_id`` or a dedicated session conversation created on first
delivery. External tools fire a trigger from a CLI command (``decafclaw
trigger <id> [message]``) or an authenticated HTTP webhook (see
:mod:`decafclaw.web.trigger_routes`). Both entry surfaces write a delivery
file into a durable on-disk queue; the :class:`TriggerDispatcher` poll loop
claims deliveries and enqueues a ``TurnKind.WAKE`` turn through
``ConversationManager.enqueue_turn``, so deliveries survive daemon restarts
and wait safely while the target conversation is busy (the manager's own
inbox persistence covers the busy case).

Trust model: definitions and the queue live under ``data/{agent_id}/triggers/``
— outside the agent-writable workspace, the same partition as
``scheduled_wakes/``, ``calendar/``, and ``file_watches/`` — so workspace file
tools cannot forge or overwrite trigger state. A trigger only wakes its target
conversation with that conversation's existing policy; it never grants
elevated shell or workspace capabilities.

Storage layout under ``config.agent_path / "triggers"``::

    defs/{trigger_id}.json     trigger definitions (one JSON file each)
    queue/{delivery_id}.json   pending deliveries (atomic create)
    inflight/{delivery_id}.json  claimed deliveries (atomic rename = claim)
    runs.jsonl                 append-only run audit log

Claiming renames ``queue/`` → ``inflight/`` (atomic on one filesystem), so
concurrent claimers cannot both deliver the same file and a crash between
claim and delivery leaves the delivery recoverable: :func:`recover_inflight`
moves ``inflight/`` files back to ``queue/`` on startup.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Default webhook payload cap (bytes). A trigger definition may lower it via
# ``max_payload_bytes``; 0 means "use the config default".
DEFAULT_MAX_PAYLOAD_BYTES = 65536

# Delivery attempt budget before a delivery is failed out of the queue.
DEFAULT_MAX_ATTEMPTS = 3

# Message preview length in run-audit records.
_PREVIEW_LIMIT = 200


class TriggerError(Exception):
    """A trigger operation was refused (unknown, disabled, or empty message)."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_id(value: str) -> str:
    """Filesystem-safe trigger id: strips path separators and traversal."""
    safe = value.replace("/", "").replace("\\", "").replace("..", "")
    return safe if safe not in ("", ".") else "_invalid"


def _preview(text: str, limit: int = _PREVIEW_LIMIT) -> str:
    return " ".join((text or "").split())[:limit]


# -- Storage paths -----------------------------------------------------------------


def triggers_root(config) -> Path:
    """Admin-managed root: data/{agent_id}/triggers (outside the workspace)."""
    return (config.agent_path / "triggers").resolve()


def trigger_def_path(config, trigger_id: str) -> Path:
    return triggers_root(config) / "defs" / f"{_safe_id(trigger_id)}.json"


def _queue_dir(config) -> Path:
    return triggers_root(config) / "queue"


def _inflight_dir(config) -> Path:
    return triggers_root(config) / "inflight"


def runs_path(config) -> Path:
    return triggers_root(config) / "runs.jsonl"


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# -- Trigger definitions ----------------------------------------------------------------


@dataclass
class TriggerDef:
    """One named external trigger.

    ``conv_id`` empty means dedicated-session mode: the first delivery creates
    a dedicated conversation (titled ``session_title`` or a default) and
    records its id back into this definition, so later deliveries share the
    conversation. ``webhook_token`` empty disables the webhook surface for
    this trigger (CLI firing still works). ``model`` optionally pins the
    conversation's active model for trigger turns.
    """

    id: str
    conv_id: str = ""
    session_title: str = ""
    enabled: bool = True
    webhook_token: str = ""
    model: str = ""
    max_payload_bytes: int = 0  # 0 → config.triggers.max_payload_bytes

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "conv_id": self.conv_id,
            "session_title": self.session_title,
            "enabled": self.enabled,
            "webhook_token": self.webhook_token,
            "model": self.model,
            "max_payload_bytes": self.max_payload_bytes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> TriggerDef:
        return cls(
            id=str(data.get("id", "")),
            conv_id=str(data.get("conv_id", "")),
            session_title=str(data.get("session_title", "")),
            enabled=bool(data.get("enabled", True)),
            webhook_token=str(data.get("webhook_token", "")),
            model=str(data.get("model", "")),
            max_payload_bytes=int(data.get("max_payload_bytes", 0) or 0),
        )


def load_trigger(config, trigger_id: str) -> TriggerDef | None:
    """Load one definition, or None when it does not exist or is unreadable."""
    path = trigger_def_path(config, trigger_id)
    if not path.exists():
        return None
    try:
        return TriggerDef.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        log.warning("Trigger definition %s unreadable: %s", trigger_id, exc)
        return None


def save_trigger(config, trigger_def: TriggerDef) -> None:
    """Persist one definition atomically."""
    _atomic_write_json(trigger_def_path(config, trigger_def.id), trigger_def.to_dict())


def list_triggers(config) -> list[TriggerDef]:
    """All definitions, sorted by id. Unreadable files are skipped."""
    defs_dir = triggers_root(config) / "defs"
    if not defs_dir.is_dir():
        return []
    out: list[TriggerDef] = []
    for path in sorted(defs_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Skipping unreadable trigger definition %s: %s", path.name, exc)
            continue
        if isinstance(data, dict):
            out.append(TriggerDef.from_dict(data))
    out.sort(key=lambda d: d.id)
    return out


# -- Durable delivery queue ----------------------------------------------------------------


@dataclass
class TriggerDelivery:
    """One pending (or claimed) trigger delivery."""

    delivery_id: str
    trigger_id: str
    message: str
    source: str = "cli"
    enqueued_at: str = field(default_factory=_now_iso)
    attempts: int = 0

    def to_dict(self) -> dict:
        return {
            "delivery_id": self.delivery_id,
            "trigger_id": self.trigger_id,
            "message": self.message,
            "source": self.source,
            "enqueued_at": self.enqueued_at,
            "attempts": self.attempts,
        }

    @classmethod
    def from_dict(cls, data: dict) -> TriggerDelivery:
        return cls(
            delivery_id=str(data.get("delivery_id", "")),
            trigger_id=str(data.get("trigger_id", "")),
            message=str(data.get("message", "")),
            source=str(data.get("source", "cli")),
            enqueued_at=str(data.get("enqueued_at", "")),
            attempts=int(data.get("attempts", 0) or 0),
        )


def _read_delivery_file(path: Path) -> TriggerDelivery | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Trigger delivery file %s unreadable: %s", path.name, exc)
        return None
    if not isinstance(data, dict):
        log.warning("Trigger delivery file %s is not an object; dropping", path.name)
        return None
    delivery = TriggerDelivery.from_dict(data)
    if not delivery.delivery_id or not delivery.trigger_id:
        log.warning("Trigger delivery file %s missing identity fields; dropping", path.name)
        return None
    return delivery


def fire_trigger(config, trigger_id: str, message: str, *, source: str = "cli") -> TriggerDelivery:
    """Enqueue a durable delivery for ``trigger_id``.

    Raises :class:`TriggerError` when the trigger does not exist, is disabled,
    or the message is empty. The delivery lands as one JSON file in ``queue/``
    (atomic create), so it survives daemon restarts and CLI/daemon races.
    """
    trigger_def = load_trigger(config, trigger_id)
    if trigger_def is None:
        raise TriggerError(f"unknown trigger {trigger_id!r}")
    if not trigger_def.enabled:
        raise TriggerError(f"trigger {trigger_id!r} is disabled")
    text = (message or "").strip()
    if not text:
        raise TriggerError("trigger message must not be empty")
    delivery = TriggerDelivery(delivery_id=uuid.uuid4().hex, trigger_id=trigger_def.id, message=text, source=source)
    _atomic_write_json(_queue_dir(config) / f"{delivery.delivery_id}.json", delivery.to_dict())
    return delivery


def claim_deliveries(config) -> list[TriggerDelivery]:
    """Atomically claim every pending delivery (queue/ → inflight/ rename).

    Returns the claimed deliveries in oldest-first order. A file that another
    claimer already took (or that vanished) is skipped, never double-delivered.
    Unreadable files are dropped with a warning so one corrupt file cannot
    block the queue.
    """
    queue_dir = _queue_dir(config)
    if not queue_dir.is_dir():
        return []
    entries: list[tuple[float, str, Path]] = []
    try:
        for path in queue_dir.iterdir():
            if not path.name.endswith(".json"):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, path.name, path))
    except OSError as exc:
        log.warning("Failed to list trigger queue %s: %s", queue_dir, exc)
        return []
    entries.sort(key=lambda item: (item[0], item[1]))

    inflight_dir = _inflight_dir(config)
    inflight_dir.mkdir(parents=True, exist_ok=True)
    claimed: list[TriggerDelivery] = []
    for _mtime, _name, path in entries:
        target = inflight_dir / path.name
        try:
            os.replace(path, target)
        except FileNotFoundError:
            # Another claimer won the race (or the file was removed).
            continue
        except OSError as exc:
            log.warning("Failed to claim trigger delivery %s: %s", path.name, exc)
            continue
        delivery = _read_delivery_file(target)
        if delivery is None:
            # Corrupt file: drop it rather than retry forever.
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        claimed.append(delivery)
    return claimed


def complete_delivery(config, delivery_id: str) -> None:
    """Remove a claimed delivery after its turn was accepted."""
    try:
        (_inflight_dir(config) / f"{_safe_id(delivery_id)}.json").unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Failed to complete trigger delivery %s: %s", delivery_id, exc)


def requeue_delivery(config, delivery: TriggerDelivery) -> None:
    """Return a claimed delivery to the queue with attempts incremented."""
    delivery.attempts += 1
    _atomic_write_json(_queue_dir(config) / f"{delivery.delivery_id}.json", delivery.to_dict())
    complete_delivery(config, delivery.delivery_id)


def fail_delivery(config, delivery: TriggerDelivery, reason: str) -> None:
    """Give up on a delivery: remove it and record the failure in the audit log."""
    complete_delivery(config, delivery.delivery_id)
    append_run(
        config,
        {
            "event": "trigger_run",
            "trigger_id": delivery.trigger_id,
            "delivery_id": delivery.delivery_id,
            "source": delivery.source,
            "outcome": "failed",
            "attempts": delivery.attempts,
            "reason": _preview(reason),
            "message_preview": _preview(delivery.message),
        },
    )


def recover_inflight(config) -> int:
    """Move every inflight delivery back to the queue (startup recovery).

    A delivery claimed by a process that died before completing stays in
    ``inflight/``; recovery returns it to ``queue/`` so the next run
    re-delivers it. Attempt counters are not incremented — recovery is not a
    delivery failure. Returns the number recovered.
    """
    inflight_dir = _inflight_dir(config)
    if not inflight_dir.is_dir():
        return 0
    queue_dir = _queue_dir(config)
    queue_dir.mkdir(parents=True, exist_ok=True)
    recovered = 0
    for path in sorted(inflight_dir.glob("*.json")):
        target = queue_dir / path.name
        try:
            os.replace(path, target)
            recovered += 1
        except OSError as exc:
            log.warning("Failed to recover trigger delivery %s: %s", path.name, exc)
    return recovered


# -- Run audit log --------------------------------------------------------------------------


def append_run(config, record: dict) -> None:
    """Append one run record to runs.jsonl (fail-open)."""
    try:
        record = dict(record)
        record.setdefault("timestamp", _now_iso())
        path = runs_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError as exc:
        log.warning("Trigger audit log write failed: %s", exc)


def list_runs(config, limit: int = 50) -> list[dict]:
    """The most recent run records (newest last in file order; returned oldest-first)."""
    path = runs_path(config)
    if not path.exists():
        return []
    lines: list[str] = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    lines.append(line)
    except OSError as exc:
        log.warning("Trigger audit log read failed: %s", exc)
        return []
    out: list[dict] = []
    for line in lines[-max(1, limit) :]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def queue_status(config) -> dict[str, dict[str, int]]:
    """Per-trigger ``{"pending": n, "claimed": n}`` delivery counts."""
    counts: dict[str, dict[str, int]] = {}

    def _bump(trigger_id: str, key: str) -> None:
        counts.setdefault(trigger_id, {"pending": 0, "claimed": 0})[key] += 1

    for directory, key in ((_queue_dir(config), "pending"), (_inflight_dir(config), "claimed")):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            delivery = _read_delivery_file(path)
            if delivery is not None:
                _bump(delivery.trigger_id, key)
    return counts


# -- Webhook payload helpers (shared by the webhook route) -------------------------------------


def payload_limit(config, trigger_def: TriggerDef | None) -> int:
    """Effective webhook payload cap for a trigger: definition override or config default."""
    if trigger_def is not None and trigger_def.max_payload_bytes > 0:
        return trigger_def.max_payload_bytes
    return int(getattr(config.triggers, "max_payload_bytes", DEFAULT_MAX_PAYLOAD_BYTES))


def webhook_token_matches(trigger_def: TriggerDef, token: str) -> bool:
    """Constant-time comparison of a presented webhook token against the definition."""
    if not trigger_def.webhook_token or not token:
        return False
    return hmac.compare_digest(token, trigger_def.webhook_token)


def build_trigger_prompt(trigger_def: TriggerDef, delivery: TriggerDelivery) -> str:
    """The WAKE turn's prompt: it carries the trigger identity and the message."""
    return (
        f"External trigger '{trigger_def.id}' fired via {delivery.source} "
        f"(delivery {delivery.delivery_id}):\n{delivery.message}"
    )


# -- Dispatcher --------------------------------------------------------------------------------


class TriggerDispatcher:
    """Polls the durable trigger queue and delivers accepted wakes via the manager.

    The poll loop (:meth:`run`) claims pending deliveries each interval and
    spawns one delivery task per claim, bounded by
    ``config.triggers.max_concurrent_deliveries``. A delivery is complete once
    ``enqueue_turn`` accepted the turn (immediately or durably queued behind a
    busy conversation) — mirroring the scheduled-wake acceptance rule (#1119).
    Deliveries still inflight at shutdown stay on disk and recover on the next
    startup (:meth:`startup`).
    """

    def __init__(self, config, manager, *, sleep=None):
        self.config = config
        self.manager = manager
        self._sleep = sleep or asyncio.sleep
        self._tasks: dict[str, asyncio.Task] = {}
        self._sem = asyncio.Semaphore(max(1, int(getattr(config.triggers, "max_concurrent_deliveries", 4))))
        self._conv_locks: dict[str, asyncio.Lock] = {}
        self._conv_locks_guard = asyncio.Lock()

    async def startup(self) -> int:
        """Recover deliveries a previous run left inflight. Returns the count."""
        recovered = recover_inflight(self.config)
        if recovered:
            log.info("Trigger dispatcher recovered %d inflight delivery(ies)", recovered)
        return recovered

    async def run(self) -> None:
        """Poll loop: drain once per interval until the task is cancelled."""
        interval = max(0.05, float(getattr(self.config.triggers, "poll_interval_sec", 1.0)))
        while True:
            try:
                await self.drain_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # fail-open: one bad tick must not kill the loop
                log.warning("Trigger drain tick failed: %s", exc)
            await self._sleep(interval)

    async def drain_once(self) -> int:
        """Claim all pending deliveries and spawn a delivery task per claim."""
        claimed = claim_deliveries(self.config)
        for delivery in claimed:
            task = asyncio.create_task(self._deliver_with_slot(delivery))
            self._tasks[delivery.delivery_id] = task
            task.add_done_callback(lambda t, did=delivery.delivery_id: self._tasks.pop(did, None))
        return len(claimed)

    async def wait_deliveries(self, timeout: float = 10.0) -> None:
        """Await all in-flight delivery tasks (tests and orderly shutdown)."""
        tasks = list(self._tasks.values())
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        for task in pending:
            log.warning("Trigger delivery task still pending after %.1fs; cancelling", timeout)
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def shutdown(self) -> None:
        """Finish or cancel delivery tasks at shutdown.

        Completing tasks leave their deliveries accepted; cancelled ones stay
        inflight and recover on next startup.
        """
        await self.wait_deliveries(timeout=5.0)

    async def _deliver_with_slot(self, delivery: TriggerDelivery) -> None:
        async with self._sem:
            await self._deliver(delivery)

    async def _ensure_dedicated_conversation(self, trigger_def: TriggerDef) -> str:
        """Create (once) the trigger's dedicated conversation and bind it in the def."""
        from .web.conversations import ConversationIndex

        async with self._conv_locks_guard:
            lock = self._conv_locks.setdefault(trigger_def.id, asyncio.Lock())
        async with lock:
            # Re-read: another delivery may have bound the conversation meanwhile.
            current = load_trigger(self.config, trigger_def.id)
            if current is None:
                raise TriggerError(f"trigger {trigger_def.id!r} disappeared")
            if current.conv_id:
                return current.conv_id
            from .archive import write_archive

            index = ConversationIndex(self.config)
            title = current.session_title or f"Trigger: {current.id}"
            conv = index.create(getattr(self.config.agent, "user_id", "user"), title=title)
            note = (
                f"This conversation was created automatically by external trigger "
                f"'{current.id}' (#2734) on its first delivery. It is a dedicated "
                f"session for that trigger; later deliveries arrive here as wake turns."
            )
            try:
                write_archive(self.config, conv.conv_id, [{"role": "system", "content": note}])
            except OSError as exc:
                log.warning("Trigger %s archive seeding failed for conv %s: %s", current.id, conv.conv_id, exc)
            save_trigger(self.config, replace(current, conv_id=conv.conv_id))
            log.info("Trigger %s created dedicated conversation %s", current.id, conv.conv_id)
            return conv.conv_id

    async def _deliver(self, delivery: TriggerDelivery) -> None:
        from .conversation_manager import TurnKind

        trigger_def = load_trigger(self.config, delivery.trigger_id)
        if trigger_def is None:
            # Definition deleted after enqueue: drop the delivery, keep the audit.
            complete_delivery(self.config, delivery.delivery_id)
            append_run(
                self.config,
                {
                    "event": "trigger_run",
                    "trigger_id": delivery.trigger_id,
                    "delivery_id": delivery.delivery_id,
                    "source": delivery.source,
                    "outcome": "dropped",
                    "reason": "trigger definition missing",
                    "message_preview": _preview(delivery.message),
                },
            )
            return
        if not trigger_def.enabled:
            # Disabled after enqueue: reject without deleting the definition.
            complete_delivery(self.config, delivery.delivery_id)
            append_run(
                self.config,
                {
                    "event": "trigger_run",
                    "trigger_id": trigger_def.id,
                    "delivery_id": delivery.delivery_id,
                    "source": delivery.source,
                    "outcome": "rejected_disabled",
                    "message_preview": _preview(delivery.message),
                },
            )
            return

        max_attempts = int(getattr(self.config.triggers, "max_attempts", DEFAULT_MAX_ATTEMPTS))
        try:
            conv_id = trigger_def.conv_id or await self._ensure_dedicated_conversation(trigger_def)
            if trigger_def.model:
                self.manager.set_flag(conv_id, "active_model", trigger_def.model)
            future = await self.manager.enqueue_turn(
                conv_id=conv_id,
                kind=TurnKind.WAKE,
                prompt=build_trigger_prompt(trigger_def, delivery),
                metadata={
                    "trigger_id": trigger_def.id,
                    "delivery_id": delivery.delivery_id,
                    "source": delivery.source,
                },
                user_id=getattr(self.config.agent, "user_id", "user"),
                bypass_wake_rate_limit=True,
            )
            if future is not None and getattr(future, "rate_limited", False):
                # The limiter dropped it despite the bypass flag (defensive):
                # retry later within the attempt budget.
                raise RuntimeError("wake rate limited")
        except asyncio.CancelledError:
            # Shutdown or cancellation: leave the delivery inflight so the next
            # startup recovers it.
            raise
        except Exception as exc:
            log.warning("Trigger delivery %s failed: %s", delivery.delivery_id, exc)
            if delivery.attempts + 1 >= max_attempts:
                fail_delivery(self.config, delivery, str(exc))
            else:
                requeue_delivery(self.config, delivery)
            return

        complete_delivery(self.config, delivery.delivery_id)
        append_run(
            self.config,
            {
                "event": "trigger_run",
                "trigger_id": trigger_def.id,
                "delivery_id": delivery.delivery_id,
                "source": delivery.source,
                "conv_id": conv_id,
                "outcome": "accepted",
                "queued": bool(getattr(future, "queued", False)),
                "attempts": delivery.attempts,
                "message_preview": _preview(delivery.message),
            },
        )


# -- CLI -----------------------------------------------------------------------------------------


def _cmd_list(config) -> int:
    triggers = list_triggers(config)
    if not triggers:
        print("No triggers defined. Add one with: decafclaw trigger add <id> [--conv ID | --title TITLE]")
        return 0
    for trigger_def in triggers:
        target = trigger_def.conv_id or "(dedicated session, created on first fire)"
        webhook = "webhook on" if trigger_def.webhook_token else "webhook off"
        state = "enabled" if trigger_def.enabled else "DISABLED"
        model = f" model={trigger_def.model}" if trigger_def.model else ""
        print(f"{trigger_def.id}  [{state}]  {webhook}{model}  target={target}")
    return 0


def _cmd_add(config, args) -> int:
    if load_trigger(config, args.id) is not None:
        print(f"Trigger {args.id!r} already exists; edit {trigger_def_path(config, args.id)} or use enable/disable.")
        return 1
    trigger_def = TriggerDef(
        id=args.id,
        conv_id=args.conv or "",
        session_title=args.title or "",
        enabled=not args.disabled,
        webhook_token=args.token or "",
        model=args.model or "",
    )
    save_trigger(config, trigger_def)
    target = trigger_def.conv_id or "a dedicated session conversation (created on first fire)"
    print(f"Trigger {trigger_def.id!r} added; target: {target}")
    return 0


def _cmd_set_enabled(config, trigger_id: str, enabled: bool) -> int:
    trigger_def = load_trigger(config, trigger_id)
    if trigger_def is None:
        print(f"Unknown trigger {trigger_id!r}.")
        return 1
    save_trigger(config, replace(trigger_def, enabled=enabled))
    print(f"Trigger {trigger_id!r} {'enabled' if enabled else 'disabled'} (definition kept).")
    return 0


def _cmd_fire(config, trigger_id: str, message: str) -> int:
    try:
        delivery = fire_trigger(config, trigger_id, message, source="cli")
    except TriggerError as exc:
        print(f"[error: {exc}]")
        return 1
    print(f"Queued delivery {delivery.delivery_id} for trigger {trigger_id!r}.")
    return 0


def _cmd_runs(config, limit: int) -> int:
    records = list_runs(config, limit=limit)
    if not records:
        print("No trigger runs recorded yet.")
        return 0
    for record in records:
        print(
            f"{record.get('timestamp', '?')}  {record.get('trigger_id', '?')}  "
            f"{record.get('outcome', '?')}  delivery={record.get('delivery_id', '?')[:8]}  "
            f"source={record.get('source', '?')}"
        )
    return 0


def _cmd_status(config) -> int:
    status = queue_status(config)
    if not status:
        print("No queued or claimed trigger deliveries.")
        return 0
    for trigger_id in sorted(status):
        counts = status[trigger_id]
        print(f"{trigger_id}: pending={counts.get('pending', 0)} claimed={counts.get('claimed', 0)}")
    return 0


_SUBCOMMANDS = {"list", "add", "enable", "disable", "fire", "runs", "status"}


def trigger_main(argv: list[str] | None = None) -> int:
    """``decafclaw trigger ...`` — the external trigger CLI.

    Forms::

        decafclaw trigger <id> [message...]   fire (message from args or stdin)
        decafclaw trigger fire <id> [message...]
        decafclaw trigger list
        decafclaw trigger add <id> [--conv ID] [--title TITLE] [--token TOKEN] [--model M] [--disabled]
        decafclaw trigger enable <id>
        decafclaw trigger disable <id>
        decafclaw trigger runs [--limit N]
        decafclaw trigger status

    Firing writes one JSON file into the durable queue under the agent data
    dir; the daemon's dispatcher claims and delivers it. No daemon connection
    is required, so deliveries made while the daemon is offline are delivered
    once it runs.
    """
    import argparse
    import sys

    from .config import load_config

    argv = list(sys.argv[1:] if argv is None else argv)

    config = load_config()

    if not argv or argv[0] not in _SUBCOMMANDS:
        # Bare fire form: decafclaw trigger <id> [message...]
        parser = argparse.ArgumentParser(
            prog="decafclaw trigger",
            description="Fire an external trigger (or manage trigger definitions).",
        )
        parser.add_argument("id", help="Trigger id (or a subcommand: list, add, enable, disable, fire, runs, status).")
        parser.add_argument("message", nargs="*", help="Message text; read from stdin when omitted.")
        ns = parser.parse_args(argv)
        message = " ".join(ns.message).strip()
        if not message:
            if sys.stdin.isatty():
                print("[error: no message; pass it as an argument or pipe it on stdin]", file=sys.stderr)
                return 2
            message = sys.stdin.read().strip()
        return _cmd_fire(config, ns.id, message)

    command = argv[0]
    rest = argv[1:]

    if command == "list":
        return _cmd_list(config)

    if command == "add":
        parser = argparse.ArgumentParser(prog="decafclaw trigger add", description="Add a trigger definition.")
        parser.add_argument("id")
        parser.add_argument("--conv", default=None, help="Bind to an existing conversation id.")
        parser.add_argument("--title", default="", help="Title for the dedicated session conversation.")
        parser.add_argument("--token", default=None, help="Per-trigger webhook bearer token (enables the webhook).")
        parser.add_argument("--model", default=None, help="Pin the conversation model for trigger turns.")
        parser.add_argument("--disabled", action="store_true", help="Add in disabled state.")
        ns = parser.parse_args(rest)
        return _cmd_add(config, ns)

    if command in ("enable", "disable"):
        parser = argparse.ArgumentParser(prog=f"decafclaw trigger {command}")
        parser.add_argument("id")
        ns = parser.parse_args(rest)
        return _cmd_set_enabled(config, ns.id, enabled=(command == "enable"))

    if command == "fire":
        parser = argparse.ArgumentParser(prog="decafclaw trigger fire", description="Fire a trigger.")
        parser.add_argument("id")
        parser.add_argument("message", nargs="*", help="Message text; read from stdin when omitted.")
        ns = parser.parse_args(rest)
        message = " ".join(ns.message).strip()
        if not message:
            if sys.stdin.isatty():
                print("[error: no message; pass it as an argument or pipe it on stdin]", file=sys.stderr)
                return 2
            message = sys.stdin.read().strip()
        return _cmd_fire(config, ns.id, message)

    if command == "runs":
        parser = argparse.ArgumentParser(prog="decafclaw trigger runs", description="Show recent run audit entries.")
        parser.add_argument("--limit", type=int, default=20)
        ns = parser.parse_args(rest)
        return _cmd_runs(config, ns.limit)

    # status
    return _cmd_status(config)
