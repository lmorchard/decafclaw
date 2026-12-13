"""Direction-aware shell approval decisions (#1641).

Direction decides whether a human is asked; the aux judge decides only whether
an in-direction command carries a concrete risk. These tests exercise the
decision pipeline end to end: the read-only tier, the new-activity prompt, the
judge's advisory-only tool feedback, and the approval telemetry events.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from decafclaw.context import TaskMode
from decafclaw.media import ToolResult
from decafclaw.tools.shell_tools import check_shell_approval, tool_shell


def _seed_activity(ctx, command: str = "touch prior-marker", cwd: str | None = None):
    ctx.history = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "prior-call",
                    "type": "function",
                    "function": {
                        "name": "shell",
                        "arguments": json.dumps({"command": command, "cwd": cwd}),
                    },
                }
            ],
        }
    ]


def _risk_judge(category: str = "irreversible", feedback: str | None = None):
    payload = {
        "auto_approve": False,
        "reason": "cannot be undone",
        "risk": "high",
        "risk_category": category,
    }
    if feedback:
        payload["feedback"] = feedback

    async def fake_call(messages):
        return {"content": json.dumps(payload)}

    return fake_call


@pytest.mark.asyncio
async def test_read_only_command_never_reaches_the_judge(ctx):
    ctx.config.shell.aux_approval_enabled = True
    judge = MagicMock()
    ctx.aux_approval_llm = judge

    result = await check_shell_approval(ctx, "ls -la")

    assert result["approved"] is True
    judge.assert_not_called()


@pytest.mark.asyncio
async def test_kill_switch_bypasses_the_read_only_tier(ctx):
    """shell.read_only_enabled=False must send read-only commands down the
    normal pipeline. This is the emergency lever for a suspect classifier, so
    it has to actually restore model/human review — not merely reorder it.
    """
    ctx.config.shell.read_only_enabled = False
    ctx.config.shell.aux_approval_enabled = True
    # Seed activity so the command reaches the JUDGE: without this it would
    # land in the new-activity tier and block on a real confirmation prompt.
    _seed_activity(ctx)

    async def allow(messages):
        return {"content": json.dumps({"auto_approve": True, "reason": "safe", "risk": "low"})}

    judge = MagicMock(return_value=allow)
    ctx.aux_approval_llm = judge
    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)

    result = await check_shell_approval(ctx, "ls -la")

    assert result["approved"] is True
    # The judge saw it, so the silent tier did not short-circuit.
    judge.assert_called_once()
    tiers = [e["tier"] for e in events if e["type"] == "approval_decision"]
    assert "read_only" not in tiers


@pytest.mark.asyncio
async def test_kill_switch_off_still_lets_a_dangerous_command_be_blocked(ctx):
    """Tier 1 must keep its veto with the tier disabled."""
    ctx.config.shell.read_only_enabled = False

    result = await check_shell_approval(ctx, "rm -rf /")

    assert result["approved"] is False
    assert "blocked" in result["reason"].lower()


@pytest.mark.asyncio
async def test_kill_switch_is_on_by_default(ctx):
    """Absent flag = tier enabled; off-by-default would ship the feature dead."""
    assert ctx.config.shell.read_only_enabled is True
    judge = MagicMock()
    ctx.aux_approval_llm = judge

    assert (await check_shell_approval(ctx, "ls -la"))["approved"] is True
    judge.assert_not_called()


@pytest.mark.asyncio
async def test_new_activity_prompts_with_direction_and_skips_judge(ctx):
    ctx.config.shell.aux_approval_enabled = True
    judge = MagicMock()
    ctx.aux_approval_llm = judge
    cwd = ctx.config.workspace_path / "decafclaw"
    cwd.mkdir(parents=True)

    with patch(
        "decafclaw.tools.shell_tools.request_confirmation",
        new_callable=AsyncMock,
        return_value={"approved": False},
    ) as confirm:
        result = await check_shell_approval(ctx, "touch marker.txt", cwd=str(cwd))

    assert result["approved"] is False
    judge.assert_not_called()
    assert confirm.await_args is not None
    kwargs = confirm.await_args.kwargs
    assert "first `decafclaw` command" in kwargs["message"]
    assert kwargs["decline_reason"] == "first `decafclaw` command in this conversation"
    assert kwargs["action_data"]["activity"] == "decafclaw"
    assert kwargs["action_data"]["activity_established"] is False


@pytest.mark.asyncio
async def test_established_activity_reaches_the_judge(ctx):
    ctx.config.shell.aux_approval_enabled = True
    cwd = str(ctx.config.workspace_path)
    _seed_activity(ctx, cwd=cwd)
    captured: dict[str, str] = {}

    async def fake_call(messages):
        captured["prompt"] = messages[0]["content"]
        return {"content": json.dumps({"auto_approve": True, "reason": "safe", "risk": "low"})}

    judge = MagicMock(return_value=fake_call)
    ctx.aux_approval_llm = judge

    result = await check_shell_approval(ctx, "touch marker.txt", cwd=cwd)

    assert result["approved"] is True
    judge.assert_called_once()
    prompt = captured["prompt"]
    assert "Conversation Activity: unknown" in prompt
    assert "established earlier in this conversation" in prompt


@pytest.mark.asyncio
async def test_judge_tool_preference_is_advisory_not_a_decline(ctx):
    """A judge with no concrete risk category must allow; its advice rides along."""
    ctx.config.shell.aux_approval_enabled = True
    _seed_activity(ctx)

    async def prefer_native(messages):
        return {
            "content": json.dumps(
                {
                    "auto_approve": False,
                    "reason": "workspace_search would fit better",
                    "risk": "low",
                    "feedback": "Use workspace_search instead of grep.",
                }
            )
        }

    ctx.aux_approval_llm = MagicMock(return_value=prefer_native)

    with (
        patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm,
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="result body"),
        ),
    ):
        result = await tool_shell(ctx, "python3 scripts/scan.py")

    confirm.assert_not_awaited()
    assert result.text == "result body\n\n[advisory: Use workspace_search instead of grep.]"


@pytest.mark.asyncio
async def test_judge_decline_with_risk_category_still_redirects(ctx):
    ctx.config.shell.aux_approval_enabled = True
    _seed_activity(ctx)
    ctx.aux_approval_llm = MagicMock(return_value=_risk_judge(feedback="Use a narrower command."))

    with patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm:
        result = await tool_shell(ctx, "python3 scripts/scan.py")

    confirm.assert_not_awaited()
    assert result.text.startswith("[error: command not run")
    assert "Use a narrower command." in result.text


@pytest.mark.asyncio
async def test_unattended_read_only_is_allowed_and_new_activity_defers(ctx):
    """Read-only allows outright; a new activity defers rather than denies."""
    ctx.task_mode = TaskMode.UNATTENDED

    assert (await check_shell_approval(ctx, "ls -la"))["approved"] is True

    # aux judge disabled: the deferral falls through to the existing
    # unattended denial path, which explains itself as unattended rather than
    # pretending a new activity was the reason.
    with patch(
        "decafclaw.tools.shell_tools.request_confirmation",
        new_callable=AsyncMock,
    ) as confirm:
        denied = await check_shell_approval(ctx, "touch marker.txt")

    confirm.assert_not_awaited()
    assert denied["approved"] is False
    assert "unattended" in denied["reason"]


@pytest.mark.asyncio
async def test_approval_decisions_and_human_prompts_are_audited(ctx):
    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)

    await check_shell_approval(ctx, "ls -la")
    decision = next(event for event in events if event["type"] == "approval_decision")
    assert decision["tier"] == "read_only"
    assert decision["decision"] == "allow"
    assert decision["conv_id"] == "test-conv"
    assert decision["command"] == "ls -la"

    _seed_activity(ctx)
    ctx.config.shell.aux_approval_enabled = False
    # The human verdict is published by the shared confirmation path itself
    # (#2209), so drive that path through a manager stub rather than patching
    # the shell-side call.
    from decafclaw.confirmations import ConfirmationResponse

    ctx.request_confirmation = AsyncMock(return_value=ConfirmationResponse(confirmation_id="c1", approved=False))
    await check_shell_approval(ctx, "touch marker.txt")

    human = next(event for event in events if event["type"] == "approval_human")
    assert human["approved"] is False
    assert isinstance(human["latency_ms"], int)
    assert human["tier"] == "aux_decline_prompt"
    assert human["activity"] == "unknown"
    assert human["activity_established"] is True
    assert human["tool"] == "shell"
    assert "call_id" in human


@pytest.mark.asyncio
async def test_human_approval_latency_is_measured(ctx):
    _seed_activity(ctx)
    ctx.config.shell.aux_approval_enabled = False
    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)

    from decafclaw.confirmations import ConfirmationResponse

    async def slow_confirm(request):
        await asyncio.sleep(0.02)
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = slow_confirm
    with patch(
        "decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock, return_value=ToolResult(text="ok")
    ):
        await check_shell_approval(ctx, "touch marker.txt")

    human = next(event for event in events if event["type"] == "approval_human")
    assert human["approved"] is True
    assert human["latency_ms"] >= 15


@pytest.mark.asyncio
async def test_read_only_tier_bypasses_the_security_monitor(ctx):
    """`is_ambiguous_command` treats any `#` as ambiguous (#1641 review).

    A read-only grep carrying an issue number must not spend a Tier 2 model
    call, and must not be able to come back ASK and cost a human prompt — so
    the read-only tier has to run before the security monitor.
    """
    ctx.config.shell.aux_approval_enabled = True
    monitor = AsyncMock()
    ctx.aux_approval_llm = MagicMock()
    _seed_activity(ctx)

    with (
        patch("decafclaw.tools.shell_tools.evaluate_command_llm", monitor),
        patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm,
    ):
        result = await check_shell_approval(ctx, 'grep -rn "#1641" src/')

    assert result["approved"] is True
    monitor.assert_not_awaited()
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_tier_still_yields_to_an_allow_pattern(ctx):
    """Reordering must not disturb the existing allow-pattern precedence."""
    ctx.tools.preapproved_shell_patterns = ["python scripts/*"]
    monitor = AsyncMock()

    with patch("decafclaw.tools.shell_tools.evaluate_command_llm", monitor):
        result = await check_shell_approval(ctx, "python scripts/build.py")

    assert result["approved"] is True
    monitor.assert_not_awaited()


@pytest.mark.asyncio
async def test_unattended_new_activity_defers_to_the_judge(ctx):
    """An unattended new activity must not hard-deny (#1641 review).

    Scheduled work legitimately starts fresh activity every run. Denying with
    no operator and no redirect is strictly worse than the judge decline this
    tier replaced, so direction abstains and the judge keeps the last word.
    """
    ctx.task_mode = TaskMode.UNATTENDED
    ctx.config.shell.aux_approval_enabled = True
    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)

    async def allow(messages):
        return {"content": json.dumps({"auto_approve": True, "reason": "safe", "risk": "low"})}

    judge = MagicMock(return_value=allow)
    ctx.aux_approval_llm = judge

    # No history: a new activity, on an unattended turn.
    result = await check_shell_approval(ctx, "touch marker.txt")

    assert result["approved"] is True
    judge.assert_called_once()
    defer = next(e for e in events if e["type"] == "approval_decision" and e["tier"] == "activity_new_unattended")
    assert defer["decision"] == "defer"


@pytest.mark.asyncio
async def test_unattended_new_activity_still_respects_a_judge_risk_decline(ctx):
    """Deferring to the judge does not mean the judge stops being able to refuse."""
    ctx.task_mode = TaskMode.UNATTENDED
    ctx.config.shell.aux_approval_enabled = True
    ctx.aux_approval_llm = MagicMock(return_value=_risk_judge())

    with patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm:
        result = await check_shell_approval(ctx, "touch marker.txt")

    confirm.assert_not_awaited()
    assert result["approved"] is False


@pytest.mark.asyncio
async def test_security_monitor_ask_passes_decline_reason(ctx):
    """When the security monitor requests confirmation, the reason must reach the UI."""
    from decafclaw.security_monitor import SecurityDecision, SecurityStatus

    decision = SecurityDecision(SecurityStatus.ASK, "Attempted operation outside workspace path: ~/.ssh/id_test")
    with (
        patch("decafclaw.tools.shell_tools.evaluate_command_llm", AsyncMock(return_value=decision)),
        patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm,
    ):
        confirm.return_value = {"approved": True}
        await check_shell_approval(ctx, "ssh -i ~/.ssh/id_test host")

    confirm.assert_awaited_once()
    assert confirm.await_args is not None
    kwargs = confirm.await_args.kwargs
    assert kwargs.get("decline_reason") == "Attempted operation outside workspace path: ~/.ssh/id_test"
    action_data = kwargs.get("action_data", {})
    assert action_data.get("decline_reason") == "Attempted operation outside workspace path: ~/.ssh/id_test"
    assert action_data.get("tier") == "security_monitor_ask"


def _external_venv_python() -> str:
    """A venv path outside the workspace and outside the allowed temp dirs."""
    return "/opt/decafclaw-venv-tests/project/.venv/bin/python"


@pytest.mark.asyncio
async def test_venv_binary_redirects_to_uv_run_before_prompt(ctx):
    """A direct external virtualenv binary gets one redirect, not a human prompt (#1693)."""
    venv_python = _external_venv_python()
    command = f'PYTHONPATH="src" {venv_python} -m pytest tests/test_tool_registry.py'

    with (
        patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
        patch("decafclaw.tools.shell_tools._execute_command_with_handoff", new_callable=AsyncMock) as execute_handoff,
    ):
        result = await tool_shell(ctx, command, purpose="Run tool registry tests")

    confirm.assert_not_awaited()
    execute.assert_not_awaited()
    execute_handoff.assert_not_awaited()
    assert result.text.startswith("[error: command not run")
    assert "Do not invoke virtualenv binaries directly" in result.text
    assert "uv run" in result.text


@pytest.mark.asyncio
async def test_venv_binary_redirects_on_unattended_turn(ctx):
    """Nobody can answer a prompt, so the one-shot redirect still applies."""
    ctx.task_mode = TaskMode.UNATTENDED
    command = f"{_external_venv_python()} -m pytest tests/test_tool_registry.py"

    with (
        patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, command, purpose="Run tool registry tests")

    confirm.assert_not_awaited()
    execute.assert_not_awaited()
    assert result.text.startswith("[error: command not run")
    assert "uv run" in result.text


@pytest.mark.asyncio
async def test_repeated_venv_binary_prompts_with_uv_run_suggestion(ctx):
    """The second identical venv invocation falls through to the human with the advice attached."""
    venv_python = _external_venv_python()
    command = f"PYTHONPATH='src' {venv_python} -m pytest tests/test_tool_registry.py"

    with (
        patch(
            "decafclaw.tools.shell_tools.request_confirmation",
            new_callable=AsyncMock,
            return_value={"approved": False},
        ) as confirm,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        first = await tool_shell(ctx, command, purpose="Run tool registry tests")
        second = await tool_shell(ctx, command, purpose="Run tool registry tests")

    assert first.text.startswith("[error: command not run")
    assert second.text.startswith("[error: command denied")
    assert "uv run" in second.text
    execute.assert_not_awaited()
    confirm.assert_awaited_once()
    kwargs = confirm.await_args.kwargs
    assert kwargs["action_data"]["tier"] == "security_monitor_ask"
    assert "uv run" in kwargs["feedback"]


@pytest.mark.asyncio
async def test_aux_decline_prompt_never_omits_reason_on_judge_error(ctx):
    """When judge fails or times out, the confirmation card still states a reason."""
    ctx.config.shell.aux_approval_enabled = True
    _seed_activity(ctx)

    async def failing_judge(*args, **kwargs):
        raise RuntimeError("judge model connection timeout")

    ctx.aux_approval_llm = MagicMock(return_value=failing_judge)

    with patch("decafclaw.tools.shell_tools.request_confirmation", new_callable=AsyncMock) as confirm:
        confirm.return_value = {"approved": True}
        await check_shell_approval(ctx, "python3 scripts/mutate.py")

    confirm.assert_awaited_once()
    assert confirm.await_args is not None
    kwargs = confirm.await_args.kwargs
    decline_reason = kwargs.get("decline_reason", "")
    assert "judge error" in decline_reason
    assert "judge model connection timeout" in decline_reason
