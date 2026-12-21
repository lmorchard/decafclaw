"""Tests for claim-level retraction ("forget") records and ``vault_retract`` (#2663).

A retraction is a durable, human-readable record that a previously
consolidated claim/preference/fact was withdrawn. It lives in an append-only
JSONL file under the agent's vault folder (``agent/retractions.jsonl``) so
``dream`` can consult it and never re-consolidate the retracted claim from
historical journal/conversation hits.
"""

import json
from datetime import datetime

from decafclaw.media import ToolResult
from decafclaw.skills.vault._retraction import (
    RETRACTIONS_FILENAME,
    format_retractions,
    load_retractions,
    record_retraction,
    retractions_path,
)
from decafclaw.skills.vault.tools import TOOL_DEFINITIONS, TOOLS, tool_vault_retract


class TestRecordRetraction:
    def test_appends_json_record_under_agent_dir(self, config):
        record = record_retraction(
            config,
            "Les prefers dark mode",
            page="agent/pages/Preferences",
            superseded_by="agent/pages/Preferences-v2",
            source_ref="conv:abc123",
            reason="user withdrew the preference",
            now=datetime(2026, 12, 20, 13, 45, 0),
        )
        path = retractions_path(config)
        assert path == config.vault_agent_dir / RETRACTIONS_FILENAME
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        stored = json.loads(lines[0])
        assert stored["claim"] == "Les prefers dark mode"
        assert stored["retracted_at"] == "2026-12-20T13:45:00"
        assert stored["page"] == "agent/pages/Preferences"
        assert stored["superseded_by"] == "agent/pages/Preferences-v2"
        assert stored["source_ref"] == "conv:abc123"
        assert stored["reason"] == "user withdrew the preference"
        assert record["claim"] == "Les prefers dark mode"

    def test_appends_multiple_records(self, config):
        record_retraction(config, "first claim")
        record_retraction(config, "second claim")
        records = load_retractions(config)
        assert [r["claim"] for r in records] == ["first claim", "second claim"]

    def test_omits_absent_optionals(self, config):
        record_retraction(config, "only the claim")
        stored = json.loads(retractions_path(config).read_text(encoding="utf-8").strip())
        assert set(stored) == {"claim", "retracted_at"}

    def test_load_skips_malformed_lines(self, config):
        path = retractions_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"claim": "good"}\nnot json at all\n\n{"no_claim_key": 1}\n["a", "list"]\n',
            encoding="utf-8",
        )
        records = load_retractions(config)
        assert [r["claim"] for r in records] == ["good"]

    def test_load_missing_file_returns_empty(self, config):
        assert load_retractions(config) == []

    def test_record_does_not_touch_journal(self, config):
        journal = config.vault_agent_journal_dir / "2026-12-20.md"
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("## original entry\n", encoding="utf-8")
        record_retraction(config, "a retracted claim")
        assert journal.read_text(encoding="utf-8") == "## original entry\n"

    def test_format_retractions_empty(self):
        assert format_retractions([]) == "No retractions recorded."

    def test_format_retractions_includes_optional_fields(self):
        text = format_retractions(
            [
                {
                    "claim": "old preference",
                    "retracted_at": "2026-12-20T13:45:00",
                    "superseded_by": "new preference",
                    "reason": "changed mind",
                }
            ]
        )
        assert "old preference" in text
        assert "2026-12-20T13:45:00" in text
        assert "superseded by: new preference" in text
        assert "reason: changed mind" in text


class TestToolVaultRetract:
    async def test_records_claim(self, ctx):
        result = await tool_vault_retract(ctx, claim="Les prefers dark mode", reason="user withdrew it")
        assert isinstance(result, ToolResult)
        assert result.text.startswith("Recorded retraction")
        records = load_retractions(ctx.config)
        assert len(records) == 1
        assert records[0]["claim"] == "Les prefers dark mode"
        assert records[0]["reason"] == "user withdrew it"

    async def test_list_mode_returns_records(self, ctx):
        await tool_vault_retract(ctx, claim="first claim")
        await tool_vault_retract(ctx, claim="second claim", superseded_by="replacement")
        result = await tool_vault_retract(ctx, list=True)
        assert isinstance(result, ToolResult)
        assert result.data is not None
        assert len(result.data["retractions"]) == 2
        assert "first claim" in result.text
        assert "second claim" in result.text

    async def test_list_mode_empty(self, ctx):
        result = await tool_vault_retract(ctx, list=True)
        assert result.data is not None
        assert result.data["retractions"] == []
        assert "No retractions" in result.text

    async def test_requires_claim_or_list(self, ctx):
        result = await tool_vault_retract(ctx)
        assert result.text.startswith("[error:")
        assert load_retractions(ctx.config) == []

    async def test_blank_claim_rejected(self, ctx):
        result = await tool_vault_retract(ctx, claim="   ")
        assert result.text.startswith("[error:")
        assert load_retractions(ctx.config) == []


class TestToolRegistration:
    def test_vault_retract_registered(self):
        assert "vault_retract" in TOOLS
        names = {d["function"]["name"] for d in TOOL_DEFINITIONS}
        assert "vault_retract" in names

    def test_vault_retract_definition_describes_both_modes(self):
        definition = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == "vault_retract")
        description = definition["function"]["description"]
        assert "retract" in description.lower()
        assert "list" in description.lower()
