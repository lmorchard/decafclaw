"""ToolResult.status: structured call outcome (#1331).

Success/error/cancelled is a first-class field, derived from the legacy
``[error: ...]`` / ``[cancelled...]`` text prefixes at construction, so
consumers read it instead of re-parsing text.
"""

import asyncio

import pytest

from decafclaw.media import ToolResult, ToolStatus, derive_tool_status
from decafclaw.tools import _to_tool_result

# -- derive_tool_status: text prefix -> status ---------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hello", ToolStatus.SUCCESS),
        ("", ToolStatus.SUCCESS),  # empty result is a success
        (None, ToolStatus.SUCCESS),
        ("  [error: nope]", ToolStatus.ERROR),  # leading whitespace is stripped
        ("[error: nope]", ToolStatus.ERROR),
        ("[error executing foo: boom]", ToolStatus.ERROR),
        ("success: [error: found an error in the data]", ToolStatus.SUCCESS),  # prefix, not substring
        ("[cancelled]", ToolStatus.CANCELLED),
        ("[cancelled: shell]", ToolStatus.CANCELLED),
        ("[tool interrupted: agent turn cancelled]", ToolStatus.CANCELLED),
        # Legacy phrasings that do not start with "[cancelled": the agent loop /
        # tool_execution cancel marker and subagent_cancel's result.
        ("[Agent turn cancelled by user]", ToolStatus.CANCELLED),
        ("[subagent cancelled: conv-abc123]", ToolStatus.CANCELLED),
        # The error marker is case-insensitive: extensions/mentions capitalizes it.
        ("[Error reading workspace file 'notes.md': boom]", ToolStatus.ERROR),
        ("[Error: reading MCP resource 'x' timed out after 30s]", ToolStatus.ERROR),
        ("[ERROR: nope]", ToolStatus.ERROR),
        # Non-outcome markers stay successes (guards against over-matching).
        ("[no context available]", ToolStatus.SUCCESS),
        ("[awaiting user response: approve?]", ToolStatus.SUCCESS),
    ],
)
def test_derive_tool_status(text, expected):
    assert derive_tool_status(text) is expected


def test_derive_tool_status_ignores_marker_case():
    # The marker's case must not change the outcome: a capitalized [Error ...]
    # is an error, exactly like its lowercase form.
    assert derive_tool_status("[Error: nope]") is ToolStatus.ERROR
    assert derive_tool_status("[error: nope]") is ToolStatus.ERROR


def test_derive_tool_status_long_text_still_classifies_by_prefix():
    # Large outputs (e.g. shell results) must classify by their leading marker
    # without the prefix being lost to truncation or case folding.
    assert derive_tool_status("[error: boom]\n" + "x" * 10_000) is ToolStatus.ERROR
    assert derive_tool_status("[Agent turn cancelled by user]\n" + "y" * 10_000) is ToolStatus.CANCELLED
    assert derive_tool_status("ok\n" + "z" * 10_000) is ToolStatus.SUCCESS


# -- ToolResult.status: derived at construction --------------------------------


def test_success_result_carries_success_status():
    assert ToolResult(text="done").status is ToolStatus.SUCCESS


def test_error_result_carries_error_status():
    assert ToolResult(text="[error: nope]").status is ToolStatus.ERROR


def test_cancelled_result_carries_cancelled_status():
    assert ToolResult(text="[cancelled]").status is ToolStatus.CANCELLED


def test_explicit_refused_status_overrides_text_derivation():
    """A deterministic pre-flight refusal sets ``ToolStatus.REFUSED``
    explicitly (#2472). The legacy ``[error:`` text prefix alone derives
    ERROR — there is no text marker for refusals, so the explicit status is
    the contract the breaker and telemetry read."""
    result = ToolResult(text="[error: Shell commands must not use ';' chaining]", status=ToolStatus.REFUSED)
    assert result.status is ToolStatus.REFUSED
    # The text derivation has no marker for it: it stays ERROR.
    assert derive_tool_status("[error: Shell commands must not use ';' chaining]") is ToolStatus.ERROR


def test_interrupted_result_carries_cancelled_status():
    assert ToolResult(text="[tool interrupted: agent turn cancelled]").status is ToolStatus.CANCELLED


def test_agent_cancel_marker_carries_cancelled_status():
    # agent._check_cancelled / tool_execution._check_cancelled produce this exact
    # phrasing (with termination_reason=CANCELLED); it must not derive SUCCESS.
    from decafclaw.media import TerminationReason

    result = ToolResult(text="[Agent turn cancelled by user]", termination_reason=TerminationReason.CANCELLED)
    assert result.status is ToolStatus.CANCELLED


def test_subagent_cancel_result_carries_cancelled_status():
    # subagent_tools.subagent_cancel's success phrasing is a cancellation of the
    # child turn, not an error — and it must not derive SUCCESS either.
    assert ToolResult(text="[subagent cancelled: conv-abc123]").status is ToolStatus.CANCELLED


def test_capitalized_error_marker_carries_error_status():
    # extensions/mentions capitalizes the error marker; case must not matter.
    assert ToolResult(text="[Error reading workspace file 'notes.md': boom]").status is ToolStatus.ERROR
    assert ToolResult(text="[Error: reading MCP resource 'x' timed out after 30s]").status is ToolStatus.ERROR


def test_explicit_status_overrides_derivation():
    # A tool that knows its own outcome can set status explicitly; the
    # derivation must not clobber it.
    assert ToolResult(text="done", status=ToolStatus.ERROR).status is ToolStatus.ERROR


def test_from_text_derives_status():
    assert ToolResult.from_text("done").status is ToolStatus.SUCCESS


def test_status_is_string_valued():
    # StrEnum: compares equal to its string so JSON round-trips and existing
    # string comparisons keep working.
    assert ToolResult(text="[error: x]").status == "error"


# -- _to_tool_result: normalization populates status ---------------------------


def test_to_tool_result_string_is_success():
    assert _to_tool_result("done").status is ToolStatus.SUCCESS


def test_to_tool_result_none_is_success():
    assert _to_tool_result(None).status is ToolStatus.SUCCESS


def test_to_tool_result_non_string_is_success():
    assert _to_tool_result(42).status is ToolStatus.SUCCESS


def test_to_tool_result_preserves_error_toolresult():
    # A tool that returns an [error: ...] ToolResult keeps the error status.
    assert _to_tool_result(ToolResult(text="[error: nope]")).status is ToolStatus.ERROR


def test_to_tool_result_preserves_explicit_status():
    # An explicit status on the returned ToolResult is preserved, not re-derived.
    assert _to_tool_result(ToolResult(text="done", status=ToolStatus.ERROR)).status is ToolStatus.ERROR


# -- execute_tool: the execution path populates status -------------------------


@pytest.mark.asyncio
async def test_execute_tool_success_carries_success_status(ctx):
    from decafclaw.tools import execute_tool

    result = await execute_tool(ctx, "workspace_write", {"path": "status.txt", "content": "hi"})
    assert result.status is ToolStatus.SUCCESS


@pytest.mark.asyncio
async def test_execute_tool_unknown_tool_carries_error_status(ctx):
    from decafclaw.tools import execute_tool

    result = await execute_tool(ctx, "definitely_not_a_real_tool", {})
    assert result.status is ToolStatus.ERROR


@pytest.mark.asyncio
async def test_execute_tool_blocked_tool_carries_error_status(ctx):
    from decafclaw.tools import execute_tool

    ctx.tools.disallowed = {"workspace_write"}
    result = await execute_tool(ctx, "workspace_write", {"path": "x.txt", "content": "hi"})
    assert result.status is ToolStatus.ERROR


# -- tool_end event: the publish site carries the field ------------------------


@pytest.mark.asyncio
async def test_tool_end_event_carries_status(ctx):
    """The tool_end event carries the structured status (#1332) so bus
    consumers (tool telemetry, metrics) read the field instead of re-parsing
    result_text. The web projection is selective, so this stays off the wire."""
    from decafclaw.tool_execution import execute_single_tool

    async def ok(ctx):
        return "fine"

    ctx.tools.extra["ok_tool"] = ok
    ctx.tools.extra_definitions.append(
        {
            "type": "function",
            "function": {
                "name": "ok_tool",
                "description": "Fake tool ok_tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )

    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)
    tc = {"id": "tc-status", "function": {"name": "ok_tool", "arguments": "{}"}}
    await execute_single_tool(ctx, tc, asyncio.Semaphore(1))

    end = next(e for e in events if e.get("type") == "tool_end")
    assert end["status"] == "success"


@pytest.mark.asyncio
async def test_tool_end_event_carries_error_status(ctx):
    from decafclaw.tool_execution import execute_single_tool

    events: list[dict] = []
    ctx.event_bus.subscribe(events.append)
    tc = {"id": "tc-status-err", "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"}}
    await execute_single_tool(ctx, tc, asyncio.Semaphore(1))

    end = next(e for e in events if e.get("type") == "tool_end")
    assert end["status"] == "error"


# -- infer_outcome: telemetry shares the one classifier ------------------------


def test_infer_outcome_delegates_to_derive_tool_status():
    from decafclaw.tool_telemetry import infer_outcome

    assert infer_outcome("all good") == "success"
    assert infer_outcome("[error executing foo: boom]") == "error"
    assert infer_outcome("[cancelled: foo]") == "cancelled"


def test_infer_outcome_recognizes_every_cancellation_phrasing():
    # These three phrasings previously read as "success" in telemetry because
    # infer_outcome only knew the bare [cancelled marker. Delegating to the
    # shared classifier fixes that (#1331).
    from decafclaw.tool_telemetry import infer_outcome

    for text in (
        "[tool interrupted: agent turn cancelled]",
        "[Agent turn cancelled by user]",
        "[subagent cancelled: conv-abc123]",
    ):
        assert infer_outcome(text) == "cancelled"


def test_embedded_section_error_stays_success_by_design():
    """Documented limitation (#1331): a report that embeds per-section errors.

    ``health_status`` returns one successful report whose sections may each note
    a failure as ``- [error: ...]``. The call returned its report, so the call
    outcome is SUCCESS; prefix-only derivation cannot see the nested lines, and
    scanning for them would misclassify successful results that quote an error
    (the #2050 bug). 5.2/5.3 move tools that care onto explicit status.
    """
    assert ToolResult(text="### Process\n- [error: database locked]").status is ToolStatus.SUCCESS


# -- Denial classification (#2395) --------------------------------------------
#
# A denial is the guard working, not the tool breaking. It keeps the ``[error:``
# text prefix (pinned for LoopBreaker / cleanup / scheduled-activity refusal
# markers — see #2289), but carries ``ToolStatus.DENIED`` so the tool circuit
# breaker does not count it as a failure. Denials are recognized by their
# leading marker, never by a substring, so ordinary tool output cannot be
# mistaken for a refusal.


@pytest.mark.parametrize(
    "text",
    [
        "[error: command denied: chained commands are refused]",
        "[error: command denied: path outside the workspace. Feedback: use cwd]",
        "[error: host 'scavenger-1' is denied by the SSH rulebook]",
        "[error: activation of skill 'cad' was denied by user]",
        "[error: activation of skill 'cad' was denied on an unattended turn: it requires confirmation]",
        "[error: HTTP request was denied by user]",
        "[error: email send was denied by user]",
        "[error: vault_write to 'agent/pages/X' was denied by user]",
        "[error: vault_delete was denied on an unattended turn: requires confirmation]",
        "[error: denied]",
        "[error: denied on unattended turn: modifying approval rules requires user confirmation]",
    ],
)
def test_derive_tool_status_classifies_denials(text):
    assert derive_tool_status(text) is ToolStatus.DENIED


@pytest.mark.parametrize(
    "text",
    [
        # Operating-system permission bit — the tool broke, it was not denied.
        "[error: permission denied: /etc/shadow]",
        # Ordinary argument/validation errors.
        "[error: invalid action. Use 'list', 'add', or 'remove'.]",
        "[error: simulated failure]",
        # The breaker's own fast-fail is an error, not a denial.
        "[error: Tool shell is temporarily unavailable due to repeated failures.]",
        # A redirect is an invitation to revise, not a denial (#2289).
        "[error: command not run — no approval requested yet. Feedback: x]",
        "[error: structured return validation failed: bad shape]",
        "[error: malformed JSON arguments for tool shell: boom]",
    ],
)
def test_derive_tool_status_leaves_real_errors_as_errors(text):
    assert derive_tool_status(text) is ToolStatus.ERROR


def test_denial_marker_only_counts_at_the_leading_edge():
    # Only the leading marker decides. Text that merely *contains* a denial
    # phrase — here after a newline, so the result does not lead with ``[error``
    # — is not an error at all, and certainly not a denial.
    assert derive_tool_status("result follows\n[error: command denied: nope]") is ToolStatus.SUCCESS


def test_denial_result_carries_denied_status():
    assert ToolResult(text="[error: command denied: nope]").status is ToolStatus.DENIED
    # An explicit status still wins over the text derivation.
    assert ToolResult(text="[error: command denied: nope]", status=ToolStatus.ERROR).status is ToolStatus.ERROR
