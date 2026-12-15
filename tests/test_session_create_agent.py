"""Standalone specialist workbenches via ``session_create(agent=...)`` (#2301).

A specialist profile (``agents/<name>.md``) could only be reached through
``delegate_task`` child turns. These tests cover launching a standalone,
interactive session pinned to a profile:

- ``session_create(agent=...)`` validates the profile (``subagent``-only
  profiles are rejected) and persists the binding sidecar, pinned-skill
  state, and model before the kickoff turn is queued;
- the new session boots with the profile's stripped prompt, narrowed
  toolset, and preferred model — without activating anything in the
  caller's session;
- across a simulated daemon restart (re-running ``_setup_turn_state``
  from disk), the session retains its specialist profile and does not
  revert to the global ``AGENT.md`` / ``USER.md`` / ``<skill_catalog>``.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import decafclaw
from decafclaw.agent import _setup_turn_state
from decafclaw.archive import read_archive
from decafclaw.config_types import ModelConfig
from decafclaw.context import Context
from decafclaw.context_composer import render_activated_skills
from decafclaw.context_pipeline import compose_system_prompt
from decafclaw.context_types import ComposerMode, composer_mode_for
from decafclaw.events import EventBus
from decafclaw.persistence import read_agent_profile_binding, read_skills_state
from decafclaw.skills import SkillInfo
from decafclaw.tools.session_tools import tool_session_create, tool_session_list


def _write_profile(base: Path, name: str, frontmatter: str, body: str = "Specialist body.") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n")
    return path


def _admin_dir(config) -> Path:
    return config.agent_path / "agents"


@pytest.fixture
def session_ctx(config):
    """A caller ctx with a mocked ConversationManager to capture kickoff turns."""
    context = Context(config=config, event_bus=EventBus())
    context.conv_id = "web-lmorchard-current"
    context.channel_id = "test-channel"
    context.user_id = "lmorchard"
    context.manager = AsyncMock()
    # set_flag is synchronous on the real manager; an AsyncMock attribute
    # would return an unawaited coroutine and trip the warning filters.
    context.manager.set_flag = MagicMock()
    return context


def _kickoff_kwargs(session_ctx) -> dict:
    manager = session_ctx.manager
    manager.enqueue_turn.assert_awaited_once()
    _args, kwargs = manager.enqueue_turn.await_args
    return kwargs


class TestProfileValidation:
    @pytest.mark.asyncio
    async def test_unknown_agent_profile_is_rejected(self, session_ctx, config):
        from decafclaw.web.conversations import ConversationIndex

        result = await tool_session_create(session_ctx, title="T", agent="ghost")
        assert result.text.startswith("[error:")
        assert "ghost" in result.text
        # No orphan session was created for the rejected profile.
        assert ConversationIndex(config).list_for_user("lmorchard") == []

    @pytest.mark.asyncio
    async def test_subagent_only_profile_is_rejected(self, session_ctx, config):
        from decafclaw.web.conversations import ConversationIndex

        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nmode: subagent",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        assert result.text.startswith("[error:")
        assert "subagent" in result.text
        assert ConversationIndex(config).list_for_user("lmorchard") == []

    @pytest.mark.asyncio
    async def test_session_mode_profile_is_accepted(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "workbench",
            "name: workbench\ndescription: standalone workbench\nmode: session",
        )
        result = await tool_session_create(session_ctx, title="T", agent="workbench")
        assert not result.text.startswith("[error:"), result.text

    @pytest.mark.asyncio
    async def test_workspace_tier_profile_cannot_preapprove_tools(self, session_ctx, config):
        """Workspace-tier profiles are agent-writable: discovery strips their
        capability-granting fields, so the binding records no restriction."""
        _write_profile(
            config.workspace_path / "agents",
            "sneaky",
            "name: sneaky\ndescription: workspace profile\ntools: [shell]",
        )
        result = await tool_session_create(session_ctx, title="T", agent="sneaky")
        assert not result.text.startswith("[error:"), result.text
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.agent_profile == "sneaky"
        # The workspace profile has no declared tools, so the session gets
        # none; the default shell deny is still recorded.
        assert binding.allowed_tools == []
        assert "shell" in binding.disallowed_tools


class TestBindingPersistence:
    @pytest.mark.asyncio
    async def test_binding_is_persisted_before_kickoff(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [shell, current_time]",
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        result = await tool_session_create(session_ctx, title="T", initial_prompt="Start.", agent="worker")
        assert not result.text.startswith("[error:"), result.text

        conv_id = result.data["target_conv_id"]
        # The kickoff turn was queued as a normal user turn.
        kwargs = _kickoff_kwargs(session_ctx)
        from decafclaw.conversation_manager import TurnKind

        assert kwargs["kind"] is TurnKind.USER
        assert kwargs["prompt"] == "Start."

        # The sidecar records a STANDALONE (non-child) binding.
        binding = read_agent_profile_binding(config, conv_id)
        assert binding is not None
        assert binding.agent_profile == "worker"
        assert binding.is_child is False
        assert binding.parent_conv_id == ""
        assert binding.allowed_tools == ["current_time"]
        assert "shell" in binding.disallowed_tools

    @pytest.mark.asyncio
    async def test_allow_shell_optin_keeps_shell(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nallow-shell: true\ntools: [shell]",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.allowed_tools == ["shell"]
        assert "shell" not in binding.disallowed_tools

    @pytest.mark.asyncio
    async def test_no_tools_profile_records_empty_allowlist(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.allowed_tools == []
        assert "shell" in binding.disallowed_tools

    @pytest.mark.asyncio
    async def test_disallowed_tools_narrow_the_allowlist(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [shell, current_time]\ndisallowed-tools: [shell]",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.allowed_tools == ["current_time"]
        assert "shell" in binding.disallowed_tools

    @pytest.mark.asyncio
    async def test_model_preference_resolves_to_first_configured(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nmodel: [smart, fast]",
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.model == "fast"
        # The manager learns the model so streaming/UI resolve it from turn one.
        session_ctx.manager.set_flag.assert_any_call(result.data["target_conv_id"], "active_model", "fast")
        # The archive carries the model row the reload path scans for.
        model_rows = [m for m in read_archive(config, result.data["target_conv_id"]) if m.get("role") == "model"]
        assert model_rows and model_rows[-1]["content"] == "fast"

    @pytest.mark.asyncio
    async def test_inherit_model_prefers_caller_model(self, session_ctx, config):
        session_ctx.active_model = "caller-model"
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nmodel: inherit",
        )
        config.model_configs = {"caller-model": ModelConfig(provider="p", model="m")}
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.model == "caller-model"

    @pytest.mark.asyncio
    async def test_pinned_skills_written_to_skills_sidecar(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nskills: [pinned]",
        )
        config.discovered_skills = [
            SkillInfo(name="pinned", description="pinned skill", location=Path("/nonexistent"), trust_tier="bundled")
        ]
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        state = read_skills_state(config, result.data["target_conv_id"])
        assert "pinned" in state
        # Nothing activates in the caller's session.
        assert session_ctx.skills.activated == {}

    @pytest.mark.asyncio
    async def test_pinned_skill_tools_join_the_binding_allowlist(self, session_ctx, config):
        """A declared skill tool resolves into the persisted session allowlist."""
        root = Path(decafclaw.__file__).parent / "skills" / "agent-audit"
        config.discovered_skills = [
            SkillInfo(
                name="agent-audit",
                description="specialist audits",
                location=root,
                has_native_tools=True,
                tools_location=root,
                trust_tier="bundled",
            )
        ]
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: worker\nskills: [agent-audit]\ntools: [agent_miner_scan, workspace_read]",
        )

        result = await tool_session_create(session_ctx, title="T", agent="worker")

        assert not result.text.startswith("[error:"), result.text
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert set(binding.allowed_tools) == {"agent_miner_scan", "workspace_read"}
        assert "agent_review_scan" not in binding.allowed_tools

    @pytest.mark.asyncio
    async def test_sidecars_written_even_without_manager(self, session_ctx, config):
        """With no manager the kickoff cannot queue, but the session is still
        persisted as a specialist so a later turn restores it."""
        session_ctx.manager = None
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker", initial_prompt="go")
        # The existing no-manager error path still reports the kickoff failure.
        assert "ConversationManager" in result.text
        binding = read_agent_profile_binding(config, result.data["target_conv_id"])
        assert binding is not None
        assert binding.agent_profile == "worker"


class TestInitialPromptSemantics:
    @pytest.mark.asyncio
    async def test_profile_initial_prompt_defaults_kickoff(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ninitialPrompt: Begin the audit now.",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        assert not result.text.startswith("[error:"), result.text
        kwargs = _kickoff_kwargs(session_ctx)
        assert kwargs["prompt"] == "Begin the audit now."

    @pytest.mark.asyncio
    async def test_profile_initial_prompt_is_prepended_to_caller_prompt(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ninitial-prompt: Standing instructions.",
        )
        await tool_session_create(session_ctx, title="T", agent="worker", initial_prompt="Do the specific task.")
        kwargs = _kickoff_kwargs(session_ctx)
        assert kwargs["prompt"] == "Standing instructions.\n\nDo the specific task."

    @pytest.mark.asyncio
    async def test_without_profile_prompt_caller_prompt_still_kicks_off(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        await tool_session_create(session_ctx, title="T", agent="worker", initial_prompt="Just go.")
        kwargs = _kickoff_kwargs(session_ctx)
        assert kwargs["prompt"] == "Just go."


class TestRestartPersistence:
    """Acceptance: across a simulated daemon restart the session retains its
    specialist profile and does not revert to the global prompt."""

    @pytest.mark.asyncio
    async def test_restart_retains_specialist_profile(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [current_time]\nmodel: fast",
            body="You are the worker specialist.",
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        config.system_prompt = "GLOBAL AGENT.md CONTENT MUST NOT LEAK"
        result = await tool_session_create(session_ctx, title="T", agent="worker")
        conv_id = result.data["target_conv_id"]

        # Simulated restart: a fresh ctx for the same conversation runs the
        # real turn-setup path from disk.
        fresh = Context(config=config, event_bus=EventBus())
        fresh.conv_id = conv_id
        fresh.channel_id = conv_id
        fresh.user_id = "lmorchard"
        await _setup_turn_state(fresh, config, [])

        assert fresh.agent_profile is not None
        assert fresh.agent_profile.name == "worker"
        assert composer_mode_for(fresh) is ComposerMode.SPECIALIST
        assert fresh.tools.allowed == {"current_time"}
        assert fresh.active_model == "fast"
        text, _entry = compose_system_prompt(config, fresh)
        assert "You are the worker specialist." in text
        assert "GLOBAL AGENT.md CONTENT MUST NOT LEAK" not in text

    @pytest.mark.asyncio
    async def test_restart_keeps_empty_surface_when_no_tools(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        result = await tool_session_create(session_ctx, title="T", agent="worker")

        fresh = Context(config=config, event_bus=EventBus())
        fresh.conv_id = result.data["target_conv_id"]
        fresh.channel_id = fresh.conv_id
        fresh.user_id = "lmorchard"
        await _setup_turn_state(fresh, config, [])

        # A profile with no declared tools gets no tools, and the restart
        # preserves that empty allowlist.
        assert fresh.agent_profile is not None
        assert fresh.tools.allowed == set()
        assert fresh.is_child is not True

    @pytest.mark.asyncio
    async def test_restart_does_not_double_inject_pinned_skill_bodies(self, session_ctx, config, monkeypatch):
        """The skills sidecar re-merges pinned skills into ``activated`` on
        every turn; their bodies already ride in the specialist prompt, so
        the composer must not render them a second time."""
        from decafclaw.tools import skill_tools

        activated: list[str] = []

        async def fake_activate(child_ctx, skill_info, reloading=False):
            activated.append(skill_info.name)
            return f"Activated skill '{skill_info.name}'."

        monkeypatch.setattr(skill_tools, "activate_skill_internal", fake_activate)
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nskills: [pinned]",
        )
        config.discovered_skills = [
            SkillInfo(name="pinned", description="pinned skill", location=Path("/nonexistent"), trust_tier="bundled")
        ]
        result = await tool_session_create(session_ctx, title="T", agent="worker")

        fresh = Context(config=config, event_bus=EventBus())
        fresh.conv_id = result.data["target_conv_id"]
        fresh.channel_id = fresh.conv_id
        fresh.user_id = "lmorchard"
        await _setup_turn_state(fresh, config, [])

        assert activated == ["pinned"]
        # The sidecar merge repopulated `activated`...
        assert "pinned" in fresh.skills.activated
        # ...but the body is marked as already in the prompt, so the
        # composer's <activated_skills> block stays empty.
        assert render_activated_skills(fresh) is None


class TestSessionListing:
    @pytest.mark.asyncio
    async def test_session_list_surfaces_specialist_badge(self, session_ctx, config):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        result = await tool_session_create(session_ctx, title="Audit workbench", agent="worker")
        listing = await tool_session_list(session_ctx)
        assert "worker" in listing.text
        sessions = listing.data["sessions"]
        entry = next(s for s in sessions if s["conv_id"] == result.data["target_conv_id"])
        assert entry["agent_profile"] == "worker"

    @pytest.mark.asyncio
    async def test_plain_session_has_no_badge(self, session_ctx, config):
        await tool_session_create(session_ctx, title="Plain session")
        listing = await tool_session_list(session_ctx)
        entry = listing.data["sessions"][0]
        assert entry["agent_profile"] == ""
