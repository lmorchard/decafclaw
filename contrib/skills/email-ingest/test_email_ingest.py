"""Tests for the contrib email-ingest skill."""

from __future__ import annotations

import email
import importlib.util
import json
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from decafclaw.media import ToolResult

_THIS_DIR = Path(__file__).parent
_tools_spec = importlib.util.spec_from_file_location("contrib_email_ingest_tools", _THIS_DIR / "tools.py")
assert _tools_spec is not None and _tools_spec.loader is not None
tools = importlib.util.module_from_spec(_tools_spec)
_tools_spec.loader.exec_module(tools)

SkillConfig = tools.SkillConfig
init = tools.init
email_ingest_sync = tools.email_ingest_sync
_html_to_markdown = tools._html_to_markdown
_extract_summary = tools._extract_summary
_sanitize_title = tools._sanitize_title


def test_html_to_markdown_basic():
    raw_html = """
    <html>
      <head><title>Ignore</title></head>
      <body>
        <h1>Headline</h1>
        <p>This is a <strong>test</strong> paragraph with <a href="https://example.com">a link</a>.</p>
        <img src="https://tracker.com/pixel.gif" width="1" height="1" />
      </body>
    </html>
    """
    md = _html_to_markdown(raw_html)
    assert "# Headline" in md
    assert "**test**" in md
    assert "[a link](https://example.com)" in md
    assert "tracker.com" not in md


def test_extract_summary():
    body = """
    # Big Title

    Read online: https://example.com/view

    This is the first real sentence explaining the topic of the newsletter.
    Another line of content.
    """
    summary = _extract_summary(body)
    assert "This is the first real sentence" in summary


def test_sanitize_title():
    raw = 'Issue #42: "What is next?" | The Future <Special> [lmorchard/decafclaw] \\path'
    cleaned = _sanitize_title(raw)
    assert ":" not in cleaned
    assert '"' not in cleaned
    assert "|" not in cleaned
    assert "<" not in cleaned
    assert ">" not in cleaned
    assert "/" not in cleaned
    assert "\\" not in cleaned
    assert "Issue #42 - What is next - The Future - Special - [lmorchard - decafclaw] - path" == cleaned


@pytest.mark.asyncio
async def test_email_ingest_sync_missing_credentials(ctx):
    init(ctx.config, SkillConfig())
    res = await email_ingest_sync(ctx)
    assert not res.data["ok"]
    assert res.data["error"] == "missing_credentials"


@pytest.mark.asyncio
async def test_email_ingest_sync_end_to_end(ctx, tmp_path):
    # Configure mock credentials
    skill_cfg = SkillConfig(
        imap_host="imap.example.com",
        imap_username="user@example.com",
        imap_password="secretpassword",
        folder="Agent/Inbox",
        output_folder="agent/pages/newsletters",
    )
    init(ctx.config, skill_cfg)

    # Prepare sample email
    msg = EmailMessage()
    msg["Subject"] = "Sample Newsletter #1"
    msg["From"] = "Author <author@example.com>"
    msg["Date"] = "Mon, 01 Dec 2026 10:00:00 +0000"
    msg.set_content("Hello from the plain text newsletter.\n\nEnjoy the issue!")
    msg.add_alternative("<p>Hello from the <b>HTML</b> newsletter.<br>Enjoy the issue!</p>", subtype="html")
    raw_bytes = msg.as_bytes()

    mock_client = MagicMock()
    mock_client.select.return_value = ("OK", [b"1"])
    mock_client.status.return_value = ("OK", [b'("Agent/Inbox" (UIDVALIDITY 12345))'])
    mock_client.uid.side_effect = [
        ("OK", [b"101"]),  # SEARCH
        ("OK", [(b"1 (RFC822 {100}", raw_bytes)]),  # FETCH
        ("OK", [b"STORE"]),  # STORE \Seen
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_client):
        res = await email_ingest_sync(ctx)

    assert res.data["ok"]
    assert res.data["count"] == 1
    assert "Sample Newsletter #1" in res.text

    vault_root = Path(ctx.config.vault_root)
    page_path = vault_root / "agent/pages/newsletters/2026-12-01 - Sample Newsletter #1.md"
    assert page_path.exists()
    content = page_path.read_text(encoding="utf-8")
    assert "Author <author@example.com>" in content
    assert "**HTML**" in content
    assert "uid: 101" in content

    # Check state file
    workspace_root = Path(ctx.config.workspace_path)
    state_file = workspace_root / "skill-state" / "email-ingest" / "state.json"
    assert state_file.exists()
    state_data = json.loads(state_file.read_text(encoding="utf-8"))
    assert state_data["Agent/Inbox"]["last_seen_uid"] == 101
    assert state_data["Agent/Inbox"]["uidvalidity"] == 12345
