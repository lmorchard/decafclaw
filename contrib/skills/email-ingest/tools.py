import email
import html
import imaplib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from email import policy
from email.header import decode_header
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from bs4.element import NavigableString, Tag

from decafclaw.media import ToolResult
from decafclaw.skill_state import skill_state

logger = logging.getLogger(__name__)


@dataclass
class SkillConfig:
    """Configuration for the email-ingest skill."""

    imap_host: str = field(default="", metadata={"env_alias": "IMAP_HOST"})
    imap_port: int = field(default=993, metadata={"env_alias": "IMAP_PORT"})
    imap_username: str = field(default="", metadata={"secret": True, "env_alias": "IMAP_USERNAME"})
    imap_password: str = field(default="", metadata={"secret": True, "env_alias": "IMAP_PASSWORD"})
    folder: str = field(default="Agent/Inbox", metadata={"env_alias": "IMAP_FOLDER"})
    output_folder: str = field(default="agent/pages/newsletters", metadata={"env_alias": "EMAIL_OUTPUT_FOLDER"})


_skill_config = skill_state(SkillConfig())


def init(config: Any, skill_config: SkillConfig) -> None:
    """Store the resolved skill config. Called by the skill loader on activation."""
    _skill_config.init(skill_config)


def _decode_str(val: str | bytes | None) -> str:
    if not val:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    parts = decode_header(val)
    out = []
    for text, enc in parts:
        if isinstance(text, bytes):
            out.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(text))
    return "".join(out)


def _slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text)
    return text.strip("-")[:80]


def _html_to_markdown(html_content: str) -> str:
    soup = BeautifulSoup(html_content, "html.parser")

    for tag in soup(["script", "style", "head", "title", "meta", "noscript", "svg", "button"]):
        tag.decompose()

    # Drop tracking pixels / tiny images
    for img in soup.find_all("img"):
        src = str(img.get("src") or "")
        width = str(img.get("width") or "")
        height = str(img.get("height") or "")
        if width in ("0", "1") or height in ("0", "1") or "pixel" in src.lower() or "tracker" in src.lower():
            img.decompose()

    def process_node(node: Any) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""

        name = node.name.lower()
        if name in ("html", "body", "[document]"):
            return "".join(process_node(child) for child in node.children)

        inner = "".join(process_node(child) for child in node.children)

        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(name[1])
            return f"\n\n{'#' * level} {inner.strip()}\n\n"
        if name == "p":
            return f"\n\n{inner.strip()}\n\n"
        if name == "br":
            return "\n"
        if name == "hr":
            return "\n\n---\n\n"
        if name in ("strong", "b"):
            s = inner.strip()
            return f"**{s}**" if s else ""
        if name in ("em", "i"):
            s = inner.strip()
            return f"*{s}*" if s else ""
        if name == "a":
            href = str(node.get("href") or "").strip()
            text = inner.strip()
            if not text:
                return ""
            if href and not href.startswith("mailto:"):
                return f"[{text}]({href})"
            return text
        if name in ("ul", "ol"):
            return f"\n{inner}\n"
        if name == "li":
            return f"- {inner.strip()}\n"
        if name == "blockquote":
            lines = inner.strip().splitlines()
            return "\n\n" + "\n".join(f"> {line}" for line in lines) + "\n\n"
        if name in ("div", "section", "article", "table", "tr"):
            return f"\n{inner}\n"
        if name in ("td", "th"):
            return f" {inner.strip()} "

        return inner

    md = process_node(soup)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def _extract_body_markdown(msg: EmailMessage) -> str:
    html_part = None
    text_part = None

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            cdisp = str(part.get("Content-Disposition", ""))
            if "attachment" in cdisp:
                continue
            if ctype == "text/html" and html_part is None:
                html_part = part
            elif ctype == "text/plain" and text_part is None:
                text_part = part
    else:
        ctype = msg.get_content_type()
        if ctype == "text/html":
            html_part = msg
        elif ctype == "text/plain":
            text_part = msg

    if html_part:
        try:
            payload = html_part.get_payload(decode=True)
            charset = html_part.get_content_charset() or "utf-8"
            if isinstance(payload, bytes):
                raw_html = payload.decode(charset, errors="replace")
            else:
                raw_html = str(payload or "")
            return _html_to_markdown(raw_html)
        except Exception as e:
            logger.debug(f"Failed to parse HTML part: {e}")

    if text_part:
        try:
            payload = text_part.get_payload(decode=True)
            charset = text_part.get_content_charset() or "utf-8"
            if isinstance(payload, bytes):
                return payload.decode(charset, errors="replace").strip()
            return str(payload or "").strip()
        except Exception as e:
            logger.debug(f"Failed to parse text part: {e}")

    return ""


def _extract_summary(body_md: str) -> str:
    lines = [
        raw_line.strip()
        for raw_line in body_md.splitlines()
        if raw_line.strip()
        and not raw_line.startswith("#")
        and not raw_line.startswith("!")
        and not raw_line.startswith("---")
    ]
    for line in lines:
        cleaned = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", line)
        cleaned = re.sub(r"[*_`]", "", cleaned).strip()
        cleaned_lower = cleaned.lower()
        if (
            len(cleaned) >= 15
            and not cleaned_lower.startswith("read online")
            and not cleaned_lower.startswith("view in browser")
            and not cleaned_lower.startswith("http://")
            and not cleaned_lower.startswith("https://")
            and not cleaned_lower == "html"
        ):
            if len(cleaned) > 250:
                return cleaned[:247].rsplit(" ", 1)[0] + "..."
            return cleaned
    return lines[0][:200] if lines else "No summary available."


def _parse_date(msg_date: str) -> str:
    if not msg_date:
        import datetime

        return datetime.date.today().isoformat()
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(msg_date)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        import datetime

        return datetime.date.today().isoformat()


def _sanitize_title(title: str) -> str:
    for ch in [":", "?", "*", '"', "<", ">", "|", "/", "\\"]:
        title = title.replace(ch, " - ")
    title = re.sub(r"(?:\s*-\s*)+", " - ", title)
    title = re.sub(r"\s+", " ", title).strip(" -")
    return title or "Untitled Email"


# --- Auth-material scrubbing (pre-write, deterministic, zero-LLM) -----------
#
# Inboxes routinely contain one-time passcodes, magic login links, and
# password-reset URLs. Persisting raw auth tokens into the vault creates a
# credential-escalation path if an email or downstream prompt injection
# reaches model context, so scrub them before the page is written (#2661).

# Path segments marking password-reset / magic-login / verification URLs.
_AUTH_URL_PATH_RE = re.compile(
    r"(?:reset[-_]?password|password[-_]?reset|magic[-_]?link|one[-_]?time|\botp\b"
    r"|verify|verification|sign[-_]?in|confirm[-_]?email|activate[-_]?account)",
    re.IGNORECASE,
)
# Query parameters carrying tokens or one-time codes (token=, code=, otp=, ...).
_AUTH_URL_QUERY_RE = re.compile(r"[?&][a-z0-9_]*(?:token|otp|code|magic|verify|secret)[a-z0-9_]*=", re.IGNORECASE)
# Markdown links produced by _html_to_markdown: [text](url)
_MD_AUTH_LINK_RE = re.compile(r"\[([^\]\n]*)\]\((https?://[^)\s]+)\)")
# Bare URLs in plain-text bodies (stops at markdown/quote delimiters).
_BARE_URL_RE = re.compile(r"""https?://[^\s<>()\[\]"']+""")
# Context terms that make a nearby 6-8 digit run an OTP rather than noise.
_OTP_CONTEXT_RE = re.compile(
    r"(?:verification\s+code|security\s+code|login\s+code|auth(?:\s+|\-)code"
    r"|one[-\s]?time|passcode|\botp\b|2fa|two[-\s]factor)",
    re.IGNORECASE,
)
# Standalone 6-8 digit runs; skips #123456-style issue refs and longer numbers.
_OTP_CODE_RE = re.compile(r"(?<![\d#])(\d{6,8})(?!\d)")
_OTP_WINDOW = 80


def _is_auth_url(url: str) -> bool:
    """True when a URL's path or query looks like auth material."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(_AUTH_URL_PATH_RE.search(parts.path) or _AUTH_URL_QUERY_RE.search("?" + parts.query))


def _scrub_auth_links(text: str) -> tuple[str, int]:
    """Replace password-reset / magic-login / token-bearing URLs with a placeholder."""
    count = 0

    def _md_link_cb(m: re.Match[str]) -> str:
        nonlocal count
        if _is_auth_url(m.group(2)):
            count += 1
            return "[REDACTED_AUTH_LINK]"
        return m.group(0)

    text = _MD_AUTH_LINK_RE.sub(_md_link_cb, text)

    def _bare_url_cb(m: re.Match[str]) -> str:
        nonlocal count
        url = m.group(0).rstrip(".,;:!?")
        if url and _is_auth_url(url):
            count += 1
            return "[REDACTED_AUTH_LINK]"
        return m.group(0)

    text = _BARE_URL_RE.sub(_bare_url_cb, text)
    return text, count


def _scrub_otps(text: str) -> tuple[str, int]:
    """Replace 6-8 digit codes that appear near auth context terms."""
    count = 0

    def _otp_cb(m: re.Match[str]) -> str:
        nonlocal count
        start, end = m.span(1)
        window = text[max(0, start - _OTP_WINDOW) : end + _OTP_WINDOW]
        if _OTP_CONTEXT_RE.search(window):
            count += 1
            return "[REDACTED_OTP]"
        return m.group(0)

    return _OTP_CODE_RE.sub(_otp_cb, text), count


def _scrub_auth_tokens(text: str) -> tuple[str, int]:
    """Deterministically strip auth material from email text before vault writes.

    Returns ``(scrubbed_text, redacted_count)`` where ``redacted_count`` is the
    number of replaced auth URLs and OTP codes (0 for benign mail).
    """
    if not text:
        return text, 0
    text, link_count = _scrub_auth_links(text)
    text, otp_count = _scrub_otps(text)
    return text, link_count + otp_count


def _redaction_frontmatter_line(redacted_count: int) -> str:
    """Frontmatter line proving scrubbing ran: the count only, never secret material."""
    if redacted_count <= 0:
        return ""
    return f"redacted_auth_items: {redacted_count}\n"


async def email_ingest_sync(
    ctx: Any,
    folder: str | None = None,
    limit: int = 20,
    mark_seen: bool = True,
) -> ToolResult:
    """Connect to IMAP, fetch unprocessed emails from folder, and write pages to the vault."""
    cfg = _skill_config
    target_folder = folder or cfg.folder or "Agent/Inbox"
    output_folder = cfg.output_folder or "agent/pages/newsletters"

    host = cfg.imap_host
    port = cfg.imap_port or 993
    user = cfg.imap_username
    password = cfg.imap_password

    # Fallback to ctx.config.env / os.environ if empty in SkillConfig
    env = getattr(ctx.config, "env", {})
    if not host:
        host = env.get("IMAP_HOST") or os.environ.get("IMAP_HOST", "")
    if not user:
        user = env.get("IMAP_USERNAME") or os.environ.get("IMAP_USERNAME", "")
    if not password:
        password = env.get("IMAP_PASSWORD") or os.environ.get("IMAP_PASSWORD", "")

    if not host or not user or not password:
        return ToolResult(
            text="IMAP credentials missing. Configure IMAP_HOST, IMAP_USERNAME, and IMAP_PASSWORD in config or env.",
            data={"ok": False, "error": "missing_credentials"},
        )

    # State file setup
    workspace_root = Path(getattr(ctx.config, "workspace_path", "."))
    state_dir = workspace_root / "skill-state" / "email-ingest"
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "state.json"

    state: dict[str, Any] = {}
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}

    folder_state = state.get(target_folder, {})
    last_uidvalidity = folder_state.get("uidvalidity")
    last_seen_uid = folder_state.get("last_seen_uid", 0)

    try:
        client = imaplib.IMAP4_SSL(host, port)
        client.login(user, password)
    except Exception as e:
        return ToolResult(
            text=f"Failed to connect to IMAP server {host}:{port}: {e}",
            data={"ok": False, "error": str(e)},
        )

    try:
        # Select target mailbox
        res, data = client.select(f'"{target_folder}"')
        if res != "OK":
            return ToolResult(
                text=f"Failed to select folder '{target_folder}': {data}",
                data={"ok": False, "error": f"select_failed: {data}"},
            )

        # Check UIDVALIDITY
        res, data = client.status(f'"{target_folder}"', "(UIDVALIDITY)")
        current_uidvalidity = None
        if res == "OK" and data and data[0]:
            raw_status = data[0]
            if isinstance(raw_status, bytes):
                raw_status = raw_status.decode("utf-8", errors="replace")
            match = re.search(r"UIDVALIDITY\s+(\d+)", str(raw_status))
            if match:
                current_uidvalidity = int(match.group(1))

        if current_uidvalidity is not None and last_uidvalidity != current_uidvalidity:
            last_seen_uid = 0
            last_uidvalidity = current_uidvalidity

        # Search for UIDs
        if last_seen_uid > 0:
            search_crit = f"UID {last_seen_uid + 1}:*"
        else:
            search_crit = "ALL"

        res, data = client.uid("SEARCH", "ALL" if last_seen_uid <= 0 else search_crit)
        if res != "OK" or not data or not data[0]:
            client.close()
            client.logout()
            return ToolResult(
                text=f"No new messages found in '{target_folder}'.",
                data={"ok": True, "count": 0, "messages": []},
            )

        raw_uids = data[0].split()
        uids = [int(u) for u in raw_uids if int(u) > last_seen_uid]
        uids.sort()

        if not uids:
            client.close()
            client.logout()
            return ToolResult(
                text=f"No new messages found in '{target_folder}' (up to date).",
                data={"ok": True, "count": 0, "messages": []},
            )

        # Apply fetch limit
        fetch_uids = uids[:limit]
        ingested = []
        highest_uid = last_seen_uid

        vault_root = Path(getattr(ctx.config, "vault_root", workspace_root / "vault"))
        out_dir = vault_root / output_folder
        out_dir.mkdir(parents=True, exist_ok=True)

        for uid in fetch_uids:
            res, fetch_data = client.uid("FETCH", str(uid), "(RFC822)")
            if res != "OK" or not fetch_data:
                continue

            raw_bytes = None
            for item in fetch_data:
                if isinstance(item, tuple) and len(item) == 2:
                    raw_bytes = item[1]
                    break

            if not raw_bytes:
                continue

            msg = email.message_from_bytes(raw_bytes, policy=policy.default)
            subject = _decode_str(msg.get("Subject", "Untitled Email"))
            from_addr = _decode_str(msg.get("From", "Unknown Sender"))
            msg_date = msg.get("Date", "")
            iso_date = _parse_date(msg_date)

            body_md = _extract_body_markdown(msg)
            # Scrub auth material before summary extraction and vault write (#2661).
            body_md, redacted_auth_items = _scrub_auth_tokens(body_md)
            summary = _extract_summary(body_md)

            safe_title = _sanitize_title(subject)
            slug = _slugify(safe_title)
            page_filename = f"{iso_date} - {safe_title}.md"
            if len(page_filename) > 120:
                page_filename = f"{iso_date} - {safe_title[:80].strip()} - {slug[:20]}.md"

            rel_page_path = f"{output_folder}/{page_filename}"
            full_page_path = vault_root / rel_page_path

            clean_subject_yaml = safe_title.replace('"', '\\"')
            clean_from_yaml = from_addr.replace('"', '\\"')
            clean_summary_yaml = summary.replace('"', '\\"')
            # Record that scrubbing ran (count only, never the secret material).
            redaction_line = _redaction_frontmatter_line(redacted_auth_items)

            page_content = f"""---
title: "{clean_subject_yaml}"
from: "{clean_from_yaml}"
date: {iso_date}
tags:
  - ingested
  - email
  - newsletter
summary: "{clean_summary_yaml}"
{redaction_line}sources:
  - added_by: email-ingest
    date: {iso_date}
    folder: "{target_folder}"
    uid: {uid}
---

# {safe_title}

- **From:** {from_addr}
- **Date:** {iso_date}
- **Folder:** `{target_folder}`

## Summary
{summary or "No summary available."}

---

## Content

{body_md}
"""

            with open(full_page_path, "w", encoding="utf-8") as pf:
                pf.write(page_content)

            # Re-index page into decafclaw memory/embeddings if helper available
            vault = getattr(ctx, "vault", None)
            if vault is not None and hasattr(vault, "index_page"):
                try:
                    await vault.index_page(rel_page_path)
                except Exception as ie:
                    logger.debug(f"Failed to index vault page: {ie}")

            if mark_seen:
                client.uid("STORE", str(uid), "+FLAGS", "(\\Seen)")

            ingested.append(
                {
                    "uid": uid,
                    "title": safe_title,
                    "from": from_addr,
                    "date": iso_date,
                    "page": rel_page_path,
                }
            )
            highest_uid = max(highest_uid, uid)

        # Update state file
        folder_state["uidvalidity"] = current_uidvalidity
        folder_state["last_seen_uid"] = highest_uid
        state[target_folder] = folder_state

        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)

        client.close()
        client.logout()

        lines = [f"Ingested {len(ingested)} message(s) from '{target_folder}':"]
        for item in ingested:
            lines.append(f"- [[{item['page']}|{item['title']}]] from {item['from']} ({item['date']})")

        return ToolResult(
            text="\n".join(lines),
            data={"ok": True, "count": len(ingested), "messages": ingested},
        )

    except Exception as e:
        try:
            client.close()
            client.logout()
        except Exception:
            pass
        logger.exception("Error during IMAP sync")
        return ToolResult(
            text=f"Error syncing emails: {e}",
            data={"ok": False, "error": str(e)},
        )


TOOLS = {
    "email_ingest_sync": email_ingest_sync,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "email_ingest_sync",
            "description": "Sync emails from IMAP folder (default 'Agent/Inbox'), convert to markdown, and save to vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "IMAP mailbox folder to inspect (default: configured folder or 'Agent/Inbox')",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max messages to ingest in one batch (default: 20)",
                    },
                    "mark_seen": {
                        "type": "boolean",
                        "description": "Whether to mark ingested messages as \\Seen (default: true)",
                    },
                },
            },
        },
    }
]


def get_tools(ctx: Any) -> tuple[dict, list]:
    return TOOLS, TOOL_DEFINITIONS
