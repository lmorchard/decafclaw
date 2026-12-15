"""Ask delivery for the notification channels (#2407).

An ask is a question a human must answer, and the channels that can
*reach* a human away from a keyboard are the interrupting ones (ntfy
push, Mattermost DM, email). The settled design: the push carries one
"Answer" affordance that opens the ask's answer page — never inline
option buttons.

Why a page and not inline options:

- ntfy clients render ~3 inline actions; ask panels routinely have 3
  *plus* free text.
- Only a page can render *"stale — here is the new question"*.
- A ``destructive`` option needs a confirm step, which needs somewhere
  to live.
- #1795 proved inline ``action=http`` buttons break on the desktop web
  client (mixed content, then CORS, then Private Network Access). A
  page served by the callback server POSTs same-origin and dodges all
  three.

Escalation mirrors the approval flow (#1664): the ask is surfaced
immediately where a human may already be looking (a live web UI via the
``/api/asks`` read API), a ``delivery: "deferred"`` channel waits
``escalate_after_sec`` before pushing, and answering anywhere cancels
the armed escalation by ``ask_id`` —
:func:`decafclaw.notification_escalation.cancel_escalations`, called
from the ask registry's resolve/timeout paths so *every* resolution
path cancels.

A channel without a usable link (``http.enabled`` off) degrades to
text — no dead-end button — and the ask stays answerable from the web
UI.
"""

from __future__ import annotations

from typing import Any

# Same urgency class as a confirmation (ntfy scale 1-5, 3 = default):
# an ask is a decision request, not a routine summary. The ntfy config's
# ``confirmation_priority`` governs both; the fallback keeps this module
# independent of any one channel's config shape.
DEFAULT_PRIORITY = 3

# The message line when an ask carries no context.
DEFAULT_MESSAGE = "The agent is waiting for your answer."


def answer_page_url(config: Any, ask: Any) -> str:
    """The answer-page URL for ``ask``, or ``""`` when no page can be reached.

    The URL carries one option token: the page renders *every* option as
    a POST button, so any live token opens it. Empty when
    ``http.enabled`` is false — without the callback server the link
    would dead-end, and a dead-end button is worse than no button.
    """
    if not config.http.enabled:
        return ""
    token = next(iter(ask.tokens), "")
    if not token:
        return ""
    return f"{config.http_callback_base}/actions/answer?token={token}"


def ask_context_line(ask: Any) -> str:
    """The ask's context values joined into one line, or ``""`` when empty.

    The asker normalizes its state into ``context``; this module does not
    guess at keys, it renders whatever values are there, in order.
    """
    parts = []
    for value in (getattr(ask, "context", None) or {}).values():
        text = str(value).strip()
        if text:
            parts.append(text)
    return " · ".join(parts)


def build_ask_payload(config: Any, ask: Any) -> dict:
    """Render an ask as an ntfy JSON publish payload.

    Shape per the settled design: title = question, message = context
    line, one ``view`` action opening the answer page. No inline option
    buttons. Without ``http.enabled`` the payload degrades to text (no
    ``actions``, no ``click``).
    """
    cfg = config.notifications.channels.ntfy
    payload: dict[str, Any] = {
        "topic": cfg.topic.strip(),
        "title": ask.question,
        "message": ask_context_line(ask) or DEFAULT_MESSAGE,
        "priority": getattr(cfg, "confirmation_priority", DEFAULT_PRIORITY),
        "tags": ["question"],
    }
    page = answer_page_url(config, ask)
    if page:
        payload["actions"] = [{"action": "view", "label": "Answer", "url": page}]
        payload["click"] = page
    return payload
