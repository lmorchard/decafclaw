"""Mattermost direct-message channel adapter for notifications.

Subscribes to the ``notification_created`` and ``ask_created`` event bus
events. When a record clears the configured ``min_priority`` threshold,
formats a short markdown DM and hands off delivery to
``MattermostClient.post_direct_message`` via an ``asyncio.create_task``
so the publishing ``notify()`` call doesn't wait on network I/O. An ask
is DM'd as question + context + answer-page link (#2407); a deferred
channel arms ``escalate_after_sec`` and cancels when the answer lands.

Wired up at startup from ``runner.py``; delivery failures log at warning
level and are otherwise swallowed — the inbox is the source of truth.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from decafclaw import notifications
from decafclaw.ask_notifications import answer_page_url, ask_context_line
from decafclaw.asks import get_ask_registry
from decafclaw.notification_escalation import EscalationScheduler
from decafclaw.notifications import NotificationRecord

from . import PRIORITY_GLYPH, meets_priority, should_defer

log = logging.getLogger(__name__)


def _format_dm(record: NotificationRecord, base_url: str) -> str:
    """Render a notification as a short markdown DM body.

    Priority glyph + title on the header line, body (if any) on the next
    lines, and an optional link if ``base_url`` is configured and the
    record carries a ``conv_id`` or explicit ``link``.
    """
    glyph = PRIORITY_GLYPH.get(record.priority, "🔔")
    parts = [f"{glyph} **{record.title}**"]
    if record.body:
        parts.append(record.body)
    link = _resolve_link(record, base_url)
    if link:
        parts.append(f"→ <{link}>")
    return "\n".join(parts)


def _resolve_link(record: NotificationRecord, base_url: str) -> str | None:
    """Pick the link URL for a DM, or None."""
    if record.link and (record.link.startswith("http://") or record.link.startswith("https://")):
        return record.link
    if base_url and record.conv_id:
        return f"{base_url.rstrip('/')}/#conv={record.conv_id}"
    return None


async def _deliver_record(config: Any, mm_client: Any, record: NotificationRecord) -> None:
    """Post one notification, resolving the recipient at delivery time."""
    cfg = config.notifications.channels.mattermost_dm
    recipient = cfg.recipient_username
    if not cfg.enabled or not recipient:
        return
    body = _format_dm(record, config.http.base_url)
    try:
        result = await mm_client.post_direct_message(recipient, body)
        if result is None:
            log.warning(
                "Mattermost DM delivery failed: recipient '%s' not found (category=%s priority=%s conv=%s)",
                recipient,
                record.category,
                record.priority,
                record.conv_id or "-",
            )
    except Exception as exc:
        log.warning(
            "Mattermost DM delivery failed (recipient=%s category=%s priority=%s conv=%s): %s",
            recipient,
            record.category,
            record.priority,
            record.conv_id or "-",
            exc,
        )


def format_ask_dm(config: Any, ask: Any) -> str:
    """Render an ask as a short markdown DM body (#2407).

    Question on the header line, context line below it when the asker
    supplied one, and the answer-page link when the callback route is
    reachable (``http.enabled``). Without a usable link the DM degrades
    to text — no dead-end button — and the ask stays answerable from the
    web UI.
    """
    parts = [f"❓ **{ask.question}**"]
    context = ask_context_line(ask)
    if context:
        parts.append(context)
    page = answer_page_url(config, ask)
    if page:
        parts.append(f"→ <{page}>")
    return "\n".join(parts)


async def _deliver_ask(config: Any, mm_client: Any, ask: Any) -> None:
    """Post one ask DM, resolving the recipient at delivery time."""
    cfg = config.notifications.channels.mattermost_dm
    recipient = cfg.recipient_username
    if not cfg.enabled or not recipient:
        return
    body = format_ask_dm(config, ask)
    try:
        result = await mm_client.post_direct_message(recipient, body)
        if result is None:
            log.warning(
                "Mattermost DM ask delivery failed: recipient '%s' not found (ask=%s)",
                recipient,
                ask.ask_id,
            )
    except Exception as exc:
        log.warning(
            "Mattermost DM ask delivery failed (recipient=%s ask=%s): %s",
            recipient,
            ask.ask_id,
            exc,
        )


def make_mattermost_dm_adapter(
    config: Any,
    mm_client: Any,
    scheduler: EscalationScheduler | None = None,
) -> Callable[[dict], Awaitable[None]]:
    """Return an event-bus handler that DMs notifications to a Mattermost user.

    The returned coroutine is what ``event_bus.subscribe(...)`` expects.
    Closes over ``config`` and ``mm_client`` so the handler has everything
    it needs without a lookup at event-fire time. All config fields
    (recipient, min_priority, base_url) are resolved **per event** from
    the live ``config`` object so in-process config mutations take effect
    on the next notification — config-file edits still require a
    restart, since there's no file-reload mechanism today.
    """

    async def deliver_deferred(payload: dict) -> None:
        record = notifications.find_record(config, str(payload.get("record_id", "")))
        if record is None:
            log.info("Deferred Mattermost DM dropped: inbox record %r no longer live", payload.get("record_id"))
            return
        if notifications.is_read(config, record.id):
            log.info("Deferred Mattermost DM cancelled: record %s was read", record.id)
            return
        await _deliver_record(config, mm_client, record)

    async def deliver_deferred_ask(payload: dict) -> None:
        """Deferred ask push: rebuild from the live registry, then deliver.

        After a restart the registry is empty and the push drops rather
        than buzzing with a dead page link; a terminal ask drops too.
        """
        ask = get_ask_registry().get(str(payload.get("ask_id", "")))
        if ask is None:
            log.info("Deferred Mattermost DM ask dropped: ask %r no longer live", payload.get("ask_id"))
            return
        if ask.terminal:
            log.info("Deferred Mattermost DM ask cancelled: ask %s already resolved", ask.ask_id)
            return
        await _deliver_ask(config, mm_client, ask)

    if scheduler is not None:
        scheduler.register("mattermost_dm", deliver_deferred)
        scheduler.register("mattermost_dm_ask", deliver_deferred_ask)

    async def handle(event: dict) -> None:
        event_type = event.get("type")
        if event_type not in ("notification_created", "ask_created"):
            return
        # Resolve all config per event so delivery and filtering see the
        # same values — avoids split-brain if `recipient_username` is
        # mutated in-process between construction and dispatch.
        cfg = config.notifications.channels.mattermost_dm
        recipient = cfg.recipient_username
        if not cfg.enabled or not recipient:
            return
        if event_type == "ask_created":
            ask = get_ask_registry().get(str(event.get("ask_id", "")))
            if ask is None:
                log.info("ask_created for unknown ask %r; nothing to deliver", event.get("ask_id"))
                return
            if scheduler is not None and cfg.delivery == "deferred":
                scheduler.arm("mattermost_dm_ask", ask.ask_id, cfg.escalate_after_sec, {"ask_id": ask.ask_id})
                return
            # Fire-and-forget — don't make the asking turn wait on MM I/O.
            asyncio.create_task(_deliver_ask(config, mm_client, ask))
            return
        record = NotificationRecord.from_dict(event["record"])
        if not meets_priority(record.priority, cfg.min_priority):
            return
        if scheduler is not None and should_defer(cfg, record):
            scheduler.arm("mattermost_dm", record.id, cfg.escalate_after_sec, {"record_id": record.id})
            return
        # Fire-and-forget — don't make notify() wait on Mattermost I/O.
        asyncio.create_task(_deliver_record(config, mm_client, record))

    return handle
