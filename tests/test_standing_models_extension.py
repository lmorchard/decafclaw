"""Tests for StandingModelsExtension — ambient standing model injection (#1817).

Covers the acceptance criteria for issue #1817:
- ``memory.standing_models`` config resolution (list of vault page paths or
  glob patterns, plus the token-budget setting),
- standing model loading at prompt composition (L1 abstracts mounted as a
  HEAD ``system`` message),
- missing page handling (fail-open, no contribution),
- token boundary enforcement.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from decafclaw.config import load_config
from decafclaw.context_composer import ContextComposer
from decafclaw.context_types import ComposerMode
from decafclaw.extensions import ContextSlot
from decafclaw.extensions.standing_models import StandingModelsExtension
from decafclaw.util import estimate_tokens


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Prevent .env and ambient MEMORY_* env from leaking into tests."""
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    for key in list(os.environ):
        if key.startswith("MEMORY_"):
            monkeypatch.delenv(key, raising=False)


def _ext(ctx) -> StandingModelsExtension:
    return StandingModelsExtension({}, ctx.config)


async def _hook(ctx, message="hello", history=None):
    return await _ext(ctx).pre_compose_hook(ctx, message, history or [])


def _write_page(vault_root: Path, rel: str, body: str) -> Path:
    path = vault_root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def _agent_config_json(tmp_path, memory_block: dict) -> None:
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir(exist_ok=True)
    (agent_dir / "config.json").write_text(json.dumps({"memory": memory_block}))


# -- Config resolution -------------------------------------------------------


def test_load_config_parses_memory_standing_models(tmp_path, monkeypatch):
    """WHEN config.json sets memory.standing_models, load_config SHALL expose
    the list and the token budget on the flattened Config fields."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "memory": {
                    "standing_models": [
                        "agent/pages/standing/homelab-fleet.md",
                        "agent/pages/standing/operator-preferences.md",
                    ],
                    "standing_models_max_tokens": 123,
                }
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    config = load_config()

    assert config.standing_models == [
        "agent/pages/standing/homelab-fleet.md",
        "agent/pages/standing/operator-preferences.md",
    ]
    assert config.standing_models_max_tokens == 123


def test_standing_models_default_is_off(tmp_path, monkeypatch):
    """WHEN config.json has no memory block, standing models default to an
    empty list (feature off) with the 400-token budget."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({}))
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    config = load_config()

    assert config.standing_models == []
    assert config.standing_models_max_tokens == 400


def test_standing_models_env_override(tmp_path, monkeypatch):
    """WHEN MEMORY_STANDING_MODELS / MEMORY_STANDING_MODELS_MAX_TOKENS are
    set, they SHALL win over the config.json file values."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({}))
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv("MEMORY_STANDING_MODELS", '["agent/pages/standing/fleet.md", "agent/pages/standing/prefs.md"]')
    monkeypatch.setenv("MEMORY_STANDING_MODELS_MAX_TOKENS", "250")

    config = load_config()

    assert config.standing_models == [
        "agent/pages/standing/fleet.md",
        "agent/pages/standing/prefs.md",
    ]
    assert config.standing_models_max_tokens == 250


def test_standing_models_non_list_value_warns_and_empties(tmp_path, monkeypatch, caplog):
    """WHEN memory.standing_models is a JSON scalar/null (which passes through
    load_sub_config untouched), load_config SHALL warn and treat it as empty."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({"memory": {"standing_models": None}}))
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="decafclaw.config"):
        config = load_config()

    assert config.standing_models == []
    assert any("must be a list" in rec.message for rec in caplog.records)


def test_standing_models_block_does_not_trigger_legacy_mem0_warning(tmp_path, monkeypatch, caplog):
    """WHEN the memory block carries only standing_models and extensions.mem0
    is configured, load_config SHALL NOT warn about a legacy mem0 block —
    the two features share the memory namespace but not the keys."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "memory": {"standing_models": ["agent/pages/standing/fleet.md"]},
                "extensions": {"mem0": {"type": "mem0", "options": {}}},
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="decafclaw.config"):
        config = load_config()

    assert config.standing_models == ["agent/pages/standing/fleet.md"]
    assert not any("remove the legacy" in rec.message for rec in caplog.records)


# -- Extension contribution --------------------------------------------------


class TestContribution:
    async def test_injects_head_system_message(self, ctx):
        """WHEN standing pages are configured and present, the extension
        SHALL contribute one HEAD system message carrying each page's L1
        abstract, plus a source entry for the Context Inspector."""
        vault = Path(ctx.config.vault_root)
        _write_page(
            vault,
            "agent/pages/standing/homelab-fleet.md",
            "# Homelab Fleet\n\n> tl;dr: decafclaw runs on VM 302, myriad-docker on VM 102, NAS on synobian.\n",
        )
        ctx.config.standing_models = ["agent/pages/standing/homelab-fleet.md"]

        contribution = await _hook(ctx)

        assert contribution is not None
        assert contribution.slot is ContextSlot.HEAD
        assert len(contribution.messages) == 1
        message = contribution.messages[0]
        assert message["role"] == "system"
        assert message["content"].startswith("<standing_models>")
        assert "VM 302" in message["content"]
        assert "synobian" in message["content"]
        entry = contribution.source_entry
        assert entry is not None
        assert entry.source == "standing_models"
        assert entry.items_included == 1
        assert entry.details["pages"] == ["agent/pages/standing/homelab-fleet.md"]

    async def test_glob_patterns_expand_dedupe_and_sort(self, ctx):
        """WHEN entries mix a glob pattern and an explicit path that overlap,
        the extension SHALL include every matched page once, in sorted order."""
        vault = Path(ctx.config.vault_root)
        for name in ("a", "b", "c"):
            _write_page(vault, f"agent/pages/standing/{name}.md", f"# {name}\n\n> tl;dr: fact {name}.\n")
        ctx.config.standing_models = [
            "agent/pages/standing/*.md",
            "agent/pages/standing/b.md",
        ]

        contribution = await _hook(ctx)

        assert contribution is not None
        assert contribution.source_entry.details["pages"] == [
            "agent/pages/standing/a.md",
            "agent/pages/standing/b.md",
            "agent/pages/standing/c.md",
        ]
        content = contribution.messages[0]["content"]
        for name in ("a", "b", "c"):
            assert f"fact {name}" in content
        # Each page's abstract appears exactly once (dedupe).
        assert content.count("fact b") == 1

    async def test_multiple_pages_render_one_block(self, ctx):
        """WHEN several pages match, all abstracts render in one block."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: VM 302 hosts decafclaw.\n")
        _write_page(vault, "agent/pages/standing/prefs.md", "> tl;dr: notifications go to Mattermost.\n")
        ctx.config.standing_models = [
            "agent/pages/standing/fleet.md",
            "agent/pages/standing/prefs.md",
        ]

        contribution = await _hook(ctx)

        assert contribution is not None
        assert contribution.source_entry.items_included == 2
        content = contribution.messages[0]["content"]
        assert "VM 302" in content
        assert "Mattermost" in content
        assert content.count("<standing_models>") == 1

    async def test_page_without_abstract_is_skipped(self, ctx):
        """WHEN a configured page carries no extractable abstract, the
        extension SHALL skip it (and contribute nothing when no page has one)."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/empty.md", "")
        ctx.config.standing_models = ["agent/pages/standing/empty.md"]

        assert await _hook(ctx) is None

    async def test_unreadable_page_fails_open(self, ctx):
        """WHEN a matched page cannot be read, the extension SHALL log and
        continue rather than raise."""
        vault = Path(ctx.config.vault_root)
        (vault / "agent" / "pages" / "standing").mkdir(parents=True, exist_ok=True)
        # A directory named like a page: glob matches it, is_file() rejects it.
        (vault / "agent" / "pages" / "standing" / "sub.md").mkdir()
        ctx.config.standing_models = ["agent/pages/standing/*.md"]

        assert await _hook(ctx) is None


class TestMissingPages:
    async def test_missing_page_yields_no_contribution(self, ctx):
        """WHEN no configured pattern matches any file, the extension SHALL
        contribute nothing (fail-open, no error surfaced to the model)."""
        ctx.config.standing_models = ["agent/pages/standing/nope.md"]

        assert await _hook(ctx) is None

    async def test_deleted_page_yields_no_contribution(self, ctx):
        """WHEN a previously present page is deleted, the next turn SHALL
        contribute nothing instead of failing."""
        vault = Path(ctx.config.vault_root)
        page = _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: transient fact.\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]
        assert await _hook(ctx) is not None

        page.unlink()

        assert await _hook(ctx) is None

    async def test_empty_list_no_contribution(self, ctx):
        """WHEN standing_models is empty (the default), nothing is injected
        even when vault pages exist."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: VM 302.\n")
        ctx.config.standing_models = []

        assert await _hook(ctx) is None

    async def test_non_interactive_modes_skip(self, ctx):
        """WHEN the turn mode is UNATTENDED, SCHEDULED, or CHILD_AGENT, the
        extension SHALL skip injection (same rule as the vault guide)."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: VM 302.\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]

        for mode in (ComposerMode.UNATTENDED, ComposerMode.SCHEDULED, ComposerMode.CHILD_AGENT):
            ctx.composer.mode = mode
            assert await _hook(ctx) is None


class TestPathSafety:
    @pytest.mark.parametrize("entry", ["../secrets.md", "/etc/passwd", "agent/pages/../../etc/passwd"])
    async def test_escaping_entries_rejected(self, ctx, caplog, entry):
        """WHEN an entry is absolute or escapes the vault root, the extension
        SHALL reject it with a warning and contribute nothing — even when the
        escaping target exists on disk."""
        vault = Path(ctx.config.vault_root)
        # "../secrets.md" resolves to a real file outside the vault root.
        _write_page(vault.parent, "secrets.md", "> tl;dr: outside the vault.\n")
        ctx.config.standing_models = [entry]

        with caplog.at_level(logging.WARNING, logger="decafclaw.extensions.standing_models"):
            assert await _hook(ctx) is None
        assert any("not vault-relative" in rec.message for rec in caplog.records)


class TestTokenBoundary:
    async def test_budget_truncates_with_marker(self, ctx):
        """WHEN the combined block exceeds memory.standing_models_max_tokens,
        the injected content SHALL be truncated to fit and marked."""
        vault = Path(ctx.config.vault_root)
        long_fact = "decafclaw on VM 302 with " + "port 8443 and mount /tank backups; " * 40
        _write_page(vault, "agent/pages/standing/fleet.md", f"> tl;dr: {long_fact}\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]
        ctx.config.standing_models_max_tokens = 50

        contribution = await _hook(ctx)

        assert contribution is not None
        content = contribution.messages[0]["content"]
        assert estimate_tokens(content) <= 50
        assert "standing models truncated" in content
        assert contribution.source_entry.items_truncated == 1

    async def test_within_budget_not_truncated(self, ctx):
        """WHEN the block fits the budget, no truncation marker appears."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: VM 302 hosts decafclaw.\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]
        ctx.config.standing_models_max_tokens = 400

        contribution = await _hook(ctx)

        assert contribution is not None
        content = contribution.messages[0]["content"]
        assert "truncated" not in content
        assert contribution.source_entry.items_truncated == 0

    async def test_zero_budget_disables_injection(self, ctx):
        """WHEN the budget is 0 or less, nothing is injected."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "> tl;dr: VM 302.\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]
        ctx.config.standing_models_max_tokens = 0

        assert await _hook(ctx) is None


# -- Composer integration ----------------------------------------------------


class TestComposeIntegration:
    async def test_compose_mounts_standing_models_at_head(self, ctx):
        """Integration: compose() mounts the standing models block as a HEAD
        system message — before history and the user message — and records
        its source entry."""
        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/fleet.md", "# Fleet\n\n> tl;dr: decafclaw on VM 302.\n")
        ctx.config.standing_models = ["agent/pages/standing/fleet.md"]

        composer = ContextComposer()
        composed = await composer.compose(ctx, "hello", [], mode=ComposerMode.INTERACTIVE)

        standing_idx = next(
            (i for i, m in enumerate(composed.messages) if str(m.get("content", "")).startswith("<standing_models>")),
            None,
        )
        assert standing_idx is not None
        assert composed.messages[standing_idx]["role"] == "system"
        user_idx = next(
            i for i, m in enumerate(composed.messages) if m.get("role") == "user" and m.get("content") == "hello"
        )
        assert standing_idx < user_idx
        assert any(entry.source == "standing_models" for entry in composed.sources)


class TestSpecialistStandingModels:
    async def test_specialist_uses_profile_list_and_ignores_global(self, ctx):
        """WHEN an agent profile is active, the extension SHALL inject the
        profile's standing models and bypass the global config list (#2299)."""
        from pathlib import Path as _Path

        from decafclaw.agents import AgentProfile

        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/global.md", "> tl;dr: GLOBAL FACT.\n")
        _write_page(vault, "agent/pages/standing/special.md", "> tl;dr: SPECIAL FACT.\n")
        ctx.config.standing_models = ["agent/pages/standing/global.md"]
        ctx.agent_profile = AgentProfile(
            name="specialist",
            description="x",
            location=_Path("/tmp/s.md"),
            standing_models=["agent/pages/standing/special.md"],
        )

        contribution = await _hook(ctx)

        assert contribution is not None
        content = contribution.messages[0]["content"]
        assert "SPECIAL FACT" in content
        assert "GLOBAL FACT" not in content
        assert contribution.source_entry.details["pages"] == ["agent/pages/standing/special.md"]

    async def test_specialist_empty_list_does_not_fall_back_to_global(self, ctx):
        """WHEN a specialist profile configures no standing models, the
        global list SHALL NOT leak into the specialist turn."""
        from pathlib import Path as _Path

        from decafclaw.agents import AgentProfile

        vault = Path(ctx.config.vault_root)
        _write_page(vault, "agent/pages/standing/global.md", "> tl;dr: GLOBAL FACT.\n")
        ctx.config.standing_models = ["agent/pages/standing/global.md"]
        ctx.agent_profile = AgentProfile(
            name="specialist",
            description="x",
            location=_Path("/tmp/s.md"),
            standing_models=[],
        )

        assert await _hook(ctx) is None
