from decafclaw.config_types import LoopBreakerConfig
from decafclaw.loop_breaker import (
    CallSignature,
    LoopBreaker,
    LoopVerdict,
    ToolPolicy,
    _render_args,
    fingerprint,
    summarize_args,
    summarize_error,
)


def _lb(**kw):
    cfg = LoopBreakerConfig(**kw)
    return LoopBreaker(cfg)


def test_fingerprint_stable_and_arg_sensitive():
    assert fingerprint("edit", {"a": 1, "b": 2}) == fingerprint("edit", {"b": 2, "a": 1})
    assert fingerprint("edit", {"a": 1}) != fingerprint("edit", {"a": 2})
    assert fingerprint("edit", {"a": 1}) != fingerprint("read", {"a": 1})


def test_error_window_trips():
    lb = _lb(repeat_threshold=99, error_threshold=4, error_window=6)
    # 3 distinct erroring calls, then a 4th → 4 errors in window
    for i in range(3):
        lb.record([CallSignature(f"t{i}", fingerprint(f"t{i}", {}), True)])
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("t3", fingerprint("t3", {}), True)])
    assert lb.verdict() is LoopVerdict.NUDGE


def test_errors_outside_window_do_not_trip():
    lb = _lb(repeat_threshold=99, error_threshold=3, error_window=3)
    lb.record([CallSignature("a", "fa", True)])
    lb.verdict()
    lb.record([CallSignature("b", "fb", False)])
    lb.verdict()
    lb.record([CallSignature("c", "fc", False)])
    lb.verdict()
    lb.record([CallSignature("d", "fd", True)])  # window now [b?,c,d] errors=1 (a aged out)
    assert lb.verdict() is LoopVerdict.NONE


def test_disabled_never_trips():
    lb = _lb(enabled=False, repeat_threshold=1, error_threshold=1, error_window=1)
    lb.record([CallSignature("edit", "fp", True)])
    assert lb.verdict() is LoopVerdict.NONE


def test_offense_reason_describes_the_repeated_call():
    lb = _lb(repeat_threshold=2, error_threshold=99, error_window=6)
    fp = fingerprint("edit", {"p": "x"})
    lb.record([CallSignature("edit", fp, False)])
    lb.verdict()
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NUDGE
    assert "edit" in lb.offense().reason


def test_offense_carries_args_and_error_text():
    """The redirect can only name the real failure if the detector kept it."""
    lb = _lb(repeat_threshold=2, error_threshold=99, error_window=6)
    fp = fingerprint("workspace_write", {"path": "skills/foo/tools.py"})
    sig = CallSignature(
        tool_name="workspace_write",
        fingerprint=fp,
        is_error=True,
        args_text='{"path": "skills/foo/tools.py"}',
        error_text="[error: ImportError: attempted relative import]",
    )
    lb.record([sig])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([sig])
    assert lb.verdict() is LoopVerdict.NUDGE

    off = lb.offense()
    assert off.tool_name == "workspace_write"
    assert "skills/foo/tools.py" in off.args_text
    assert "ImportError" in off.error_text
    assert "workspace_write" in off.reason


def test_summarize_args_matches_render_args_byte_for_byte_under_cap():
    """summarize_args() must not alter _render_args()'s output beyond a
    length cap — the model is told the summary IS the arguments being
    counted toward the loop-breaker's fingerprint, so any extra
    normalization (e.g. whitespace-collapsing) would let the displayed args
    disagree with what was actually hashed."""
    args = {"body": "hello  world", "cmd": "grep\tfoo"}
    assert summarize_args(args) == _render_args(args)


def test_summarize_args_does_not_collapse_whitespace_inside_values():
    """Whitespace inside a JSON string argument value is call data, not
    formatting. Two dicts that fingerprint differently (#711) must not
    summarize identically."""
    a, b = {"body": "a  b"}, {"body": "a b"}
    assert fingerprint("t", a) != fingerprint("t", b)
    assert summarize_args(a) != summarize_args(b)


def test_summarize_args_truncates_long_values():
    long_args = {"body": "x" * 5000}
    out = summarize_args(long_args)
    assert len(out) <= 401  # _MAX_ARG_CHARS + the ellipsis
    assert out.endswith("…")


def test_summarize_args_neutralizes_raw_linebreaks_from_repr_fallback():
    """json.dumps escapes real newlines inside string *values* to a literal
    two-char "\\n", so the normal path can't introduce a raw line break.
    But _render_args() falls back to repr() when json.dumps rejects the
    input outright (e.g. a non-str/int/float/bool/None dict key raises
    TypeError) — and if that key's own __repr__ returns a raw multi-line
    string, dict repr embeds it verbatim, with a genuine newline character.
    summarize_args() must still neutralize that without collapsing
    surrounding whitespace runs."""

    class Weird:
        def __repr__(self):
            return "weird\nkey"

        def __hash__(self):
            return 1

        def __eq__(self, other):
            return self is other

    args = {Weird(): "a  b"}
    rendered = _render_args(args)
    assert "\n" in rendered  # confirms the repr() fallback path is in play
    out = summarize_args(args)
    assert "\n" not in out
    assert "\r" not in out
    # Line-break neutralization only — whitespace elsewhere is untouched.
    assert "a  b" in out


def test_summarize_error_truncates_and_collapses_newlines():
    """Error bodies are raw multi-line tracebacks, and they get interpolated
    into a single-sentence prompt ("The error every time: ..."), so an
    embedded newline would visibly mangle the diagnostic."""
    assert "\n" not in summarize_error("Traceback:\n  File x\nImportError: boom")
    assert summarize_error("e" * 5000).endswith("…")
    assert len(summarize_error("e" * 5000)) <= 301  # _MAX_ERROR_CHARS + ellipsis


def test_error_surge_offense_has_no_tool_name_but_keeps_error_text():
    """An error surge has no single offending call, so tool_name is empty —
    but the most recent error body is still worth naming."""
    lb = _lb(repeat_threshold=99, error_threshold=2, error_window=6)
    lb.record([CallSignature("a", "fa", True, "{}", "[error: boom A]")])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("b", "fb", True, "{}", "[error: boom B]")])
    assert lb.verdict() is LoopVerdict.NUDGE
    off = lb.offense()
    assert off.tool_name == ""
    assert "boom B" in off.error_text


def test_compliance_after_nudge_does_not_trip_again():
    """#707: the round after a NUDGE must not trip when the agent obeyed.

    The old detector tested a standing condition (count >= threshold) that
    stayed true forever once crossed, so this round always escalated to STOP
    regardless of what the agent did — the agent was never given a round in
    which changing course could pay off.
    """
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=6)
    fp = fingerprint("edit", {"path": "x"})
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NUDGE
    # The agent obeys: a different call, not the offending one.
    lb.record([CallSignature("read", fingerprint("read", {"path": "y"}), False)])
    assert lb.verdict() is LoopVerdict.NONE


def test_error_surge_does_not_retrip_without_new_errors():
    """#707: a window still holding old errors must not re-trip on its own.

    _recent_errors is a rolling window, so after 4 errors one clean call
    leaves 4 errors still in a 6-wide window — enough to satisfy the old
    standing-condition test and stop a recovering agent.
    """
    lb = _lb(repeat_threshold=99, error_threshold=4, error_window=6)
    verdict = None
    for i in range(4):
        lb.record([CallSignature(f"t{i}", fingerprint(f"t{i}", {}), True)])
        verdict = lb.verdict()
    assert verdict is LoopVerdict.NUDGE
    # The agent recovers: one clean call, no new errors.
    lb.record([CallSignature("ok", fingerprint("ok", {}), False)])
    assert lb.verdict() is LoopVerdict.NONE


def test_repeating_the_same_call_after_nudge_advances_a_rung():
    """The reprieve is conditional: re-offending still advances the ladder."""
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=6)
    fp = fingerprint("edit", {"path": "x"})
    for _ in range(2):
        lb.record([CallSignature("edit", fp, False)])
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NUDGE
    lb.record([CallSignature("edit", fp, False)])  # count 3 -> 4: a fresh offense
    assert lb.verdict() is LoopVerdict.REDIRECT


def test_compliance_after_a_multi_call_batch_does_not_trip_again():
    """#707 review: EVERY fresh offender's watermark must advance, not just the
    worst one's.

    Tool calls run concurrently (asyncio.gather), so a repeated multi-call
    batch is the canonical thrash shape — and it pushes several fingerprints
    over threshold in the same round. Advancing only the worst one's watermark
    left the others permanently "fresh", so they re-tripped on later rounds
    with counts that had stopped growing three rounds earlier: a fully
    compliant agent got walked REDIRECT -> STOP anyway, quoting stale counts.
    Every other repeat test records exactly ONE signature per round, which is
    why this survived.
    """
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=50)
    batch = [
        CallSignature("shell", fingerprint("shell", {"c": "make test"}), False),
        CallSignature("read", fingerprint("read", {"p": "a.py"}), False),
        CallSignature("edit", fingerprint("edit", {"p": "b.py"}), False),
    ]
    verdict = None
    for _ in range(3):
        lb.record(batch)
        verdict = lb.verdict()
    assert verdict is LoopVerdict.NUDGE
    # The agent obeys completely: brand-new, non-repeating, non-erroring calls.
    for i in range(3):
        lb.record([CallSignature(f"new{i}", fingerprint(f"new{i}", {"n": i}), False)])
        assert lb.verdict() is LoopVerdict.NONE, "a compliant round escalated off a co-offender's stale count"


def test_compliant_but_erroring_round_after_a_nudge_does_not_escalate():
    """#707 review: the error signal must not enter its first round loaded.

    The redirect *instructs* the model to "take exactly one read-only action",
    and in the broken environments where the breaker fires that diagnostic read
    frequently errors. Requiring only "any new error" on top of a window still
    full of pre-trip failures meant the mechanism escalated on the very
    behavior it had just demanded.
    """
    lb = _lb(repeat_threshold=3, error_threshold=4, error_window=6)
    fp = fingerprint("edit", {"p": "b.py"})
    verdict = None
    for _ in range(3):
        lb.record([CallSignature("edit", fp, True, '{"p": "b.py"}', "[error: boom]")])
        verdict = lb.verdict()
    assert verdict is LoopVerdict.NUDGE
    # The agent obeys: distinct read-only calls — which happen to error.
    for i in range(3):
        lb.record(
            [CallSignature(f"read{i}", fingerprint("read", {"p": f"log{i}"}), True, "{}", "[error: no such file]")]
        )
        assert lb.verdict() is LoopVerdict.NONE, "the ladder punished the diagnostic read it asked for"


def test_a_genuine_new_error_surge_after_a_nudge_still_escalates():
    """The counterpart to the test above: fixing the false positive must not
    disable the signal. A full fresh threshold of errors still advances."""
    lb = _lb(repeat_threshold=99, error_threshold=3, error_window=6)
    verdict = None
    for i in range(3):
        lb.record([CallSignature(f"a{i}", fingerprint(f"a{i}", {}), True)])
        verdict = lb.verdict()
    assert verdict is LoopVerdict.NUDGE
    for i in range(3):
        lb.record([CallSignature(f"b{i}", fingerprint(f"b{i}", {}), True)])
        verdict = lb.verdict()
    assert verdict is LoopVerdict.REDIRECT


def test_error_text_clears_when_the_call_starts_succeeding():
    """The nudge says "the failure each time" — so a fingerprint that failed
    early and then succeeded must not keep quoting the stale error. Repeated
    *successful* identical calls trip the repeat signal too, so this is
    reachable."""
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=50)
    fp = fingerprint("read", {"p": "x"})
    lb.record([CallSignature("read", fp, True, "{}", "[error: transient]")])
    assert lb.verdict() is LoopVerdict.NONE
    for _ in range(2):
        lb.record([CallSignature("read", fp, False, "{}", "")])
        verdict = lb.verdict()
    assert verdict is LoopVerdict.NUDGE
    assert lb.offense().error_text == ""


def test_ladder_is_nudge_then_redirect_then_stop():
    """Three rungs: reaching STOP now requires re-offending twice after being
    told twice, not merely one elapsed round (#707)."""
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=6)
    fp = fingerprint("edit", {"path": "x"})
    for _ in range(2):
        lb.record([CallSignature("edit", fp, False)])
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.NUDGE
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.REDIRECT
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.STOP
    lb.record([CallSignature("edit", fp, False)])
    assert lb.verdict() is LoopVerdict.STOP


def test_exempt_tools_do_not_trip_repeat_threshold():
    """Polling tools like 'wait' and 'shell_background_status' are exempt from
    repeat-call trip detection (#1107)."""
    lb = _lb(repeat_threshold=3, error_threshold=99, error_window=6)
    fp_wait = fingerprint("wait", {"seconds": 5})
    for _ in range(10):
        lb.record([CallSignature("wait", fp_wait, False)])
        assert lb.verdict() is LoopVerdict.NONE

    fp_status = fingerprint("shell_background_status", {"job_id": "job-123"})
    for _ in range(10):
        lb.record([CallSignature("shell_background_status", fp_status, False)])
        assert lb.verdict() is LoopVerdict.NONE


def test_exempt_tools_errors_still_trip_error_surge():
    """Errors from exempt tools must still accumulate toward error surge (#1107)."""
    lb = _lb(repeat_threshold=99, error_threshold=3, error_window=6)
    fp_wait = fingerprint("wait", {"seconds": 5})
    lb.record([CallSignature("wait", fp_wait, True, "{}", "[error: timeout]")])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("wait", fp_wait, True, "{}", "[error: timeout]")])
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("wait", fp_wait, True, "{}", "[error: timeout]")])
    assert lb.verdict() is LoopVerdict.NUDGE


def test_exempt_tools_configurable():
    """Custom exempt tools configured on LoopBreakerConfig are honored."""
    lb = _lb(repeat_threshold=3, exempt_tools=("custom_poll",))
    fp_custom = fingerprint("custom_poll", {"id": 1})
    for _ in range(5):
        lb.record([CallSignature("custom_poll", fp_custom, False)])
        assert lb.verdict() is LoopVerdict.NONE

    # 'wait' is no longer exempt because it was overridden
    fp_wait = fingerprint("wait", {"seconds": 5})
    for _ in range(2):
        lb.record([CallSignature("wait", fp_wait, False)])
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([CallSignature("wait", fp_wait, False)])
    assert lb.verdict() is LoopVerdict.NUDGE


# --- State-moving tools (#2860) ---------------------------------------------
# A sync/copy/remote-exec call's args name a location or command, while the
# changing payload lives in a file edited between calls. A successful mutation
# of the bucket a tool reads must clear that tool's repeats.

LOCAL = "local"
REMOTE = "remote"
_EDIT = ToolPolicy(mutates=LOCAL)
_SYNC = ToolPolicy(mutates=REMOTE, reads=LOCAL)
_EXEC = ToolPolicy(mutates=REMOTE, reads=REMOTE)
_POLICIES = {
    "workspace_edit": _EDIT,
    "shell": _EDIT,
    "scavenger_env_sync": _SYNC,
    "scavenger_env_exec": _EXEC,
    "workspace_read": ToolPolicy(),
}


def _call(name, args):
    return CallSignature(name, fingerprint(name, args), False)


def test_edit_sync_exec_iterates_without_tripping():
    lb = _lb(repeat_threshold=3)
    for i in range(6):
        # Distinct edits: each changes the payload the sync carries.
        lb.record([_call("workspace_edit", {"path": "a.py", "content": f"v{i}"})], _POLICIES)
        assert lb.verdict() is LoopVerdict.NONE
        lb.record([_call("scavenger_env_sync", {"env_id": "e1", "direction": "up"})], _POLICIES)
        assert lb.verdict() is LoopVerdict.NONE
        lb.record([_call("scavenger_env_exec", {"env_id": "e1", "command": "pytest"})], _POLICIES)
        assert lb.verdict() is LoopVerdict.NONE


def test_unchanged_sync_repeats_still_trip():
    lb = _lb(repeat_threshold=3)
    call = _call("scavenger_env_sync", {"env_id": "e1", "direction": "up"})
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([_call("workspace_read", {"path": "a.py"})], _POLICIES)
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NONE
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NUDGE


def test_unchanged_exec_repeats_still_trip():
    lb = _lb(repeat_threshold=3)
    call = _call("scavenger_env_exec", {"env_id": "e1", "command": "pytest"})
    for i in range(2):
        lb.record([call], _POLICIES)
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NUDGE


def test_read_never_resets():
    lb = _lb(repeat_threshold=3)
    call = _call("scavenger_env_sync", {"env_id": "e1"})
    lb.record([call], _POLICIES)
    lb.verdict()
    for i in range(3):
        # Distinct reads: identical reads repeating is itself a real trip.
        lb.record([_call("workspace_read", {"path": f"a{i}.py"})], _POLICIES)
        lb.verdict()
    lb.record([call], _POLICIES)
    lb.verdict()
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NUDGE


def test_failed_mutation_never_resets():
    lb = _lb(repeat_threshold=3)
    call = _call("scavenger_env_sync", {"env_id": "e1"})
    lb.record([call], _POLICIES)
    lb.verdict()
    # An erroring edit changes nothing, so it must not clear the sync's count.
    lb.record([CallSignature("workspace_edit", fingerprint("workspace_edit", {"path": "a"}), True)], _POLICIES)
    lb.verdict()
    lb.record([call], _POLICIES)
    lb.verdict()
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NUDGE


def test_alternating_sync_and_exec_still_trips():
    # Neither reads the bucket the other mutates... except exec reads remote,
    # so sync would reset it. The repeating-mutation limit is what stops the
    # ping-pong: once exec is itself repeating it stops clearing sync.
    lb = _lb(repeat_threshold=3)
    sync = _call("scavenger_env_sync", {"env_id": "e1"})
    ex = _call("scavenger_env_exec", {"env_id": "e1", "command": "pytest"})
    verdicts = []
    for _ in range(4):
        lb.record([sync], _POLICIES)
        verdicts.append(lb.verdict())
        lb.record([ex], _POLICIES)
        verdicts.append(lb.verdict())
    assert any(v is not LoopVerdict.NONE for v in verdicts)


def test_reset_restores_a_tripped_fingerprint():
    # After a reset a fingerprint may trip again: the watermark goes with the
    # count, or a tripped entry would stay silently exempt for the turn.
    lb = _lb(repeat_threshold=2)
    call = _call("scavenger_env_sync", {"env_id": "e1"})
    lb.record([call], _POLICIES)
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.NUDGE
    lb.record([_call("workspace_edit", {"path": "a", "content": "v"})], _POLICIES)
    lb.verdict()
    lb.record([call], _POLICIES)
    lb.record([call], _POLICIES)
    assert lb.verdict() is LoopVerdict.REDIRECT


def test_no_policies_preserves_old_behaviour():
    lb = _lb(repeat_threshold=3)
    call = _call("scavenger_env_sync", {"env_id": "e1"})
    for _ in range(2):
        lb.record([call])
        assert lb.verdict() is LoopVerdict.NONE
    lb.record([call])
    assert lb.verdict() is LoopVerdict.NUDGE
