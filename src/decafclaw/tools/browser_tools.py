"""On-demand browser page-sensing tools (#2152).

``browser_get_active_tab`` and ``browser_read_selection`` query the DecafClaw
browser extension over the local sensory bridge (:mod:`decafclaw.browser_bridge`).
Reads are strictly user-prompted or tool-initiated: the extension keeps an
ephemeral active-tab buffer client-side and answers only these requests —
there is no passive keystroke or form tracking anywhere in the chain.
"""

import logging
from typing import TYPE_CHECKING

from ..browser_bridge import (
    BrowserBridgeError,
    BrowserDisconnectedError,
    BrowserTimeoutError,
    NoBrowserClientError,
    get_browser_bridge,
)
from ..media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Cap on the readable-text excerpt handed to the model. The extension already
# sends an excerpt; this bounds what one tab can put into context.
_MAX_TEXT_CHARS = 20_000
# Cap on the anchor context around a selection (one line of prose each way).
_MAX_ANCHOR_CHARS = 300

_NO_CLIENT_TEXT = (
    "[error: no browser extension is connected to the DecafClaw bridge. Page-sensing "
    "tools need the DecafClaw browser extension running and connected to "
    "/ws/browser (open its side panel, or check its bridge settings). Do not retry "
    "in a loop — tell the user the extension is not connected.]"
)


def _cap(text: str, limit: int) -> tuple[str, bool]:
    """Clamp ``text`` to ``limit`` chars, reporting whether it was truncated."""
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n[truncated at {limit} chars]", True


def _timeout_of(ctx: "Context") -> float:
    return ctx.config.http.browser_bridge_timeout_sec


async def _request(ctx: "Context", method: str) -> dict | ToolResult:
    """Run one bridge request, mapping bridge failures to error ToolResults.

    Returns the extension's result dict, or a ToolResult the caller should
    return as-is (checked with ``isinstance``).
    """
    bridge = get_browser_bridge()
    if bridge is None:
        return ToolResult(text=_NO_CLIENT_TEXT)
    timeout = _timeout_of(ctx)
    try:
        return await bridge.request(method, timeout=timeout)
    except NoBrowserClientError:
        return ToolResult(text=_NO_CLIENT_TEXT)
    except BrowserTimeoutError as e:
        return ToolResult(
            text=(
                f"[error: {e}. The browser extension may be busy or its tab may have "
                "closed. Tell the user, and only retry once if they confirm the page "
                "is still open.]"
            )
        )
    except BrowserDisconnectedError as e:
        return ToolResult(text=f"[error: {e} while waiting for the page context.]")
    except BrowserBridgeError as e:
        return ToolResult(text=f"[error: the browser extension reported: {e}]")


async def tool_browser_get_active_tab(ctx: "Context") -> str | ToolResult:
    """Read the page the user is currently viewing in their browser."""
    result = await _request(ctx, "get_active_tab")
    if isinstance(result, ToolResult):
        return result
    assert isinstance(result, dict)

    url = str(result.get("url") or "").strip()
    title = str(result.get("title") or "").strip()
    byline = str(result.get("byline") or "").strip()
    published = str(result.get("published_date") or "").strip()
    description = str(result.get("description") or "").strip()
    text = str(result.get("text") or "")

    lines = ["Active browser tab:"]
    lines.append(f"URL: {url or '(unknown)'}")
    if title:
        lines.append(f"Title: {title}")
    if byline:
        lines.append(f"Byline: {byline}")
    if published:
        lines.append(f"Published: {published}")
    if description:
        lines.append(f"Description: {description}")
    truncated = False
    if text.strip():
        text, truncated = _cap(text.strip(), _MAX_TEXT_CHARS)
        lines.append("")
        lines.append("Page text (readable excerpt):")
        lines.append(text)

    data = {
        "status": "ok",
        "url": url or None,
        "title": title or None,
        "byline": byline or None,
        "published_date": published or None,
        "description": description or None,
        "text_chars": len(text),
        "truncated": truncated,
    }
    return ToolResult(
        text="\n".join(lines),
        data=data,
        display_short_text=title or url or "active tab",
    )


async def tool_browser_read_selection(ctx: "Context") -> str | ToolResult:
    """Read the text the user has selected in their browser."""
    result = await _request(ctx, "read_selection")
    if isinstance(result, ToolResult):
        return result
    assert isinstance(result, dict)

    text = str(result.get("text") or "").strip()
    url = str(result.get("url") or "").strip()
    title = str(result.get("title") or "").strip()
    if not text:
        return ToolResult(
            text="No text is currently selected in the active browser tab.",
            data={"status": "no_selection", "url": url or None, "title": title or None},
            display_short_text="no selection",
        )

    before = str(result.get("before") or "").strip()
    after = str(result.get("after") or "").strip()
    before, before_cut = _cap(before, _MAX_ANCHOR_CHARS) if before else ("", False)
    after, after_cut = _cap(after, _MAX_ANCHOR_CHARS) if after else ("", False)

    lines = ["Selected text:", text]
    if before or after:
        lines.append("")
        lines.append("Anchor context:")
        if before:
            lines.append(f"…{before}")
        if after:
            lines.append(f"{after}…")
    source = " — ".join(part for part in (title, url) if part)
    if source:
        lines.append("")
        lines.append(f"(Source: {source})")

    data = {
        "status": "ok",
        "selected_chars": len(text),
        "url": url or None,
        "title": title or None,
        "anchor_truncated": before_cut or after_cut,
    }
    return ToolResult(
        text="\n".join(lines),
        data=data,
        display_short_text=f"selection · {len(text)} chars",
    )


BROWSER_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "summary": "Read the page the user is viewing in their browser.",
        "function": {
            "name": "browser_get_active_tab",
            "description": (
                "Read the page the user is currently viewing in their own browser, via "
                "the DecafClaw browser extension's local sensory bridge. Returns the "
                "active tab's URL, title, metadata (description, byline, published "
                "date), and a readable-text excerpt of the page. Use when the user "
                "refers to what they are looking at — 'summarize this page', 'what am "
                "I reading', 'explain this article' — without pasting a URL. For URLs "
                "the user types or pastes, use web_fetch or the tabstack tools instead. "
                "Reads are strictly on-demand: nothing is tracked passively. Returns an "
                "error when no browser extension is connected."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "priority": "low",
        "summary": "Read text the user selected in their browser.",
        "function": {
            "name": "browser_read_selection",
            "description": (
                "Read the text the user has highlighted/selected in their browser, via "
                "the DecafClaw browser extension's local sensory bridge. Returns the "
                "selected snippet plus the anchor text surrounding it and the tab's "
                "URL/title. Use when the user asks about text they selected — 'explain "
                "this paragraph', 'what does this mean', 'translate what I highlighted'. "
                "If nothing is selected, the result says so; ask the user to highlight "
                "the passage. For unselected pages use browser_get_active_tab; for "
                "pasted URLs use web_fetch. Returns an error when no browser extension "
                "is connected."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

BROWSER_TOOLS = {
    "browser_get_active_tab": tool_browser_get_active_tab,
    "browser_read_selection": tool_browser_read_selection,
}
