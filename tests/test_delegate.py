"""Tests for sub-agent delegation."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.tools.delegate import (
    _PARENT_CHANNEL_INSTRUCTION,
    _READ_ONLY_INSTRUCTION,
    DEFAULT_CHILD_SYSTEM_PROMPT,
    run_child_turn,
    tool_delegate_task,
    tool_delegate_tasks,
)


def _text(result):
    """Extract text from a str / ToolResult / (text, data) tuple."""
    if isinstance(result, ToolResult):
        return result.text
    if isinstance(result, tuple):
        return result[0]
    return result


def _mock_llm_response(content="child result"):
    return {
        "content": content,
        "tool_calls": None,
        "role": "assistant",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


@pytest.fixture
def ctx(config):
    """ctx fixture with a ConversationManager attached (required for delegation)."""
    from decafclaw.context import Context

    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "test-conv"
    context.channel_id = "test-channel"
    context.user_id = "testuser"
    context.manager = ConversationManager(config, bus)
    return context


class TestRunChildTurn:
    @pytest.mark.asyncio
    async def test_basic_child_turn(self, ctx):
        """Child agent runs and returns (text, None) when no schema given."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="child says hello")

            result = await run_child_turn(ctx, "say hello")

        assert result == ("child says hello", None)
        mock_run.assert_called_once()

        # Check the child context passed to run_agent_turn
        call_args = mock_run.call_args
        child_ctx = call_args[0][0]
        assert child_ctx.config.agent.max_tool_iterations == 10
        assert child_ctx.config.system_prompt.startswith(DEFAULT_CHILD_SYSTEM_PROMPT)
        # #2492: the named parent channel rides in every child's prompt.
        assert _PARENT_CHANNEL_INSTRUCTION in child_ctx.config.system_prompt

    @pytest.mark.asyncio
    async def test_child_inherits_parent_confirmation_channel(self, ctx):
        """#2492: the child inherits the parent's request_confirmation
        closure, so an ask_user_* widget from a child surfaces in the
        PARENT conversation — the subscribed channel that makes the child's
        question answerable. Pinned by identity: swapping the binding would
        silently strand the child's widget."""

        def marker(request):  # stand-in for the manager-bound closure
            raise AssertionError("not called by run_child_turn")

        ctx.request_confirmation = marker
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task")
        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.request_confirmation is marker

    @pytest.mark.asyncio
    async def test_delegate_task_excluded_from_child(self, ctx):
        """The delegate_task tool is excluded from child's allowed tools."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert "delegate_task" not in child_ctx.tools.allowed
        assert "activate_skill" not in child_ctx.tools.allowed
        # Core tools should be inherited
        assert "current_time" in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_inherits_parent_skill_data(self, ctx):
        """Child inherits parent's skill_data."""
        ctx.skills.data = {"vault_base_path": "obsidian/main"}

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.skills.data == {"vault_base_path": "obsidian/main"}

    @pytest.mark.asyncio
    async def test_inherits_parent_extra_tools(self, ctx):
        """Child inherits parent's extra_tools from activated skills.
        Uses a non-vault example since vault tools have their own
        allowlist policy (see TestVaultAccessPolicy)."""
        ctx.tools.extra = {"some_skill_tool": lambda ctx, **kw: "data"}

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert "some_skill_tool" in child_ctx.tools.extra
        assert "some_skill_tool" in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_timeout(self, ctx):
        """Child that exceeds timeout returns error."""

        async def slow_turn(*args, **kwargs):
            await asyncio.sleep(10)

        ctx.config.agent.child_timeout_sec = 0.1

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=slow_turn):
            result = await run_child_turn(ctx, "slow task")

        assert "timed out" in _text(result)

    @pytest.mark.asyncio
    async def test_child_error(self, ctx):
        """Child that raises returns error text containing the exception message."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=Exception("boom")):
            result = await run_child_turn(ctx, "bad task")

        # _start_turn catches the exception and forwards it as [error: boom]
        assert "boom" in _text(result)

    @pytest.mark.asyncio
    async def test_cancel_propagation(self, ctx):
        """Parent cancel event is propagated to child context."""
        cancel = asyncio.Event()
        ctx.cancelled = cancel

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.cancelled is cancel

    @pytest.mark.asyncio
    async def test_no_manager_returns_error(self, ctx):
        """Missing manager on parent ctx returns an error."""
        ctx.manager = None

        result = await run_child_turn(ctx, "task")

        assert "error" in _text(result)
        assert "manager" in _text(result).lower()

    @pytest.mark.asyncio
    async def test_threads_parent_user_id(self, ctx):
        """Child turn inherits parent's user_id."""
        ctx.user_id = "alice"

        seen = {}

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            seen["user_id"] = child_ctx.user_id
            return ToolResult(text="done")

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=fake_run_agent_turn):
            await run_child_turn(ctx, "whatever")

        assert seen["user_id"] == "alice"


class TestToolDelegateTask:
    @pytest.mark.asyncio
    async def test_single_task(self, ctx):
        """Single task returns result wrapped in ToolResult."""
        with patch(
            "decafclaw.tools.delegate.run_child_turn", new_callable=AsyncMock, return_value=("result one", None)
        ):
            result = await tool_delegate_task(ctx, "do thing")

        assert isinstance(result, ToolResult)
        assert result.text == "result one"
        # Awaited runs surface child_conv_id on data (#2300) so the parent
        # can consult the same child again via conv_id.
        assert result.data["child_conv_id"].startswith("test-conv--child-")

    @pytest.mark.asyncio
    async def test_empty_task(self, ctx):
        """Empty task returns error."""
        result = await tool_delegate_task(ctx, "")
        assert "error" in _text(result)

    @pytest.mark.asyncio
    async def test_whitespace_task(self, ctx):
        """Whitespace-only task returns error."""
        result = await tool_delegate_task(ctx, "   ")
        assert "error" in _text(result)


class TestChildIterationBudget:
    """Caller-sized child iteration budgets (#1827).

    `delegate_task` exposes `max_iterations`, threaded to
    `run_child_turn`. Omitted keeps the historical child default;
    an explicit value is honored; an oversized value is clamped to the
    parent's `agent.max_tool_iterations`.
    """

    @pytest.mark.asyncio
    async def test_omitted_uses_child_default(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert ctx.config.agent.child_max_tool_iterations == 10
        assert child_ctx.config.agent.max_tool_iterations == 10

    @pytest.mark.asyncio
    async def test_explicit_budget_honored(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", max_iterations=25)

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.config.agent.max_tool_iterations == 25

    @pytest.mark.asyncio
    async def test_oversized_budget_clamped_to_parent(self, ctx):
        ctx.config.agent.max_tool_iterations = 20

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", max_iterations=500)

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.config.agent.max_tool_iterations == 20

    @pytest.mark.asyncio
    async def test_tool_wrapper_threads_budget_single_and_batch(self, ctx):
        seen = []

        async def fake_run(parent_ctx, task, model="", max_iterations=0, **kwargs):
            seen.append(max_iterations)
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await tool_delegate_task(ctx, "task", max_iterations=30)
            await tool_delegate_tasks(ctx, ["a", "b"], max_iterations=40)

        assert seen[0] == 30
        assert seen[1:] == [40, 40]

    @pytest.mark.asyncio
    async def test_tool_wrapper_omitted_threads_zero(self, ctx):
        """Omitted budget reaches `run_child_turn` as 0 (child default)."""
        seen = []

        async def fake_run(parent_ctx, task, model="", max_iterations=0, **kwargs):
            seen.append(max_iterations)
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await tool_delegate_task(ctx, "task")

        assert seen == [0]

    def test_definition_documents_max_iterations(self):
        from decafclaw.tools.delegate import DELEGATE_TOOL_DEFINITIONS

        params = DELEGATE_TOOL_DEFINITIONS[0]["function"]["parameters"]["properties"]
        assert params["max_iterations"]["type"] == "integer"
        assert "default" in params["max_iterations"]["description"].lower()
        assert "research" in params["max_iterations"]["description"].lower()


# -- Structured return schema (#395) ------------------------------------------


class TestParseStructuredOutput:
    """Unit tests for the JSON-block extraction helper."""

    def test_valid_object_extracts_and_strips(self):
        from decafclaw.tools.delegate import _parse_structured_output

        text = 'Found 3 issues in the auth module.\n\n```json\n{"count": 3, "severity": "medium"}\n```\nTrailing prose.'
        parsed, prose = _parse_structured_output(text)
        assert parsed == {"count": 3, "severity": "medium"}
        # Block is stripped from the prose half so the auto-rendered
        # ToolResult.data block doesn't get duplicated by the agent loop.
        assert "```json" not in prose
        assert "Found 3 issues" in prose
        assert "Trailing prose" in prose

    def test_no_json_block_returns_none(self):
        from decafclaw.tools.delegate import _parse_structured_output

        parsed, prose = _parse_structured_output("Just prose, no json.")
        assert parsed is None
        assert prose == "Just prose, no json."

    def test_malformed_json_returns_none(self):
        from decafclaw.tools.delegate import _parse_structured_output

        text = "prose\n```json\n{not valid json,\n```"
        parsed, prose = _parse_structured_output(text)
        assert parsed is None
        # On parse failure, prose is the original text unchanged so the
        # caller can fall back to text-only return cleanly.
        assert prose == text

    def test_list_root_is_accepted(self):
        """Schema is opaque — non-object roots parse fine since we
        don't enforce the shape."""
        from decafclaw.tools.delegate import _parse_structured_output

        text = "ok\n```json\n[1, 2, 3]\n```"
        parsed, prose = _parse_structured_output(text)
        assert parsed == [1, 2, 3]

    def test_empty_input_returns_none(self):
        from decafclaw.tools.delegate import _parse_structured_output

        parsed, prose = _parse_structured_output("")
        assert parsed is None
        assert prose == ""


class TestStructuredReturns:
    """Behaviour of `tool_delegate_task` with `return_schema`."""

    @pytest.mark.asyncio
    async def test_no_schema_text_only(self, ctx):
        """Without schema → the child's prose lands on .text; data carries
        only child_conv_id for multi-turn consultation (#2300)."""
        with patch(
            "decafclaw.tools.delegate.run_child_turn", new_callable=AsyncMock, return_value=("just prose", None)
        ):
            result = await tool_delegate_task(ctx, "do thing")
        assert result.text == "just prose"
        assert result.data["child_conv_id"].startswith("test-conv--child-")

    @pytest.mark.asyncio
    async def test_schema_with_valid_json_populates_data(self, ctx):
        """With schema → prose lands on .text, parsed JSON on .data.
        Parsing now happens inside run_child_turn, so the mock returns
        the post-parsed tuple."""
        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            new_callable=AsyncMock,
            return_value=(
                "Analyzed the auth module — three issues found.",
                {"count": 3, "items": ["x", "y", "z"]},
            ),
        ):
            result = await tool_delegate_task(
                ctx,
                "audit auth",
                return_schema={"count": "int", "items": "list[str]"},
            )
        assert result.data["count"] == 3
        assert result.data["items"] == ["x", "y", "z"]
        # child_conv_id rides alongside the parsed payload (#2300).
        assert result.data["child_conv_id"].startswith("test-conv--child-")
        # Prose half is stripped of the JSON block.
        assert "```json" not in result.text
        assert "three issues found" in result.text

    @pytest.mark.asyncio
    async def test_schema_with_no_json_falls_back_to_prose(self, ctx, caplog):
        """Child forgot to emit JSON → silent fallback, debug log.
        With parsing moved into run_child_turn, the fallback shows up
        as (raw_text, None)."""
        with patch(
            "decafclaw.tools.delegate.run_child_turn", new_callable=AsyncMock, return_value=("forgot the json", None)
        ):
            result = await tool_delegate_task(
                ctx,
                "audit",
                return_schema={"count": "int"},
            )
        assert result.text == "forgot the json"
        # Prose fallback still surfaces child_conv_id (#2300).
        assert result.data["child_conv_id"].startswith("test-conv--child-")

    @pytest.mark.asyncio
    async def test_schema_with_malformed_json_falls_back(self, ctx):
        """Bad JSON → silent fallback, raw text returned as-is."""
        bad = "prose\n```json\n{bad json,\n```"
        with patch("decafclaw.tools.delegate.run_child_turn", new_callable=AsyncMock, return_value=(bad, None)):
            result = await tool_delegate_task(
                ctx,
                "audit",
                return_schema={"count": "int"},
            )
        assert result.text == bad
        # Prose fallback still surfaces child_conv_id (#2300).
        assert result.data["child_conv_id"].startswith("test-conv--child-")

    @pytest.mark.asyncio
    async def test_schema_passes_through_to_child_turn(self, ctx):
        """Verify the schema reaches `run_child_turn` so the addendum
        gets rendered into the child system prompt."""
        seen = {}

        async def fake_run(parent_ctx, task, model="", max_iterations=0, **kwargs):
            seen["schema"] = kwargs.get("return_schema")
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await tool_delegate_task(
                ctx,
                "go",
                return_schema={"foo": "bar"},
            )
        assert seen["schema"] == {"foo": "bar"}

    @pytest.mark.asyncio
    async def test_render_schema_addendum_in_child_prompt(self, ctx, monkeypatch):
        """End-to-end: schema arrives, child system prompt contains
        the rendered JSON example."""
        seen_prompts = []

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            seen_prompts.append(child_ctx.config.system_prompt)
            return ToolResult(text='ok\n```json\n{"x": 1}\n```')

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        result = await tool_delegate_task(
            ctx,
            "investigate",
            return_schema={"x": "int", "items": ["a", "b"]},
        )
        assert seen_prompts, "child agent never ran"
        prompt = seen_prompts[0]
        # Addendum text + the rendered schema both present.
        assert "fenced JSON block matching this exact schema" in prompt
        assert '"x": "int"' in prompt
        # End-to-end the parsed payload landed (plus child_conv_id, #2300).
        assert result.data["x"] == 1
        assert result.data["child_conv_id"].startswith("test-conv--child-")


class TestStrictReturnMode:
    """Opt-in strict return mode (#1123): validate the child's structured
    submission before accepting it; the permissive prose fallback stays the
    default behavior."""

    def test_token_matches_type_tokens(self):
        from decafclaw.tools.delegate import _token_matches

        assert _token_matches("int", 3) is True
        assert _token_matches("int", True) is False  # bool is not an int
        assert _token_matches("int", "3") is False
        assert _token_matches("number", 2.5) is True
        assert _token_matches("string", "x") is True
        assert _token_matches("string", 5) is False
        assert _token_matches("bool", True) is True
        assert _token_matches("bool", 0) is False
        assert _token_matches("null", None) is True
        assert _token_matches("list[string]", ["a", "b"]) is True
        assert _token_matches("list[string]", ["a", 1]) is False
        assert _token_matches("list[string]", "a") is False
        assert _token_matches("low|medium|high", "high") is True
        assert _token_matches("low|medium|high", "red") is False

    def test_validate_return_schema_errors(self):
        from decafclaw.tools.delegate import _validate_return_schema

        assert _validate_return_schema({"count": "int"}, {"count": 1}) == []
        errors = _validate_return_schema({"count": "int", "severity": "string"}, {"count": 1})
        assert errors == ["missing required field 'severity'"]

    @pytest.mark.asyncio
    async def test_strict_valid_submission_returns_parsed(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text='Looks clean.\n```json\n{"count": 2}\n```')

            text, data = await run_child_turn(ctx, "audit auth", return_schema={"count": "int"}, strict=True)

        assert data == {"count": 2}
        assert "Looks clean" in text
        assert "```json" not in text

    @pytest.mark.asyncio
    async def test_strict_missing_field_fails(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text='```json\n{"count": 2}\n```')

            text, data = await run_child_turn(
                ctx,
                "audit auth",
                return_schema={"count": "int", "severity": "string"},
                strict=True,
            )

        assert text.startswith("[error:")
        assert "missing required field 'severity'" in text
        structured = data["structured"]
        assert structured["ok"] is False
        assert structured["errors"][0] == "missing required field 'severity'"

    @pytest.mark.asyncio
    async def test_strict_invalid_type_fails_with_field_error(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text='```json\n{"count": "two"}\n```')

            text, data = await run_child_turn(ctx, "audit auth", return_schema={"count": "int"}, strict=True)

        assert text.startswith("[error:")
        assert "field 'count'" in text
        assert data["structured"]["ok"] is False

    @pytest.mark.asyncio
    async def test_strict_malformed_json_fails_explicitly(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="prose only\n```json\n{bad json\n```")

            text, data = await run_child_turn(ctx, "audit auth", return_schema={"count": "int"}, strict=True)

        assert text.startswith("[error:")
        assert "no parseable JSON block" in text
        assert data["structured"]["ok"] is False

    @pytest.mark.asyncio
    async def test_strict_requires_return_schema(self, ctx):
        result = await tool_delegate_task(ctx, "do thing", strict=True)

        assert isinstance(result, ToolResult)
        assert result.text.startswith("[error:")
        assert "strict=true requires return_schema" in result.text

    @pytest.mark.asyncio
    async def test_strict_false_permissive_falls_back_to_prose(self, ctx):
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="just prose, no json")

            text, data = await run_child_turn(ctx, "audit auth", return_schema={"count": "int"}, strict=False)

        assert data is None
        assert text == "just prose, no json"

    @pytest.mark.asyncio
    async def test_batch_strict_marks_failed_entry_not_silent(self, ctx):
        async def fake_run(parent_ctx, task, **kwargs):
            if task == "bad":
                return (
                    "[error: structured return validation failed: missing required field 'x']",
                    {"structured": {"ok": False, "errors": ["missing required field 'x'"], "raw": "{}"}},
                )
            return ("prose ok", {"ok": True})

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            result = await tool_delegate_tasks(ctx, ["bad", "good"], strict=True, return_schema={"x": "int"})

        assert result.data["summary"]["ok"] == 1
        assert result.data["summary"]["failed"] == 1
        failed = result.data["results"][0]
        assert failed["ok"] is False
        assert "missing required field" in failed["error"]


class TestDelegateRoutingThroughManager:
    @pytest.mark.asyncio
    async def test_delegate_routes_through_manager(self, ctx, monkeypatch):
        """delegate_task routes child turns through ConversationManager.enqueue_turn."""
        seen = []
        orig_enqueue = ctx.manager.enqueue_turn

        async def spy_enqueue(conv_id, *, kind, prompt, **kwargs):
            seen.append({"conv_id": conv_id, "kind": kind, "prompt": prompt[:40]})
            return await orig_enqueue(conv_id, kind=kind, prompt=prompt, **kwargs)

        monkeypatch.setattr(ctx.manager, "enqueue_turn", spy_enqueue)

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            return ToolResult(text="done")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        result = await tool_delegate_task(ctx, "do a thing")

        assert len(seen) == 1
        assert seen[0]["kind"] is TurnKind.CHILD_AGENT
        assert "--child-" in seen[0]["conv_id"]
        assert "done" in _text(result)

    @pytest.mark.asyncio
    async def test_child_conv_id_format(self, ctx, monkeypatch):
        """Child conv_id is based on parent conv_id with a unique suffix."""
        seen_conv_ids = []
        orig_enqueue = ctx.manager.enqueue_turn

        async def spy_enqueue(conv_id, *, kind, prompt, **kwargs):
            seen_conv_ids.append(conv_id)
            return await orig_enqueue(conv_id, kind=kind, prompt=prompt, **kwargs)

        monkeypatch.setattr(ctx.manager, "enqueue_turn", spy_enqueue)
        monkeypatch.setattr(
            "decafclaw.agent.run_agent_turn",
            AsyncMock(return_value=ToolResult(text="ok")),
        )

        await tool_delegate_task(ctx, "task one")
        await tool_delegate_task(ctx, "task two")

        assert len(seen_conv_ids) == 2
        # Both should start with parent conv_id
        assert seen_conv_ids[0].startswith("test-conv--child-")
        assert seen_conv_ids[1].startswith("test-conv--child-")
        # They should be different (random suffix)
        assert seen_conv_ids[0] != seen_conv_ids[1]


# -- Vault access policy (#396) -----------------------------------------------


class TestVaultAccessPolicy:
    """Children get NO vault access by default; parent opts in via flags."""

    @pytest.mark.asyncio
    async def test_default_blocks_all_vault_tools(self, ctx):
        """No flags → child can't call any vault tool, read or write."""
        from decafclaw.tools.delegate import (
            _VAULT_READ_TOOLS,
            _VAULT_WRITE_TOOLS,
        )

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        for tool in _VAULT_READ_TOOLS:
            assert tool not in child_ctx.tools.allowed, f"{tool} should be excluded by default"
        for tool in _VAULT_WRITE_TOOLS:
            assert tool not in child_ctx.tools.allowed, f"{tool} should always be excluded for children"
        # Default also disables proactive retrieval.
        assert child_ctx.skip_vault_retrieval is True

    @pytest.mark.asyncio
    async def test_allow_vault_read_lets_in_read_set_only(self, ctx):
        """Opt-in for read tools; writes still excluded."""
        from decafclaw.tools.delegate import (
            _VAULT_READ_TOOLS,
            _VAULT_WRITE_TOOLS,
        )

        # Seed parent with the vault tools as activated-skill tools so
        # the inheritance path actually has something to keep/exclude.
        ctx.tools.extra = {tool: (lambda ctx, **kw: "x") for tool in _VAULT_READ_TOOLS | _VAULT_WRITE_TOOLS}

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", allow_vault_read=True)

        child_ctx = mock_run.call_args[0][0]
        for tool in _VAULT_READ_TOOLS:
            assert tool in child_ctx.tools.allowed, f"{tool} should be allowed when allow_vault_read=True"
        for tool in _VAULT_WRITE_TOOLS:
            assert tool not in child_ctx.tools.allowed, f"{tool} should never be allowed for children"

    @pytest.mark.asyncio
    async def test_allow_vault_retrieval_enables_proactive_retrieval(self, ctx):
        """Opt-in for proactive retrieval flips skip_vault_retrieval off."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", allow_vault_retrieval=True)

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.skip_vault_retrieval is False

    @pytest.mark.asyncio
    async def test_flags_combine(self, ctx):
        """Both flags can be set together."""
        from decafclaw.tools.delegate import (
            _VAULT_READ_TOOLS,
            _VAULT_WRITE_TOOLS,
        )

        ctx.tools.extra = {tool: (lambda ctx, **kw: "x") for tool in _VAULT_READ_TOOLS | _VAULT_WRITE_TOOLS}

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(
                ctx,
                "task",
                allow_vault_retrieval=True,
                allow_vault_read=True,
            )

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.skip_vault_retrieval is False
        for tool in _VAULT_READ_TOOLS:
            assert tool in child_ctx.tools.allowed
        for tool in _VAULT_WRITE_TOOLS:
            assert tool not in child_ctx.tools.allowed

    @pytest.mark.asyncio
    async def test_tool_wrapper_threads_flags_through(self, ctx):
        """`tool_delegate_task` parameters reach `run_child_turn`."""
        seen = {}

        async def fake_run(parent_ctx, task, model="", max_iterations=0, **kwargs):
            seen["allow_vault_retrieval"] = kwargs.get("allow_vault_retrieval")
            seen["allow_vault_read"] = kwargs.get("allow_vault_read")
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await tool_delegate_task(
                ctx,
                "task",
                allow_vault_retrieval=True,
                allow_vault_read=True,
            )

        assert seen == {
            "allow_vault_retrieval": True,
            "allow_vault_read": True,
        }


class TestDelegateTasks:
    """Parallel batch dispatch via `delegate_tasks` (#397).

    These tests patch ``run_child_turn`` so we can control per-task
    return values, simulate failures, and observe concurrency without
    spinning up real child agents.
    """

    @pytest.mark.asyncio
    async def test_happy_path_three_tasks(self, ctx):
        """Three tasks all return prose; result has ok entries in
        input order, summary counts match, and the parent emits one
        progress event per child."""
        # Subscribe to the real bus rather than replacing ctx.publish. An
        # earlier version of this test installed a fake `publish(event_type,
        # payload)` accepting a positional dict — which is exactly how
        # delegate.py called it, and exactly what Context.publish does NOT
        # accept. The mock encoded the bug as the contract, so the assertions
        # below passed for two months while no event ever reached the bus
        # in production (#721).
        published: list[dict] = []
        ctx.event_bus.subscribe(lambda event: published.append(event))

        async def fake_run(parent_ctx, task, **kwargs):
            return (f"result for {task}", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(ctx, ["a", "b", "c"])

        assert isinstance(result, ToolResult)
        assert result.data["summary"] == {"total": 3, "ok": 3, "failed": 0}
        results = result.data["results"]
        assert [r["index"] for r in results] == [0, 1, 2]
        assert all(r["ok"] for r in results)
        assert results[0]["text"] == "result for a"
        assert results[1]["text"] == "result for b"
        assert results[2]["text"] == "result for c"
        assert "3 subtasks" in result.text
        # One progress event per completion, as delivered by the real bus.
        statuses = [e for e in published if e.get("type") == "tool_status"]
        assert len(statuses) == 3, f"expected 3 tool_status events on the bus, got {len(statuses)}: {published}"
        assert all(e["tool"] == "delegate_tasks" for e in statuses)
        # Payload keys must be top-level on the event — that is where every
        # consumer reads them (web/websocket.py reads event["tool"]), and a
        # positional dict would nest them under an argument instead.
        assert all("subtasks complete" in e["message"] for e in statuses)

    @pytest.mark.asyncio
    async def test_mixed_failures(self, ctx):
        """One child returns an error ToolResult, another raises;
        siblings still complete and the result reflects per-task
        status."""

        async def fake_run(parent_ctx, task, **kwargs):
            if task == "boom":
                raise RuntimeError("kaboom")
            if task == "softfail":
                return ("[error: subtask timed out]", None)
            return (f"ok for {task}", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(
                ctx,
                ["fine", "softfail", "boom", "alsofine"],
            )

        assert result.data["summary"] == {
            "total": 4,
            "ok": 2,
            "failed": 2,
        }
        results = result.data["results"]
        assert results[0] == {"index": 0, "ok": True, "text": "ok for fine"}
        assert results[1]["ok"] is False
        assert "[error: subtask timed out]" in results[1]["error"]
        assert results[2]["ok"] is False
        assert "kaboom" in results[2]["error"]
        assert results[3] == {
            "index": 3,
            "ok": True,
            "text": "ok for alsofine",
        }

    @pytest.mark.asyncio
    async def test_batch_classifies_capitalized_error_marker(self, ctx):
        """A child whose text uses a capitalized [Error marker is a failed
        task: batch classification reads the shared structured status
        (#1332), not an ad-hoc case-sensitive prefix check."""

        async def fake_run(parent_ctx, task, **kwargs):
            return ("[Error: subtask failed]", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(ctx, ["boom"])

        assert result.data["summary"] == {"total": 1, "ok": 0, "failed": 1}
        assert result.data["results"][0]["ok"] is False

    @pytest.mark.asyncio
    async def test_batch_classifies_colonless_error_marker(self, ctx):
        """A colonless [error marker classifies as a failure too — the shared
        classifier matches the marker, not the full prefix (#1332)."""

        async def fake_run(parent_ctx, task, **kwargs):
            return ("[error subtask failed]", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(ctx, ["boom"])

        assert result.data["summary"] == {"total": 1, "ok": 0, "failed": 1}
        assert result.data["results"][0]["ok"] is False

    @pytest.mark.asyncio
    async def test_empty_list_errors(self, ctx):
        result = await tool_delegate_tasks(ctx, [])
        assert isinstance(result, ToolResult)
        assert result.text.startswith("[error:")
        assert "non-empty list" in result.text

    @pytest.mark.asyncio
    async def test_blank_entry_errors(self, ctx):
        result = await tool_delegate_tasks(ctx, ["valid", "  "])
        assert result.text.startswith("[error:")
        assert "tasks[1]" in result.text

    @pytest.mark.asyncio
    async def test_non_string_entry_errors(self, ctx):
        result = await tool_delegate_tasks(ctx, ["valid", 42])  # type: ignore[list-item]
        assert result.text.startswith("[error:")
        assert "tasks[1]" in result.text

    @pytest.mark.asyncio
    async def test_over_cap_errors(self, ctx):
        ctx.config.agent.max_tasks_per_delegate_call = 2
        result = await tool_delegate_tasks(ctx, ["a", "b", "c"])
        assert result.text.startswith("[error:")
        assert "cap is 2" in result.text

    @pytest.mark.asyncio
    async def test_concurrency_cap_honored(self, ctx):
        """With cap=2 and 4 tasks, never more than 2 children are
        in-flight simultaneously."""
        ctx.config.agent.max_parallel_delegates = 2
        ctx.config.agent.max_tasks_per_delegate_call = 10
        # This fake requires two children in fake_run at once; the #2437
        # stagger gate would hold a sibling before its first LLM call and
        # deadlock the barrier. The semaphore cap is what's under test
        # here — the stagger has its own tests.
        ctx.config.agent.delegate_prefix_stagger_sec = 0

        state = {"in_flight": 0, "max_observed": 0}
        state_lock = asyncio.Lock()
        cap_full = asyncio.Event()

        async def fake_run(parent_ctx, task, **kwargs):
            async with state_lock:
                state["in_flight"] += 1
                if state["in_flight"] > state["max_observed"]:
                    state["max_observed"] = state["in_flight"]
                if state["in_flight"] >= 2:
                    cap_full.set()
            # Wait until both slots are occupied before any one releases,
            # so a buggy implementation that allowed 3+ would visibly
            # exceed the cap.
            await cap_full.wait()
            async with state_lock:
                state["in_flight"] -= 1
            return (f"done {task}", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(
                ctx,
                ["a", "b", "c", "d"],
            )

        assert state["max_observed"] == 2
        assert result.data["summary"]["ok"] == 4

    @pytest.mark.asyncio
    async def test_structured_return_parses_per_task(self, ctx):
        """When return_schema is supplied, each successful entry's
        data is the parsed JSON and text is the prose.

        Parsing happens inside run_child_turn now, so the mock returns
        the post-parsed (prose, data) tuple."""

        async def fake_run(parent_ctx, task, **kwargs):
            return (f"prose for {task}", {"task": task, "score": 7})

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            result = await tool_delegate_tasks(
                ctx,
                ["x", "y"],
                return_schema={"task": "string", "score": 0},
            )

        results = result.data["results"]
        assert results[0]["data"] == {"task": "x", "score": 7}
        assert results[0]["text"] == "prose for x"
        assert results[1]["data"] == {"task": "y", "score": 7}
        assert results[1]["text"] == "prose for y"

    @pytest.mark.asyncio
    async def test_event_override_routed_to_child_id(self, ctx):
        """Each child's run_child_turn call gets a unique override
        for `event_context_id`, so parent UI doesn't get flooded."""
        seen_overrides: list[str | None] = []

        async def fake_run(parent_ctx, task, **kwargs):
            seen_overrides.append(kwargs.get("event_context_id_override"))
            return (f"ok {task}", None)

        with patch(
            "decafclaw.tools.delegate.run_child_turn",
            side_effect=fake_run,
        ):
            await tool_delegate_tasks(ctx, ["a", "b", "c"])

        assert all(o is not None for o in seen_overrides)
        assert len(set(seen_overrides)) == 3  # all distinct
        assert all("delegate-tasks-child-" in o for o in seen_overrides)

    @pytest.mark.asyncio
    async def test_run_child_turn_event_override_kwarg(self, ctx):
        """The new `event_context_id_override` kwarg on
        `run_child_turn` reaches the setup callback that
        `enqueue_turn` invokes — so the singular path stays unaffected
        and the plural override actually lands on the child ctx."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(
                ctx,
                "task",
                event_context_id_override="custom-override-id",
            )

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.event_context_id == "custom-override-id"

    @pytest.mark.asyncio
    async def test_singular_event_routing_unchanged(self, ctx):
        """When the override is omitted (singular case), the child
        still routes events to the parent's subscriber id."""
        ctx.event_context_id = "parent-subscriber-id"
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")

            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        assert child_ctx.event_context_id == "parent-subscriber-id"


class TestSharedBatchEngine:
    """#1336: the batch fan-out routes through the shared run_concurrent helper."""

    @pytest.mark.asyncio
    async def test_delegate_tasks_calls_run_concurrent(self, ctx):
        """tool_delegate_tasks fans out via the shared engine with the
        configured concurrency cap; its results and summary pass through."""
        seen: dict = {}

        async def fake_run_concurrent(worker, items, concurrency, publish_status, **kwargs):
            seen["items"] = list(items)
            seen["concurrency"] = concurrency
            return (
                [{"index": i, "ok": True, "text": f"done {t}"} for i, t in enumerate(items)],
                {"total": len(items), "ok": len(items), "failed": 0},
            )

        with patch("decafclaw.tools.delegate.run_concurrent", side_effect=fake_run_concurrent):
            result = await tool_delegate_tasks(ctx, ["a", "b"])

        assert seen["items"] == ["a", "b"]
        assert seen["concurrency"] == ctx.config.agent.max_parallel_delegates
        assert result.data["summary"] == {"total": 2, "ok": 2, "failed": 0}
        assert result.data["results"][1]["text"] == "done b"


# -- Abnormal child termination must still hand back accumulated work (#707 round 1) --


class TestChildAbnormalTermination:
    """#707 stopped `_finalize_with_note` from re-delivering accumulated
    preambles on abnormal turn end, because interactive transports already
    render each one live via `text_before_tools`. A child agent turn has no
    transport watching it live — the parent LLM never subscribes to the
    event bus — so `ToolResult.text` (routed back through
    `run_child_turn`) is its only channel for the child's work. These tests
    drive a REAL child turn (only `call_llm` is mocked, not
    `run_agent_turn`) through `ConversationManager.enqueue_turn` so the
    actual `TurnRunner._finalize_max_iterations` /
    `_finalize_with_note` code runs with a real `ctx.is_child` flag,
    matching the review finding that flagged this as an untested
    programmatic-caller path."""

    @pytest.mark.asyncio
    async def test_child_max_iterations_delivers_accumulated_text(self, ctx):
        """Child hits max_tool_iterations; the grace-turn LLM call returns
        empty content, so the turn falls back to `_finalize_max_iterations`.
        Because the real child ctx has `is_child=True`, the delivered text
        must still include what the child accumulated before hitting the
        wall — dropping it here would silently lose the child's work with
        no other channel back to the parent (children also run with
        `skip_reflection=True`, so the reflection judge doesn't get a
        second look either)."""
        ctx.config.llm.streaming = False

        preamble = "Let me check the workspace files for that."
        tool_call_response = {
            "content": preamble,
            "tool_calls": [
                {
                    "id": "tc1",
                    "function": {
                        "name": "definitely_not_a_real_tool",
                        "arguments": "{}",
                    },
                }
            ],
            "role": "assistant",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        empty_grace_response = {
            "content": "",
            "tool_calls": None,
            "role": "assistant",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

        with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
            # Two tool-call iterations (budget=2), then the grace-turn call
            # returns empty content, forcing the max-iterations fallback.
            mock_llm.side_effect = [
                tool_call_response,
                tool_call_response,
                empty_grace_response,
            ]
            text, data = await run_child_turn(ctx, "loop forever", max_iterations=2)

        assert data is None
        assert "max tool iterations" in text
        assert preamble in text, (
            "child's accumulated preamble was dropped from the delivered "
            "text — the parent agent has no other channel to see it"
        )

    @pytest.mark.asyncio
    async def test_child_max_iterations_archives_only_the_note(self, ctx, monkeypatch):
        """The is_child delivery gate must not reopen the archive
        duplication #675 fixed: only the note is ever appended to
        history/archive, for children exactly as for interactive turns."""
        ctx.config.llm.streaming = False

        seen_conv_ids: list[str] = []
        orig_enqueue = ctx.manager.enqueue_turn

        async def spy_enqueue(conv_id, *, kind, prompt, **kwargs):
            seen_conv_ids.append(conv_id)
            return await orig_enqueue(conv_id, kind=kind, prompt=prompt, **kwargs)

        monkeypatch.setattr(ctx.manager, "enqueue_turn", spy_enqueue)

        preamble = "Let me check the workspace files for that."
        tool_call_response = {
            "content": preamble,
            "tool_calls": [
                {
                    "id": "tc1",
                    "function": {
                        "name": "definitely_not_a_real_tool",
                        "arguments": "{}",
                    },
                }
            ],
            "role": "assistant",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        empty_grace_response = {
            "content": "",
            "tool_calls": None,
            "role": "assistant",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

        with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
            mock_llm.side_effect = [
                tool_call_response,
                tool_call_response,
                empty_grace_response,
            ]
            text, _ = await run_child_turn(ctx, "loop forever", max_iterations=2)

        assert preamble in text  # sanity: delivery half still holds here

        from decafclaw.archive import read_archive

        assert len(seen_conv_ids) == 1
        archived = read_archive(ctx.config, seen_conv_ids[0])
        occurrences = sum((m.get("content") or "").count(preamble) for m in archived if m.get("role") == "assistant")
        # The preamble was emitted and archived once per tool-call iteration
        # (2). The finalizer's note must not add a third occurrence.
        assert occurrences == 2, (
            f"preamble archived {occurrences}x — the finalizer is "
            "re-archiving already-archived text even though it now "
            "re-delivers it to the parent"
        )

    @pytest.mark.asyncio
    async def test_delegate_task_consolidated_batch_dispatch(self, ctx):
        """tool_delegate_task dispatches batch when passed task list or tasks arg."""

        async def fake_run(parent_ctx, task, **kwargs):
            return (f"result for {task}", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            # Passed as task=[...]
            result1 = await tool_delegate_task(ctx, ["task1", "task2"])
            assert isinstance(result1, ToolResult)
            assert result1.data["summary"] == {"total": 2, "ok": 2, "failed": 0}

            # Passed as tasks=[...]
            result2 = await tool_delegate_task(ctx, tasks=["task1", "task2"])
            assert isinstance(result2, ToolResult)
            assert result2.data["summary"] == {"total": 2, "ok": 2, "failed": 0}


class TestReadOnlyDelegation:
    """`delegate_task(read_only=true)` strips write-capable tools and adds
    read-only instructions (#87)."""

    @pytest.mark.asyncio
    async def test_read_only_strips_write_tools(self, ctx):
        """With read_only=True, write tools (workspace_write, send_email) are
        absent and read-only tools (workspace_read) survive.

        ``shell`` is deliberately NOT stripped: it declares writes=True but is
        the only path to `gh`/`git`, so it survives with a per-command gate
        (see test_shell_read_only_gate_*). Stripping it sent read-only children
        to unauthenticated endpoints instead.
        """
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", read_only=True)

        child_ctx = mock_run.call_args[0][0]
        allowed = child_ctx.tools.allowed or set()
        for name in ("workspace_write", "send_email"):
            assert name not in allowed, f"{name} should be stripped in read-only mode"
        assert "shell" in allowed, "shell must survive so `gh`/`git` remain reachable"
        assert child_ctx.tools.read_only is True, "the shell gate must be armed"
        assert "workspace_read" in allowed, "workspace_read should survive read-only filtering"

    @pytest.mark.asyncio
    async def test_read_only_keeps_only_writes_false_tools(self, ctx):
        """Surviving tools must declare writes:False — except ``shell``, which is
        kept deliberately and gated per command instead."""
        from decafclaw.tools import TOOL_DEFINITIONS

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", read_only=True)

        child_ctx = mock_run.call_args[0][0]
        allowed = child_ctx.tools.allowed or set()
        for td in TOOL_DEFINITIONS:
            fn = td.get("function") or {}
            name = fn.get("name")
            if name in allowed and name != "shell":
                assert td.get("writes") is False, (
                    f"{name} survived read-only filter but declares writes={td.get('writes')}"
                )
        assert "shell" in allowed

    @pytest.mark.asyncio
    async def test_read_only_default_keeps_write_tools(self, ctx):
        """With read_only unset, the child tool set is unchanged (write tools present)."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task")

        child_ctx = mock_run.call_args[0][0]
        allowed = child_ctx.tools.allowed or set()
        for name in ("shell", "workspace_write", "send_email"):
            assert name in allowed, f"{name} should survive when read_only is unset"

    @pytest.mark.asyncio
    async def test_read_only_adds_prompt_instruction(self, ctx, monkeypatch):
        """Child system prompt contains the read-only instruction only when read_only=True."""
        prompts = []

        async def fake_run_agent_turn(child_ctx, user_message, history, **kwargs):
            prompts.append(child_ctx.config.system_prompt)
            return ToolResult(text="ok")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        await run_child_turn(ctx, "task", read_only=True)
        assert any("READ-ONLY MODE" in p for p in prompts)
        await run_child_turn(ctx, "task")
        assert prompts[-1] and "READ-ONLY MODE" not in prompts[-1]

    def test_read_only_instruction_permits_read_shell(self):
        """Read-only forbids mutations, not the shell itself.

        ``gh`` lives in the shell, so instructing a child not to call ``shell``
        cut it off from the authenticated GitHub API. It then fell back to
        anonymous ``api.github.com``, which allows 60 requests/hour per IP, and
        sweeps stalled on 403s. The instruction must name writes to avoid and
        leave read-only shell use explicitly available.
        """
        text = _READ_ONLY_INSTRUCTION
        assert "READ-ONLY MODE" in text
        for permitted in ("gh issue view", "git log", "grep"):
            assert permitted in text, f"read-only prompt should permit {permitted}"
        for forbidden in ("gh issue close", "gh pr merge", "git commit"):
            assert forbidden in text, f"read-only prompt should name {forbidden} as a write"
        assert "Do not call write-capable tools (for example workspace_write" not in text

    def test_shell_read_only_gate_allows_reads(self):
        """Read-only children must reach gh/git/grep; denying those was the bug."""
        from decafclaw.tools.shell_tools import _read_only_denial

        for command in (
            "gh issue view 1314 --json number,title",
            "gh pr checks 5",
            "gh api rate_limit",
            "gh api repos/o/r/issues --jq .[].title",
            "gh api --method GET repos",
            "gh api -X GET repos",
            "gh search issues foo",
            "git log --oneline -5",
            "git diff origin/main --stat",
            "git branch",
            "git remote -v",
            "grep -rn foo src/",
            "ls -la",
            "cat file.txt",
            "gh issue view 1 | head -20",
            "find . -name '*.py'",
        ):
            assert _read_only_denial(command) is None, f"read-only should allow: {command}"

    def test_shell_read_only_gate_denies_writes(self):
        """Every mutating shape must be refused before it runs."""
        from decafclaw.tools.shell_tools import _read_only_denial

        for command in (
            "gh issue close 1",
            "gh issue edit 1 --add-label triage:ready",
            "gh issue comment 1 --body hi",
            "gh pr merge 5 --squash",
            "gh pr create --title x",
            "gh api -X POST repos/o/r/issues",
            "gh api --method=DELETE repos/o/r/issues/1",
            "gh api -XPOST repos",
            "gh api -f title=x repos",
            "gh api -X",
            "git commit -m x",
            "git push",
            "git checkout -b x",
            "git branch -D foo",
            "git config --global user.name x",
            "echo hi > file.txt",
            "ls; rm -rf /",
            "ls && rm x",
            "python3 evil.py",
            "curl http://example.com",
            "sed -i s/a/b/ f",
            "tee out.txt",
            "sh -c 'rm x'",
            "gh\nissue close 1",
        ):
            denial = _read_only_denial(command)
            assert denial, f"read-only must deny: {command}"

    def test_shell_read_only_gate_fails_closed_on_unknown(self):
        """An unrecognised verb is refused, not assumed harmless."""
        from decafclaw.tools.shell_tools import _read_only_denial

        assert _read_only_denial("some-new-tool --flag") is not None
        assert _read_only_denial("") is not None
        assert _read_only_denial("   ") is not None

    @pytest.mark.asyncio
    async def test_tool_shell_refuses_writes_when_read_only(self, ctx):
        """The gate runs inside tool_shell, before approval or execution."""
        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ToolResult(text="ok")
            await run_child_turn(ctx, "task", read_only=True)

        child_ctx = mock_run.call_args[0][0]

        from decafclaw.tools.shell_tools import tool_shell

        result = await tool_shell(child_ctx, "gh issue close 1")
        text = result.text if hasattr(result, "text") else str(result)
        assert "[error:" in text and "read-only mode" in text

    @pytest.mark.asyncio
    async def test_tool_wrapper_threads_read_only(self, ctx):
        """`tool_delegate_task` / `tool_delegate_tasks` pass read_only through to run_child_turn."""
        seen = []

        async def fake_run(parent_ctx, task, model="", max_iterations=0, **kwargs):
            seen.append(kwargs.get("read_only"))
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await tool_delegate_task(ctx, "task", read_only=True)
            await tool_delegate_tasks(ctx, ["a"], read_only=True)
        assert seen == [True, True]

    def test_writes_flag_matches_categorical_write_sets(self):
        """Every vault_/admin_ tool declaring writes:True is in the matching categorical set."""
        from decafclaw.skills.background.tools import TOOL_DEFINITIONS as BACKGROUND_TOOLS
        from decafclaw.skills.dream.tools import TOOL_DEFINITIONS as DREAM_TOOLS
        from decafclaw.skills.garden.tools import TOOL_DEFINITIONS as GARDEN_TOOLS
        from decafclaw.skills.mcp.tools import TOOL_DEFINITIONS as MCP_TOOLS
        from decafclaw.skills.newsletter.tools import TOOL_DEFINITIONS as NEWSLETTER_TOOLS
        from decafclaw.skills.project.tools import TOOL_DEFINITIONS as PROJECT_TOOLS
        from decafclaw.skills.tabstack.tools import TOOL_DEFINITIONS as TABSTACK_TOOLS
        from decafclaw.skills.vault.tools import TOOL_DEFINITIONS as VAULT_TOOLS
        from decafclaw.tools import TOOL_DEFINITIONS
        from decafclaw.tools.delegate import _ADMIN_WRITE_TOOLS, _VAULT_WRITE_TOOLS

        # Core + bundled-skill definitions. The read-only filter resolves a
        # tool name against core TOOL_DEFINITIONS plus the context's skill
        # extra_definitions, so the consistency check must span all three
        # sources or vault_/admin_ tools only visible via a skill module read
        # as "missing".
        by_name: dict = {}
        for td in (
            *TOOL_DEFINITIONS,
            *BACKGROUND_TOOLS,
            *DREAM_TOOLS,
            *GARDEN_TOOLS,
            *MCP_TOOLS,
            *NEWSLETTER_TOOLS,
            *PROJECT_TOOLS,
            *TABSTACK_TOOLS,
            *VAULT_TOOLS,
        ):
            fn = td.get("function") or {}
            name = fn.get("name")
            if name and name not in by_name:
                by_name[name] = td
        for name in sorted(_VAULT_WRITE_TOOLS | _ADMIN_WRITE_TOOLS):
            assert by_name.get(name, {}).get("writes") is True, (
                f"{name} is a categorical child-blocked write tool but does not declare writes:True"
            )
        for name, td in sorted(by_name.items()):
            if not (name.startswith("vault_") or name.startswith("admin_")):
                continue
            is_write = td.get("writes") is True
            expected_in_set = name in _VAULT_WRITE_TOOLS if name.startswith("vault_") else name in _ADMIN_WRITE_TOOLS
            assert is_write == expected_in_set, f"{name}: writes should be {expected_in_set} for a vault/admin tool"
