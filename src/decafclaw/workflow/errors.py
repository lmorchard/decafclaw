"""Workflow engine exceptions."""


class WorkflowError(Exception):
    """Base for workflow engine failures."""


class WorkflowSuspended(Exception):
    """Raised by a journaled primitive that needs to suspend for the user.

    Deliberately extends Exception, NOT WorkflowError: a suspension is normal
    control flow (the engine catches it and posts a confirmation), not a
    failure. Do not change the base class to WorkflowError — `except
    WorkflowError` in the engine must NOT swallow suspensions.

    Carries everything the harness needs to post a confirmation and, on
    response, journal the answer at the right position.
    """

    def __init__(self, *, seq: tuple[int, ...], args_fingerprint: str, prompt: str, choices: list[str] | None = None):
        super().__init__(f"workflow suspended at step {seq}: {prompt!r}")
        self.seq: tuple[int, ...] = seq
        self.args_fingerprint = args_fingerprint
        self.prompt = prompt
        self.choices = choices


class WorkflowToolNotAllowed(WorkflowError):
    """Raised when `wf.tool_call` requests a tool not in ctx.tools.allowed.

    A workflow's allowlist is a hard gate: a tool name missing from it is
    a programming error in the orchestrator, not a workflow desync, so we
    fail loud before consulting the journal. The check still fires during
    replay — if the allowlist shrinks between turns, the caller should
    hear about it.
    """


class WorkflowSkillActivationFailed(WorkflowError):
    """Raised when an explicitly-requested skill (from
    @workflow(requires_skills=...)) fails to activate at workflow-turn
    start. Surfaces before run_workflow runs the orchestrator so the
    workflow author hears about it loudly.
    """


class WorkflowToolInterrupted(WorkflowError):
    """A tool_call's intent was persisted but its result never was (#920).

    The process died (or was cancelled) between the tool's side effect and
    the completion write. Recovery refuses to blindly re-execute: unless
    BOTH the policy stored with the intent and the current implementation
    declare the tool replay-safe, the interrupted call is surfaced as a
    partial-execution uncertainty instead of retried. The message must not
    invent a result — exactly-once delivery of the external effect still
    requires an idempotency key or reconciliation at the service.
    """

    def __init__(self, seq: tuple[int, ...], tool: str, op_id: str):
        super().__init__(
            f"tool {tool!r} at step {seq} was interrupted before its result "
            f"was recorded (op {op_id}); it may have executed partially or "
            f"fully. Replay will not retry a tool that is not declared "
            f"replay-safe — verify the external effect (idempotency key or "
            f"service-side reconciliation) or re-run the operation manually."
        )
        self.seq: tuple[int, ...] = seq
        self.tool = tool
        self.op_id = op_id


class WorkflowNonDeterministic(WorkflowError):
    """Replay reached a journaled call whose args don't match the record.

    Means control flow diverged between runs — a determinism bug in the
    orchestrator. Fail loudly rather than return a stale result.
    """

    def __init__(self, seq: tuple[int, ...], recorded_kind: str, recorded_fp: str, got_kind: str, got_fp: str):
        super().__init__(
            f"workflow non-deterministic at step {seq}: recorded "
            f"{recorded_kind}/{recorded_fp}, replay produced {got_kind}/{got_fp}"
        )
        self.seq: tuple[int, ...] = seq
        self.recorded_kind = recorded_kind
        self.recorded_fp = recorded_fp
        self.got_kind = got_kind
        self.got_fp = got_fp
