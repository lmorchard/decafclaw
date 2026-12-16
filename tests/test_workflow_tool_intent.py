"""Crash-window regression tests for workflow tool intent persistence (#920).

`WorkflowHandle.tool_call` must persist execution intent BEFORE the tool's
side effects begin, so a crash between the effect and result persistence
leaves a recoverable pending record instead of causing a blind re-execution
on restart. Replay of a pending operation requires BOTH the stored policy
and the current implementation to declare the tool replay-safe; otherwise
recovery surfaces the partial-execution uncertainty instead of retrying.
"""

import json

import pytest

from decafclaw.media import ToolResult
from decafclaw.workflow.engine import run_workflow
from decafclaw.workflow.errors import WorkflowNonDeterministic, WorkflowToolInterrupted
from decafclaw.workflow.handle import WorkflowHandle
from decafclaw.workflow.journal import Journal, fingerprint, load_journal, save_journal
from decafclaw.workflow.paths import workflow_path
from decafclaw.workflow.replay import REPLAY_SAFE_ATTR, declare_replay_safe, is_replay_safe, replay_policy


class _SimulatedProcessDeath(BaseException):
    """Injected by crash-simulating tools: models "the process died here".

    Derives from BaseException so it propagates through `execute_tool`
    (which converts Exception into an error ToolResult) — exactly like a
    real process death, the call never returns and no result is journaled.
    """


def _disk_journal(ctx) -> dict:
    return json.loads(workflow_path(ctx.config, ctx.conv_id).read_text())


@pytest.mark.asyncio
async def test_intent_persisted_before_tool_side_effect(ctx):
    """The intent record (tool name, arg fingerprint, stable op id, pending
    state, policy) is on disk BEFORE the tool body runs — that ordering is
    the whole point: a crash after the side effect still leaves the record.
    """
    observed: dict = {}

    async def peek_tool(ctx, **kwargs):
        # Read the journal file mid-execution: the intent must already be there.
        observed["disk"] = _disk_journal(ctx)
        return ToolResult(text="ok", data={"k": 1})

    ctx.tools.extra = {"send_email": peek_tool}
    ctx.tools.allowed = {"send_email"}

    j = Journal(workflow_name="t")
    h = WorkflowHandle(ctx, j)
    out = await h.tool_call("send_email", to="alice@example.com")
    assert out == {"text": "ok", "data": {"k": 1}}

    pending = observed["disk"].get("pending", {})
    assert "0" in pending, "intent was not flushed to disk before the tool ran"
    rec = pending["0"]
    assert rec["tool"] == "send_email"
    assert rec["kind"] == "tool_call"
    assert rec["args_fingerprint"] == fingerprint(
        "tool_call", {"name": "send_email", "args": {"to": "alice@example.com"}}
    )
    assert rec["op_id"], "intent must carry a stable operation identity"
    assert rec["policy"] == "unsafe", "undeclared tools default to unsafe"

    # Completion replaced the pending record: the tool finished normally, so
    # no pending entry remains on disk.
    assert "pending" not in _disk_journal(ctx) or not _disk_journal(ctx)["pending"]
    assert j.get((0,)).result == {"text": "ok", "data": {"k": 1}}


@pytest.mark.asyncio
async def test_crash_before_result_persistence_does_not_reinvoke_unsafe_tool(ctx):
    """Acceptance criterion: inject a crash after a simulated unsafe side
    effect but before result persistence; restart does not invoke the side
    effect a second time."""
    side_effects: list = []

    async def send_email(ctx, to=None, **kwargs):
        side_effects.append(to)
        raise _SimulatedProcessDeath()

    ctx.tools.extra = {"send_email": send_email}
    ctx.tools.allowed = {"send_email"}

    j = Journal(workflow_name="t")
    h = WorkflowHandle(ctx, j)
    with pytest.raises(_SimulatedProcessDeath):
        await h.tool_call("send_email", to="alice@example.com")
    assert side_effects == ["alice@example.com"]

    # Restart: fresh journal state loaded from disk, fresh handle.
    j2 = load_journal(ctx.config, ctx.conv_id)
    assert j2 is not None
    intent = j2.get_pending((0,))
    assert intent is not None, "the interrupted call must leave a pending record on disk"
    assert intent.tool == "send_email"
    assert intent.policy == "unsafe"
    assert intent.op_id
    assert j2.get((0,)) is None, "no completed result was persisted"

    h2 = WorkflowHandle(ctx, j2)
    with pytest.raises(WorkflowToolInterrupted) as exc_info:
        await h2.tool_call("send_email", to="alice@example.com")
    # The surfaced message must name the tool and refuse to invent success.
    assert "send_email" in str(exc_info.value)

    # The side effect was NOT performed a second time.
    assert side_effects == ["alice@example.com"]


@pytest.mark.asyncio
async def test_safe_pending_operation_resumes_and_journals_one_result(ctx):
    """Acceptance criterion: a pending explicitly safe operation can resume
    and records one completed journal result."""
    calls: list = []

    async def safe_tool(ctx, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            # First attempt: side effect happened, then the process died.
            raise _SimulatedProcessDeath()
        return ToolResult(text="done", data={"ok": True})

    declare_replay_safe(safe_tool)
    ctx.tools.extra = {"safe_tool": safe_tool}
    ctx.tools.allowed = {"safe_tool"}

    j = Journal(workflow_name="t")
    h = WorkflowHandle(ctx, j)
    with pytest.raises(_SimulatedProcessDeath):
        await h.tool_call("safe_tool", x=1)
    assert len(calls) == 1

    # Restart and replay: the pending safe operation resumes.
    j2 = load_journal(ctx.config, ctx.conv_id)
    assert j2.get_pending((0,)) is not None
    assert j2.get_pending((0,)).policy == "safe"
    h2 = WorkflowHandle(ctx, j2)
    out = await h2.tool_call("safe_tool", x=1)
    assert out == {"text": "done", "data": {"ok": True}}
    assert len(calls) == 2, "resumed safe operation runs exactly once more"

    # Exactly one completed journal result; the pending record is gone.
    entry = j2.get((0,))
    assert entry is not None
    assert entry.kind == "tool_call"
    assert entry.result == {"text": "done", "data": {"ok": True}}
    assert j2.get_pending((0,)) is None
    assert "pending" not in _disk_journal(ctx) or not _disk_journal(ctx)["pending"]

    # Acceptance criterion: a completed operation returns its cached result
    # without reexecution.
    h3 = WorkflowHandle(ctx, load_journal(ctx.config, ctx.conv_id))
    out3 = await h3.tool_call("safe_tool", x=1)
    assert out3 == out
    assert len(calls) == 2, "completed operation must not reexecute"


@pytest.mark.asyncio
async def test_missing_replay_metadata_defaults_to_unsafe(ctx):
    """Acceptance criterion: missing replay metadata defaults to unsafe."""
    # A tool name nothing declares, and a registered tool that says nothing
    # about replay safety, are both unsafe.
    assert is_replay_safe(ctx, "never_heard_of_it") is False
    assert replay_policy(ctx, "never_heard_of_it") == "unsafe"

    def plain_tool(ctx, **kwargs):
        return ToolResult(text="ok")

    ctx.tools.extra = {"plain_tool": plain_tool}
    assert is_replay_safe(ctx, "plain_tool") is False
    assert replay_policy(ctx, "plain_tool") == "unsafe"

    # And the persisted intent records that conservative default.
    j = Journal(workflow_name="t")
    j.record_intent(
        (0,),
        "tool_call",
        fingerprint("tool_call", {"name": "plain_tool", "args": {}}),
        "plain_tool",
        replay_policy(ctx, "plain_tool"),
    )
    save_journal(ctx.config, ctx.conv_id, j)
    assert _disk_journal(ctx)["pending"]["0"]["policy"] == "unsafe"


@pytest.mark.asyncio
async def test_safe_to_unsafe_transition_prevents_replay_of_pending_work(ctx):
    """Acceptance criterion: changing a tool from safe to unsafe prevents
    replay of pending work — recovery consults the CURRENT implementation,
    not just the policy stored at intent time."""
    calls: list = []

    async def flaky_tool(ctx, **kwargs):
        calls.append(kwargs)
        raise _SimulatedProcessDeath()

    declare_replay_safe(flaky_tool)
    ctx.tools.extra = {"flaky_tool": flaky_tool}
    ctx.tools.allowed = {"flaky_tool"}

    j = Journal(workflow_name="t")
    h = WorkflowHandle(ctx, j)
    with pytest.raises(_SimulatedProcessDeath):
        await h.tool_call("flaky_tool", x=1)
    # The stored policy was "safe" at intent time.
    assert _disk_journal(ctx)["pending"]["0"]["policy"] == "safe"

    # The implementation drops its safe declaration (safe -> unsafe).
    delattr(flaky_tool, REPLAY_SAFE_ATTR)

    j2 = load_journal(ctx.config, ctx.conv_id)
    h2 = WorkflowHandle(ctx, j2)
    with pytest.raises(WorkflowToolInterrupted):
        await h2.tool_call("flaky_tool", x=1)
    # The tool was not re-invoked despite the stored "safe" policy.
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_pending_intent_fingerprint_mismatch_is_non_deterministic(ctx):
    """Replay reaching a pending intent whose args differ from the recorded
    fingerprint is a determinism violation, exactly like a completed-entry
    mismatch."""

    async def crash_tool(ctx, **kwargs):
        raise _SimulatedProcessDeath()

    ctx.tools.extra = {"send_email": crash_tool}
    ctx.tools.allowed = {"send_email"}

    j = Journal(workflow_name="t")
    h = WorkflowHandle(ctx, j)
    with pytest.raises(_SimulatedProcessDeath):
        await h.tool_call("send_email", to="alice@example.com")

    h2 = WorkflowHandle(ctx, load_journal(ctx.config, ctx.conv_id))
    with pytest.raises(WorkflowNonDeterministic):
        await h2.tool_call("send_email", to="bob@example.com")


def test_mcp_and_undeclared_tools_are_never_replay_safe(ctx):
    """MCP tools route through the MCP registry (never present in the
    callables this policy inspects), so their semantics stay unknown and
    the policy stays unsafe."""
    assert is_replay_safe(ctx, "mcp__srv__tool") is False
    assert replay_policy(ctx, "mcp__srv__tool") == "unsafe"


def test_journal_pending_roundtrip_and_legacy_compat():
    """Pending intents survive to_dict/from_dict; journal files written
    before this field existed load with no pendings; appending a completed
    result clears the pending record at that seq."""
    j = Journal(workflow_name="t")
    intent = j.record_intent((1, 2), "tool_call", "fp123", "send_email", "unsafe")
    assert intent.op_id  # stable identity assigned at record time
    d = j.to_dict()
    assert d["pending"]["1.2"]["tool"] == "send_email"
    assert d["pending"]["1.2"]["policy"] == "unsafe"

    restored = Journal.from_dict(d)
    p = restored.get_pending((1, 2))
    assert p is not None
    assert p.tool == "send_email"
    assert p.policy == "unsafe"
    assert p.args_fingerprint == "fp123"

    # Completion replaces the pending record at the same seq.
    restored.append((1, 2), "tool_call", "fp123", {"text": "x", "data": None})
    assert restored.get_pending((1, 2)) is None
    assert restored.get((1, 2)).result == {"text": "x", "data": None}

    # Legacy journals without a "pending" key load cleanly.
    legacy = {"workflow_name": "t", "status": "running", "entries": []}
    assert Journal.from_dict(legacy).get_pending((0,)) is None


@pytest.mark.asyncio
async def test_engine_surfaces_interrupted_unsafe_tool_without_fabricating_success(ctx):
    """Acceptance criterion: recovery surfaces the uncertain outcome without
    inventing success. The engine classifies the interrupted call as an
    error (halt), names the tool, and does not pretend a result exists."""

    async def boom(ctx, **kwargs):
        raise AssertionError("tool must NOT be re-invoked for a pending unsafe intent")

    ctx.tools.extra = {"send_email": boom}
    ctx.tools.allowed = {"send_email"}

    j = Journal(workflow_name="t")
    j.record_intent(
        (0,),
        "tool_call",
        fingerprint("tool_call", {"name": "send_email", "args": {"to": "alice@example.com"}}),
        "send_email",
        "unsafe",
    )
    save_journal(ctx.config, ctx.conv_id, j)

    j2 = load_journal(ctx.config, ctx.conv_id)
    outcome = await run_workflow(ctx, lambda h: h.tool_call("send_email", to="alice@example.com"), j2)
    assert outcome.status == "error"
    assert "send_email" in outcome.error
    assert j2.status == "error", "an interrupted unsafe tool halts the workflow"
