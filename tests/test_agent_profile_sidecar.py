"""Agent-profile sidecar persistence (#2300).

A delegated child's identity used to live only in ``run_child_turn``'s
ephemeral ``setup`` closure, so a ``session_send`` WAKE or a resume booted
the child with the global prompt and full toolset. These tests cover:

- the sidecar round-trip (``persistence.py``);
- restoring the binding in ``_setup_turn_state`` on every turn kind,
  including the wake path a sibling ``session_send`` triggers;
- multi-turn consultation: ``delegate_task(conv_id=...)`` validation,
  profile restoration, archive-history continuation, and the
  ``child_conv_id`` on awaited results;
- the sibling ping-pong guard on child-to-sibling wakes.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.agent import _setup_turn_state
from decafclaw.config_types import ModelConfig
from decafclaw.context import Context
from decafclaw.context_pipeline import compose_system_prompt
from decafclaw.context_types import ComposerMode, composer_mode_for
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.persistence import (
    AgentProfileBinding,
    read_agent_profile_binding,
    write_agent_profile_binding,
)
from decafclaw.session_messaging import (
    SIBLING_WAKE_MAX_PER_WINDOW,
    deliver_session_message,
    reset_sibling_wake_guard,
)
from decafclaw.tools.delegate import run_child_turn, tool_delegate_task
from decafclaw.tools.session_tools import tool_session_send


@pytest.fixture(autouse=True)
def _isolate_sibling_guard():
    """The sibling-wake guard is module-level state; isolate per test."""
    reset_sibling_wake_guard()
    yield
    reset_sibling_wake_guard()


@pytest.fixture
def ctx(config):
    """ctx fixture with a ConversationManager attached (required for delegation)."""
    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "root-conv"
    context.channel_id = "root-channel"
    context.user_id = "testuser"
    context.manager = ConversationManager(config, bus)
    return context


def _write_profile(base: Path, name: str, frontmatter: str, body: str = "Specialist body.") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n")
    return path


def _admin_dir(config) -> Path:
    return config.agent_path / "agents"


class TestSidecarPersistence:
    def test_round_trip(self, config):
        binding = AgentProfileBinding(
            agent_profile="worker",
            is_child=True,
            parent_conv_id="root-conv",
            allowed_tools=["current_time"],
            model="fast",
        )
        write_agent_profile_binding(config, "root-conv--child-ab12", binding)
        restored = read_agent_profile_binding(config, "root-conv--child-ab12")
        assert restored == binding

    def test_sidecar_is_human_readable_json(self, config):
        write_agent_profile_binding(
            config,
            "root-conv--child-ab12",
            AgentProfileBinding(agent_profile="worker", is_child=True, parent_conv_id="root-conv"),
        )
        from decafclaw.conversation_paths import sidecar_path

        raw = sidecar_path(config, "root-conv--child-ab12", "agent_profile.json").read_text()
        data = json.loads(raw)
        assert data["agent_profile"] == "worker"
        assert data["is_child"] is True
        assert data["parent_conv_id"] == "root-conv"

    def test_unrestricted_binding_records_null_allowed_tools(self, config):
        write_agent_profile_binding(config, "c1", AgentProfileBinding(agent_profile="", is_child=True))
        restored = read_agent_profile_binding(config, "c1")
        assert restored is not None
        assert restored.allowed_tools is None

    def test_empty_allowlist_is_a_restriction(self, config):
        """An empty list restricts to nothing; it must not read as 'unrestricted'."""
        write_agent_profile_binding(config, "c1", AgentProfileBinding(allowed_tools=[]))
        restored = read_agent_profile_binding(config, "c1")
        assert restored is not None
        assert restored.allowed_tools == []

    def test_missing_sidecar_returns_none(self, config):
        assert read_agent_profile_binding(config, "no-such-conv") is None

    def test_malformed_sidecar_fails_open(self, config, caplog):
        from decafclaw.conversation_paths import sidecar_path

        path = sidecar_path(config, "c1", "agent_profile.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        with caplog.at_level("WARNING"):
            assert read_agent_profile_binding(config, "c1") is None
        assert "agent-profile sidecar" in caplog.text

    def test_unknown_keys_are_filtered(self, config):
        from decafclaw.conversation_paths import sidecar_path

        path = sidecar_path(config, "c1", "agent_profile.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"agent_profile": "worker", "future_field": 1}))
        restored = read_agent_profile_binding(config, "c1")
        assert restored is not None
        assert restored.agent_profile == "worker"


class TestSetupTurnStateAppliesBinding:
    """The wake/resume path: no setup closure, so the sidecar restores everything."""

    @pytest.fixture
    def wake_ctx(self, config):
        """A ctx shaped like a delivered WAKE turn on a child conversation."""
        context = Context(config=config, event_bus=EventBus())
        context.conv_id = "root-conv--child-ab12"
        context.channel_id = "root-conv--child-ab12"
        context.user_id = "testuser"
        from decafclaw.context_types import TaskMode

        context.task_mode = TaskMode.BACKGROUND_WAKE
        return context

    @pytest.mark.asyncio
    async def test_wake_turn_restores_specialist_identity(self, config, wake_ctx, caplog):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
            body="You are the worker specialist.",
        )
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(
                agent_profile="worker",
                is_child=True,
                parent_conv_id="root-conv",
                allowed_tools=["current_time"],
                model="fast",
            ),
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        await _setup_turn_state(wake_ctx, config, [])

        assert wake_ctx.is_child is True
        assert wake_ctx.agent_profile is not None
        assert wake_ctx.agent_profile.name == "worker"
        assert composer_mode_for(wake_ctx) is ComposerMode.SPECIALIST
        assert wake_ctx.tools.allowed == {"current_time"}
        assert wake_ctx.active_model == "fast"

    @pytest.mark.asyncio
    async def test_old_binding_without_disallowed_tools_gets_default_shell_deny(self, config, wake_ctx):
        """A sidecar written before #2523 still cannot restore shell."""
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [shell, current_time]",
        )
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(
                agent_profile="worker",
                is_child=True,
                allowed_tools=["current_time", "shell"],
            ),
        )
        await _setup_turn_state(wake_ctx, config, [])

        assert wake_ctx.tools.allowed == {"current_time"}
        assert "shell" in (wake_ctx.tools.disallowed or set())

    @pytest.mark.asyncio
    async def test_woken_child_prompt_has_no_global_context(self, config, wake_ctx):
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
            body="You are the worker specialist.",
        )
        config.system_prompt = "GLOBAL AGENT.md CONTENT MUST NOT LEAK"
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(agent_profile="worker", is_child=True),
        )
        await _setup_turn_state(wake_ctx, config, [])

        text, _entry = compose_system_prompt(config, wake_ctx)
        assert "You are the worker specialist." in text
        assert "GLOBAL AGENT.md CONTENT MUST NOT LEAK" not in text

    @pytest.mark.asyncio
    async def test_existing_values_are_not_clobbered(self, config, wake_ctx):
        _write_profile(_admin_dir(config), "worker", "name: worker\ndescription: generic worker")
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(agent_profile="worker", is_child=True, allowed_tools=["current_time"], model="fast"),
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        # The conversation already narrowed its tools and picked a model.
        wake_ctx.tools.allowed = {"current_time"}
        wake_ctx.active_model = "chosen"
        await _setup_turn_state(wake_ctx, config, [])

        # Restrictions only ever narrow: the intersection keeps "current_time" only.
        assert wake_ctx.tools.allowed == {"current_time"}
        assert wake_ctx.active_model == "chosen"

    @pytest.mark.asyncio
    async def test_child_agent_turns_keep_the_config_swap(self, config, wake_ctx):
        """CHILD_AGENT turns arrive through delegate.py's setup closure, which
        already swapped in the child config — rebinding the profile there
        would drop the per-task prompt addenda, so the sidecar skips it."""
        from decafclaw.context_types import TaskMode

        _write_profile(_admin_dir(config), "worker", "name: worker\ndescription: generic worker")
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(agent_profile="worker", is_child=True, allowed_tools=["current_time"], model="fast"),
        )
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        wake_ctx.task_mode = TaskMode.CHILD_AGENT
        await _setup_turn_state(wake_ctx, config, [])

        assert wake_ctx.agent_profile is None
        # The non-profile parts still apply.
        assert wake_ctx.is_child is True
        assert wake_ctx.tools.allowed == {"current_time"}
        assert wake_ctx.active_model == "fast"

    @pytest.mark.asyncio
    async def test_stale_profile_warns_and_still_restricts(self, config, wake_ctx, caplog):
        write_agent_profile_binding(
            config,
            wake_ctx.conv_id,
            AgentProfileBinding(agent_profile="ghost", is_child=True, allowed_tools=["current_time", "shell"]),
        )
        with caplog.at_level("WARNING"):
            await _setup_turn_state(wake_ctx, config, [])
        assert wake_ctx.agent_profile is None
        assert wake_ctx.tools.allowed == {"current_time"}
        assert "shell" in (wake_ctx.tools.disallowed or set())
        assert "ghost" in caplog.text

    @pytest.mark.asyncio
    async def test_pinned_skills_are_pre_activated(self, config, wake_ctx, monkeypatch):
        """A woken specialist keeps its pinned skill tools, mirroring the
        delegate setup closure; `activated` stays empty so the bodies ride
        in the specialist prompt instead of being injected twice."""
        from decafclaw.tools.skill_tools import SkillActivationResult

        activated: list[str] = []

        async def fake_activate(child_ctx, skill_info, reloading=False):
            activated.append(skill_info.name)
            child_ctx.tools.skill_contributions[skill_info.name] = ({"pinned_tool": lambda ctx, **kw: "x"}, [])
            return f"Activated skill '{skill_info.name}'."

        monkeypatch.setattr("decafclaw.tools.skill_tools.activate_skill_internal", fake_activate)
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker\nskills: [pinned]",
        )
        from decafclaw.skills import SkillInfo

        config.discovered_skills = [
            SkillInfo(name="pinned", description="pinned skill", location=Path("/nonexistent"), trust_tier="bundled")
        ]
        write_agent_profile_binding(
            config, wake_ctx.conv_id, AgentProfileBinding(agent_profile="worker", is_child=True)
        )
        await _setup_turn_state(wake_ctx, config, [])

        assert activated == ["pinned"]
        assert wake_ctx.skills.activated == {}


class TestDelegateWritesSidecar:
    async def _capture_child(self, ctx, **kwargs):
        """Run a child turn with run_agent_turn stubbed; return the child ctx."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", **kwargs)
        return mock_run.call_args[0][0]

    @pytest.mark.asyncio
    async def test_spawn_persists_binding(self, ctx, config):
        _write_profile(_admin_dir(config), "worker", "name: worker\ndescription: generic worker\ntools: [current_time]")
        child_ctx = await self._capture_child(ctx, agent="worker")
        binding = read_agent_profile_binding(config, child_ctx.conv_id)
        assert binding is not None
        assert binding.agent_profile == "worker"
        assert binding.is_child is True
        assert binding.parent_conv_id == "root-conv"
        assert binding.allowed_tools == ["current_time"]

    @pytest.mark.asyncio
    async def test_generic_child_binding_is_unrestricted_profile(self, ctx, config):
        child_ctx = await self._capture_child(ctx)
        binding = read_agent_profile_binding(config, child_ctx.conv_id)
        assert binding is not None
        assert binding.agent_profile == ""
        assert binding.is_child is True
        # The resolved spawn-time allowlist is recorded (minus the standard
        # child excludes), so a wake cannot reintroduce them.
        assert binding.allowed_tools is not None
        assert "delegate_task" not in binding.allowed_tools
        assert "subagent_list" not in binding.allowed_tools
        assert "current_time" in binding.allowed_tools

    @pytest.mark.asyncio
    async def test_model_is_recorded(self, ctx, config):
        config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        child_ctx = await self._capture_child(ctx, model="fast")
        binding = read_agent_profile_binding(config, child_ctx.conv_id)
        assert binding is not None
        assert binding.model == "fast"


class TestMultiTurnConsultation:
    @pytest.mark.asyncio
    async def test_conv_id_must_be_a_child_of_this_conversation(self, ctx):
        result = await tool_delegate_task(ctx, "task", conv_id="unrelated--child-ab12")
        assert result.text.startswith("[error:")
        assert "not a child conversation" in result.text

    @pytest.mark.asyncio
    async def test_conv_id_cannot_target_self(self, ctx):
        result = await tool_delegate_task(ctx, "task", conv_id="root-conv")
        assert result.text.startswith("[error:")
        assert "not a child conversation" in result.text

    @pytest.mark.asyncio
    async def test_conv_id_rejects_task_list(self, ctx):
        result = await tool_delegate_task(ctx, task=["a", "b"], conv_id="root-conv--child-ab12")
        assert result.text.startswith("[error:")
        assert "cannot be combined with a task list" in result.text

    @pytest.mark.asyncio
    async def test_followup_continues_history_and_profile(self, ctx, config, monkeypatch):
        """delegate_task(conv_id=...) loads the child's archive history and
        restores its persisted profile binding (#2300 acceptance criterion)."""
        from decafclaw.archive import append_message

        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
            body="You are the worker specialist.",
        )
        child_id = "root-conv--child-ab12"
        append_message(config, child_id, {"role": "user", "content": "prior question"})
        append_message(config, child_id, {"role": "assistant", "content": "prior answer"})
        write_agent_profile_binding(
            config,
            child_id,
            AgentProfileBinding(agent_profile="worker", is_child=True, parent_conv_id="root-conv"),
        )

        seen = {}

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            seen["ctx"] = child_ctx
            seen["history"] = history
            return ToolResult(text="follow-up answer")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)
        result = await tool_delegate_task(ctx, "follow up", conv_id=child_id)

        assert result.text == "follow-up answer"
        # The prior turns reached the child.
        contents = [m.get("content") for m in seen["history"]]
        assert "prior question" in contents
        assert "prior answer" in contents
        # The persisted profile was restored without naming agent=.
        assert seen["ctx"].config.system_prompt != ""
        assert "You are the worker specialist." in seen["ctx"].config.system_prompt
        # The awaited result surfaces the same child id (#2300).
        assert result.data["child_conv_id"] == child_id

    @pytest.mark.asyncio
    async def test_followup_with_stale_profile_errors(self, ctx, config):
        child_id = "root-conv--child-ab12"
        write_agent_profile_binding(config, child_id, AgentProfileBinding(agent_profile="ghost", is_child=True))
        result = await tool_delegate_task(ctx, "follow up", conv_id=child_id)
        assert result.text.startswith("[error:")
        assert "no longer discoverable" in result.text

    @pytest.mark.asyncio
    async def test_fresh_spawn_surfaces_child_conv_id(self, ctx, config):
        with patch(
            "decafclaw.tools.delegate.run_child_turn", new_callable=AsyncMock, return_value=("done", None)
        ) as mock_run:
            result = await tool_delegate_task(ctx, "task")
        assert result.data["child_conv_id"].startswith("root-conv--child-")
        # The minted id is what run_child_turn was given.
        assert mock_run.call_args.kwargs["child_conv_id_override"] == result.data["child_conv_id"]


class TestSiblingSessionSend:
    @pytest.fixture
    def sibling_setup(self, config, monkeypatch):
        """Two specialist children under one root; child-B carries the binding.

        Returns ``(ctx_a, seen)`` where ``ctx_a`` is child-A's sending ctx and
        ``seen`` collects the ctx each delivered turn runs on (after the real
        ``_setup_turn_state`` binding restoration).
        """
        _write_profile(
            _admin_dir(config),
            "worker",
            "name: worker\ndescription: generic worker",
            body="You are the worker specialist.",
        )
        write_agent_profile_binding(
            config,
            "root-conv--child-bbbb",
            AgentProfileBinding(
                agent_profile="worker",
                is_child=True,
                parent_conv_id="root-conv",
                allowed_tools=["current_time"],
            ),
        )
        seen: list[Context] = []

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            # Mirror the real turn entry so the sidecar restoration runs.
            await _setup_turn_state(child_ctx, child_ctx.config, history)
            seen.append(child_ctx)
            return ToolResult(text="handled")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        bus = EventBus()
        ctx_a = Context(config=config, event_bus=bus)
        ctx_a.conv_id = "root-conv--child-aaaa"
        ctx_a.channel_id = "root-conv--child-aaaa"
        ctx_a.user_id = "testuser"
        ctx_a.manager = ConversationManager(config, bus)
        return ctx_a, seen

    @pytest.mark.asyncio
    async def test_sibling_send_runs_target_with_sidecar_intact(self, sibling_setup, config):
        """session_send from child-A to child-B runs child-B with its
        specialist sidecar intact: no global AGENT.md/USER.md, no leaked
        tools, is_child=True (#2300 acceptance criterion)."""
        ctx_a, seen = sibling_setup
        config.system_prompt = "GLOBAL AGENT.md CONTENT MUST NOT LEAK"
        # The delivered wake runs as a task behind the tool call; wait for
        # the target turn to settle instead of polling or sleeping.
        settled = asyncio.Event()

        def _watch(event):
            if event.get("type") == "message_complete":
                settled.set()

        ctx_a.manager.subscribe("root-conv--child-bbbb", _watch)

        result = await tool_session_send(ctx_a, "root-conv--child-bbbb", "status?")

        assert not result.text.startswith("[error:"), result.text
        await asyncio.wait_for(settled.wait(), 5.0)
        (child_b_ctx,) = seen
        assert child_b_ctx.is_child is True
        assert child_b_ctx.agent_profile is not None
        assert child_b_ctx.agent_profile.name == "worker"
        assert composer_mode_for(child_b_ctx) is ComposerMode.SPECIALIST
        assert child_b_ctx.tools.allowed == {"current_time"}
        text, _entry = compose_system_prompt(config, child_b_ctx)
        assert "You are the worker specialist." in text
        assert "GLOBAL AGENT.md CONTENT MUST NOT LEAK" not in text

    @pytest.mark.asyncio
    async def test_non_sibling_wakes_do_not_touch_the_guard(self, sibling_setup):
        """Child→root and root→child wakes are not sibling wakes; the guard
        must not count them or fire on them."""
        ctx_a, _seen = sibling_setup
        for i in range(SIBLING_WAKE_MAX_PER_WINDOW + 3):
            fut = await deliver_session_message(ctx_a.manager, "root-conv", ctx_a.conv_id, f"progress {i}")
            assert not fut.sibling_dropped
            await asyncio.wait_for(fut, 5.0)

    @pytest.mark.asyncio
    async def test_sibling_wakes_are_capped(self, sibling_setup):
        """Excess sibling wakes are dropped with a clear ping-pong error
        instead of looping the two specialists indefinitely."""
        ctx_a, _seen = sibling_setup
        # Exhaust the guard at the delivery primitive, awaiting each wake.
        for i in range(SIBLING_WAKE_MAX_PER_WINDOW):
            fut = await deliver_session_message(ctx_a.manager, "root-conv--child-bbbb", ctx_a.conv_id, f"ping {i}")
            assert not fut.sibling_dropped
            await asyncio.wait_for(fut, 5.0)
        # The next sibling wake is dropped, and the tool reports it clearly.
        result = await tool_session_send(ctx_a, "root-conv--child-bbbb", "ping over")
        assert result.text.startswith("[error:")
        assert "sibling ping-pong guard" in result.text

    @pytest.mark.asyncio
    async def test_dropped_sibling_wake_is_marked_on_the_future(self, sibling_setup):
        """The delivery primitive marks the drop on the returned future."""
        ctx_a, _seen = sibling_setup
        futures = []
        for i in range(SIBLING_WAKE_MAX_PER_WINDOW + 1):
            fut = await deliver_session_message(ctx_a.manager, "root-conv--child-bbbb", ctx_a.conv_id, f"ping {i}")
            futures.append(fut)
            await asyncio.wait_for(fut, 5.0)
        dropped = [f for f in futures if f.sibling_dropped]
        assert len(dropped) == 1
        assert dropped[0].done()

    @pytest.mark.asyncio
    async def test_cross_session_send_from_child_still_refused(self, ctx):
        """Acceptance criterion: cross-session / non-sibling sends from a
        child continue to be refused."""
        ctx.conv_id = "root-conv--child-aaaa"
        result = await tool_session_send(ctx, "some-other-session", "hello?")
        assert result.text.startswith("[error:")
        assert "outside this session" in result.text
