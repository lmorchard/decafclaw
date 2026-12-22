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
_scrub_auth_tokens = tools._scrub_auth_tokens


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


def test_scrub_auth_tokens_redacts_plain_text_auth_urls():
    body = (
        "Hi,\n\n"
        "Reset your password here: https://accounts.example.com/reset-password?token=deadbeefcafe\n\n"
        "Or use your magic link: https://accounts.example.com/magic-link?code=magicxyz99\n\n"
        "Or verify with: https://example.com/verify-email?otp=1\n"
    )
    scrubbed, count = _scrub_auth_tokens(body)
    assert scrubbed.count("[REDACTED_AUTH_LINK]") == 3
    assert "deadbeefcafe" not in scrubbed
    assert "magicxyz99" not in scrubbed
    assert "reset-password" not in scrubbed
    assert "magic-link" not in scrubbed
    assert "verify-email" not in scrubbed
    assert count == 3


def test_scrub_auth_tokens_redacts_html_anchor_urls():
    raw_html = (
        '<p><a href="https://accounts.example.com/magic-link?t=abc">Sign in</a> '
        'or <a href="https://example.com/article/42">read the article</a>.</p>'
    )
    scrubbed, count = _scrub_auth_tokens(_html_to_markdown(raw_html))
    assert "[REDACTED_AUTH_LINK]" in scrubbed
    assert "magic-link" not in scrubbed
    assert "[read the article](https://example.com/article/42)" in scrubbed
    assert count == 1


def test_scrub_auth_tokens_preserves_benign_links():
    body = (
        "This week: https://blog.example.com/2026/12/issue-42 is a deep dive.\n"
        "See https://github.com/lmorchard/decafclaw/issues/2661 for the discussion.\n"
        "Read online: https://example.com/newsletter?utm_source=email&utm_campaign=weekly\n"
    )
    scrubbed, count = _scrub_auth_tokens(body)
    assert scrubbed == body
    assert count == 0


def test_scrub_auth_tokens_redacts_contextual_otps():
    body = (
        "Your verification code is 123456.\n"
        "One-time passcode: 654321 (expires in 10 minutes).\n"
        "Your 2FA login code is 12345678.\n"
        "Security code: 87654321\n"
    )
    scrubbed, count = _scrub_auth_tokens(body)
    assert scrubbed.count("[REDACTED_OTP]") == 4
    assert "123456" not in scrubbed
    assert "654321" not in scrubbed
    assert "12345678" not in scrubbed
    assert "87654321" not in scrubbed
    assert count == 4


def test_scrub_auth_tokens_preserves_non_otp_numbers():
    body = (
        "See issue #123456 for context.\n"
        "Release date: 20261219, price: $123456.78.\n"
        "Order number 987654321098 shipped today.\n"
    )
    scrubbed, count = _scrub_auth_tokens(body)
    assert scrubbed == body
    assert count == 0


def test_scrub_auth_tokens_empty_text():
    scrubbed, count = _scrub_auth_tokens("")
    assert scrubbed == ""
    assert count == 0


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
    # Benign newsletter: no auth scrubbing markers should appear.
    assert "[REDACTED" not in content
    assert "redacted_auth_items" not in content


@pytest.mark.asyncio
async def test_email_ingest_sync_scrubs_auth_email_end_to_end(ctx, tmp_path):
    """Auth emails must not persist OTPs or auth URLs into the vault (#2661)."""
    skill_cfg = SkillConfig(
        imap_host="imap.example.com",
        imap_username="user@example.com",
        imap_password="secretpassword",
        folder="Agent/Inbox",
        output_folder="agent/pages/newsletters",
    )
    init(ctx.config, skill_cfg)

    msg = EmailMessage()
    msg["Subject"] = "Your verification code"
    msg["From"] = "Security <security@example.com>"
    msg["Date"] = "Mon, 14 Dec 2026 09:00:00 +0000"
    msg.set_content(
        "Your verification code is 123456.\n\n"
        "Reset your password: https://accounts.example.com/reset-password?token=deadbeefcafe\n"
    )
    raw_bytes = msg.as_bytes()

    mock_client = MagicMock()
    mock_client.select.return_value = ("OK", [b"1"])
    mock_client.status.return_value = ("OK", [b'("Agent/Inbox" (UIDVALIDITY 12345))'])
    mock_client.uid.side_effect = [
        ("OK", [b"201"]),  # SEARCH
        ("OK", [(b"1 (RFC822 {100}", raw_bytes)]),  # FETCH
        ("OK", [b"STORE"]),  # STORE \Seen
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_client):
        res = await email_ingest_sync(ctx)

    assert res.data["ok"]
    assert res.data["count"] == 1

    vault_root = Path(ctx.config.vault_root)
    page_path = vault_root / "agent/pages/newsletters/2026-12-14 - Your verification code.md"
    assert page_path.exists()
    content = page_path.read_text(encoding="utf-8")
    # Secrets are replaced by placeholders...
    assert "[REDACTED_OTP]" in content
    assert "[REDACTED_AUTH_LINK]" in content
    # ...and the frontmatter records that scrubbing ran.
    assert "redacted_auth_items: 2" in content
    # Raw secret material never reaches the vault page (body, summary, or headers).
    assert "123456" not in content
    assert "deadbeefcafe" not in content
    assert "reset-password" not in content


@pytest.mark.asyncio
async def test_email_ingest_sync_passes_through_benign_notification(ctx, tmp_path):
    """Ordinary notification mail with benign links is persisted untouched (#2661)."""
    skill_cfg = SkillConfig(
        imap_host="imap.example.com",
        imap_username="user@example.com",
        imap_password="secretpassword",
        folder="Agent/Inbox",
        output_folder="agent/pages/newsletters",
    )
    init(ctx.config, skill_cfg)

    msg = EmailMessage()
    msg["Subject"] = "Mentioned in issue #2661"
    msg["From"] = "GitHub <noreply@github.com>"
    msg["Date"] = "Tue, 15 Dec 2026 08:00:00 +0000"
    msg.set_content(
        "You are mentioned in issue #2661.\n\nView it at https://github.com/lmorchard/decafclaw/issues/2661\n"
    )
    raw_bytes = msg.as_bytes()

    mock_client = MagicMock()
    mock_client.select.return_value = ("OK", [b"1"])
    mock_client.status.return_value = ("OK", [b'("Agent/Inbox" (UIDVALIDITY 12345))'])
    mock_client.uid.side_effect = [
        ("OK", [b"301"]),  # SEARCH
        ("OK", [(b"1 (RFC822 {100}", raw_bytes)]),  # FETCH
        ("OK", [b"STORE"]),  # STORE \Seen
    ]

    with patch("imaplib.IMAP4_SSL", return_value=mock_client):
        res = await email_ingest_sync(ctx)

    assert res.data["ok"]
    assert res.data["count"] == 1

    vault_root = Path(ctx.config.vault_root)
    page_path = vault_root / "agent/pages/newsletters/2026-12-15 - Mentioned in issue #2661.md"
    assert page_path.exists()
    content = page_path.read_text(encoding="utf-8")
    assert "https://github.com/lmorchard/decafclaw/issues/2661" in content
    assert "#2661" in content
    assert "[REDACTED" not in content
    assert "redacted_auth_items" not in content
