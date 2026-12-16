"""Repetition-guarded LLM call wrappers (#2436).

The detection side lives in :mod:`decafclaw.llm.repetition_guard`; this
module adapts it to the call sites in ``agent.py`` so the agent module
does not carry stream-abort plumbing:

- :func:`call_llm_streaming_guarded` runs a streaming call under a
  per-call :class:`~decafclaw.llm.repetition_guard.StreamRepetitionGuard`:
  a trip aborts the stream mid-flight (``StreamState.emit`` propagates
  the guard's exception, so the provider's retry loop treats it as a
  non-retryable stream error) and the looped text is replaced with
  ``REPETITION_NOTICE`` before it can reach history.
- :func:`settle_guarded_response` applies the same replacement to a
  completed response (non-streaming calls, or any response that came
  back repetition-dominated).

Looped text never reaching history is the point: archived loop text
re-seeds the loop on the next turn.
"""

import logging

from .repetition_guard import (
    REPETITION_NOTICE,
    StreamRepetitionAbort,
    StreamRepetitionGuard,
    is_repetition_dominated,
)

log = logging.getLogger(__name__)


def make_guarded_chunk_handler(base_on_chunk, on_text=None):
    """Return an ``on_chunk`` wrapper feeding a per-call repetition guard.

    The wrapper forwards every chunk to ``base_on_chunk`` (delivery is
    unchanged) and feeds ``text`` chunks to a fresh
    :class:`StreamRepetitionGuard`, which raises ``StreamRepetitionAbort``
    on trip. ``on_text``, when given, fires for every text chunk; callers
    use it for time-to-first-token tracking.

    Returns ``(on_chunk, guard)``; the guard records ``tripped`` for the
    caller's post-call settle.
    """
    guard = StreamRepetitionGuard()

    def on_chunk(chunk_type, data):
        if chunk_type == "text":
            if on_text is not None:
                on_text()
            guard.feed(data)  # raises StreamRepetitionAbort on trip
        if base_on_chunk is not None:
            return base_on_chunk(chunk_type, data)

    return on_chunk, guard


def abort_notice_response() -> dict:
    """The response served when a guard aborted the stream with nothing kept.

    The provider's partial-output path re-raises when no output was
    accumulated; instead of propagating, the call site serves this
    explicit error notice so the turn ends cleanly.
    """
    return {
        "content": REPETITION_NOTICE,
        "thinking": None,
        "tool_calls": None,
        "role": "assistant",
        "usage": {},
        "finish_reason": "interrupted",
    }


def settle_guarded_response(
    response: dict,
    guard: StreamRepetitionGuard | None = None,
    *,
    conv_id: str | None = None,
) -> dict:
    """Replace a repetition-dominated response with the notice (#2436).

    Trips when the streaming guard tripped, or when completed text is
    dominated by verbatim repetition (the non-streaming check). The
    looped text and any in-flight tool calls are dropped, so the notice
    is what gets archived and delivered.
    """
    tripped = guard is not None and guard.tripped
    if tripped or is_repetition_dominated(response.get("content") or ""):
        log.warning("LLM response aborted: repetition loop detected (conv=%s)", conv_id)
        return {**response, "content": REPETITION_NOTICE, "tool_calls": None, "finish_reason": "interrupted"}
    return response


async def call_llm_streaming_guarded(
    config,
    messages,
    *,
    tools=None,
    base_on_chunk=None,
    cancel_event=None,
    llm_kwargs=None,
    on_text=None,
    conv_id=None,
) -> dict:
    """Run ``call_llm_streaming`` under a per-call repetition guard (#2436).

    Aborts the stream when the guard trips, then settles the response so
    looped text is replaced by ``REPETITION_NOTICE`` before history sees
    it. ``llm_kwargs`` carries the resolved model overrides
    (``model_name``/``thinking_level``); ``on_text`` fires per text chunk
    (callers use it for time-to-first-token).
    """
    # Late-bound so tests can patch the decafclaw.llm seam.
    from . import call_llm_streaming

    guarded_on_chunk, guard = make_guarded_chunk_handler(base_on_chunk, on_text)
    try:
        response = await call_llm_streaming(
            config, messages, tools=tools, on_chunk=guarded_on_chunk, cancel_event=cancel_event, **(llm_kwargs or {})
        )
    except StreamRepetitionAbort:
        response = abort_notice_response()
    return settle_guarded_response(response, guard, conv_id=conv_id)
