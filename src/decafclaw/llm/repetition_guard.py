"""Pure repetition detection for degenerate LLM output (#2436).

Local MoE models (notably qwen4-35b-a3b on llama.cpp gateways) can enter
degenerate token-repetition loops when running without a repetition
penalty: the model repeats one unit verbatim until it hits max tokens or
a stop sequence. Looped text persisted into conversation history can
re-seed the loop on the next turn, so the guard has two jobs:

1. Detect the loop in completed or trailing response text
   (:func:`is_repetition_dominated` / :func:`is_runaway_repetition`,
   after the prior art in ``NousResearch/hermes-agent``).
2. Give callers an abort signal (:class:`StreamRepetitionAbort`) they can
   raise from a streaming ``on_chunk`` callback so the provider stops
   consuming the stream, and a neutral notice (:data:`REPETITION_NOTICE`)
   to substitute for the looped text before it reaches history.

Detection is deliberately conservative: a repeated window must be at
least :data:`REPEAT_WINDOW` characters long, appear at least
:data:`MIN_REPEATS` times, and cover at least :data:`MIN_COVERAGE` of the
scanned region. Text whose lines are mostly distinct (legitimate tables,
batch output) is never flagged. Short-unit loops (under the window) are
out of scope — ``presence_penalty``/``frequency_penalty`` sampler config
is the mitigation for mild repetition.
"""

import logging

log = logging.getLogger(__name__)

#: Texts shorter than this are never flagged — too little to judge.
MIN_TEXT_LENGTH = 240

#: Minimum length (characters) of a verbatim repeated unit.
REPEAT_WINDOW = 60

#: Occurrences of a repeated window required to trip.
MIN_REPEATS = 5

#: Fraction of the scanned region the repeated windows must cover to trip.
MIN_COVERAGE = 0.5

#: Only the trailing ``TAIL_CHARS`` are scanned: loops run to max tokens
#: or a stop sequence, so the repetition lives at the end of the response.
TAIL_CHARS = 2400

#: Streaming re-check cadence (new characters between checks).
CHECK_INTERVAL = 240

#: When at least this fraction of a region's lines are distinct, the text
#: is legitimate structured output (tables, batch lists) — never flag it.
DISTINCT_LINE_ESCAPE = 0.5

#: Neutral placeholder substituted for looped text before it can reach
#: conversation history (prior art: ``REPETITION_LOOP_INTERRUPTED``).
REPETITION_NOTICE = (
    "[error: the model's response was stopped because it was repeating the "
    "same text in a loop. The looped output was not saved to the "
    "conversation. Try again, or configure presence_penalty / "
    "repetition_penalty for this model.]"
)

# Candidate window lengths, smallest first. Smaller windows are cheaper
# and catch short units; the ladder must span at least half of any unit
# length that can appear MIN_REPEATS times within TAIL_CHARS.
_WINDOW_LADDER = (REPEAT_WINDOW, 120, 240, 480)


class StreamRepetitionAbort(Exception):
    """Raised from a streaming ``on_chunk`` callback to abort the stream.

    :meth:`~decafclaw.llm.stream_state.StreamState.emit` propagates this
    exception (unlike other callback errors, which are swallowed) so the
    provider's retry loop treats it as a non-retryable stream error and
    stops consuming the response instead of looping to max tokens.
    """


def _validate(text: str) -> None:
    if not isinstance(text, str):
        raise TypeError(f"repetition guard expects str, got {type(text).__name__}")


def _has_dominant_repetition(region: str) -> bool:
    """True when ``region`` is dominated by a verbatim repeated window."""
    lines = [line for line in region.splitlines() if line.strip()]
    if len(lines) >= 4 and len(set(lines)) / len(lines) >= DISTINCT_LINE_ESCAPE:
        # Mostly-distinct lines: legitimate structured output (tables,
        # batch lists), not a verbatim loop.
        return False

    n = len(region)
    for window in _WINDOW_LADDER:
        if window * MIN_REPEATS > n:
            continue  # window cannot appear MIN_REPEATS times in region
        counts: dict[str, int] = {}
        for i in range(n - window + 1):
            candidate = region[i : i + window]
            counts[candidate] = counts.get(candidate, 0) + 1
        best = max(counts.values(), default=0)
        if best >= MIN_REPEATS and best * window >= MIN_COVERAGE * n:
            return True
    return False


def is_repetition_dominated(text: str) -> bool:
    """True when completed text is dominated by verbatim repetition (#2436).

    Scans the trailing :data:`TAIL_CHARS` — repetition loops run to max
    tokens or a stop sequence, so the loop lives at the end of the
    response. Use for completed (non-streaming) responses.
    """
    _validate(text)
    if len(text) < MIN_TEXT_LENGTH:
        return False
    return _has_dominant_repetition(text[-TAIL_CHARS:])


def is_runaway_repetition(text: str) -> bool:
    """Tail-focused check for trailing stream fragments (#2436).

    Same thresholds as :func:`is_repetition_dominated`; the name marks
    the streaming use — call it on the text accumulated so far to catch
    a loop before the full response arrives.
    """
    return is_repetition_dominated(text)


class StreamRepetitionGuard:
    """Per-call text accumulator that trips on runaway repetition (#2436).

    Feed every text chunk of one streaming LLM call. When the accumulated
    text crosses the repetition thresholds, :meth:`feed` raises
    :class:`StreamRepetitionAbort` so the provider stops consuming the
    stream; :attr:`tripped` records the outcome for the caller's
    post-call check. One guard instance per LLM call.
    """

    def __init__(self, *, check_interval: int = CHECK_INTERVAL):
        self._parts: list[str] = []
        self._length = 0
        self._next_check = MIN_TEXT_LENGTH
        self._check_interval = check_interval
        self.tripped = False

    @property
    def text(self) -> str:
        """The text accumulated so far."""
        return "".join(self._parts)

    def feed(self, text: str) -> None:
        """Accumulate one text chunk; raise :class:`StreamRepetitionAbort` on trip."""
        if self.tripped or not text:
            return
        self._parts.append(text)
        self._length += len(text)
        if self._length >= self._next_check:
            self._next_check = self._length + self._check_interval
            if is_runaway_repetition(self.text):
                self.tripped = True
                log.warning(
                    "Repetition guard tripped after %d characters; aborting stream",
                    self._length,
                )
                raise StreamRepetitionAbort(f"runaway repetition detected after {self._length} characters")
