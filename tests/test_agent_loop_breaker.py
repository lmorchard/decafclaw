"""Tests for LoopBreaker wiring into TurnRunner (#598)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.agent import run_agent_turn
from decafclaw.context import TaskMode
from decafclaw.loop_breaker import extract_call_signatures


def _mock_llm_response(content="Hello!", tool_calls=None, usage=None):
    """Build a mock LLM response dict (mirrors test_agent_turn.py's helper)."""
    return {
        "content": content,
        "tool_calls": tool_calls,
        "role": "assistant",
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 50},
    }


def _fake_success_execute(content="Upload complete."):
    """Build an execute_tool_calls stand-in whose tool results all succeed
    (non-error content), so the repeat signal trips on *successful* calls —
    the case behind #2481, where every repeated call succeeded."""

    async def fake_execute_tool_calls(fork_ctx, tool_calls, history, messages):
        for tc in tool_calls:
            tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": content}
            history.append(tool_msg)
            messages.append(tool_msg)
        return None, False

    return fake_execute_tool_calls


# -- extract_call_signatures ---------------------------------------------------


def test_extract_signatures_flags_errors():
    tool_calls = [
        {"id": "1", "function": {"name": "edit", "arguments": '{"path": "x"}'}},
        {"id": "2", "function": {"name": "read", "arguments": '{"path": "y"}'}},
    ]
    messages = [
        {"role": "tool", "tool_call_id": "1", "content": "[error: bad edit]"},
        {"role": "tool", "tool_call_id": "2", "content": "ok"},
    ]
    sigs = extract_call_signatures(tool_calls, messages)
    assert sigs[0][0] == "edit" and sigs[0][2] is True
    assert sigs[1][0] == "read" and sigs[1][2] is False
    assert sigs[0][1] != sigs[1][1]


def test_extract_signatures_handles_missing_tool_result():
    """A tool_call with no matching tool-result message (shouldn't happen in
    practice, but defend against it) is treated as non-error, with no error
    text to quote."""
    tool_calls = [
        {"id": "missing", "function": {"name": "edit", "arguments": "{}"}},
    ]
    sigs = extract_call_signatures(tool_calls, [])
    assert sigs[0].tool_name == "edit"
    assert sigs[0].is_error is False
    assert sigs[0].error_text == ""


def test_extract_signatures_retains_args_and_error_text():
    tool_calls = [
        {"id": "1", "function": {"name": "edit", "arguments": '{"path": "x"}'}},
    ]
    messages = [
        {"role": "tool", "tool_call_id": "1", "content": "[error: bad edit]"},
    ]
    sigs = extract_call_signatures(tool_calls, messages)
    assert '"path": "x"' in sigs[0].args_text
    assert "bad edit" in sigs[0].error_text


def test_extract_signatures_handles_malformed_json_args():
    """Malformed JSON args fall back to the raw string rather than raising."""
    tool_calls = [
        {"id": "1", "function": {"name": "edit", "arguments": "not json"}},
    ]
    messages = [{"role": "tool", "tool_call_id": "1", "content": "ok"}]
    sigs = extract_call_signatures(tool_calls, messages)
    assert sigs[0][0] == "edit"
    assert sigs[0][2] is False


# -- Integration: TurnRunner nudges then hard-stops on repeated tool errors ----


@pytest.mark.asyncio
async def test_turn_runner_nudges_then_stops_on_repeated_tool_errors(ctx):
    """A repeated failing tool call trips the loop-breaker: a [loop-breaker]
    user-role message is injected after repeat_threshold iterations, and the
    turn ends via _finalize_loop_break rather than running to
    max_tool_iterations."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99  # isolate the repeat signal
    ctx.config.loop_breaker.error_window = 50

    # Unknown tool name -> execute_tool naturally returns a "[error: ...]"
    # ToolResult without any stubbing of execute_tool_calls.
    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {
                    "name": "definitely_not_a_real_tool",
                    "arguments": "{}",
                },
            }
        ],
    )

    published_events = []
    ctx.event_bus.subscribe(lambda event: published_events.append(event))

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        # Repeat the same failing tool call indefinitely; the loop-breaker
        # should stop the turn well before max_tool_iterations (50).
        mock_llm.side_effect = [repeated_call] * 10
        history = []
        result = await run_agent_turn(ctx, "loop forever", history)

    assert "[loop-breaker] Stopped" in result.text
    assert "max tool iterations" not in result.text

    # The nudge itself is ephemeral: appended to the LLM-facing message list
    # only (mirroring the grace-turn nudge pattern, which is also user-role),
    # never archived — an archived "user"-role message would get read back
    # into history by restore_history on a restart/reload, permanently
    # polluting context on later turns. Confirm it's absent from the archive...
    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, ctx.conv_id)
    user_msgs = [m for m in archived if m.get("role") == "user"]
    assert not any("[loop-breaker]" in (m.get("content") or "") for m in user_msgs)

    # ...and confirm the nudge that WAS injected into the live LLM-facing
    # message list carries role "user", not "system" (models weight
    # user-role directives more heavily for mid-turn corrections). The same
    # `messages` list object is mutated in place across LLM calls, so the last
    # recorded call's list reflects the final state — both injected
    # diagnostics.
    sent_messages = mock_llm.call_args_list[-1][0][1]
    diagnostics = [m for m in sent_messages if "[loop-breaker]" in (m.get("content") or "")]
    assert len(diagnostics) == 2, "expected both the nudge and the redirect"
    assert all(m["role"] == "user" for m in diagnostics)
    assert "STOP repeating that move" in diagnostics[0]["content"]
    assert "single best hypothesis" in diagnostics[1]["content"]

    # ...while the hard-stop's final assistant message IS archived (it's the
    # turn's actual output, correctly durable).
    assistant_msgs = [m for m in archived if m.get("role") == "assistant"]
    assert any("[loop-breaker] Stopped" in (m.get("content") or "") for m in assistant_msgs)

    # The nudge is still observable via the durable/observable event signal.
    nudge_events = [e for e in published_events if e.get("type") == "loop_breaker" and e.get("action") == "nudge"]
    assert len(nudge_events) == 1
    assert nudge_events[0].get("signal") == "repeat"

    stop_events = [e for e in published_events if e.get("type") == "loop_breaker" and e.get("action") == "stop"]
    assert len(stop_events) == 1
    assert stop_events[0].get("signal") == "repeat"

    # Tripped at repeat_threshold=3, and the LLM was called once per
    # iteration up to and including the stop iteration (NUDGE at the 3rd
    # call's iteration, REDIRECT at the 4th, STOP at the 5th) — well short
    # of the 10 stubbed responses or the 50-iteration budget.
    assert mock_llm.call_count < 10


@pytest.mark.asyncio
async def test_redirect_rung_fires_between_nudge_and_stop(ctx):
    """The second trip must inject a diagnosis contract, not end the turn.

    Asserts on the LLM-facing message list rather than the archive: the
    redirect is ephemeral by design, so the archive can never show it.
    """
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    published_events = []
    ctx.event_bus.subscribe(lambda event: published_events.append(event))

    repeated_call = _mock_llm_response(
        content="Trying again.",
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "loop forever", [])

    sent_messages = mock_llm.call_args_list[-1][0][1]
    contents = [m.get("content") or "" for m in sent_messages]
    assert any("STOP repeating that move" in c for c in contents), "rung 1 (nudge) never fired"
    assert any("single best hypothesis" in c for c in contents), "rung 2 (redirect) never fired"
    assert "[loop-breaker] Stopped" in result.text, "rung 3 (stop) never fired"

    # The redirect names the actual offending tool, not generic advice (#707).
    redirect = next(c for c in contents if "single best hypothesis" in c)
    assert "definitely_not_a_real_tool" in redirect

    actions = [e.get("action") for e in published_events if e.get("type") == "loop_breaker"]
    assert actions == ["nudge", "redirect", "stop"]


@pytest.mark.asyncio
async def test_redirect_is_never_archived(ctx):
    """Same ephemerality contract as the nudge (#598): archiving a user-role
    diagnostic would let restore_history resurrect it into every later turn."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content="Trying again.",
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        await run_agent_turn(ctx, "loop forever", [])

    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, ctx.conv_id)
    user_msgs = [m for m in archived if m.get("role") == "user"]
    assert not any("[loop-breaker]" in (m.get("content") or "") for m in user_msgs), (
        "an ephemeral diagnostic was archived"
    )


# -- Integration: a genuine end-turn signal always wins over the breaker ------


@pytest.mark.asyncio
async def test_end_turn_signal_preempts_loop_breaker(ctx):
    """A genuine end-turn signal (e.g. end_turn=True from a tool result) must
    win over the loop-breaker even when the tool-call history would
    otherwise trip it on that very iteration.

    _handle_tool_calls checks end_turn_signal (widget pause / EndTurnConfirm
    / end_turn=True) BEFORE recording the iteration's calls into the
    LoopBreaker and computing a verdict — so a genuine end-turn returns
    early and never reaches loop_breaker.record()/verdict() for that
    iteration. This locks in that ordering: two prior iterations of
    identical failing tool calls prime the breaker to its NUDGE trip (and it
    fires), then the third iteration reaches repeat_threshold again but
    signals end_turn=True instead of a normal tool result — the turn must
    end via the end-turn path, not _finalize_loop_break."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 2
    ctx.config.loop_breaker.error_threshold = 99  # isolate the repeat signal
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {
                    "name": "some_tool",
                    "arguments": "{}",
                },
            }
        ],
    )
    final_response = _mock_llm_response(content="All done here.")

    # end_turn_signal sequence for the three tool-call iterations: the first
    # two look like normal (non-end-turn) tool completions so the breaker
    # accumulates the repeat count and fires its one-shot NUDGE; the third
    # would push the same repeated call past repeat_threshold again (which
    # would be a STOP if recorded) but instead signals a genuine end_turn.
    end_turn_signals = iter([False, False, True])

    async def fake_execute_tool_calls(fork_ctx, tool_calls, history, messages):
        for tc in tool_calls:
            tool_msg = {
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": "still not done",
            }
            history.append(tool_msg)
            messages.append(tool_msg)
        return None, next(end_turn_signals)

    published_events = []
    ctx.event_bus.subscribe(lambda event: published_events.append(event))

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=fake_execute_tool_calls) as mock_execute,
    ):
        mock_llm.side_effect = [repeated_call, repeated_call, repeated_call, final_response]
        history = []
        result = await run_agent_turn(ctx, "keep trying", history)

    # The real end-turn signal wins: the turn ends with the final no-tools
    # LLM call's content, not the loop-breaker's hard-stop text.
    assert result.text == "All done here."
    assert "[loop-breaker] Stopped" not in result.text

    # A NUDGE legitimately fired on the second iteration (breaker still
    # observes and escalates right up to the end-turn iteration)...
    nudge_events = [e for e in published_events if e.get("type") == "loop_breaker" and e.get("action") == "nudge"]
    assert len(nudge_events) == 1

    # ...but STOP never fires, because the third iteration's end_turn=True
    # is handled before the breaker ever records/verdicts that iteration.
    stop_events = [e for e in published_events if e.get("type") == "loop_breaker" and e.get("action") == "stop"]
    assert len(stop_events) == 0

    # 3 tool-call iterations + 1 final no-tools call after end_turn=True.
    assert mock_llm.call_count == 4
    assert mock_execute.call_count == 3


# -- Hard-stop must not re-deliver or re-archive text it already emitted (#675, #707) --


@pytest.mark.asyncio
async def test_loop_break_delivers_and_archives_only_the_note(ctx):
    """Each iteration's preamble is published as text_before_tools and
    rendered live by every transport, then archived as it happens. The
    finalizer must re-emit neither — #675 fixed the archive half and left the
    delivery half, which is the wall of repeated text users actually see
    (#707). The normal end-of-turn path (agent.py:865) likewise delivers only
    its final content, so this matches it."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    preamble = "I will try activating the skill again."
    repeated_call = _mock_llm_response(
        content=preamble,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        history = []
        result = await run_agent_turn(ctx, "loop forever", history)

    assert "[loop-breaker] Stopped" in result.text
    # The delivery half (#707).
    assert preamble not in result.text, "the finalizer re-delivered preambles the transport already rendered"

    # The archive half (#675) — unchanged.
    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, ctx.conv_id)
    occurrences = sum((m.get("content") or "").count(preamble) for m in archived if m.get("role") == "assistant")
    iterations = mock_llm.call_count
    assert occurrences == iterations, (
        f"preamble archived {occurrences}× across {iterations} iterations — "
        "the finalizer is re-archiving already-archived text"
    )


@pytest.mark.parametrize("task_mode", [TaskMode.UNATTENDED, TaskMode.SCHEDULED])
@pytest.mark.asyncio
async def test_loop_break_delivers_preambles_for_unwatched_task_turns(ctx, task_mode):
    """#707 review: the delivery gate is "did anyone watch this live", not
    `ctx.is_child`.

    Unattended system and scheduled turns run on synthetic conv_ids no transport
    subscribed to, so nothing rendered their `text_before_tools` — yet their
    `ToolResult.text` is parsed (sentinels.py's `is_heartbeat_ok`) and shown
    to the user afterwards (schedules.py). Gating on
    `is_child` alone dropped everything those turns did before hitting the
    wall.
    """
    ctx.task_mode = task_mode
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    preamble = "Checking the feed again."
    repeated_call = _mock_llm_response(
        content=preamble,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "check the feed", [])

    assert "[loop-breaker] Stopped" in result.text
    assert preamble in result.text, "an unwatched turn's accumulated work was dropped from delivery"

    # Archiving stays note-only regardless of the delivery branch (#675).
    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, ctx.conv_id)
    occurrences = sum((m.get("content") or "").count(preamble) for m in archived if m.get("role") == "assistant")
    assert occurrences == mock_llm.call_count


@pytest.mark.asyncio
async def test_loop_break_note_comes_first_for_unwatched_turns(ctx):
    """The note must lead the unwatched-turn join, not trail it.

    heartbeat.py's `is_heartbeat_ok` only scans the first 300 characters of
    `ToolResult.text`, and polling.py tells the agent to say HEARTBEAT_OK
    when there's nothing to report — a plausible substring of a mid-turn
    preamble. If the accumulated preamble came first, a preamble mentioning
    the sentinel would sit inside that window and bury the loop-breaker
    note that should have been the visible signal. Note-first fixes that
    for this (long) loop-breaker note; see task-5-report.md for the
    max-iterations note's narrower case.
    """
    ctx.task_mode = TaskMode.UNATTENDED
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    preamble = "Checking the feed again, HEARTBEAT_OK for now."
    repeated_call = _mock_llm_response(
        content=preamble,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "check the feed", [])

    note_index = result.text.find("[loop-breaker] Stopped")
    preamble_index = result.text.find(preamble)
    assert note_index != -1 and preamble_index != -1
    assert note_index < preamble_index, (
        "the note must lead the delivered text so the sentinel check's "
        "300-char window sees the abnormal-termination note, not a stray "
        "preamble mention of HEARTBEAT_OK"
    )

    from decafclaw.sentinels import is_heartbeat_ok

    assert not is_heartbeat_ok(result), (
        "note-first should push this (long) loop-breaker note's own text "
        "to the front, keeping the sentinel out of the 300-char window"
    )

    # Archiving stays note-only regardless of delivery ordering (#675).
    from decafclaw.archive import read_archive

    archived = read_archive(ctx.config, ctx.conv_id)
    occurrences = sum((m.get("content") or "").count(preamble) for m in archived if m.get("role") == "assistant")
    assert occurrences == mock_llm.call_count


@pytest.mark.asyncio
async def test_loop_break_delivers_only_the_note_for_a_background_wake(ctx):
    """A wake turn fires on the user's real conversation, which DOES have a
    live subscriber — so it stays on the note-only branch. This is the
    boundary of `UNWATCHED_TASK_MODES`."""
    ctx.task_mode = TaskMode.BACKGROUND_WAKE
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    preamble = "Following up on that job."
    repeated_call = _mock_llm_response(
        content=preamble,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "wake up", [])

    assert "[loop-breaker] Stopped" in result.text
    assert preamble not in result.text


# -- The nudge must not read as the user speaking (#680) -----------------------


@pytest.mark.asyncio
async def test_nudge_self_identifies_as_automated(ctx):
    """The nudge is user-role on purpose (models follow user-role mid-turn
    directives more reliably), but that makes the model read it as the user
    talking: in the session behind #675 it replied "You're right. I was stuck
    in a loop" to a correction Les never made.

    Locks all three properties at once so a later edit can't quietly drop
    one: still user-role, still directive, and now explicitly attributed to
    the system rather than the user."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        await run_agent_turn(ctx, "loop forever", [])

    sent_messages = mock_llm.call_args_list[-1][0][1]
    nudge = next(m for m in sent_messages if "[loop-breaker]" in (m.get("content") or ""))

    # Compliance: the user-role choice and the directive both survive.
    assert nudge["role"] == "user"
    assert "STOP" in nudge["content"]

    # Attribution: the text says outright that the user didn't write it.
    assert "the user did not send this" in nudge["content"].lower()


@pytest.mark.asyncio
async def test_turn_runner_does_not_trip_on_exempt_polling_tool(ctx):
    """Calling an exempt tool (like 'wait') repeatedly does not trip the loop breaker (#1107)."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 10
    ctx.config.loop_breaker.repeat_threshold = 2
    ctx.config.loop_breaker.error_threshold = 99

    wait_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-wait",
                "function": {"name": "wait", "arguments": '{"seconds": 1}'},
            }
        ],
    )
    final_response = _mock_llm_response(content="Build completed successfully.")

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.tools.core.asyncio.sleep", new_callable=AsyncMock),
    ):
        # 4 identical calls to wait (exceeding repeat_threshold=2), then final response
        mock_llm.side_effect = [wait_call, wait_call, wait_call, wait_call, final_response]
        result = await run_agent_turn(ctx, "poll the build", [])

    assert result.text == "Build completed successfully."
    assert "[loop-breaker]" not in result.text


# -- Signal-aware wording: the message must name the signal that fired (#2481) --


@pytest.mark.asyncio
async def test_stop_message_on_successful_repeat_trip_names_the_signal(ctx):
    """A repeat trip whose calls all succeeded must not read "Stopped after
    repeated failures" — nothing failed. The message states the signal and
    says outright that the calls succeeded, because that is the load-bearing
    fact: repeating an identical call cannot produce a different result
    (#2481)."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99  # isolate the repeat signal
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "scavenger_env_sync", "arguments": '{"path": "x"}'},
            }
        ],
    )

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=_fake_success_execute()),
    ):
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "sync the files", [])

    assert "[loop-breaker] Stopped" in result.text, "the breaker never hard-stopped"
    assert "repeated failures" not in result.text, (
        "repeat trip with successful calls reported failures that never happened"
    )
    assert "repeated identical calls" in result.text
    assert "did not fail" in result.text


@pytest.mark.asyncio
async def test_nudge_on_successful_repeat_trip_says_calls_succeeded(ctx):
    """On a repeat trip with no error, the nudge must say the calls
    succeeded rather than leaving a failure-shaped silence: an agent told
    "no progress" with no error keeps re-issuing a call that works,
    because from its point of view it does (#2481)."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "scavenger_env_sync", "arguments": '{"path": "x"}'},
            }
        ],
    )

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=_fake_success_execute()),
    ):
        mock_llm.side_effect = [repeated_call] * 10
        await run_agent_turn(ctx, "sync the files", [])

    sent_messages = mock_llm.call_args_list[-1][0][1]
    contents = [m.get("content") or "" for m in sent_messages]
    nudge = next((c for c in contents if "STOP repeating that move" in c), None)
    assert nudge is not None, "rung 1 (nudge) never fired"
    assert "succeeded" in nudge, "the nudge never told the model the calls succeeded"
    assert "failure each time" not in nudge
    assert "read the actual error text" not in nudge, "the nudge directs the model to read an error that does not exist"


@pytest.mark.asyncio
async def test_redirect_on_successful_repeat_trip_names_success(ctx):
    """The redirect gets the same treatment: on a repeat trip with no error,
    it says the calls succeeded instead of leaving failure-shaped silence
    (#2481). It already named the offending call and arguments."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "scavenger_env_sync", "arguments": '{"path": "x"}'},
            }
        ],
    )

    with (
        patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm,
        patch("decafclaw.agent.execute_tool_calls", side_effect=_fake_success_execute()),
    ):
        mock_llm.side_effect = [repeated_call] * 10
        await run_agent_turn(ctx, "sync the files", [])

    sent_messages = mock_llm.call_args_list[-1][0][1]
    contents = [m.get("content") or "" for m in sent_messages]
    redirect = next((c for c in contents if "single best hypothesis" in c), None)
    assert redirect is not None, "rung 2 (redirect) never fired"
    assert "succeeded" in redirect, "the redirect never said the calls succeeded"
    assert "scavenger_env_sync" in redirect, "the redirect stopped naming the offending call"


@pytest.mark.asyncio
async def test_stop_message_on_error_surge_trip_says_errors(ctx):
    """The error-surge stop message says "errors" — the signal that fired —
    not a hardcoded "failures" (#2481)."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 99  # isolate the error signal
    ctx.config.loop_breaker.error_threshold = 2
    ctx.config.loop_breaker.error_window = 50

    failing_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-fail",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [failing_call] * 10
        result = await run_agent_turn(ctx, "try again", [])

    assert "[loop-breaker] Stopped" in result.text, "the breaker never hard-stopped"
    assert "[loop-breaker] Stopped after repeated errors" in result.text
    assert "[loop-breaker] Stopped after repeated failures" not in result.text
    assert "The error each time:" in result.text, "the error clause vanished on the error signal"


@pytest.mark.asyncio
async def test_stop_message_on_failing_repeat_trip_keeps_failures_wording(ctx):
    """The repeat signal on calls that *did* fail is accurately described
    as failures — the fix names the signal, it does not erase real
    failures (#2481)."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 50
    ctx.config.loop_breaker.repeat_threshold = 3
    ctx.config.loop_breaker.error_threshold = 99
    ctx.config.loop_breaker.error_window = 50

    repeated_call = _mock_llm_response(
        content=None,
        tool_calls=[
            {
                "id": "tc-repeat",
                "function": {"name": "definitely_not_a_real_tool", "arguments": "{}"},
            }
        ],
    )

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [repeated_call] * 10
        result = await run_agent_turn(ctx, "loop forever", [])

    assert "Stopped after repeated failures" in result.text
    assert "The error each time:" in result.text


# -- State-moving tools: policy resolution and wiring (#2860) ----------------


def test_loop_policy_resolves_core_write_tools(ctx):
    """The resolver reads `loop_mutates`/`loop_reads` off real tool definitions.

    Nov-Dec telemetry showed repeats of the *same* edit->sync->exec cycle being
    counted as thrash; the policy metadata is what lets a successful mutation
    clear the repeats it invalidated (#2860).
    """
    from decafclaw.tool_execution import resolve_loop_policies

    found = resolve_loop_policies(ctx, {"workspace_write", "shell", "workspace_read"})
    assert found["workspace_write"].mutates == "local"
    # `shell` both reads and changes the local tree: the same `pytest` command
    # after an edit is iteration, not thrash.
    assert found["shell"].reads == "local"
    assert found["shell"].mutates == "local"
    # Reads declare nothing, so they can never reset a counter.
    assert "workspace_read" not in found


def test_loop_policy_is_empty_for_unknown_names(ctx):
    from decafclaw.tool_execution import resolve_loop_policies

    assert resolve_loop_policies(ctx, {"not_a_real_tool"}) == {}


@pytest.mark.asyncio
async def test_turn_runner_passes_resolved_policies_to_record(ctx):
    """The wiring half: TurnRunner resolves policies from the active tool defs
    and hands them to the breaker — a resolver that exists but is never called
    would leave the defect in place."""
    ctx.config.llm.streaming = False
    ctx.config.agent.max_tool_iterations = 10
    ctx.config.loop_breaker.repeat_threshold = 3

    response = _mock_llm_response(
        content="done",
        tool_calls=[
            {"id": "tc1", "function": {"name": "workspace_write", "arguments": '{"path":"a.py","content":"x"}'}}
        ],
    )
    seen = {}

    with patch("decafclaw.agent.call_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.side_effect = [response]
        from decafclaw.loop_breaker import LoopBreaker

        real_record = LoopBreaker.record

        def spy(self, calls, policies=None):
            seen["policies"] = policies
            return real_record(self, calls, policies)

        with patch.object(LoopBreaker, "record", spy):
            await run_agent_turn(ctx, "write a file", [])

    assert seen.get("policies"), "TurnRunner must pass resolved policies to record()"
    assert seen["policies"]["workspace_write"].mutates == "local"
