"""Tests for the config loader (JSON file + env vars + defaults)."""

import dataclasses
import json
import os

import pytest

from decafclaw.config import Config, ConfigRuntime, load_config
from decafclaw.config_types import (
    AgentConfig,
    CompactionConfig,
    EmbeddingConfig,
    LlmConfig,
    MattermostConfig,
    ModelConfig,
    is_secret,
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Prevent .env file from leaking into tests."""
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    # Clear common env vars that .env may have set
    for key in list(os.environ):
        if any(
            key.startswith(p)
            for p in (
                "LLM_",
                "MATTERMOST_",
                "COMPACTION_",
                "EMBEDDING_",
                "HTTP_",
                "TABSTACK_",
                "CLAUDE_CODE_",
                "SKILLS_",
                "TRUSTED_WORKSPACE_SKILLS",
                "MEMORY_SEARCH",
                "SYSTEM_PROMPT",
                "NOTIFICATIONS_",
                "EMAIL_",
                "EXTRA_SKILL_",
                "VAULT_GUIDE_",
                "WORKFLOW_",
                "LOOP_BREAKER_",
                "DECAFCLAW_DEFAULT_MODEL",
                "DECAFCLAW_AUXILIARY_MODEL",
                "DEFAULT_MODEL",
                "AUXILIARY_MODEL",
                "MAX_TOOL_OUTPUT_",
            )
        ):
            monkeypatch.delenv(key, raising=False)


class TestDefaults:
    def test_default_config(self):
        """Config() with no args gives expected defaults."""
        c = Config()
        assert c.llm.url == ""
        assert c.llm.model == ""
        assert c.llm.streaming is True
        assert c.mattermost.url == ""
        assert c.mattermost.enabled is True
        assert c.mattermost.channel_blocklist == []
        assert c.agent.data_home == "./data"
        assert c.agent.id == "decafclaw"
        assert c.agent.critical_tools == []
        assert c.agent.preemptive_search.enabled is True
        assert c.agent.preemptive_search.max_matches == 10
        assert c.compaction.max_tokens == 100000
        assert c.embedding.search_strategy == "substring"
        assert c.schedules.enabled is True

    def test_notifications_defaults(self):
        c = Config()
        assert c.notifications.retention_days == 30
        # Channel adapters default to disabled with no recipient.
        assert c.notifications.channels.mattermost_dm.enabled is False
        assert c.notifications.channels.mattermost_dm.recipient_username == ""
        assert c.notifications.channels.mattermost_dm.min_priority == "high"
        # Email channel has its own list of recipients as the trust boundary.
        assert c.notifications.channels.email.enabled is False
        assert c.notifications.channels.email.recipient_addresses == []
        assert c.notifications.channels.email.min_priority == "high"
        # Ntfy push channel — opt-in, no topic means the adapter is not wired.
        assert c.notifications.channels.ntfy.enabled is False
        assert c.notifications.channels.ntfy.topic == ""
        assert c.notifications.channels.ntfy.min_priority == "low"
        assert c.notifications.channels.ntfy.default_priority == 1
        assert c.notifications.channels.ntfy.confirmation_priority == 3
        assert c.notifications.channels.ntfy.notify_on_confirmation is True
        # Deferred delivery (#1664, #1665): every interrupting channel
        # defers by default, so an attended record never buzzes a channel
        # the operator is already looking at.
        assert c.notifications.channels.ntfy.delivery == "deferred"
        assert c.notifications.channels.ntfy.escalate_after_sec == 60.0
        assert c.notifications.channels.ntfy.confirmation_escalate_after_sec == 60.0
        assert c.notifications.channels.mattermost_dm.delivery == "deferred"
        assert c.notifications.channels.email.delivery == "deferred"
        # Vault page channel — local audit trail, on by default (no
        # external delivery, no cost, useful out of the box).
        assert c.notifications.channels.vault_page.enabled is True
        assert c.notifications.channels.vault_page.min_priority == "low"
        assert c.notifications.channels.vault_page.folder == "agent/pages/notifications"

    def test_email_defaults(self):
        c = Config()
        assert c.email.enabled is False
        assert c.email.smtp_host == ""
        assert c.email.smtp_port == 587
        assert c.email.use_tls is True
        assert c.email.sender_address == ""
        assert c.email.allowed_recipients == []
        assert c.email.max_attachment_bytes == 10 * 1024 * 1024

    def test_derived_properties(self):
        c = Config(agent=AgentConfig(data_home="/tmp/test", id="mybot"))
        assert str(c.agent_path) == "/tmp/test/mybot"
        assert str(c.workspace_path) == "/tmp/test/mybot/workspace"

    def test_tool_context_budget_tracks_model_window(self):
        c = Config(
            compaction=CompactionConfig(max_tokens=300000),
            # Ceiling off: this test covers the percentage math in isolation.
            agent=AgentConfig(tool_context_budget_pct=0.10, tool_context_budget_max_tokens=0),
        )
        c.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)
        c.model_configs["measured"] = ModelConfig(provider="local", model="wide", context_window_size=128000)
        c.model_configs["unmeasured"] = ModelConfig(provider="local", model="proxy")
        c.default_model = "small"

        # The selected model's declared window drives the budget (#1718).
        assert c.tool_context_budget_for("small") == 3200
        # The budget changes with the active model.
        assert c.tool_context_budget_for("measured") == 12800
        # An empty name means the default model.
        assert c.tool_context_budget_for() == 3200
        # No declared window (or an unknown name) keeps the old proxy.
        assert c.tool_context_budget_for("unmeasured") == 30000
        assert c.tool_context_budget_for("no-such-model") == 30000

    def test_tool_context_budget_ceiling_caps_large_windows(self):
        """A positive ceiling caps the percentage budget (#2381)."""
        c = Config(
            compaction=CompactionConfig(max_tokens=300000),
            agent=AgentConfig(tool_context_budget_pct=0.10, tool_context_budget_max_tokens=20000),
        )
        c.model_configs["wide"] = ModelConfig(provider="local", model="wide", context_window_size=1_048_576)
        c.model_configs["small"] = ModelConfig(provider="local", model="tiny", context_window_size=32000)

        # 1M window * 10% = 104857, capped to the ceiling.
        assert c.tool_context_budget_for("wide") == 20000
        # Budgets already below the ceiling are unchanged.
        assert c.tool_context_budget_for("small") == 3200

    def test_tool_context_budget_ceiling_non_positive_disables(self):
        """Zero or negative ceilings disable the cap (#2381)."""
        c = Config(
            compaction=CompactionConfig(max_tokens=300000),
            agent=AgentConfig(tool_context_budget_pct=0.10, tool_context_budget_max_tokens=0),
        )
        c.model_configs["wide"] = ModelConfig(provider="local", model="wide", context_window_size=1_048_576)
        assert c.tool_context_budget_for("wide") == 104857

    def test_compaction_context_budget(self):
        c = Config(compaction=CompactionConfig(max_tokens=100000, llm_max_tokens=50000))
        assert c.compaction_context_budget == 50000

    def test_compaction_context_budget_fallback(self):
        c = Config(compaction=CompactionConfig(max_tokens=100000, llm_max_tokens=0))
        assert c.compaction_context_budget == 100000

    def test_compaction_threshold_ratio_default(self):
        """#1099 — global threshold_ratio defaults to None (fixed-cap mode)."""
        c = Config()
        assert c.compaction.threshold_ratio is None

    def test_compaction_threshold_ratio_env_override(self, tmp_path, monkeypatch):
        """#1099 — COMPACTION_THRESHOLD_RATIO env var drives the global ratio."""
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("COMPACTION_THRESHOLD_RATIO", "0.4")
        c = load_config()
        assert c.compaction.threshold_ratio == 0.4

    def test_vault_guide_defaults(self):
        """VaultGuideConfig defaults: enabled, AGENTS.md, 2000-token cap."""
        from decafclaw.config_types import VaultGuideConfig

        c = Config()
        assert isinstance(c.vault_guide, VaultGuideConfig)
        assert c.vault_guide.enabled is True
        assert c.vault_guide.path == "AGENTS.md"
        assert c.vault_guide.max_tokens == 2000

    def test_vault_guide_env_override(self, tmp_path, monkeypatch):
        """Env prefix VAULT_GUIDE_* overrides the guide config."""
        monkeypatch.setenv("VAULT_GUIDE_ENABLED", "false")
        monkeypatch.setenv("VAULT_GUIDE_PATH", "protocols/GUIDE.md")
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.vault_guide.enabled is False
        assert c.vault_guide.path == "protocols/GUIDE.md"

    def test_reflection_verifier_model_env_override(self, tmp_path, monkeypatch):
        """REFLECTION_VERIFIER_MODEL reaches the field via load_sub_config (#591).

        The env var and `config set reflection.verifier_model` are both derived
        from the dataclass field by generic machinery, so they need no
        registration — but "derived for free" is a claim, and nothing else under
        tests/ asserts any REFLECTION_* env var.
        """
        monkeypatch.setenv("REFLECTION_VERIFIER_MODEL", "judge")
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.reflection.verifier_model == "judge"

    def test_reflection_verifier_model_defaults_empty(self):
        """Unset by default, so the existing fallback chain is untouched (#591)."""
        assert Config().reflection.verifier_model == ""


class TestFieldIntrospection:
    def test_load_materializes_all_fields(self, tmp_path, monkeypatch):
        """A fresh load materializes every declared Config field (#1326).

        Completeness check only: every field has a dataclass default, so any
        Config instance carries all names and this cannot fail on its own —
        it would pass against the pre-PR explicit kwarg list too. The
        introspection mechanism itself is pinned by
        test_construction_driven_by_field_introspection.
        """
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()  # no config.json — pure defaults path
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        loaded = load_config()
        for f in dataclasses.fields(Config):
            assert f.name in vars(loaded), f"field {f.name!r} missing from loaded config"

    def test_construction_driven_by_field_introspection(self, tmp_path, monkeypatch):
        """load_config builds Config by iterating dataclasses.fields(Config) (#1326).

        The materialization test above cannot detect a regression to a
        hand-maintained kwarg list: every field has a default, so both the
        introspection step and the pre-PR explicit list materialize identical
        values for every existing field. This test pins the mechanism instead:
        patch the field iterator to drop one field whose resolved value differs
        from its default, and assert that field falls back to the dataclass
        default on the loaded instance. An explicit kwarg list would ignore the
        patch and keep the resolved value, so this fails if construction stops
        being introspection-driven.
        """
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()  # no config.json — pure defaults path
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        # Give the llm field a resolved value that differs from its default.
        monkeypatch.setenv("LLM_MODEL", "probe-model")

        # Control: the unpatched load picks up the resolved value.
        assert load_config().llm.model == "probe-model"

        # Drop llm from the introspected field set; every other class passes
        # through untouched (load_sub_config also iterates dc_fields).
        real_fields = dataclasses.fields

        def fields_without_llm(cls):
            result = real_fields(cls)
            if cls is Config:
                return [f for f in result if f.name != "llm"]
            return result

        monkeypatch.setattr("decafclaw.config.dc_fields", fields_without_llm)
        loaded = load_config()
        assert loaded.llm.model == "", "dropped field must fall back to its dataclass default"


class TestJsonFileLoading:
    def test_loads_from_json(self, tmp_path, monkeypatch):
        """Config file values are loaded."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "llm": {"model": "test-model"},
                    "mattermost": {"url": "https://mm.test.com"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        # Clear env vars that .env may have set so JSON values win
        monkeypatch.delenv("LLM_MODEL", raising=False)
        monkeypatch.delenv("MATTERMOST_URL", raising=False)
        c = load_config()
        assert c.llm.model == "test-model"
        assert c.mattermost.url == "https://mm.test.com"

    def test_mattermost_enabled_env_override(self, tmp_path, monkeypatch):
        """MATTERMOST_ENABLED=false disables MM even with url+token in JSON.

        This is the web-only path the decafclaw client relies on: run the
        gateway without connecting to Mattermost.
        """
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "mattermost": {"url": "https://mm.test.com", "token": "tok"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MATTERMOST_ENABLED", "false")
        c = load_config()
        assert c.mattermost.enabled is False
        # url/token still load — only the master switch is off
        assert c.mattermost.url == "https://mm.test.com"
        assert c.mattermost.token == "tok"

    def test_loads_nested_dataclass(self, tmp_path, monkeypatch):
        """Nested dataclass fields (e.g. agent.preemptive_search) load from JSON."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "agent": {
                        "preemptive_search": {"enabled": False, "max_matches": 5},
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.agent.preemptive_search.enabled is False
        assert c.agent.preemptive_search.max_matches == 5

    def test_vault_guide_from_json(self, tmp_path, monkeypatch):
        """VaultGuideConfig block loads from config.json (#600)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "vault_guide": {
                        "path": "protocols/GUIDE.md",
                        "max_tokens": 500,
                        "enabled": False,
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.vault_guide.path == "protocols/GUIDE.md"
        assert c.vault_guide.max_tokens == 500
        assert c.vault_guide.enabled is False

    def test_vault_guide_env_beats_json(self, tmp_path, monkeypatch):
        """VAULT_GUIDE_PATH env beats the JSON value; unset fields keep JSON (#600)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "vault_guide": {
                        "path": "protocols/GUIDE.md",
                        "max_tokens": 500,
                        "enabled": False,
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        # Distinct from the JSON path so the precedence assertion is not vacuous
        monkeypatch.setenv("VAULT_GUIDE_PATH", "env/OVERRIDE.md")
        c = load_config()
        assert c.vault_guide.path == "env/OVERRIDE.md"
        # Fields env does not set keep their JSON values
        assert c.vault_guide.max_tokens == 500
        assert c.vault_guide.enabled is False

    def test_widgets_map_config_defaults(self):
        """MapWidgetConfig defaults to OpenStreetMap public tiles."""
        from decafclaw.config_types import MapWidgetConfig, WidgetsConfig

        w = WidgetsConfig()
        assert isinstance(w.map, MapWidgetConfig)
        assert w.map.tile_url == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        assert "OpenStreetMap" in w.map.tile_attribution
        assert w.map.max_zoom == 19

    def test_widgets_map_config_env_override(self, tmp_path, monkeypatch):
        """Systematic env prefix WIDGETS_MAP_* overrides the tile config."""
        monkeypatch.setenv("WIDGETS_MAP_TILE_URL", "https://example.test/{z}/{x}/{y}.png")
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.widgets.map.tile_url == "https://example.test/{z}/{x}/{y}.png"

    def test_widgets_malformed_type_falls_back_to_defaults(self, tmp_path, monkeypatch):
        """A non-dict `widgets` (or `widgets.map`) in config.json degrades to
        defaults instead of raising — matches how other sections tolerate
        unexpected types."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "widgets": "not-a-dict",
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()  # must not raise
        assert c.widgets.map.tile_url == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

    def test_loads_notifications_from_json(self, tmp_path, monkeypatch):
        """NotificationsConfig fields load from JSON."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "notifications": {"retention_days": 7},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.notifications.retention_days == 7

    def test_loads_email_from_json(self, tmp_path, monkeypatch):
        """EmailConfig loads from JSON."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "email": {
                        "enabled": True,
                        "smtp_host": "smtp.fastmail.com",
                        "smtp_port": 587,
                        "smtp_username": "bot@example.com",
                        "smtp_password": "app-password",
                        "sender_address": "bot@example.com",
                        "allowed_recipients": ["admin@example.com", "@team.example.com"],
                        "max_attachment_bytes": 5000000,
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.email.enabled is True
        assert c.email.smtp_host == "smtp.fastmail.com"
        assert c.email.smtp_port == 587
        assert c.email.sender_address == "bot@example.com"
        assert c.email.allowed_recipients == [
            "admin@example.com",
            "@team.example.com",
        ]
        assert c.email.max_attachment_bytes == 5000000

    def test_loads_email_channel_from_json(self, tmp_path, monkeypatch):
        """EmailChannelConfig loads via nested channels recursion."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "notifications": {
                        "channels": {
                            "email": {
                                "enabled": True,
                                "recipient_addresses": ["ops@example.com"],
                                "min_priority": "normal",
                            },
                        },
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        email_ch = c.notifications.channels.email
        assert email_ch.enabled is True
        assert email_ch.recipient_addresses == ["ops@example.com"]
        assert email_ch.min_priority == "normal"

    def test_loads_nested_channels_from_json(self, tmp_path, monkeypatch):
        """Nested channel config loads via the recursion in load_sub_config."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "notifications": {
                        "channels": {
                            "mattermost_dm": {
                                "enabled": True,
                                "recipient_username": "les",
                                "min_priority": "normal",
                            },
                        },
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.notifications.channels.mattermost_dm.enabled is True
        assert c.notifications.channels.mattermost_dm.recipient_username == "les"
        assert c.notifications.channels.mattermost_dm.min_priority == "normal"

    def test_loads_vault_page_channel_from_json(self, tmp_path, monkeypatch):
        """VaultPageChannelConfig loads via nested channels recursion."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "notifications": {
                        "channels": {
                            "vault_page": {
                                "enabled": True,
                                "min_priority": "normal",
                                "folder": "agent/logs/notifications",
                            },
                        },
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        vp = c.notifications.channels.vault_page
        assert vp.enabled is True
        assert vp.min_priority == "normal"
        assert vp.folder == "agent/logs/notifications"

    def test_loads_ntfy_channel_from_json(self, tmp_path, monkeypatch):
        """NtfyChannelConfig loads via nested channels recursion."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "notifications": {
                        "channels": {
                            "ntfy": {
                                "enabled": True,
                                "server_url": "https://ntfy.example",
                                "topic": "agent-alerts",
                                "access_token": "tk_secret",
                                "min_priority": "normal",
                                "notify_on_confirmation": False,
                            },
                        },
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        ntfy = c.notifications.channels.ntfy
        assert ntfy.enabled is True
        assert ntfy.server_url == "https://ntfy.example"
        assert ntfy.topic == "agent-alerts"
        assert ntfy.access_token == "tk_secret"
        assert ntfy.min_priority == "normal"
        assert ntfy.notify_on_confirmation is False

    def test_missing_file_uses_defaults(self, tmp_path, monkeypatch):
        """Missing config file gracefully falls back to defaults."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("LLM_MODEL", raising=False)
        c = load_config()
        assert c.llm.model == ""

    def test_loads_extra_skill_paths_from_json(self, tmp_path, monkeypatch):
        """extra_skill_paths read from config.json as a list of strings."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "extra_skill_paths": ["/opt/team-skills", "~/.claude/skills"],
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.extra_skill_paths == ["/opt/team-skills", "~/.claude/skills"]

    def test_extra_skill_paths_env_comma_separated(self, tmp_path, monkeypatch):
        """EXTRA_SKILL_PATHS env var (comma-separated) overrides config.json."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "extra_skill_paths": ["/from-json"],
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("EXTRA_SKILL_PATHS", "/a,/b,/c")
        c = load_config()
        assert c.extra_skill_paths == ["/a", "/b", "/c"]

    def test_extra_skill_paths_env_json_array(self, tmp_path, monkeypatch):
        """EXTRA_SKILL_PATHS env var accepts a JSON array."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("EXTRA_SKILL_PATHS", '["/x", "/y"]')
        c = load_config()
        assert c.extra_skill_paths == ["/x", "/y"]

    def test_extra_skill_paths_default_empty(self, tmp_path, monkeypatch):
        """Default is an empty list when neither env nor JSON set."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.extra_skill_paths == []

    def test_extra_skill_paths_empty_env_does_not_clobber_json(
        self,
        tmp_path,
        monkeypatch,
    ):
        """An empty EXTRA_SKILL_PATHS env var falls through to config.json,
        matching the module's "first non-empty wins" docstring and
        load_sub_config's empty-string handling."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "extra_skill_paths": ["/from-json"],
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("EXTRA_SKILL_PATHS", "")
        c = load_config()
        assert c.extra_skill_paths == ["/from-json"]


class TestEnvVarOverride:
    def test_env_overrides_file(self, tmp_path, monkeypatch):
        """Env vars take priority over config file."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        config_file = agent_dir / "config.json"
        config_file.write_text(
            json.dumps(
                {
                    "llm": {"model": "from-file"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("LLM_MODEL", "from-env")
        c = load_config()
        assert c.llm.model == "from-env"


class TestSchedulesConfig:
    """Global schedule-timer switch (#957)."""

    def test_default_enabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SCHEDULES_ENABLED", raising=False)
        c = load_config()
        assert c.schedules.enabled is True

    def test_disabled_from_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"schedules": {"enabled": False}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SCHEDULES_ENABLED", raising=False)
        c = load_config()
        assert c.schedules.enabled is False

    def test_env_override_beats_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"schedules": {"enabled": False}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("SCHEDULES_ENABLED", "true")
        c = load_config()
        assert c.schedules.enabled is True

    def test_max_concurrent_tasks_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SCHEDULES_MAX_CONCURRENT_TASKS", raising=False)
        c = load_config()
        assert c.schedules.max_concurrent_tasks == 2

    def test_max_concurrent_tasks_from_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"schedules": {"max_concurrent_tasks": 5}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SCHEDULES_MAX_CONCURRENT_TASKS", raising=False)
        c = load_config()
        assert c.schedules.max_concurrent_tasks == 5

    def test_max_concurrent_tasks_env_beats_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"schedules": {"max_concurrent_tasks": 5}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("SCHEDULES_MAX_CONCURRENT_TASKS", "3")
        c = load_config()
        assert c.schedules.max_concurrent_tasks == 3


class TestListFields:
    def test_comma_separated(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MATTERMOST_CHANNEL_BLOCKLIST", "a,b,c")
        c = load_config()
        assert c.mattermost.channel_blocklist == ["a", "b", "c"]

    def test_json_array(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MATTERMOST_CHANNEL_BLOCKLIST", '["x","y"]')
        c = load_config()
        assert c.mattermost.channel_blocklist == ["x", "y"]

    def test_empty_string(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MATTERMOST_CHANNEL_BLOCKLIST", "")
        c = load_config()
        assert c.mattermost.channel_blocklist == []

    def test_list_from_json_file(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "mattermost": {"channel_blocklist": ["id1", "id2"]},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("MATTERMOST_CHANNEL_BLOCKLIST", raising=False)
        c = load_config()
        assert c.mattermost.channel_blocklist == ["id1", "id2"]


class TestDictFields:
    """Env dict fields parse as JSON objects and keep scalar types (#1306)."""

    def test_env_dict_preserves_scalar_types(self, tmp_path, monkeypatch):
        """Numbers, booleans, and null in a nested env dict stay typed."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv(
            "IMAGE_BUDGET_PROVIDERS",
            '{"vertex": {"max_images": 10, "ratio": 0.5, "flag": true, "disabled": null}}',
        )
        c = load_config()
        entry = c.image_budget.providers["vertex"]
        assert isinstance(entry, dict)  # nested mapping stays a mapping
        assert entry["max_images"] == 10 and isinstance(entry["max_images"], int)
        assert entry["ratio"] == 0.5 and isinstance(entry["ratio"], float)
        assert entry["flag"] is True
        assert entry["disabled"] is None

    def test_env_dict_malformed_returns_empty(self, tmp_path, monkeypatch):
        """A non-JSON env value yields an empty dict (fail open)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("IMAGE_BUDGET_PROVIDERS", "not-json")
        c = load_config()
        assert c.image_budget.providers == {}

    def test_dict_from_json_file(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "image_budget": {"providers": {"vertex": {"max_images": 10, "max_request_bytes": None}}},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("IMAGE_BUDGET_PROVIDERS", raising=False)
        c = load_config()
        entry = c.image_budget.providers["vertex"]
        assert isinstance(entry, dict)
        assert entry["max_images"] == 10 and isinstance(entry["max_images"], int)
        assert entry["max_request_bytes"] is None


class TestVaultUserWritablePathsTypeGuard:
    """Misconfigured `vault.user_writable_paths` should not crash load_config."""

    def test_null_value_coerced_to_empty(self, tmp_path, monkeypatch, caplog):
        """`null` in JSON arrives as None — must not crash the validation loop."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "vault": {"user_writable_paths": None},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        with caplog.at_level("WARNING", logger="decafclaw.config"):
            c = load_config()
        assert c.vault.user_writable_paths == []
        assert any("user_writable_paths must be a list" in rec.message for rec in caplog.records)

    def test_dict_value_coerced_to_empty(self, tmp_path, monkeypatch, caplog):
        """A non-list/non-None value (e.g. a dict) would silently iterate keys
        in the validation loop — guard catches it and warns."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "vault": {"user_writable_paths": {"creative": True}},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        with caplog.at_level("WARNING", logger="decafclaw.config"):
            c = load_config()
        assert c.vault.user_writable_paths == []
        assert any("user_writable_paths must be a list" in rec.message for rec in caplog.records)


class TestFallbackResolution:
    def test_compaction_resolved(self):
        """CompactionConfig.resolved() fills from llm."""
        c = Config(
            llm=LlmConfig(url="http://llm", model="llm-model", api_key="llm-key"),
            compaction=CompactionConfig(),  # all empty
        )
        cc = c.compaction.resolved(c)
        assert cc.url == "http://llm"
        assert cc.model == "llm-model"
        assert cc.api_key == "llm-key"

    def test_compaction_override(self):
        """Explicit compaction values are preserved."""
        c = Config(
            llm=LlmConfig(url="http://llm", model="llm-model"),
            compaction=CompactionConfig(url="http://compact", model="compact-model"),
        )
        cc = c.compaction.resolved(c)
        assert cc.url == "http://compact"
        assert cc.model == "compact-model"

    def test_embedding_resolved(self):
        """EmbeddingConfig.resolved() derives URL from llm."""
        c = Config(
            llm=LlmConfig(
                url="http://llm/v1/chat/completions",
                api_key="llm-key",
            ),
            embedding=EmbeddingConfig(),
        )
        ec = c.embedding.resolved(c)
        assert ec.url == "http://llm/v1/embeddings"
        assert ec.api_key == "llm-key"

    def test_embedding_override(self):
        c = Config(
            llm=LlmConfig(url="http://llm/v1/chat/completions"),
            embedding=EmbeddingConfig(url="http://custom-embed"),
        )
        ec = c.embedding.resolved(c)
        assert ec.url == "http://custom-embed"


class TestBootstrapOrder:
    def test_data_home_from_env_not_file(self, tmp_path, monkeypatch):
        """data_home comes from env, not from config file."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "agent": {"data_home": "/should/be/ignored"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        # The file's data_home is ignored because DATA_HOME env var wins
        # (and DATA_HOME is checked first during bootstrap)
        assert c.agent.data_home == str(tmp_path)


class TestSecretMetadata:
    def test_llm_api_key_is_secret(self):
        assert is_secret(LlmConfig, "api_key") is True

    def test_llm_api_key_ref_resolves_from_env(self, tmp_path, monkeypatch):
        """``${VAR}`` secret references resolve to the env value on load (#1032)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"llm": {"api_key": "${MY_KEY}"}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MY_KEY", "sk-live-xyz")
        c = load_config()
        assert c.llm.api_key == "sk-live-xyz"

    def test_llm_api_key_literal_warns_deprecated(self, tmp_path, monkeypatch, caplog):
        """Literal secret values still load, but log a deprecation warning (#1032)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"llm": {"api_key": "sk-live-abc"}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert c.llm.api_key == "sk-live-abc"
        assert "literal secret" in caplog.text

    def test_llm_model_not_secret(self):
        assert is_secret(LlmConfig, "model") is False

    def test_mattermost_token_is_secret(self):
        assert is_secret(MattermostConfig, "token") is True

    def test_compaction_api_key_is_secret(self):
        assert is_secret(CompactionConfig, "api_key") is True

    def test_embedding_api_key_is_secret(self):
        assert is_secret(EmbeddingConfig, "api_key") is True


class TestEnvSection:
    def test_env_loaded_from_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "env": {"MY_CUSTOM_VAR": "hello", "ANOTHER": "world"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("MY_CUSTOM_VAR", raising=False)
        monkeypatch.delenv("ANOTHER", raising=False)
        c = load_config()
        assert c.env == {"MY_CUSTOM_VAR": "hello", "ANOTHER": "world"}
        assert os.environ["MY_CUSTOM_VAR"] == "hello"
        assert os.environ["ANOTHER"] == "world"

    def test_env_does_not_override_existing(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "env": {"EXISTING_VAR": "from-config"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("EXISTING_VAR", "from-env")
        load_config()
        assert os.environ["EXISTING_VAR"] == "from-env"

    def test_apply_env_idempotent(self):
        c = Config(env={"TEST_APPLY": "val"})
        os.environ.pop("TEST_APPLY", None)
        c.runtime.apply_env(c.env)
        assert os.environ["TEST_APPLY"] == "val"
        # Second call shouldn't fail
        c.runtime.apply_env(c.env)
        assert os.environ["TEST_APPLY"] == "val"
        os.environ.pop("TEST_APPLY", None)


class TestConfigRuntime:
    """The runtime state holder keeps env-applied and catalog-materialized
    values off the config data fields (#1330)."""

    def test_apply_env_records_applied_section(self, monkeypatch):
        """apply_env sets absent vars, skips present ones, and records the
        section so a later update knows which variables it owns."""
        monkeypatch.delenv("PR1330_NEW", raising=False)
        monkeypatch.setenv("PR1330_REAL", "real")
        runtime = ConfigRuntime()
        runtime.apply_env({"PR1330_NEW": "from-config", "PR1330_REAL": "from-config"})
        assert os.environ["PR1330_NEW"] == "from-config"  # absent → set
        assert os.environ["PR1330_REAL"] == "real"  # present → untouched
        assert runtime.applied_env == {"PR1330_NEW": "from-config", "PR1330_REAL": "from-config"}

    def test_apply_env_update_uses_recorded_section(self, monkeypatch):
        """apply_env_update diffs the fresh section against applied_env: owned
        vars update, dropped vars unset, real-env overrides stay untouched."""
        monkeypatch.setenv("PR1330_OWNED", "old")  # live value matches recorded → owned
        monkeypatch.setenv("PR1330_FOREIGN", "real")  # live value differs from recorded → foreign
        runtime = ConfigRuntime(applied_env={"PR1330_OWNED": "old", "PR1330_FOREIGN": "config"})
        runtime.apply_env_update({"PR1330_OWNED": "new", "PR1330_FOREIGN": "mine"})
        assert os.environ["PR1330_OWNED"] == "new"  # owned → updated
        assert os.environ["PR1330_FOREIGN"] == "real"  # real env overrode us → untouched
        assert runtime.applied_env == {"PR1330_OWNED": "new", "PR1330_FOREIGN": "mine"}

    def test_config_data_fields_stay_untouched_by_apply(self):
        """The holder mutates its own state and os.environ, never the Config."""
        c = Config(env={"PR1330_KEY": "one"})
        before = dict(c.env)
        c.runtime.apply_env(c.env)
        assert c.env == before  # the config data field is not rewritten


class TestCompatRemoved:
    def test_old_flat_names_raise(self):
        """Old flat names should raise AttributeError."""
        c = Config()
        with pytest.raises(AttributeError):
            _ = c.mattermost_url
        with pytest.raises(AttributeError):
            _ = c.llm_model
        with pytest.raises(AttributeError):
            _ = c.data_home


class TestWorkflowConfig:
    """WorkflowConfig — settings for the durable workflow engine (#581)."""

    def test_workflow_config_defaults(self, tmp_path, monkeypatch):
        """load_config() with no env / no JSON → default max_resume_attempts."""
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("WORKFLOW_MAX_RESUME_ATTEMPTS", raising=False)
        c = load_config()
        assert c.workflow.max_resume_attempts == 3

    def test_workflow_config_env_override(self, tmp_path, monkeypatch):
        """WORKFLOW_MAX_RESUME_ATTEMPTS env var overrides the default."""
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("WORKFLOW_MAX_RESUME_ATTEMPTS", "5")
        c = load_config()
        assert c.workflow.max_resume_attempts == 5

    def test_workflow_config_json_override(self, tmp_path, monkeypatch):
        """config.json workflow.max_resume_attempts overrides the default."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "workflow": {"max_resume_attempts": 7},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("WORKFLOW_MAX_RESUME_ATTEMPTS", raising=False)
        c = load_config()
        assert c.workflow.max_resume_attempts == 7


class TestTerminalConfig:
    """TerminalConfig — settings for the web terminal feature (#442)."""

    def test_terminal_config_defaults(self):
        from decafclaw.config import load_config

        cfg = load_config()
        assert cfg.terminal.enabled is True
        assert cfg.terminal.buffer_bytes == 10 * 1024 * 1024
        assert cfg.terminal.max_sessions_per_conv == 8
        assert cfg.terminal.allowed_cwd_roots == []

    def test_terminal_config_env_override(self, monkeypatch):
        from decafclaw.config import load_config

        monkeypatch.setenv("TERMINAL_ENABLED", "false")
        monkeypatch.setenv("TERMINAL_BUFFER_BYTES", "2048")
        monkeypatch.setenv("TERMINAL_ALLOWED_CWD_ROOTS", "/tmp,/var")
        cfg = load_config()
        assert cfg.terminal.enabled is False
        assert cfg.terminal.buffer_bytes == 2048
        assert cfg.terminal.allowed_cwd_roots == ["/tmp", "/var"]

    def test_terminal_config_bad_list_falls_back(self, tmp_path, monkeypatch):
        # A JSON null where a list is expected (via config.json) must not
        # crash config load.
        from decafclaw.config import load_config

        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "terminal": {"allowed_cwd_roots": None},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()  # must not raise
        assert cfg.terminal.allowed_cwd_roots == []


class TestShellReadOnlyAllowedRootsConfig:
    """ShellConfig.read_only_allowed_roots — external read-only inspection (#2290)."""

    def test_defaults_to_empty(self, tmp_path, monkeypatch):
        from decafclaw.config import load_config

        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SHELL_READ_ONLY_ALLOWED_ROOTS", raising=False)
        cfg = load_config()
        assert cfg.shell.read_only_allowed_roots == []

    def test_env_override(self, tmp_path, monkeypatch):
        from decafclaw.config import load_config

        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("SHELL_READ_ONLY_ALLOWED_ROOTS", "/srv/runtime,~/state")
        cfg = load_config()
        assert cfg.shell.read_only_allowed_roots == ["/srv/runtime", "~/state"]

    def test_json_override(self, tmp_path, monkeypatch):
        from decafclaw.config import load_config

        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"shell": {"read_only_allowed_roots": ["/var/lib/app"]}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SHELL_READ_ONLY_ALLOWED_ROOTS", raising=False)
        cfg = load_config()
        assert cfg.shell.read_only_allowed_roots == ["/var/lib/app"]

    def test_bad_list_falls_back(self, tmp_path, monkeypatch):
        from decafclaw.config import load_config

        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"shell": {"read_only_allowed_roots": None}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.delenv("SHELL_READ_ONLY_ALLOWED_ROOTS", raising=False)
        cfg = load_config()
        assert cfg.shell.read_only_allowed_roots == []


class TestLoopBreakerConfig:
    """LoopBreakerConfig — diagnostic guardrails for infinite loop detection (#598)."""

    def test_loop_breaker_config_defaults(self):
        from decafclaw.config import load_config

        cfg = load_config()
        assert cfg.loop_breaker.enabled is True
        assert cfg.loop_breaker.repeat_threshold == 3
        assert cfg.loop_breaker.error_threshold == 4
        assert cfg.loop_breaker.error_window == 6

    def test_loop_breaker_config_env_override(self, monkeypatch):
        from decafclaw.config import load_config

        monkeypatch.setenv("LOOP_BREAKER_ENABLED", "false")
        monkeypatch.setenv("LOOP_BREAKER_REPEAT_THRESHOLD", "2")
        cfg = load_config()
        assert cfg.loop_breaker.enabled is False
        assert cfg.loop_breaker.repeat_threshold == 2


class TestDefaultModelInference:
    """When default_model is omitted from config.json, it should be inferred."""

    def test_default_model_inferred_from_llm_model(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "providers": {"vertex": {"type": "vertex", "project": "test"}},
                    "model_configs": {
                        "gemini-flash": {"provider": "vertex", "model": "gemini-2.5-flash"},
                        "gemini-pro": {"provider": "vertex", "model": "gemini-2.5-pro"},
                    },
                    "llm": {"model": "gemini-pro"},
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.default_model == "gemini-pro"

    def test_default_model_inferred_from_first_model_config(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "providers": {"vertex": {"type": "vertex", "project": "test"}},
                    "model_configs": {
                        "gemini-flash": {"provider": "vertex", "model": "gemini-2.5-flash"},
                    },
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.default_model == "gemini-flash"


class TestModelSelectorEnvOverride:
    """Top-level model selectors (#1328): ``DECAFCLAW_*`` env var > config.json.

    ``default_model`` and ``auxiliary_model`` had no env override at all, unlike
    their sibling top-level scalars (``EXTRA_SKILL_PATHS``, ``MAX_TOOL_OUTPUT_*``).
    These pin the wiring: a non-empty env var wins, an empty/unset one falls
    through to config.json (the module's "first non-empty wins" contract).
    """

    def test_default_model_env_overrides_file(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"default_model": "from-file"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_DEFAULT_MODEL", "from-env")
        cfg = load_config()
        assert cfg.default_model == "from-env"

    def test_auxiliary_model_env_overrides_file(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"auxiliary_model": "from-file"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_AUXILIARY_MODEL", "from-env")
        cfg = load_config()
        assert cfg.auxiliary_model == "from-env"

    def test_empty_env_falls_through_to_file(self, tmp_path, monkeypatch):
        """An empty env var is not a value — config.json wins (first non-empty)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps({"default_model": "from-file", "auxiliary_model": "aux-file"})
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_DEFAULT_MODEL", "")
        monkeypatch.setenv("DECAFCLAW_AUXILIARY_MODEL", "")
        cfg = load_config()
        assert cfg.default_model == "from-file"
        assert cfg.auxiliary_model == "aux-file"

    def test_env_without_file(self, tmp_path, monkeypatch):
        """Env var alone (no config.json) supplies the value."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_DEFAULT_MODEL", "from-env")
        monkeypatch.setenv("DECAFCLAW_AUXILIARY_MODEL", "aux-env")
        cfg = load_config()
        assert cfg.default_model == "from-env"
        assert cfg.auxiliary_model == "aux-env"

    def test_decafclaw_env_alias_precedes_generic_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_DEFAULT_MODEL", "preferred")
        monkeypatch.setenv("DEFAULT_MODEL", "fallback")
        cfg = load_config()
        assert cfg.default_model == "preferred"


class TestConfirmationTimeoutConfig:
    """Confirmation timeout settings in AgentConfig and env coercion."""

    def test_confirmation_timeout_default(self):
        cfg = load_config()
        assert cfg.agent.confirmation_timeout_sec is None

    def test_confirmation_timeout_env_int(self, monkeypatch):
        monkeypatch.setenv("CONFIRMATION_TIMEOUT_SEC", "120")
        cfg = load_config()
        assert cfg.agent.confirmation_timeout_sec == 120
        assert isinstance(cfg.agent.confirmation_timeout_sec, int)

    def test_confirmation_timeout_env_null(self, monkeypatch):
        monkeypatch.setenv("CONFIRMATION_TIMEOUT_SEC", "null")
        cfg = load_config()
        assert cfg.agent.confirmation_timeout_sec is None


class TestToolOutputBounds:
    """Top-level tool-output bound knobs (#922): env var > config.json > default.

    max_tool_output_bytes existed but was never wired into load_config — these
    tests pin the wiring for all three knobs.
    """

    def test_defaults(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATA_HOME", str(tmp_path))  # fresh home, no config.json
        cfg = load_config()
        assert cfg.max_tool_output_bytes == 51200
        assert cfg.max_tool_output_lines == 2000
        assert cfg.max_tool_output_disk_bytes == 10 * 1024 * 1024

    def test_from_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps(
                {
                    "max_tool_output_bytes": 12345,
                    "max_tool_output_lines": 777,
                    "max_tool_output_disk_bytes": 999999,
                }
            )
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_tool_output_bytes == 12345
        assert cfg.max_tool_output_lines == 777
        assert cfg.max_tool_output_disk_bytes == 999999

    def test_env_beats_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_lines": 777}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MAX_TOOL_OUTPUT_LINES", "42")
        cfg = load_config()
        assert cfg.max_tool_output_lines == 42

    def test_explicit_null_disables_byte_cap(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_bytes": None}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_tool_output_bytes is None

    def test_malformed_value_falls_back_to_default(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_lines": "not-an-int"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()  # must not raise
        assert cfg.max_tool_output_lines == 2000

    def test_explicit_null_falls_back_to_default_for_bounded_knobs(self, tmp_path, monkeypatch):
        """Hard-bounded knobs fall back to defaults on explicit null (#922).

        Unlike ``max_tool_output_bytes`` (null disables the cap), the line and
        disk bounds are safety limits — a null is not a usable value, so it falls
        back to the default instead of flowing into the StreamCollector, which
        takes non-optional ints.
        """
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps({"max_tool_output_lines": None, "max_tool_output_disk_bytes": None})
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_tool_output_lines == 2000
        assert cfg.max_tool_output_disk_bytes == 10 * 1024 * 1024


class TestFileShareLimit:
    """`max_file_share_bytes` (#2044): env > config.json > default.

    A hard safety bound, so an explicit null falls back to the default rather
    than disabling the limit.
    """

    def test_default(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_file_share_bytes == 25 * 1024 * 1024

    def test_from_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_file_share_bytes": 4096}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_file_share_bytes == 4096

    def test_env_beats_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_file_share_bytes": 4096}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MAX_FILE_SHARE_BYTES", "2048")
        cfg = load_config()
        assert cfg.max_file_share_bytes == 2048

    def test_explicit_null_falls_back_to_default(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_file_share_bytes": None}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.max_file_share_bytes == 25 * 1024 * 1024


class TestTopLevelScalarEnvAliases:
    """Each top-level scalar resolves through its env alias (#1327):

    env var > config.json > dataclass default, via the shared
    ``_resolve_top_level_scalar`` path. One case per named scalar pins its
    alias; the empty-env cases pin the "first non-empty wins" fall-through.
    """

    def test_default_model_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"default_model": "from-json"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DEFAULT_MODEL", "from-env")
        cfg = load_config()
        assert cfg.default_model == "from-env"

    def test_auxiliary_model_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"auxiliary_model": "from-json"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AUXILIARY_MODEL", "from-env")
        cfg = load_config()
        assert cfg.auxiliary_model == "from-env"

    def test_empty_env_falls_through_to_json(self, tmp_path, monkeypatch):
        """Empty env vars fall through to config.json (first non-empty wins)."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(
            json.dumps({"default_model": "from-json", "auxiliary_model": "aux-json"})
        )
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DEFAULT_MODEL", "")
        monkeypatch.setenv("AUXILIARY_MODEL", "")
        cfg = load_config()
        assert cfg.default_model == "from-json"
        assert cfg.auxiliary_model == "aux-json"

    def test_extra_skill_paths_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"extra_skill_paths": ["/from-json"]}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("EXTRA_SKILL_PATHS", "/a,/b")
        cfg = load_config()
        assert cfg.extra_skill_paths == ["/a", "/b"]

    def test_skills_always_loaded_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"skills_always_loaded": ["from-json"]}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("SKILLS_ALWAYS_LOADED", "alpha,beta")
        cfg = load_config()
        assert cfg.skills_always_loaded == ["alpha", "beta"]

    def test_trusted_workspace_skills_resolves_json_and_env(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"trusted_workspace_skills": ["from-json"]}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.trusted_workspace_skills == ["from-json"]

        monkeypatch.setenv("TRUSTED_WORKSPACE_SKILLS", "alpha,beta")
        cfg = load_config()
        assert cfg.trusted_workspace_skills == ["alpha", "beta"]

    def test_trusted_workspace_skills_defaults_empty(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.trusted_workspace_skills == []

    def test_max_tool_output_bytes_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_bytes": 12345}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MAX_TOOL_OUTPUT_BYTES", "999")
        cfg = load_config()
        assert cfg.max_tool_output_bytes == 999

    def test_max_tool_output_lines_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_lines": 777}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MAX_TOOL_OUTPUT_LINES", "42")
        cfg = load_config()
        assert cfg.max_tool_output_lines == 42

    def test_max_tool_output_disk_bytes_env_alias(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"max_tool_output_disk_bytes": 999999}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("MAX_TOOL_OUTPUT_DISK_BYTES", "5000")
        cfg = load_config()
        assert cfg.max_tool_output_disk_bytes == 5000


class TestNotificationDeliveryValidation:
    @staticmethod
    def _write_notification_config(tmp_path, channels: dict) -> None:
        """load_sub_config recurses into nested channels only when the JSON
        has their dict keys, so the env overrides below need this file."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir(parents=True, exist_ok=True)
        (agent_dir / "config.json").write_text(json.dumps({"notifications": {"channels": channels}}), encoding="utf-8")

    def test_escalation_must_precede_confirmation_timeout(self, tmp_path, monkeypatch):
        self._write_notification_config(tmp_path, {"ntfy": {}})
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ID", "decafclaw")
        monkeypatch.setenv("CONFIRMATION_TIMEOUT_SEC", "60")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_ENABLED", "true")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_CONFIRMATION_ESCALATE_AFTER_SEC", "60")
        with pytest.raises(ValueError, match="confirmation_escalate_after_sec"):
            load_config()

    def test_escalation_before_timeout_is_accepted(self, tmp_path, monkeypatch):
        self._write_notification_config(tmp_path, {"ntfy": {}})
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ID", "decafclaw")
        monkeypatch.setenv("CONFIRMATION_TIMEOUT_SEC", "60")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_ENABLED", "true")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_CONFIRMATION_ESCALATE_AFTER_SEC", "30")
        c = load_config()
        assert c.notifications.channels.ntfy.confirmation_escalate_after_sec == 30

    def test_indefinite_timeout_needs_no_escalation_bound(self, tmp_path, monkeypatch):
        self._write_notification_config(tmp_path, {"ntfy": {}})
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ID", "decafclaw")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_ENABLED", "true")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_CONFIRMATION_ESCALATE_AFTER_SEC", "600")
        c = load_config()
        assert c.agent.confirmation_timeout_sec is None

    def test_invalid_delivery_mode_is_a_startup_error(self, tmp_path, monkeypatch):
        self._write_notification_config(tmp_path, {"email": {}})
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ID", "decafclaw")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_EMAIL_DELIVERY", "sometimes")
        with pytest.raises(ValueError, match="delivery"):
            load_config()

    def test_negative_escalation_is_a_startup_error(self, tmp_path, monkeypatch):
        self._write_notification_config(tmp_path, {"ntfy": {}})
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("AGENT_ID", "decafclaw")
        monkeypatch.setenv("NOTIFICATIONS_CHANNELS_NTFY_ESCALATE_AFTER_SEC", "-1")
        with pytest.raises(ValueError, match="escalate_after_sec"):
            load_config()


class TestHeartbeatExcision:
    """The heartbeat timer primitive is excised (#2350); guard the removal."""

    def test_config_has_no_heartbeat_field(self):
        names = {f.name for f in dataclasses.fields(Config)}
        assert "heartbeat" not in names

    def test_heartbeat_env_var_is_ignored(self, tmp_path, monkeypatch):
        """HEARTBEAT_INTERVAL configures nothing anymore (#2350)."""
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("HEARTBEAT_INTERVAL", "30m")
        c = load_config()
        assert not hasattr(c, "heartbeat")

    def test_heartbeat_json_key_is_ignored(self, tmp_path, monkeypatch):
        """A legacy config.json heartbeat section is dropped, not an error."""
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"heartbeat": {"interval": "30m"}}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        c = load_config()
        assert not hasattr(c, "heartbeat")

    def test_heartbeat_module_is_gone(self):
        import importlib

        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("decafclaw.heartbeat")

    def test_heartbeat_tools_module_is_status_tool_only(self):
        """The heartbeat timer machinery stays excised (#2350), but the
        ``heartbeat_tools`` path is re-created on purpose as the structured
        status tool (#553). Guard the new contract instead of the absence:
        the module exists, exposes exactly one tool, and restricts the
        verdict to the two structured statuses."""
        from decafclaw.tools import heartbeat_tools

        assert callable(heartbeat_tools.heartbeat_status)
        assert heartbeat_tools.HEARTBEAT_STATUSES == ("quiet", "action_needed")
        exposed = {td["function"]["name"] for td in heartbeat_tools.HEARTBEAT_TOOL_DEFINITIONS}
        assert exposed == {"heartbeat_status"}


class TestModelSamplerPenaltyConfig:
    """ModelConfig accepts optional presence/frequency penalties (#2436).

    Local MoE models can enter token-repetition loops; the penalties are
    validated finite floats in [-2.0, 2.0], mirroring the sampler bounds
    the OpenAI-compatible wire API enforces.
    """

    def test_defaults_are_none(self):
        mc = ModelConfig(provider="p", model="m")
        assert mc.presence_penalty is None
        assert mc.frequency_penalty is None

    @pytest.mark.parametrize("value", [None, 0.0, 1.0, -2.0, 2.0, 0.5])
    def test_valid_values_accepted(self, value):
        mc = ModelConfig(provider="p", model="m", presence_penalty=value, frequency_penalty=value)
        assert mc.presence_penalty == value
        assert mc.frequency_penalty == value

    @pytest.mark.parametrize("bad", [2.5, -2.5, 100.0, float("nan"), float("inf"), float("-inf")])
    def test_out_of_range_or_nonfinite_rejected(self, bad):
        with pytest.raises(ValueError, match="presence_penalty"):
            ModelConfig(provider="p", model="m", presence_penalty=bad)
        with pytest.raises(ValueError, match="frequency_penalty"):
            ModelConfig(provider="p", model="m", frequency_penalty=bad)

    @pytest.mark.parametrize("bad", [True, False, "0.5", [0.5], {"a": 1}])
    def test_non_numeric_rejected(self, bad):
        with pytest.raises(ValueError, match="presence_penalty"):
            ModelConfig(provider="p", model="m", presence_penalty=bad)
        with pytest.raises(ValueError, match="frequency_penalty"):
            ModelConfig(provider="p", model="m", frequency_penalty=bad)

    def test_json_round_trip(self):
        mc = ModelConfig(provider="p", model="m", presence_penalty=0.7)
        restored = ModelConfig(**dataclasses.asdict(mc))
        assert restored.presence_penalty == 0.7
