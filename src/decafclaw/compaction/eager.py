"""Eager background compaction (#2662).

When a turn settles above a soft watermark ahead of the hard compaction
threshold, :mod:`decafclaw.extensions.compaction` stages a compaction summary
out-of-band instead of letting the next hard-threshold hit stall the turn on
the summarizer LLM. Staging is strictly read-only with respect to conversation
state: it never mutates the live ``history`` and never writes
``compacted.jsonl`` or ``archive.jsonl``.

The staged candidate (``StagedCompaction``) records the summarizer output plus
the settled-history snapshot it covers — boundary index and strong references
to the exact head message objects. Adoption (``apply_staged_summary``) first
validates that the live history head still holds those same objects; a manual
compact, fork, restore, or any other rewrite replaces the objects and cleanly
invalidates the snapshot, falling back to synchronous ``compact_history``.

Fail-open by contract: every entry point logs and returns ``None``/``False``
on error; no staging or adoption failure may affect an active turn.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..prompts import wrap_xml
from ..util import estimate_tokens
from . import (
    _await_memory_sweep,
    _chunked_summarize,
    _dispatch_pre_compaction,
    _emit_compaction_end,
    _extract_file_operations,
    _extract_previous_summary,
    _load_compaction_prompt,
    _rebuild_history,
    _single_summarize,
    _split_into_turns,
    _with_decisions_addendum,
    estimate_history_tokens,
    flatten_messages,
)
from .decisions import (
    format_slice,
    load_slice,
    merge_slice,
    parse_slice_from_response,
    save_slice,
    strip_json_block,
)

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Bound on one out-of-band staging attempt. The task is unawaited by the turn,
# so a timeout cannot delay a turn; it only discards the candidate and frees
# the in-flight slot.
EAGER_STAGE_TIMEOUT_SEC = 300.0

# Roles that carry no conversation content for the summarizer.
_NON_CONTENT_ROLES = ("compaction", "model", "mode", "turn_error", "wake_trigger")


@dataclass
class StagedCompaction:
    """An out-of-band compaction candidate awaiting adoption (#2662).

    ``boundary`` is ``len(history)`` at staging time: the summary covers
    ``history[:boundary]``. ``head`` holds strong references to those exact
    message objects, so ``validate_staged`` can tell an unchanged prefix from
    a rewrite (manual compact, fork, restore) that replaced the objects.
    """

    summary: str
    boundary: int
    head: tuple[dict, ...]
    input_estimate: int = 0
    staged_at: float = field(default_factory=time.monotonic)


def validate_staged(staged: StagedCompaction | None, history: list) -> bool:
    """True when ``history[:boundary]`` still holds the staged message objects.

    Identity (not content) comparison: in-place mutations such as the
    tool-result clear pass through, while a list rewrite — compaction,
    restore, fork — replaces the objects and fails validation.
    """
    if staged is None:
        return False
    boundary = staged.boundary
    if len(history) < boundary:
        return False
    return all(msg is ref for msg, ref in zip(history[:boundary], staged.head))


def _staged_user_input(prev_summary: str | None, slice_block: str, messages: list[dict]) -> str:
    """Assemble the summarizer user input for a staged (whole-history) summary."""
    sections: list[str] = []
    if slice_block.strip():
        sections.append(slice_block.strip())
    flattened = flatten_messages(messages)
    if prev_summary:
        sections.append(wrap_xml("previous_summary", prev_summary))
        sections.append(wrap_xml("new_messages", flattened))
    else:
        sections.append(wrap_xml("messages_to_compact", flattened))
    return "\n\n".join(s for s in sections if s)


async def stage_compaction_summary(
    ctx: "Context",
    config: Any,
    conv_id: str,
    history: list,
) -> StagedCompaction | None:
    """Compute a summary of the whole settled history out-of-band (#2662).

    Read-only: no history mutation, no sidecar/archive writes, no memory
    sweep, no PRE_COMPACTION flush — those all happen at adoption. Returns
    ``None`` when there is nothing to summarize (≤1 turn, empty summarizer
    output); callers must treat ``None`` as "no candidate".
    """
    messages = [m for m in history if m.get("role") not in _NON_CONTENT_ROLES]
    turns = _split_into_turns(messages)
    if len(turns) <= 1:
        log.debug("Eager compaction: conv_id=%s has <=1 turn; nothing to stage", conv_id)
        return None

    prompt = _with_decisions_addendum(_load_compaction_prompt(config), config)
    prev_summary, _prev_ts = _extract_previous_summary(config, conv_id)
    slice_block = ""
    if config.compaction.decisions_enabled:
        old_slice = load_slice(config, conv_id)
        if old_slice is not None and not old_slice.is_empty():
            slice_block = format_slice(old_slice)

    user_input = _staged_user_input(prev_summary, slice_block, messages)
    budget = config.compaction_context_budget
    if estimate_tokens(user_input) > budget:
        summary = await _chunked_summarize(ctx, config, turns, prompt, budget)
    else:
        summary = await _single_summarize(ctx, config, user_input, prompt)
    if not summary:
        log.warning("Eager compaction: conv_id=%s summarizer returned empty; nothing staged", conv_id)
        return None

    log.info(
        "Eager compaction staged: conv_id=%s, covered=%d messages, input~%d tokens",
        conv_id,
        len(history),
        estimate_tokens(user_input),
    )
    return StagedCompaction(
        summary=summary,
        boundary=len(history),
        head=tuple(history),
        input_estimate=estimate_tokens(user_input),
    )


async def apply_staged_summary(
    ctx: "Context",
    config: Any,
    conv_id: str,
    history: list,
    staged: StagedCompaction,
) -> bool:
    """Apply a staged summary as a real compaction (#2662).

    Runs the same persistence steps as ``compact_history``'s apply phase —
    memory sweep, PRE_COMPACTION flush, decision-slice merge, sidecar write,
    in-place history swap, token meter update, ``compaction_end`` event — but
    skips the summarizer LLM call, which the staged candidate already did.
    Delta turns appended after the snapshot boundary are preserved verbatim.

    Fail-open: any error is logged and ``False`` returned with the history
    left untouched, so the caller can fall back to synchronous compaction.
    """
    before_messages = len(history)
    history_tokens_before = estimate_history_tokens(history)
    start = time.monotonic()
    estimated_tokens_after: int | None = None

    try:
        covered = history[: staged.boundary]
        if config.compaction.memory_sweep_enabled and covered:
            await _await_memory_sweep(ctx, covered)

        # Sibling extensions flush pending state immediately before the
        # transcript is dropped (#1490); hooks may append, so the preserved
        # tail is read after the dispatch.
        await _dispatch_pre_compaction(ctx, history)
        await ctx.publish("compaction_start")
        recent = history[staged.boundary :]

        # Parse + merge the structured slice (#302), mirroring
        # compact_history: best-effort, parse failure falls through prose-only.
        slice_prefix = ""
        clean_summary = staged.summary
        if config.compaction.decisions_enabled:
            parsed = parse_slice_from_response(staged.summary)
            if parsed is not None:
                file_ops = _extract_file_operations(covered)
                merged = merge_slice(
                    load_slice(config, conv_id),
                    {
                        "decisions": parsed.get("decisions", []) if parsed else [],
                        "open_questions": parsed.get("open_questions", []) if parsed else [],
                        "artifacts": parsed.get("artifacts", []) if parsed else [],
                        "file_operations": file_ops,
                    },
                    max_per_category=config.compaction.decisions_max_per_category,
                )
                save_slice(config, conv_id, merged)
                slice_prefix = format_slice(merged)
                clean_summary = strip_json_block(staged.summary)
            else:
                log.debug("Staged compaction response had no parseable slice; prose-only fallback")

        # Security flags found in the covered turns are carried forward
        # deterministically so summarization cannot launder them away (#2210).
        from ..extensions.output_guard import retained_security_notice

        security_prefix = retained_security_notice(covered)
        _rebuild_history(
            history,
            clean_summary,
            recent,
            config,
            conv_id,
            slice_prefix=slice_prefix,
            security_prefix=security_prefix,
        )

        # #1005 — meter reads the post-compaction history size on success.
        estimated_tokens_after = estimate_history_tokens(history)
        ctx.tokens.last_compaction_estimate = estimated_tokens_after
        ctx.tokens.post_compaction_estimate = estimated_tokens_after
        if getattr(ctx, "composer", None) is not None:
            ctx.composer.reset_for_compaction()
        log.info(
            "Staged eager compaction adopted: conv_id=%s, summary covered %d messages, %d preserved",
            conv_id,
            staged.boundary,
            len(recent),
        )
        return True
    except Exception as e:
        log.error("Staged eager compaction failed for conv_id=%s: %s", conv_id, e, exc_info=True)
        return False
    finally:
        elapsed = time.monotonic() - start
        await _emit_compaction_end(
            ctx,
            config,
            conv_id,
            success=estimated_tokens_after is not None,
            before_messages=before_messages,
            after_messages=len(history),
            elapsed_sec=round(elapsed, 1),
            estimated_tokens_before=staged.input_estimate,
            estimated_tokens_after=estimated_tokens_after,
            history_tokens_before=history_tokens_before,
            history_tokens_after=estimated_tokens_after,
        )
