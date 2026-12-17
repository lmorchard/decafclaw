"""Tests for the shared output secret scrubber (#2444).

Covers the scrubber primitive, its wiring into the default-enabled
``TOOL_RESULT`` hook (so tool results entering context are scrubbed), the
``tool_outputs`` capture path (saved spill artifacts), and the shell stream
collector's stdout/stderr artifacts.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from decafclaw.output_redaction import REDACTED, runtime_secret_values, scrub_bytes, scrub_text
from decafclaw.stream_outputs import StreamCollector
from decafclaw.tool_outputs import COMPLETE, capture


def _tool_call(call_id: str, name: str) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps({})}}


# ---------------------------------------------------------------------------
# The scrubber primitive
# ---------------------------------------------------------------------------


def test_url_userinfo_credentials_are_redacted():
    text, categories = scrub_text("connecting to postgres://alice:s3cret-pass@db.example.com:5432/app")

    assert "alice" not in text
    assert "s3cret-pass" not in text
    assert f"postgres://{REDACTED}@db.example.com:5432/app" in text
    assert "url userinfo credentials" in categories


def test_url_without_userinfo_is_untouched():
    text = "see https://example.com:8080/path?a=b and http://localhost:3000 for details"
    scrubbed, categories = scrub_text(text)

    assert scrubbed == text
    assert categories == []


def test_authorization_bearer_header_is_redacted():
    text, categories = scrub_text("curl -H 'Authorization: Bearer abc123TOKEN456' https://api.example.com")

    assert "abc123TOKEN456" not in text
    assert f"Authorization: Bearer {REDACTED}" in text
    assert "authorization header" in categories


def test_authorization_basic_header_is_redacted():
    text, categories = scrub_text("Authorization: Basic dXNlcjpwYXNzd29yZA==")

    assert "dXNlcjpwYXNzd29yZA==" not in text
    assert f"Authorization: Basic {REDACTED}" in text
    assert "authorization header" in categories


def test_schemeless_authorization_value_is_redacted():
    text, _ = scrub_text("Authorization: 9xynABCD1234efgh5678")

    assert "9xynABCD1234efgh5678" not in text
    assert REDACTED in text


def test_clean_text_has_no_categories():
    text, categories = scrub_text("The build passed in 12 seconds.")

    assert text == "The build passed in 12 seconds."
    assert categories == []


def test_configured_secret_values_are_redacted():
    secrets = ("sk-abc123SECRET",)
    text, categories = scrub_text("export TOKEN=sk-abc123SECRET; done", secrets)

    assert "sk-abc123SECRET" not in text
    assert f"TOKEN={REDACTED}" in text
    assert "configured secret value" in categories


def test_configured_secret_partial_prefix_is_not_mangled():
    # A longer token that merely starts with the secret value is not the
    # secret: redacting it would mangle ordinary text. Only a whole-token
    # occurrence is scrubbed.
    secrets = ("sk-abc123SECRET",)
    text, categories = scrub_text("longer token sk-abc123SECRET456 stays; standalone sk-abc123SECRET goes", secrets)

    assert "sk-abc123SECRET456" in text
    assert f"standalone {REDACTED} goes" in text
    assert "configured secret value" in categories


def test_short_secret_values_are_not_scrubbed():
    # Below the minimum length a value would match ordinary words.
    text, categories = scrub_text("the password is abc123", ("abc123",))

    assert text == "the password is abc123"
    assert categories == []


def test_scrub_is_idempotent():
    once, _ = scrub_text("Authorization: Bearer abc123TOKEN456 postgres://u:p-pass@host/db", ("p-pass-long",))
    twice, _ = scrub_text(once, ())
    assert once == twice


def test_scrub_bytes_scrubs_utf8():
    out = scrub_bytes("Authorization: Bearer abc123TOKEN456".encode(), ())
    assert b"abc123TOKEN456" not in out
    assert REDACTED.encode() in out


def test_scrub_bytes_fails_open_on_binary():
    # A binary artifact cannot be text-scrubbed faithfully; decoding with
    # replacement characters would corrupt it, so the bytes pass through.
    data = b"\x00\x01\xff\x02binary"
    assert scrub_bytes(data, ("secret-value-123",)) == data


# ---------------------------------------------------------------------------
# Runtime secret values from config
# ---------------------------------------------------------------------------


def test_runtime_secret_values_collects_env_and_annotated_fields(config):
    config.env["PROVIDER_TOKEN"] = "env-secret-value-123"
    config.llm.api_key = "llm-secret-value-456"

    values = runtime_secret_values(config)

    assert "env-secret-value-123" in values
    assert "llm-secret-value-456" in values


def test_runtime_secret_values_skips_short_values(config):
    # Credential-shaped keys (so the key shape does not gate them out); the
    # minimum length is what decides.
    config.env["SHORT_TOKEN"] = "abc123"
    config.env["LONG_TOKEN"] = "a-long-secret-value"

    values = runtime_secret_values(config)

    assert "abc123" not in values
    assert "a-long-secret-value" in values


# ---------------------------------------------------------------------------
# Env key-shape decision (#2607): only credential-shaped env keys are secrets,
# and the operator can exempt or force specific keys via secret_policy.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "OPENAI_API_KEY",  # *_KEY suffix
        "GITHUB_TOKEN",  # *_TOKEN suffix
        "CLIENT_SECRET",  # *_SECRET suffix
        "DB_PASSWORD",  # *_PASSWORD suffix
        "LEGACY_PASSWD",  # *_PASSWD suffix
        "AUTH_SERVICE_HEADER",  # AUTH* prefix
        "TOKEN",  # exact credential name
        "APIKEY",  # exact credential name
        "openai_api_key",  # key shape is case-insensitive
    ],
)
def test_credential_shaped_env_keys_are_secrets(config, key):
    config.env[key] = "a-real-credential-value"

    assert "a-real-credential-value" in runtime_secret_values(config)


@pytest.mark.parametrize(
    "key",
    [
        "WORKDIR",  # the #2607 repro: a workspace-root path in env
        "LOG_LEVEL",
        "FEATURE_FLAGS",
        "BASE_URL",
        "HOME_DIR",
    ],
)
def test_non_credential_env_keys_are_not_secrets(config, key):
    config.env[key] = "/home/operator/.decafclaw/agent/workspace"

    assert "/home/operator/.decafclaw/agent/workspace" not in runtime_secret_values(config)


def test_operator_exempts_env_key(config):
    # AUTH* would be credential-shaped by key, but the operator says this
    # value is an ordinary URL, not a credential.
    config.env["AUTH_SERVICE_URL"] = "https://auth.internal.example/service"
    config.secret_policy.env_non_secret_keys = ["AUTH_SERVICE_URL"]

    assert "https://auth.internal.example/service" not in runtime_secret_values(config)


def test_operator_exemption_is_case_insensitive(config):
    config.env["AUTH_SERVICE_URL"] = "https://auth.internal.example/service"
    config.secret_policy.env_non_secret_keys = ["auth_service_url"]

    assert "https://auth.internal.example/service" not in runtime_secret_values(config)


def test_operator_forces_env_key(config):
    # A non-credential-shaped key that actually holds a secret: the operator
    # forces it into the secret set without editing code.
    config.env["SESSION_BLOB"] = "a-long-opaque-session-value"
    config.secret_policy.env_secret_keys = ["SESSION_BLOB"]

    assert "a-long-opaque-session-value" in runtime_secret_values(config)


def test_operator_exemption_wins_over_force(config):
    # Conflicting operator lists: the explicit exemption wins, so an operator
    # always has a reliable way to stop over-redaction.
    config.env["MY_TOKEN"] = "a-contested-credential-value"
    config.secret_policy.env_secret_keys = ["MY_TOKEN"]
    config.secret_policy.env_non_secret_keys = ["MY_TOKEN"]

    assert "a-contested-credential-value" not in runtime_secret_values(config)


@pytest.mark.asyncio
async def test_output_guard_does_not_flag_non_credential_env_value(ctx):
    # The #2607 repro end-to-end: a workspace path in env must survive tool
    # output unredacted and produce no security finding.
    from decafclaw.extensions.output_guard import OutputGuardExtension
    from decafclaw.media import ToolResult

    extension = ctx.extension_manager.get("output_guard")
    assert isinstance(extension, OutputGuardExtension)
    ctx.config.env["CLAWHUB_WORKDIR"] = "/home/lmorchard/.decafclaw/decafclaw/workspace"

    result = ToolResult(text="resolved to /home/lmorchard/.decafclaw/decafclaw/workspace/live-hint-check.txt")
    await extension.guard(ctx, result)

    assert result.text == "resolved to /home/lmorchard/.decafclaw/decafclaw/workspace/live-hint-check.txt"
    assert "[security-warning:" not in result.text


@pytest.mark.asyncio
async def test_output_guard_still_flags_credential_env_value(ctx):
    from decafclaw.extensions.output_guard import OutputGuardExtension
    from decafclaw.media import ToolResult

    extension = ctx.extension_manager.get("output_guard")
    assert isinstance(extension, OutputGuardExtension)
    ctx.config.env["PROVIDER_TOKEN"] = "a-real-credential-value"

    result = ToolResult(text="using a-real-credential-value for the provider")
    await extension.guard(ctx, result)

    assert "a-real-credential-value" not in result.text
    assert "[security-warning:" in result.text
    assert "configured secret value redacted" in result.text


# ---------------------------------------------------------------------------
# Wiring: TOOL_RESULT hook, capture artifacts, shell stream artifacts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_result_hook_scrubs_url_credentials(ctx):
    from decafclaw.extensions.output_guard import OutputGuardExtension

    extension = ctx.extension_manager.get("output_guard")
    assert isinstance(extension, OutputGuardExtension)

    from decafclaw.media import ToolResult

    result = ToolResult(text="connected to mysql://root:hunter2pass@db.internal:3306/prod")
    await extension.guard(ctx, result)

    assert "hunter2pass" not in result.text
    assert REDACTED in result.text


@pytest.mark.asyncio
async def test_execute_single_tool_scrubs_secrets_in_context(ctx):
    from decafclaw.tool_execution import execute_single_tool

    async def leaky(_ctx):
        return "connected: postgres://admin:Sup3rSecretPass@prod-db.internal:5432/app"

    ctx.tools.extra["leaky"] = leaky
    ctx.tools.extra_definitions.append(
        {
            "type": "function",
            "function": {
                "name": "leaky",
                "description": "returns a connection string",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )

    tool_msg, _ = await execute_single_tool(
        ctx.fork_for_tool_call("tc-2444"),
        _tool_call("tc-2444", "leaky"),
        asyncio.Semaphore(1),
    )

    assert "Sup3rSecretPass" not in tool_msg["content"]
    assert REDACTED in tool_msg["content"]


def test_capture_scrubs_saved_artifact(config):
    content = ("output line\n" * 5 + "db=postgres://admin:Sup3rSecretPass@prod.internal/app\n" + "tail\n" * 5).encode()

    result = capture(config, "conv1", "call1", content)

    assert result.state == COMPLETE
    assert result.path is not None
    stored = result.path.read_bytes().decode()
    assert "Sup3rSecretPass" not in stored
    assert REDACTED in stored


def test_stream_collector_scrubs_spill_artifact(tmp_path):
    path = tmp_path / "call1.stdout.txt"
    collector = StreamCollector(path, max_bytes=10, disk_cap=1024, max_lines=100, secret_values=("Sup3rSecretPass",))
    collector.feed(b"token=Sup3rSecretPass\n" + b"x" * 64)
    collector.finish()
    collector.close()

    assert path.exists()
    stored = path.read_text()
    assert "Sup3rSecretPass" not in stored
    assert REDACTED in stored


def test_stream_collector_without_secret_values_is_unchanged(tmp_path):
    path = tmp_path / "call1.stdout.txt"
    collector = StreamCollector(path, max_bytes=10, disk_cap=1024, max_lines=100)
    collector.feed(b"token=Sup3rSecretPass\n" + b"x" * 64)
    collector.finish()
    collector.close()

    assert "Sup3rSecretPass" in path.read_text()
