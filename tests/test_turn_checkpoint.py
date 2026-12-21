"""#2664 — resumable interrupted turns from incremental archive checkpoints.

Covers the acceptance criteria:

- the active-turn checkpoint (``turn_checkpoint.json``) is created at turn
  start and removed cleanly on settle, cancellation, or handled error;
- a simulated daemon restart mid-turn reconciles dangling ``tool_calls``
  without re-executing interrupted tools and resumes cleanly within the
  max-attempt and staleness bounds;
- conversations with ``pending_confirmation`` or an active ``workflow.json``
  do not double-resume;
- child and workflow turns never write the marker.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.archive import append_message, now_iso, read_archive
from decafclaw.conversation_manager import ConversationManager, TurnKind
from decafclaw.events import EventBus
from decafclaw.turn_checkpoint import (
    INTERRUPTED_TOOL_NOTICE,
    RESUME_TURN_PROMPT,
    checkpoint_path,
    clear_turn_checkpoint,
    read_turn_checkpoint,
    reconcile_dangling_tool_calls,
    write_turn_checkpoint,
)


@pytest.fixture
def manager(config):
    return ConversationManager(config, EventBus())


def _enable_resume(config, **overrides):
    config.resume.enabled = True
    for key, value in overrides.items():
        setattr(config.resume, key, value)


def _fake_agent_turn(fired, result_text="ok", on_turn=None):
    """Build a ``run_agent_turn`` stub that records each invocation."""
    from decafclaw.media import ToolResult

    async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
        fired.append({"text": user_message, "history": list(history), "conv_id": ctx.conv_id})
        if on_turn is not None:
            on_turn(ctx, conv_id=ctx.conv_id)
        return ToolResult(text=result_text)

    return fake_run_agent_turn


def _wait_for_turn_complete(manager, conv_id):
    """Return an asyncio.Event that fires on the conversation's turn_complete."""
    done = asyncio.Event()

    def on_event(event):
        if event.get("type") == "turn_complete":
            done.set()

    manager.subscribe(conv_id, on_event)
    return done


def _tool_call(call_id, name="shell", arguments="{}"):
    return {"id": call_id, "function": {"name": name, "arguments": arguments}}


def _interrupted_archive(config, conv_id, *, answered=(), user_text="deploy the app"):
    """Archive shape of a turn killed mid-tool-batch: user + assistant
    tool_calls, optionally some real tool results already appended."""
    append_message(config, conv_id, {"role": "user", "content": user_text})
    append_message(
        config,
        conv_id,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call("call_a"), _tool_call("call_b")],
        },
    )
    for call_id in answered:
        append_message(config, conv_id, {"role": "tool", "tool_call_id": call_id, "content": f"result {call_id}"})


# -- Checkpoint persistence unit tests ------------------------------------------


def test_checkpoint_roundtrip(config):
    assert read_turn_checkpoint(config, "c1") is None
    write_turn_checkpoint(config, "c1", {"kind": "user", "started_at": now_iso(), "resume_attempts": 0})
    record = read_turn_checkpoint(config, "c1")
    assert record is not None
    assert record["kind"] == "user"
    assert checkpoint_path(config, "c1").exists()
    clear_turn_checkpoint(config, "c1")
    assert read_turn_checkpoint(config, "c1") is None
    assert not checkpoint_path(config, "c1").exists()


def test_corrupt_checkpoint_reads_as_none(config):
    path = checkpoint_path(config, "c1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json")
    assert read_turn_checkpoint(config, "c1") is None


def test_clear_missing_checkpoint_is_noop(config):
    clear_turn_checkpoint(config, "never-written")  # must not raise


# -- Reconciliation unit tests ---------------------------------------------------


def test_reconcile_appends_missing_tool_results(config):
    _interrupted_archive(config, "c1", answered=("call_a",))
    appended = reconcile_dangling_tool_calls(config, "c1")
    assert appended == 1
    messages = read_archive(config, "c1")
    assert messages[-1]["role"] == "tool"
    assert messages[-1]["tool_call_id"] == "call_b"
    assert messages[-1]["content"] == INTERRUPTED_TOOL_NOTICE


def test_reconcile_appends_for_every_dangling_call(config):
    _interrupted_archive(config, "c1")
    appended = reconcile_dangling_tool_calls(config, "c1")
    assert appended == 2
    messages = read_archive(config, "c1")
    synthetic = [m for m in messages if m.get("content") == INTERRUPTED_TOOL_NOTICE]
    assert [m["tool_call_id"] for m in synthetic] == ["call_a", "call_b"]


def test_reconcile_is_idempotent(config):
    _interrupted_archive(config, "c1")
    assert reconcile_dangling_tool_calls(config, "c1") == 2
    assert reconcile_dangling_tool_calls(config, "c1") == 0


def test_reconcile_noop_when_tools_already_answered(config):
    _interrupted_archive(config, "c1", answered=("call_a", "call_b"))
    assert reconcile_dangling_tool_calls(config, "c1") == 0
    messages = read_archive(config, "c1")
    assert all(m.get("content") != INTERRUPTED_TOOL_NOTICE for m in messages)


def test_reconcile_noop_without_trailing_tool_calls(config):
    append_message(config, "c1", {"role": "user", "content": "hi"})
    append_message(config, "c1", {"role": "assistant", "content": "hello"})
    assert reconcile_dangling_tool_calls(config, "c1") == 0


def test_reconcile_noop_when_turn_moved_on(config):
    # A user message after the assistant tool_calls row means the turn's tool
    # phase is closed; appending a tool row there would break provider pairing
    # differently, so reconciliation must leave the archive untouched.
    _interrupted_archive(config, "c1")
    append_message(config, "c1", {"role": "user", "content": "never mind"})
    assert reconcile_dangling_tool_calls(config, "c1") == 0


def test_reconcile_noop_on_empty_archive(config):
    assert reconcile_dangling_tool_calls(config, "missing-conv") == 0


# -- Checkpoint lifecycle: write on start, clear on settle -----------------------


@pytest.mark.asyncio
async def test_turn_start_writes_checkpoint_and_settle_clears(manager, config, monkeypatch):
    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn([]))

    future = await manager.enqueue_turn("c-lifecycle", kind=TurnKind.USER, prompt="hi")
    await asyncio.wait_for(future, timeout=2.0)

    assert read_turn_checkpoint(config, "c-lifecycle") is None


@pytest.mark.asyncio
async def test_checkpoint_visible_during_turn(manager, config, monkeypatch):
    seen = {}

    def on_turn(ctx, conv_id):
        seen["record"] = read_turn_checkpoint(config, conv_id)

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn([], on_turn=on_turn))

    future = await manager.enqueue_turn("c-during", kind=TurnKind.USER, prompt="hi")
    await asyncio.wait_for(future, timeout=2.0)

    assert seen.get("record") is not None
    assert seen["record"]["kind"] == "user"


@pytest.mark.asyncio
async def test_cancelled_turn_clears_checkpoint(manager, config, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
        entered.set()
        await release.wait()
        from decafclaw.media import ToolResult

        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

    future = await manager.enqueue_turn("c-cancel", kind=TurnKind.USER, prompt="hi")
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await manager.cancel_turn("c-cancel")
    await asyncio.wait_for(future, timeout=2.0)

    assert read_turn_checkpoint(config, "c-cancel") is None


@pytest.mark.asyncio
async def test_failed_turn_clears_checkpoint(manager, config, monkeypatch):
    async def boom(ctx, user_message, history, **kwargs):
        raise RuntimeError("simulated crash inside the turn")

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", boom)

    future = await manager.enqueue_turn("c-error", kind=TurnKind.USER, prompt="hi")
    await asyncio.wait_for(future, timeout=2.0)

    assert read_turn_checkpoint(config, "c-error") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [TurnKind.CHILD_AGENT, TurnKind.WORKFLOW])
async def test_child_and_workflow_kinds_write_no_checkpoint(manager, config, monkeypatch, kind):
    """Child turns and workflow turns own other durability mechanisms; the
    marker must not be written for them."""
    if kind is TurnKind.WORKFLOW:
        monkeypatch.setattr("decafclaw.workflow.resume.run_workflow_turn", _fake_agent_turn([]))
    else:
        monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn([]))

    future = await manager.enqueue_turn("c-no-marker", kind=kind, prompt="hi")
    await asyncio.wait_for(future, timeout=2.0)

    assert read_turn_checkpoint(config, "c-no-marker") is None


@pytest.mark.asyncio
async def test_queued_turn_writes_no_checkpoint_until_start(manager, config, monkeypatch):
    """A turn queued behind a busy conversation must not write the marker —
    it has not started, and the inbox already owns its durability."""
    from decafclaw.inbox import _read_inbox

    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn([]))
    state = manager._get_or_create("c-queued")
    state.busy = True

    future = await manager.enqueue_turn("c-queued", kind=TurnKind.USER, prompt="hi")
    assert future.queued
    assert read_turn_checkpoint(config, "c-queued") is None
    assert len(_read_inbox(manager.config, "c-queued")) == 1


# -- Startup scan resume ----------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_scan_resumes_mid_tool_batch(manager, config, monkeypatch):
    """Archive ends on assistant tool_calls with no results: the scan appends
    synthetic interrupted-tool notices and enqueues a resume turn that sees
    the archived history."""
    conv_id = "c-resume-mid"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    fired = []
    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn(fired))
    completed = _wait_for_turn_complete(manager, conv_id)

    await manager.startup_scan()
    await asyncio.wait_for(completed.wait(), timeout=2.0)

    assert len(fired) == 1
    assert fired[0]["text"] == RESUME_TURN_PROMPT
    assert fired[0]["conv_id"] == conv_id
    # The resumed turn runs against the archived history, not an empty one.
    assert any(m.get("role") == "user" and m.get("content") == "deploy the app" for m in fired[0]["history"])
    # Dangling tool calls reconciled without re-execution.
    messages = read_archive(config, conv_id)
    synthetic = [m for m in messages if m.get("content") == INTERRUPTED_TOOL_NOTICE]
    assert [m["tool_call_id"] for m in synthetic] == ["call_a", "call_b"]
    # Settle cleared the marker.
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_startup_scan_resumes_post_tool_batch(manager, config, monkeypatch):
    """Archive ends on complete tool results (no final assistant reply): no
    synthetic rows are appended, and the resume turn still fires."""
    conv_id = "c-resume-post"
    _interrupted_archive(config, conv_id, answered=("call_a", "call_b"))
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    fired = []
    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn(fired))
    completed = _wait_for_turn_complete(manager, conv_id)

    await manager.startup_scan()
    await asyncio.wait_for(completed.wait(), timeout=2.0)

    assert len(fired) == 1
    assert fired[0]["text"] == RESUME_TURN_PROMPT
    messages = read_archive(config, conv_id)
    assert all(m.get("content") != INTERRUPTED_TOOL_NOTICE for m in messages)
    assert messages[-1]["role"] == "tool"
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_resume_disabled_by_default(manager, config, monkeypatch):
    """The feature is opt-in: without the config flag an interrupted turn is
    left alone."""
    conv_id = "c-resume-off"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()
    # Marker untouched: it may still be resumed once the flag is enabled.
    assert read_turn_checkpoint(config, conv_id) is not None


@pytest.mark.asyncio
async def test_resume_carries_attempt_counter_across_resume_turn(manager, config, monkeypatch):
    """The scan's attempt increment must survive the resumed turn's own start
    (which rewrites the marker) — otherwise a repeatedly interrupted turn
    would reset the cap counter and loop forever."""
    conv_id = "c-resume-attempts"
    append_message(config, conv_id, {"role": "user", "content": "hi"})
    append_message(config, conv_id, {"role": "assistant", "content": "", "tool_calls": [_tool_call("call_x")]})
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso(), "resume_attempts": 0})
    _enable_resume(config)

    seen = {}

    def on_turn(ctx, conv_id):
        seen["record"] = read_turn_checkpoint(config, conv_id)

    fired = []
    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn(fired, on_turn=on_turn))
    completed = _wait_for_turn_complete(manager, conv_id)

    await manager.startup_scan()
    await asyncio.wait_for(completed.wait(), timeout=2.0)

    assert len(fired) == 1
    assert seen["record"]["resume_attempts"] == 1
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_resume_stops_at_max_attempts(manager, config, monkeypatch):
    """At the attempt cap the marker is cleared and no resume fires — the
    crash-restart loop guard (cf. #1961)."""
    conv_id = "c-resume-cap"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso(), "resume_attempts": 3})
    _enable_resume(config, max_resume_attempts=3)

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_resume_skips_stale_checkpoint(manager, config, monkeypatch):
    """A checkpoint older than the staleness window is dropped, not resumed."""
    conv_id = "c-resume-stale"
    _interrupted_archive(config, conv_id)
    old = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": old})
    _enable_resume(config, max_age_hours=24)

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_resume_skips_unparseable_timestamp(manager, config, monkeypatch):
    """An unreadable started_at is treated as stale (bounded, safe)."""
    conv_id = "c-resume-badts"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": "not-a-timestamp"})
    _enable_resume(config)

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()
    assert read_turn_checkpoint(config, conv_id) is None


@pytest.mark.asyncio
async def test_resume_skips_pending_confirmation(manager, config, monkeypatch):
    """A conversation whose confirmation was recovered at startup must not
    also get a resume turn."""
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest

    conv_id = "c-resume-confirm"
    request = ConfirmationRequest(
        action_type=ConfirmationAction.RUN_SHELL_COMMAND,
        action_data={"command": "ls"},
        message="Allow?",
    )
    append_message(config, conv_id, request.to_archive_message())
    append_message(config, conv_id, {"role": "assistant", "content": "", "tool_calls": [_tool_call("call_x")]})
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        recovered = await manager.startup_scan()

    mock_eq.assert_not_called()
    assert recovered == 1
    state = manager.get_state(conv_id)
    assert state is not None and state.pending_confirmation is not None


@pytest.mark.asyncio
async def test_resume_skips_active_workflow(manager, config, monkeypatch):
    """A conversation with a running workflow journal is workflow-managed;
    the scan must not also resume its turn."""
    from decafclaw.workflow.journal import Journal, save_journal

    conv_id = "c-resume-workflow"
    _interrupted_archive(config, conv_id)
    save_journal(config, conv_id, Journal(workflow_name="wf", status="running"))
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()


@pytest.mark.asyncio
async def test_resume_allowed_when_workflow_finished(manager, config, monkeypatch):
    """A finished (done/error/suspended) journal does not block resume — the
    workflow no longer manages the conversation."""
    from decafclaw.workflow.journal import Journal, save_journal

    conv_id = "c-resume-wf-done"
    _interrupted_archive(config, conv_id)
    save_journal(config, conv_id, Journal(workflow_name="wf", status="done"))
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    fired = []
    monkeypatch.setattr("decafclaw.agent.run_agent_turn", _fake_agent_turn(fired))
    completed = _wait_for_turn_complete(manager, conv_id)

    await manager.startup_scan()
    await asyncio.wait_for(completed.wait(), timeout=2.0)

    assert len(fired) == 1
    assert fired[0]["text"] == RESUME_TURN_PROMPT


@pytest.mark.asyncio
async def test_resume_skips_busy_conversation(manager, config, monkeypatch):
    """A live turn in this process owns the marker; the scan must not stack a
    resume behind it."""
    conv_id = "c-resume-busy"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    state = manager._get_or_create(conv_id)
    state.busy = True

    with patch.object(manager, "enqueue_turn", new_callable=AsyncMock) as mock_eq:
        await manager.startup_scan()

    mock_eq.assert_not_called()
    # Marker untouched — the live turn clears it on settle.
    assert read_turn_checkpoint(config, conv_id) is not None


@pytest.mark.asyncio
async def test_resume_enqueue_failure_is_fail_open(manager, config, monkeypatch, caplog):
    """A failing enqueue logs and continues; the attempt was already spent on
    disk so a crash inside enqueue cannot leak into a retry loop."""
    import logging

    conv_id = "c-resume-fail"
    _interrupted_archive(config, conv_id)
    write_turn_checkpoint(config, conv_id, {"kind": "user", "started_at": now_iso()})
    _enable_resume(config)

    async def _boom(*args, **kwargs):
        raise RuntimeError("enqueue failed")

    with patch.object(manager, "enqueue_turn", new=_boom):
        with caplog.at_level(logging.WARNING):
            await manager.startup_scan()

    from decafclaw.turn_checkpoint import read_turn_checkpoint as _read

    record = _read(manager.config, conv_id)
    assert record is not None
    assert record["resume_attempts"] == 1
    assert any("resume" in rec.message.lower() for rec in caplog.records)
