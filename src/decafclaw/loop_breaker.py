"""Per-turn loop-breaker: detects autonomous tool-call thrash and escalates
through three rungs — a diagnostic nudge, then a redirect that demands a
diagnosis before another action, then a hard stop. Trips are watermarked per
fingerprint so a rung only advances on a genuinely fresh offense, not a
standing condition. Pure/deterministic — no agent or LLM imports; driven by
TurnRunner. See docs/behavior/loop-breaker.md (#598, #707)."""

import dataclasses
import enum
import hashlib
import json
from typing import NamedTuple


class LoopVerdict(enum.Enum):
    NONE = "none"
    NUDGE = "nudge"
    REDIRECT = "redirect"
    STOP = "stop"


_MAX_ARG_CHARS = 400
_MAX_ERROR_CHARS = 300


def _render_args(args) -> str:
    """Canonical, order-insensitive text form of a call's arguments."""
    try:
        return json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(args)


def _truncate(text: str, limit: int) -> str:
    """Length-cap only. Preserves the text otherwise (no whitespace changes)."""
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "…"


def _neutralize_linebreaks(text: str) -> str:
    """Strip CR/LF so the text can't break a single-line prompt sentence.

    Unlike `_flatten`, this leaves runs of spaces/tabs alone — only line
    breaks are prompt-structurally dangerous for `summarize_args`, and the
    normal `json.dumps` path already escapes them (`\\n` stays literal
    backslash-n), so this only ever fires via `_render_args`'s `repr()`
    fallback for inputs `json.dumps` rejects (e.g. a circular reference).
    """
    return (text or "").replace("\r", "").replace("\n", " ")


def _flatten(text: str) -> str:
    """Collapse all whitespace runs to single spaces (for raw error bodies)."""
    return " ".join((text or "").split())


def fingerprint(tool_name: str, args) -> str:
    """Stable hash of a tool call's name + arguments (order-insensitive)."""
    return hashlib.sha1(f"{tool_name}\x00{_render_args(args)}".encode()).hexdigest()


def summarize_args(args) -> str:
    """Render a call's arguments as one length-capped line for redirect text.

    Must not otherwise alter `_render_args()`'s output: the model is told
    these are the arguments being counted toward the loop-breaker's
    fingerprint, so this can only line-break-neutralize (in case of the
    `repr()` fallback) and length-cap — never whitespace-collapse, since a
    JSON string value's internal whitespace is call data, not formatting,
    and collapsing it can make two calls that fingerprint differently
    display identically (#711 review).
    """
    return _truncate(_neutralize_linebreaks(_render_args(args)), _MAX_ARG_CHARS)


def summarize_error(text: str) -> str:
    """Render a tool-result error body as one flattened, truncated line."""
    return _truncate(_flatten(text), _MAX_ERROR_CHARS)


@dataclasses.dataclass(frozen=True)
class ToolPolicy:
    """Loop-breaker state metadata for one tool, resolved from its definition.

    `mutates` names the state bucket a successful call changes; `reads` names the
    bucket whose change makes an identical-args repeat meaningful again. A sync or
    remote-exec call's args name a *location or command*, while the payload that
    changes between calls lives in a file — so for those tools a same-args repeat
    is often the correct next step, not thrash (#2860). Bucket names are opaque
    here: the loop breaker only compares them, so it stays pure and I/O-free.
    """

    mutates: str = ""
    reads: str = ""


class CallSignature(NamedTuple):
    """One tool call's loop-relevant record.

    `args_text` and `error_text` are retained (pre-truncated) so a redirect
    can name the actual offending call and its actual failure instead of
    giving generic advice — the detector used to hash the args away and keep
    only an is_error bool (#707).
    """

    tool_name: str
    fingerprint: str
    is_error: bool
    args_text: str = ""
    error_text: str = ""


def extract_call_signatures(tool_calls, messages) -> list[CallSignature]:
    """Map each tool_call to a CallSignature using the tool-result messages
    just appended by execute_tool_calls. Errors are tool-role messages whose
    content starts with '[error' (see tool_execution.py:ToolResult(
    text="[error: ...]")).

    Arguments and error bodies are retained (truncated) so the loop-breaker's
    redirect can name the actual failing call rather than giving generic
    advice (#707).
    """
    results_by_id = {m.get("tool_call_id"): (m.get("content") or "") for m in messages if m.get("role") == "tool"}
    out = []
    for tc in tool_calls:
        fn = tc.get("function", {})
        name = fn.get("name") or tc.get("name", "")
        raw_args = fn.get("arguments", tc.get("arguments", ""))
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except (TypeError, ValueError):
            args = raw_args
        content = results_by_id.get(tc.get("id"), "")
        is_error = content.lstrip().startswith("[error")
        out.append(
            CallSignature(
                tool_name=name,
                fingerprint=fingerprint(name, args),
                is_error=is_error,
                args_text=summarize_args(args),
                error_text=summarize_error(content) if is_error else "",
            )
        )
    return out


@dataclasses.dataclass(frozen=True)
class Offense:
    """What tripped the breaker, in enough detail to name it in a redirect.

    `tool_name` and `args_text` are empty for an error-surge trip, which by
    definition has no single offending call.
    """

    reason: str = ""
    tool_name: str = ""
    args_text: str = ""
    error_text: str = ""
    signal: str = ""

    @property
    def repeated_calls_succeeded(self) -> bool:
        """True when the repeat signal tripped with no error to show: the
        repeated calls all succeeded. Messages must say so outright —
        failure-shaped silence reads as lost evidence ("the error wasn't
        captured"), and a hardcoded "failures" headline claims a fault that
        does not exist (#2481)."""
        return self.signal == "repeat" and not self.error_text


@dataclasses.dataclass
class _Offender:
    """Per-fingerprint tally, plus a watermark of where `count` stood the last
    time this fingerprint tripped the breaker.

    The watermark is what makes escalation event-shaped instead of
    state-shaped (#707): a fingerprint that has already tripped at count N
    only trips again once it reaches N+1, i.e. once the agent has repeated
    the call *again* after being told to stop.
    """

    tool_name: str
    count: int = 0
    last_tripped_count: int = 0
    args_text: str = ""
    error_text: str = ""


class LoopBreaker:
    """Detects tool-call thrash within a single turn and escalates.

    Trips on either signal:
    - the same (tool_name, args_fingerprint) seen >= repeat_threshold times
    - >= error_threshold errors, both within the last error_window results and
      newly accrued since the last trip

    Escalation is one-way per instance and advances only on a *fresh* offense
    (see verdict(), _fresh_repeat_offenders() and _fresh_error_surge()): first
    trip returns NUDGE, second REDIRECT, third and later STOP.
    `enabled=False` always returns NONE. One LoopBreaker per turn — state is
    not meant to persist across turns.
    """

    def __init__(self, config):
        self._cfg = config
        self._counts: dict[str, _Offender] = {}
        self._recent_errors: list[bool] = []  # rolling is_error flags
        self._total_errors = 0  # monotonic; never trimmed
        self._errors_at_last_trip = 0  # watermark for the error signal
        self._trips = 0
        self._last_error_text = ""
        self._offense = Offense()

    @property
    def enabled(self) -> bool:
        return self._cfg.enabled

    def record(self, calls, policies=None) -> None:
        """Record one iteration's tool calls.

        calls: iterable of CallSignature.
        policies: optional mapping of tool name to ToolPolicy, resolved from the
            active tool definitions. Absent policy metadata disables only the
            mutation reset — counting and the ladder are unchanged.
        """
        exempt_tools = getattr(self._cfg, "exempt_tools", ())
        for sig in calls:
            if sig.tool_name not in exempt_tools:
                entry = self._counts.get(sig.fingerprint)
                if entry is None:
                    entry = self._counts[sig.fingerprint] = _Offender(
                        tool_name=sig.tool_name,
                    )
                entry.tool_name = sig.tool_name
                entry.count += 1
                entry.args_text = sig.args_text
                # Keep the latest error for this call — the one a redirect quotes.
                # Cleared on a successful occurrence: the nudge/redirect wording is
                # "the error every time", and a call that failed early then started
                # succeeding would otherwise keep quoting a stale failure forever.
                # Reachable because repeated *successful* identical calls trip the
                # repeat signal too.
                entry.error_text = sig.error_text if sig.is_error else ""
            self._recent_errors.append(bool(sig.is_error))
            if sig.is_error:
                self._total_errors += 1
                self._last_error_text = sig.error_text
        window = self._cfg.error_window
        if len(self._recent_errors) > window:
            self._recent_errors = self._recent_errors[-window:]
        self._reset_after_mutations(calls, policies or {})

    def _reset_after_mutations(self, calls, policies) -> None:
        """Clear repeats of tools whose target state a successful mutation changed.

        Without this, an `edit -> sync -> exec` loop trips on the 3rd iteration
        because each repeat counts toward one per-turn ladder: the edit between
        calls changes exactly the state that makes the repeat meaningful (#2860).

        Three deliberate limits keep the real guardrails:

        - Reads and erroring calls never reset (`workspace_read` after a failure
          must still let the repeat trip).
        - A tool never resets its own fingerprint — same-args repeats of *that*
          tool are what the guard exists to catch.
        - A mutation that is itself already repeating (`count >= repeat_threshold`)
          stops resetting, so an alternating sync/exec loop with unchanged args
          still trips instead of ping-ponging forever at count 1.
        """
        threshold = self._cfg.repeat_threshold
        for sig in calls:
            if sig.is_error:
                continue
            policy = policies.get(sig.tool_name)
            bucket = getattr(policy, "mutates", "") if policy else ""
            if not bucket:
                continue
            own = self._counts.get(sig.fingerprint)
            if own is None or own.count >= threshold:
                continue
            for fp, entry in self._counts.items():
                if fp == sig.fingerprint:
                    continue
                other = policies.get(entry.tool_name)
                if not other or getattr(other, "reads", "") != bucket:
                    continue
                if entry.count or entry.last_tripped_count:
                    entry.count = 0
                    # The watermark goes too: otherwise a fingerprint that had
                    # already tripped could never reach `count > watermark` again
                    # and would stay silently exempt for the rest of the turn.
                    entry.last_tripped_count = 0

    def _fresh_repeat_offenders(self) -> "list[_Offender]":
        """Every fingerprint at/over threshold that has grown since it last
        tripped.

        Returns all of them, not just the worst, because `verdict()` has to
        watermark *all* of them when it trips — tool calls run concurrently
        (`asyncio.gather`), so a repeated multi-call batch pushes several
        fingerprints over threshold in the same round. Advancing only the
        worst one's watermark left the rest permanently "fresh", so they
        re-tripped on later rounds with counts that had stopped growing, and
        a fully compliant agent still got walked to a hard stop (#707).
        """
        return [
            entry
            for entry in self._counts.values()
            if entry.count >= self._cfg.repeat_threshold
            # count == last_tripped_count → already tripped at this count, so
            # the agent stopped repeating it.
            and entry.count > entry.last_tripped_count
        ]

    def _fresh_error_surge(self) -> bool:
        """True when a full threshold's worth of *new* errors has landed since
        the last trip, and those errors are recent.

        Two necessary conditions, each doing a distinct job:

        - `_total_errors - _errors_at_last_trip >= error_threshold` — the
          freshness half. A whole new surge, not one new error tacked onto a
          window still holding pre-trip failures. Requiring only "any new
          error" meant the round after a trip started already loaded, so the
          redirect's own instruction ("take exactly one read-only action")
          escalated the ladder whenever that diagnostic read errored — the
          mechanism punished the behavior it had just demanded (#707).
        - `sum(_recent_errors) >= error_threshold` — the density half. A slow
          trickle of errors interleaved with successes over many rounds isn't
          thrash; `error_window` is what keeps it from accumulating into one.

        The first trip is unaffected by the freshness half: with
        `_errors_at_last_trip == 0`, a window sum at threshold implies a total
        at threshold.
        """
        if sum(self._recent_errors) < self._cfg.error_threshold:
            return False
        return self._total_errors - self._errors_at_last_trip >= self._cfg.error_threshold

    def verdict(self) -> LoopVerdict:
        """Compute the verdict for the most recently recorded round.

        Mutates escalation state: a trip advances the rung counter and moves
        *every* watermark the trip consumed, so a later round only trips again
        on a genuinely new offense. Call exactly once per recorded round.

        A repeat trip consumes the error credit too (`_errors_at_last_trip`).
        The errors that piled up alongside the thrash have already been
        accounted for by the rung the agent just got; leaving them uncounted
        let the error signal fire on the very next round off the same
        failures, double-charging one offense (#707). The reverse doesn't need
        handling: when the error branch runs there are no fresh repeat
        offenders by construction, since the repeat branch is checked first.
        """
        if not self._cfg.enabled:
            return LoopVerdict.NONE
        fresh = self._fresh_repeat_offenders()
        if fresh:
            offender = max(fresh, key=lambda e: e.count)
            for entry in fresh:
                entry.last_tripped_count = entry.count
            self._errors_at_last_trip = self._total_errors
            self._offense = Offense(
                reason=(f"called {offender.tool_name} {offender.count}× with the same args"),
                tool_name=offender.tool_name,
                args_text=offender.args_text,
                error_text=offender.error_text,
                signal="repeat",
            )
        elif self._fresh_error_surge():
            self._errors_at_last_trip = self._total_errors
            errs = sum(self._recent_errors)
            self._offense = Offense(
                reason=(f"{errs} of the last {len(self._recent_errors)} tool results were errors"),
                error_text=self._last_error_text,
                signal="error_surge",
            )
        else:
            return LoopVerdict.NONE
        self._trips += 1
        if self._trips == 1:
            return LoopVerdict.NUDGE
        if self._trips == 2:
            return LoopVerdict.REDIRECT
        return LoopVerdict.STOP

    def offense(self) -> Offense:
        """The most recent trip's evidence. Empty-field Offense before any trip."""
        return self._offense
