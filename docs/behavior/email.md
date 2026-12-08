# Email

Outbound SMTP (`src/decafclaw/mail.py`, STARTTLS on port 587 with optional plain AUTH) backing two surfaces: the `send_email` agent tool and the email notification channel.

## SMTP configuration

Configure under `config.email` ([Configuration — `notifications` & `email`](../setup/config.md#notifications--email)): `enabled`, `smtp_host`, `smtp_port` (`587`), `smtp_username`/`smtp_password` (secret, empty = no AUTH), `use_tls` (`true`), `sender_address`, `allowed_recipients` (exact addresses or strict `@domain.com` suffix), `max_attachment_bytes` (`10 MB`).

Implicit TLS (465) and OAuth2 are out of scope.

## Agent tool: `send_email`

```python
send_email(
    to="alice@example.com",          # or list[str]
    subject="Weekly digest",
    body="Plain text body.",
    html_body="<p>Optional HTML.</p>",
    attachments=["reports/digest.pdf"]  # workspace-relative paths
)
```

- **Confirmation gate:** Sends directly only if **every** recipient matches `config.email.allowed_recipients` or `ctx.tools.preapproved_email_recipients` (from `email-recipients` frontmatter on admin/bundled schedules); otherwise prompts for interactive confirmation (fails in unattended runs).
- **Attachments:** Workspace-contained; total bytes capped at `email.max_attachment_bytes`.
- **No auto-retry:** SMTP errors return a `ToolResult` error.

## Notification channel & Scheduled tasks

- **Notification channel (`notifications.channels.email`):** Requires `enabled`, `recipient_addresses` (its own trust boundary, independent of `email.allowed_recipients`), `email.enabled`, `smtp_host`, and `sender_address`. Sends plain-text `[<agent_id>] [<category>] <title>` emails (`delivery: deferred` by default; see [Notifications](notifications.md)).
- **Scheduled tasks:** `email-recipients` frontmatter pre-approves matching sends at `admin` and `bundled` schedule tiers only (ignored at `workspace` and `extra` tiers; [Schedules](schedules.md#permissions-are-tier-dependent)).

## Testing

Unit tests: `tests/test_mail.py`, `tests/test_email_tool.py`, `tests/test_notification_channels_email.py`. Local `aiosmtpd` wire-format integration tests: `tests/test_mail_integration.py` (`make test-integration`).
