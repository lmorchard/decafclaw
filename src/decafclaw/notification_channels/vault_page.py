"""Vault page notification channel adapter.

Subscribes to ``notification_created`` and ``ask_created`` and appends
each matching record to a daily rollup file under the configured folder
(default ``<vault_root>/agent/pages/notifications/YYYY-MM-DD.md``).

Each entry becomes its own markdown section — subheading + metadata
block + body — so the daily page acts as a browsable, fragment-linkable
audit trail. Pages are plain markdown; they are deliberately NOT
embedded for semantic search (notifications are rolling logs, not
reference material — avoids re-embedding a growing day-page on every
append).

Concurrency is guarded by a per-path ``asyncio.Lock`` (same pattern as
``notifications._locks``) so multiple adapters firing in the same
second can't corrupt the file. Wired up at startup from
``notification_channels.init_notification_channels``; delivery failures
log at warning level and are otherwise swallowed — the inbox is the
source of truth.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from decafclaw.ask_notifications import answer_page_url, ask_context_line
from decafclaw.asks import get_ask_registry
from decafclaw.notifications import NotificationRecord, _parse_iso

from . import PRIORITY_GLYPH, meets_priority

log = logging.getLogger(__name__)


# Per-path locks so concurrent appends to the same daily page serialize.
# Keyed on the str() of the resolved path, mirroring notifications._locks.
_locks: dict[str, asyncio.Lock] = {}

# Folder paths we've already warned about, so a misconfigured folder
# doesn't spam the log once per notification.
_warned_bad_folders: set[str] = set()


def _get_lock(path: Path) -> asyncio.Lock:
    key = str(path)
    if key not in _locks:
        _locks[key] = asyncio.Lock()
    return _locks[key]


def _daily_page_path(config: Any, iso_timestamp: str) -> Path | None:
    """Resolve the daily page path for a notification timestamp.

    Returns None when the configured folder is empty, absolute, contains
    ``..``, or resolves outside the vault root — same sandboxing as the
    vault tools. On success returns ``<vault>/<folder>/YYYY-MM-DD.md``.

    Logs a warning the first time a given bad folder is rejected; stays
    quiet on repeats so a misconfigured channel doesn't spam the log
    per notification.
    """
    folder_cfg = config.notifications.channels.vault_page.folder
    if not folder_cfg:
        return _warn_once_and_none(folder_cfg, "empty")
    if folder_cfg.startswith("/") or ".." in folder_cfg:
        return _warn_once_and_none(folder_cfg, "absolute or contains '..'")

    vault = config.vault_root.resolve()
    folder = (vault / folder_cfg).resolve()
    if not folder.is_relative_to(vault):
        return _warn_once_and_none(folder_cfg, "escapes the vault root")

    try:
        date_part = _parse_iso(iso_timestamp).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        # Malformed timestamp — can't form a filename. Skip rather than
        # write to a fallback that'd be confusing.
        log.warning(
            "Vault page: malformed notification timestamp %r — skipping",
            iso_timestamp,
        )
        return None

    return folder / f"{date_part}.md"


def _warn_once_and_none(folder: str, reason: str) -> None:
    if folder not in _warned_bad_folders:
        log.warning(
            "Vault page: folder %r rejected (%s) — channel is effectively disabled",
            folder,
            reason,
        )
        _warned_bad_folders.add(folder)
    return None


def _format_new_page_header(date_str: str) -> str:
    """Initial contents for a freshly created daily page."""
    return (
        "---\n"
        f'title: "Notifications {date_str}"\n'
        "tags: [notifications, system]\n"
        "---\n\n"
        f"# Notifications — {date_str}\n\n"
    )


def _format_entry(record: NotificationRecord, base_url: str) -> str:
    """Format a single notification as a markdown section.

    Shape::

        ## HH:MM UTC · <glyph> [<category>] <title>

        - priority: <priority>
        - conv_id: <conv_id or —>
        - link: <link or —>

        <body or —>

    Trailing blank line so consecutive appends stay visually separated.
    """
    try:
        dt = _parse_iso(record.timestamp)
        time_str = dt.strftime("%H:%M UTC")
    except (ValueError, TypeError):
        time_str = "??:?? UTC"

    glyph = PRIORITY_GLYPH.get(record.priority, "🔔")
    heading = f"## {time_str} · {glyph} [{record.category}] {record.title}"

    conv_id = record.conv_id or "—"
    link = _resolve_link(record, base_url) or "—"
    body = record.body or "—"

    return f"{heading}\n\n- priority: {record.priority}\n- conv_id: {conv_id}\n- link: {link}\n\n{body}\n\n"


def _resolve_link(record: NotificationRecord, base_url: str) -> str | None:
    """Same resolution rules as the email channel — explicit http(s)
    link wins; else build ``<base_url>/#conv=<conv_id>`` when both are
    available; else None."""
    if record.link and (record.link.startswith("http://") or record.link.startswith("https://")):
        return record.link
    if base_url and record.conv_id:
        return f"{base_url.rstrip('/')}/#conv={record.conv_id}"
    return None


def _format_ask_entry(config: Any, ask: Any) -> str:
    """Format one ask as a markdown section on the daily page (#2407).

    An audit-trail entry: the question, the context line, and the
    answer-page link when the callback route is reachable. No
    interaction — the vault page records that a question was asked.
    """
    try:
        dt = datetime.fromtimestamp(ask.created, tz=timezone.utc)
        time_str = dt.strftime("%H:%M UTC")
    except (ValueError, OSError, OverflowError):
        time_str = "??:?? UTC"

    heading = f"## {time_str} · ❓ [ask] {ask.question}"
    conv_id = ask.conv_id or "—"
    link = answer_page_url(config, ask) or "—"
    context = ask_context_line(ask) or "—"

    return f"{heading}\n\n- ask_id: {ask.ask_id}\n- conv_id: {conv_id}\n- link: {link}\n\n{context}\n\n"


def make_vault_page_adapter(
    config: Any,
) -> Callable[[dict], Awaitable[None]]:
    """Return an event-bus handler that appends notifications to a
    daily vault page.

    Closes over ``config``; all fields (enabled flag, min_priority,
    folder, vault_root, http.base_url) are re-read per event so
    in-process config mutations take effect on the next notification.
    """

    async def _append_entry(path: Path, text: str) -> None:
        """Serialize appends to one daily page under a per-path lock."""
        lock = _get_lock(path)
        async with lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            created_new = not path.exists()
            with path.open("a", encoding="utf-8") as f:
                if created_new:
                    date_str = path.stem  # YYYY-MM-DD
                    f.write(_format_new_page_header(date_str))
                f.write(text)

    async def _deliver(record: NotificationRecord, path: Path, base_url: str) -> None:
        """Background-task write — fire-and-forget from the handler."""
        try:
            await _append_entry(path, _format_entry(record, base_url))
        except Exception as exc:
            log.warning(
                "Vault page delivery failed (path=%s category=%s priority=%s conv=%s): %s",
                path,
                record.category,
                record.priority,
                record.conv_id or "-",
                exc,
            )

    async def _deliver_ask(ask: Any, path: Path) -> None:
        """Background-task write for one ask entry (#2407)."""
        try:
            await _append_entry(path, _format_ask_entry(config, ask))
        except Exception as exc:
            log.warning(
                "Vault page ask delivery failed (path=%s ask=%s): %s",
                path,
                ask.ask_id,
                exc,
            )

    async def handle(event: dict) -> None:
        event_type = event.get("type")
        if event_type not in ("notification_created", "ask_created"):
            return
        ch = config.notifications.channels.vault_page
        if not ch.enabled:
            return
        if event_type == "ask_created":
            ask = get_ask_registry().get(str(event.get("ask_id", "")))
            if ask is None:
                return
            # The daily page is keyed by date; derive it from the ask's
            # creation time (epoch) rather than the event's timestamp.
            iso = datetime.fromtimestamp(ask.created, tz=timezone.utc).isoformat()
            path = _daily_page_path(config, iso)
            if path is None:
                return
            asyncio.create_task(_deliver_ask(ask, path))
            return
        record = NotificationRecord.from_dict(event["record"])
        if not meets_priority(record.priority, ch.min_priority):
            return
        # Folder validity (including emptiness) is checked inside
        # `_daily_page_path`, which emits a one-time warning per bad
        # folder and returns None — the handler stays quiet on repeat.
        path = _daily_page_path(config, record.timestamp)
        if path is None:
            return
        base_url = config.http.base_url
        asyncio.create_task(_deliver(record, path, base_url))

    return handle
