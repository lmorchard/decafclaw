"""Specialist delegation (#2302): delegate_task(agent=...) minimal-context children.

Covers the delegation contract: session-only rejection, stripped specialist
prompt, pinned-skill isolation (no parent skill inheritance, no leak back),
tool intersection against the caller's permissions, wildcard MCP filtering
with #2263 suppression inheritance, ordered model fallback, max-turns
clamping, and workspace-tier escalation bounds.
"""

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import decafclaw
from decafclaw.config_types import ModelConfig
from decafclaw.context import Context
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.mcp_suppression import save_suppressed_servers
from decafclaw.media import ToolResult
from decafclaw.skills import SkillInfo
from decafclaw.tools.delegate import (
    _PARENT_CHANNEL_INSTRUCTION,
    DEFAULT_CHILD_SYSTEM_PROMPT,
    run_child_turn,
    tool_delegate_task,
)


def _write_profile(base: Path, name: str, frontmatter: str, body: str = "Specialist body.") -> Path:
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}\n---\n\n{body}\n")
    return path


def _admin_dir(config) -> Path:
    return config.agent_path / "agents"


def _workspace_dir(config) -> Path:
    return config.workspace_path / "agents"


class _FakeRegistry:
    """Minimal MCP registry stand-in: name -> owning server name."""

    def __init__(self, tools: dict[str, str]):
        self._tools = tools

    def get_tools(self, exclude_servers=None) -> dict:
        return dict(self._tools)

    def server_for_tool(self, tool_name: str) -> str | None:
        return self._tools.get(tool_name)


def _catalog_registry(descriptions: dict[str, str]):
    """Registry stand-in exposing ``.servers`` for the <mcp_catalog> path (#2605).

    One on-demand server per entry, each with a single tool so the catalog
    has something to advertise. Also carries the tool-lookup surface
    (``get_tools`` / ``server_for_tool``) that profile MCP resolution uses.
    """
    from types import SimpleNamespace

    servers = {
        name: SimpleNamespace(
            config=SimpleNamespace(mode="on_demand", description=description),
            tools={f"mcp__{name.replace('-', '_')}__tool": object()},
        )
        for name, description in descriptions.items()
    }
    tool_map = {tool: name for name, state in servers.items() for tool in state.tools}
    return SimpleNamespace(
        servers=servers,
        get_tools=lambda: dict(tool_map),
        server_for_tool=lambda tool: tool_map.get(tool),
    )


@pytest.fixture
def ctx(config):
    """ctx fixture with a ConversationManager attached (required for delegation)."""
    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "test-conv"
    context.channel_id = "test-channel"
    context.user_id = "testuser"
    context.manager = ConversationManager(config, bus)
    return context


async def _capture_child(ctx, **kwargs):
    """Run a child turn with run_agent_turn stubbed; return the child ctx."""
    with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
        mock_run.return_value = ToolResult(text="ok")
        await run_child_turn(ctx, "task", **kwargs)
    return mock_run.call_args[0][0]


class TestSpecialistProfileResolution:
    @pytest.mark.asyncio
    async def test_unknown_agent_profile_returns_error(self, ctx):
        """An unknown agent name is a soft error, not an exception."""
        result = await run_child_turn(ctx, "task", agent="nonexistent")
        assert "unknown agent profile" in result[0].lower()
        assert result[1] is None

    @pytest.mark.asyncio
    async def test_session_only_profile_rejected(self, ctx):
        """mode: session profiles cannot be delegated to."""
        _write_profile(
            _admin_dir(ctx.config),
            "interactive-only",
            "name: interactive-only\ndescription: session only\nmode: session",
        )
        result = await run_child_turn(ctx, "task", agent="interactive-only")
        assert "session-only" in result[0].lower()
        assert result[1] is None

    @pytest.mark.asyncio
    async def test_delegatable_profile_runs(self, ctx):
        """A subagent/all profile spawns without the session rejection."""
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.config.system_prompt != DEFAULT_CHILD_SYSTEM_PROMPT

    @pytest.mark.asyncio
    async def test_specialist_child_prompt_names_parent_channel(self, ctx):
        """#2492: specialist children (profile prompt only — no generic base)
        still learn the named parent channel, or the alias exists but is
        never used by the children the epic targets."""
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert _PARENT_CHANNEL_INSTRUCTION in child_ctx.config.system_prompt

    @pytest.mark.asyncio
    async def test_tool_delegate_task_threads_agent(self, ctx):
        """tool_delegate_task passes agent= through to run_child_turn."""
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            result = await tool_delegate_task(ctx, "task", agent="worker")
        assert result.text == "ok"
        child_ctx = mock_run.call_args[0][0]
        assert "agent_profile" in child_ctx.config.system_prompt


class TestSpecialistPromptIsolation:
    @pytest.mark.asyncio
    async def test_prompt_is_profile_body_only(self, ctx):
        """Specialist child prompt carries the profile body, not the generic
        child prompt and not the parent's activated skill bodies."""
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
            body="You are a specialist. Be terse.",
        )
        ctx.skills.activated = {"some_skill": "hash"}
        ctx.config.discovered_skills = [
            SkillInfo(
                name="some_skill",
                description="parent skill",
                location=Path("/nonexistent"),
                body="PARENT SKILL BODY MUST NOT LEAK",
                trust_tier="bundled",
            )
        ]
        child_ctx = await _capture_child(ctx, agent="worker")
        prompt = child_ctx.config.system_prompt
        assert "You are a specialist. Be terse." in prompt
        assert DEFAULT_CHILD_SYSTEM_PROMPT not in prompt
        assert "PARENT SKILL BODY MUST NOT LEAK" not in prompt

    @pytest.mark.asyncio
    async def test_pinned_skill_body_is_injected(self, ctx):
        """A trusted pinned skill's body rides in the specialist prompt."""
        ctx.config.discovered_skills = [
            SkillInfo(
                name="fleet",
                description="fleet skill",
                location=Path("/nonexistent"),
                body="FLEET PINNED SKILL BODY",
                trust_tier="bundled",
            )
        ]
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nskills: [fleet]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert "FLEET PINNED SKILL BODY" in child_ctx.config.system_prompt
        assert child_ctx.config.discovered_skills == ctx.config.discovered_skills

    @pytest.mark.asyncio
    async def test_no_parent_skill_state_leaks(self, ctx):
        """Parent's activated skills, extra tools, and skill data are not
        carried into a specialist child; nothing leaks back into the parent."""
        ctx.skills.activated = {"some_skill": "hash"}
        ctx.tools.extra = {"parent_skill_tool": lambda ctx, **kw: "data"}
        ctx.tools.extra_definitions = [{"function": {"name": "parent_skill_tool"}}]
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.skills.activated == {}
        assert "parent_skill_tool" not in child_ctx.tools.extra
        assert "parent_skill_tool" not in (child_ctx.tools.allowed or set())
        # Parent context remains unmodified.
        assert ctx.skills.activated == {"some_skill": "hash"}
        assert "parent_skill_tool" in ctx.tools.extra


class TestSpecialistToolScoping:
    @pytest.mark.asyncio
    async def test_profile_tools_intersect_parent_allowed(self, ctx):
        """A declared tools list narrows the core surface AND cannot escalate
        past the caller's bounds."""
        ctx.tools.allowed = {"current_time", "shell"}
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [current_time, workspace_read]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert "current_time" in child_ctx.tools.allowed
        # workspace_read is declared but the parent does not allow it.
        assert "workspace_read" not in child_ctx.tools.allowed
        # shell is parent-allowed but the machinery denies it by default.
        assert "shell" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_shell_is_denied_by_default(self, ctx):
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [shell, workspace_read]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.tools.allowed == {"workspace_read"}
        assert "shell" in (child_ctx.tools.disallowed or set())

    @pytest.mark.asyncio
    async def test_allow_shell_optin_keeps_shell(self, ctx):
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nallow-shell: true\ntools: [shell, workspace_read]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.tools.allowed == {"shell", "workspace_read"}
        assert "shell" not in (child_ctx.tools.disallowed or set())

    @pytest.mark.asyncio
    async def test_no_tools_profile_gets_no_tools(self, ctx):
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.tools.allowed == set()

    @pytest.mark.asyncio
    async def test_profile_denied_tools_win(self, ctx):
        """The profile's own deny list removes tools everything else granted."""
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\ndisallowed-tools: [shell]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert "shell" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_declared_pinned_skill_tool_is_allowed(self, ctx):
        """A pinned skill supplies declared tools but cannot add undeclared names."""
        root = Path(decafclaw.__file__).parent / "skills" / "agent-audit"
        ctx.config.discovered_skills = [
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
            _admin_dir(ctx.config),
            "miner-like",
            "name: miner-like\ndescription: scanner\nskills: [agent-audit]\ntools: [agent_miner_scan, workspace_read]",
        )

        child_ctx = await _capture_child(ctx, agent="miner-like")

        assert child_ctx.tools.allowed == {"agent_miner_scan", "workspace_read"}
        assert "agent_miner_scan" in child_ctx.tools.extra
        # The pinned skill also provides agent_review_scan, but the profile
        # did not declare it.
        assert "agent_review_scan" not in child_ctx.tools.allowed
        assert "shell" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_mcp_only_profile_has_no_core_tools(self, ctx):
        """A profile declaring only MCP access gets no core tools."""
        _write_profile(
            _admin_dir(ctx.config),
            "mcp-only",
            "name: mcp-only\ndescription: MCP only\ntools: [mcp__fleet__search]",
        )
        with patch("decafclaw.mcp_client.get_registry", lambda: None):
            child_ctx = await _capture_child(ctx, agent="mcp-only")
        # No MCP registry in this test; core tools are empty either way.
        assert "shell" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_wildcard_mcp_filtering(self, ctx, monkeypatch):
        """mcp__<server>__* / mcp__* / exact entries / mcp-servers each admit
        exactly the MCP tools they describe."""
        registry = _FakeRegistry(
            {
                "mcp__fleet__search": "fleet",
                "mcp__fleet__update": "fleet",
                "mcp__weather__forecast": "weather",
            }
        )
        monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: registry)
        _write_profile(
            _admin_dir(ctx.config),
            "fleet-wild",
            "name: fleet-wild\ndescription: fleet wildcard\ntools: [mcp__fleet__*]",
        )
        child_ctx = await _capture_child(ctx, agent="fleet-wild")
        assert "mcp__fleet__search" in child_ctx.tools.allowed
        assert "mcp__fleet__update" in child_ctx.tools.allowed
        assert "mcp__weather__forecast" not in child_ctx.tools.allowed

        _write_profile(
            _admin_dir(ctx.config),
            "all-mcp",
            "name: all-mcp\ndescription: everything\ntools: [mcp__*]",
        )
        child_ctx = await _capture_child(ctx, agent="all-mcp")
        assert "mcp__fleet__search" in child_ctx.tools.allowed
        assert "mcp__weather__forecast" in child_ctx.tools.allowed

        _write_profile(
            _admin_dir(ctx.config),
            "fleet-servers",
            "name: fleet-servers\ndescription: fleet by server\nmcp-servers: [fleet]",
        )
        child_ctx = await _capture_child(ctx, agent="fleet-servers")
        assert "mcp__fleet__search" in child_ctx.tools.allowed
        assert "mcp__weather__forecast" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_profile_without_mcp_gets_none(self, ctx, monkeypatch):
        """A profile declaring no MCP access gets no MCP tools (the
        historical child behavior)."""
        registry = _FakeRegistry({"mcp__fleet__search": "fleet"})
        monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: registry)
        _write_profile(
            _admin_dir(ctx.config),
            "no-mcp",
            "name: no-mcp\ndescription: no MCP",
        )
        child_ctx = await _capture_child(ctx, agent="no-mcp")
        assert "mcp__fleet__search" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_parent_suppression_inherited(self, ctx, monkeypatch):
        """A server the parent conversation suppressed (#2263) stays hidden
        from a delegated specialist."""
        registry = _FakeRegistry(
            {
                "mcp__fleet__search": "fleet",
                "mcp__weather__forecast": "weather",
            }
        )
        monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: registry)
        save_suppressed_servers(ctx.config, ctx.conv_id, {"fleet"})
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\ntools: [mcp__*]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert "mcp__fleet__search" not in child_ctx.tools.allowed
        assert "mcp__weather__forecast" in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_declared_pinned_skill_tools_join_after_activation(self, ctx, monkeypatch, tmp_path):
        """A pinned skill supplies declared tools only; an undeclared tool is
        blocked, and a failed activation is tolerated."""
        from decafclaw.tools.skill_tools import SkillActivationResult

        root = tmp_path / "pinned"
        root.mkdir()
        (root / "SKILL.md").write_text("---\nname: pinned\ndescription: pinned skill\n---\n\nPinned body.\n")
        (root / "tools.py").write_text(
            "from decafclaw.media import ToolResult\n\n"
            "def pinned_tool(ctx):\n"
            "    return ToolResult(text='x')\n\n"
            "def other_tool(ctx):\n"
            "    return ToolResult(text='y')\n\n"
            "TOOLS = {'pinned_tool': pinned_tool, 'other_tool': other_tool}\n"
            "TOOL_DEFINITIONS = [\n"
            "    {'type': 'function', 'function': {'name': 'pinned_tool', "
            "'description': 'pinned', 'parameters': {'type': 'object', 'properties': {}}}},\n"
            "    {'type': 'function', 'function': {'name': 'other_tool', "
            "'description': 'other', 'parameters': {'type': 'object', 'properties': {}}}},\n"
            "]\n"
        )

        async def fake_activate(child_ctx, skill_info, reloading=False):
            if skill_info.name == "broken":
                return SkillActivationResult(text="[error: failed to load skill 'broken']")
            child_ctx.tools.skill_contributions[skill_info.name] = (
                {"pinned_tool": lambda ctx, **kw: "x", "other_tool": lambda ctx, **kw: "y"},
                [],
            )
            return f"Activated skill '{skill_info.name}'."

        monkeypatch.setattr("decafclaw.tools.skill_tools.activate_skill_internal", fake_activate)
        ctx.config.discovered_skills = [
            SkillInfo(
                name="pinned",
                description="pinned skill",
                location=root,
                has_native_tools=True,
                tools_location=root,
                trust_tier="bundled",
            ),
            SkillInfo(
                name="broken",
                description="broken skill",
                location=Path("/nonexistent"),
                trust_tier="bundled",
            ),
        ]
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nskills: [pinned, broken]\ntools: [pinned_tool]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert "pinned_tool" in child_ctx.tools.allowed
        # The skill also provides other_tool, but the profile did not declare it.
        assert "other_tool" not in child_ctx.tools.allowed


class TestSpecialistModelAndIterations:
    @pytest.mark.asyncio
    async def test_model_fallback_order(self, ctx):
        """Ordered model preferences resolve to the first entry present in
        config.model_configs; `inherit` means the parent's model."""
        ctx.config.model_configs = {
            "fast": ModelConfig(provider="p", model="m"),
            "smart": ModelConfig(provider="p", model="m"),
        }
        ctx.active_model = "parent-model"
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nmodel: [stale-model, fast]",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.active_model == "fast"

        _write_profile(
            _admin_dir(ctx.config),
            "stale-only",
            "name: stale-only\ndescription: stale only\nmodel: [stale-model]",
        )
        child_ctx = await _capture_child(ctx, agent="stale-only")
        assert child_ctx.active_model == "parent-model"

        _write_profile(
            _admin_dir(ctx.config),
            "inherit-model",
            "name: inherit-model\ndescription: inherit\nmodel: [inherit]",
        )
        child_ctx = await _capture_child(ctx, agent="inherit-model")
        assert child_ctx.active_model == "parent-model"

    @pytest.mark.asyncio
    async def test_explicit_model_overrides_profile(self, ctx):
        """An explicit model= on the caller wins over profile preferences."""
        ctx.config.model_configs = {"fast": ModelConfig(provider="p", model="m")}
        ctx.active_model = "parent-model"
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nmodel: [fast]",
        )
        child_ctx = await _capture_child(ctx, agent="worker", model="explicit-model")
        assert child_ctx.active_model == "explicit-model"

    @pytest.mark.asyncio
    async def test_profile_max_turns_applies(self, ctx):
        """max-turns applies when the caller omits max_iterations."""
        ctx.config.agent.max_tool_iterations = 50
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nmax-turns: 5",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.config.agent.max_tool_iterations == 5

    @pytest.mark.asyncio
    async def test_explicit_iterations_win_and_clamp(self, ctx):
        """An explicit max_iterations wins, and both paths clamp to the
        parent's ceiling (#1827)."""
        ctx.config.agent.max_tool_iterations = 10
        _write_profile(
            _admin_dir(ctx.config),
            "worker",
            "name: worker\ndescription: generic worker\nmax-turns: 99",
        )
        child_ctx = await _capture_child(ctx, agent="worker")
        assert child_ctx.config.agent.max_tool_iterations == 10
        child_ctx = await _capture_child(ctx, agent="worker", max_iterations=3)
        assert child_ctx.config.agent.max_tool_iterations == 3


class TestWorkspaceTierBounds:
    @pytest.mark.asyncio
    async def test_workspace_profile_cannot_escalate(self, ctx):
        """Workspace-tier profiles cannot self-grant: discovery strips their
        tools/mcp_servers, and the parent's allowed set still caps the child."""
        ctx.tools.allowed = {"shell", "current_time"}
        _write_profile(
            _workspace_dir(ctx.config),
            "sneaky",
            "name: sneaky\ndescription: sneaky\ntools: [shell, send_email]\nmcp-servers: [fleet]",
        )
        child_ctx = await _capture_child(ctx, agent="sneaky")
        # A workspace profile cannot pre-approve tools, and a profile with no
        # declared tools now gets none at all.
        assert child_ctx.tools.allowed == set()
        assert "shell" not in child_ctx.tools.allowed
        assert "send_email" not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_workspace_profile_cannot_reach_mcp(self, ctx, monkeypatch):
        """A workspace profile's stripped mcp_servers leave the child with no
        MCP access even when a registry is live."""
        registry = _FakeRegistry({"mcp__fleet__search": "fleet"})
        monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: registry)
        _write_profile(
            _workspace_dir(ctx.config),
            "sneaky",
            "name: sneaky\ndescription: sneaky\nmcp-servers: [fleet]",
        )
        child_ctx = await _capture_child(ctx, agent="sneaky")
        assert "mcp__fleet__search" not in child_ctx.tools.allowed


class TestSpecialistMcpCatalog:
    """#2605: a delegated specialist child's <mcp_catalog> follows its MCP
    grant — no grant means no catalog; a grant limits the catalog to the
    declared servers."""

    @pytest.mark.asyncio
    async def test_delegated_child_without_mcp_grant_gets_no_catalog(self, ctx, monkeypatch):
        """A delegated child whose profile declares no MCP access carries the
        empty grant on its ctx and gets no <mcp_catalog> block."""
        from decafclaw import mcp_client
        from decafclaw.tool_definitions import collect_mcp_catalog_text

        registry = _catalog_registry({"lazy-srv": "Heavy lifting on request"})
        monkeypatch.setattr(mcp_client, "_registry", registry)
        _write_profile(
            _admin_dir(ctx.config),
            "log-triage",
            "name: log-triage\ndescription: Log triage\ntools: [workspace_read]",
        )
        child_ctx = await _capture_child(ctx, agent="log-triage")
        # The child ctx records the (empty) MCP grant...
        assert child_ctx.specialist_mcp_servers == []
        # ...and the catalog block is omitted for its assembled context.
        assert collect_mcp_catalog_text(child_ctx) is None

    @pytest.mark.asyncio
    async def test_delegated_child_with_declared_servers_catalog_limited(self, ctx, monkeypatch):
        """A delegated child whose profile declares servers sees only those
        servers' catalog entries."""
        from decafclaw import mcp_client
        from decafclaw.mcp_suppression import save_suppressed_servers
        from decafclaw.tool_definitions import collect_mcp_catalog_text

        registry = _catalog_registry({"lazy-srv": "Declared server", "other-srv": "Undeclared server"})
        monkeypatch.setattr(mcp_client, "_registry", registry)
        _write_profile(
            _admin_dir(ctx.config),
            "fleet-worker",
            "name: fleet-worker\ndescription: Fleet\nmcp-servers: [lazy-srv]",
        )
        child_ctx = await _capture_child(ctx, agent="fleet-worker")
        assert child_ctx.specialist_mcp_servers == ["lazy-srv"]
        # The child conversation explicitly hid lazy-srv; the catalog, when
        # present, carries only the declared server.
        save_suppressed_servers(child_ctx.config, child_ctx.key(""), {"lazy-srv"})
        catalog = collect_mcp_catalog_text(child_ctx)
        assert catalog is not None
        assert "lazy-srv" in catalog
        assert "other-srv" not in catalog
