"""Conversation compaction — summarize old history to stay within context budget."""

import asyncio
import inspect
import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ..archive import parse_timestamp, read_archive, read_compacted_history, write_compacted_history
from ..events import TurnLifecycle
from ..llm import call_llm
from ..media import ToolResult, ToolStatus
from ..model_catalog import effective_default_model
from ..prompts import wrap_xml
from ..util import estimate_tokens
from ..wake_replay import normalize_suppressed_wakes
from .cleanup import clear_old_tool_results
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


async def _dispatch_pre_compaction(ctx: "Context", history: list) -> None:
    """Run ``PRE_COMPACTION`` collectors with per-hook fail-open bounds (#1490).

    Hooks are for side effects (flushing pending state, recording episode
    boundaries) and run immediately before summarization. A raising or slow
    hook is logged and skipped; caller cancellation still propagates.
    """
    hooks = ctx.get_interceptors(TurnLifecycle.PRE_COMPACTION)
    if not hooks:
        return
    lifecycle_cfg = getattr(ctx.config, "lifecycle", None)
    default_timeout = float(getattr(lifecycle_cfg, "pre_compaction_timeout", 2.0))

    async def _call(hook) -> None:
        res = hook(ctx, history)
        if inspect.iscoroutine(res):
            await res

    async def _bounded(hook) -> None:
        declared = getattr(hook, "pre_compaction_timeout", None)
        if declared is None:
            declared = getattr(getattr(hook, "__self__", None), "pre_compaction_timeout", None)
        timeout = float(declared) if isinstance(declared, (int, float)) and declared > 0 else default_timeout
        try:
            await asyncio.wait_for(_call(hook), timeout=timeout)
        except asyncio.TimeoutError:
            log.warning("PRE_COMPACTION hook %s timed out after %.3fs", hook, timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("PRE_COMPACTION hook failed")

    await asyncio.gather(*(_bounded(hook) for hook in hooks))


# `compaction/__init__.py` sits one level below the package root; the bundled
# prompt stays with its siblings in `decafclaw/prompts/`.
_BUNDLED_SWEEP_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "MEMORY_SWEEP.md"


def _load_sweep_prompt(config) -> str:
    """Load the memory sweep prompt (agent-level override or bundled default)."""
    override = config.agent_path / "MEMORY_SWEEP.md"
    if override.exists():
        return override.read_text()
    return _BUNDLED_SWEEP_PROMPT_PATH.read_text()


def _build_sweep_user_input(flattened: str) -> str:
    """Wrap flattened messages in <messages_to_compact> for the memory sweep child agent."""
    return wrap_xml("messages_to_compact", flattened)


# The memory-sweep child's tool surface (#2446): read-only vault lookups plus
# the append-only journal writer. Curated-page writers (vault_write,
# vault_edit, …) and destructive tools (vault_delete, vault_rename) are
# deliberately absent — a sweep that rewrites knowledge pages mid-flight can
# lose decisions to the lossy summary; appending an episode before
# summarization cannot.
_SWEEP_TOOL_NAMES = frozenset({"vault_read", "vault_search", "vault_journal_append"})

# Append-only persistence tools whose successful executions count as
# persistence evidence (the openclaw ``wrapPersistenceTool`` pattern: a
# resolved error result is not evidence, just like a thrown error).
_SWEEP_PERSISTENCE_TOOLS = frozenset({"vault_journal_append"})


@dataclass
class SweepEvidence:
    """What the pre-compaction flush actually persisted (#2446).

    Filled by the wrapped persistence tool and summarized by
    :func:`_run_memory_sweep` so a blocked or errored write can never
    masquerade as a silent success.
    """

    # Successful (non-error, non-denied, non-cancelled) persistence calls.
    persisted: int = 0
    # Persistence tool names whose execution errored, was denied, or raised.
    failed: list[str] = field(default_factory=list)


def _make_sweep_tool(name: str, fn, evidence: SweepEvidence):
    """Wrap the sweep's append-only persistence tool so success is verified (#2446).

    Only a successful execution counts as persistence evidence. An errored,
    denied, or cancelled write — a writer blocked by policy — logs a warning
    naming the tool and its status instead of passing as a silent success.
    The wrapper keeps the underlying function's signature so ``execute_tool``
    still attributes argument TypeErrors to the caller, not the tool body.
    """

    async def wrapped(ctx_arg: "Context", *args, **kwargs) -> ToolResult:
        try:
            result = fn(ctx_arg, *args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
        except Exception as e:
            evidence.failed.append(name)
            log.warning("Memory sweep persistence tool %s raised %s", name, e)
            raise
        if not isinstance(result, ToolResult):
            result = ToolResult(text="" if result is None else str(result))
        if result.status is ToolStatus.SUCCESS:
            evidence.persisted += 1
        else:
            evidence.failed.append(name)
            log.warning(
                "Memory sweep persistence failed: %s returned status=%s (%s)",
                name,
                getattr(result.status, "value", result.status),
                (result.text or "")[:200],
            )
        return result

    try:
        wrapped.__signature__ = inspect.signature(fn)
    except (ValueError, TypeError):
        pass
    return wrapped


async def _run_memory_sweep(ctx: "Context", old_messages: list[dict]) -> None:
    """Run a memory sweep over messages about to be compacted (#2446).

    Fires an isolated child agent turn whose tool surface is restricted to
    read + append-only persistence (``vault_read``, ``vault_search``,
    ``vault_journal_append``). The persistence tool is wrapped so only
    successful writes count as evidence; a blocked or errored write is
    logged as a warning rather than passing as a silent success. The child
    gets fresh tools/composer state, so the sweep never touches the parent's
    prompt-prefix cache boundary. Fail-open: errors are logged and discarded.
    """
    from ..agent import run_agent_turn  # deferred: circular dep
    from ..context import Context, TaskMode
    from ..skills.vault.tools import TOOL_DEFINITIONS as VAULT_TOOL_DEFS
    from ..skills.vault.tools import TOOLS as VAULT_TOOLS

    config = ctx.config
    conv_id = ctx.key()
    log.info(f"Memory sweep starting for {conv_id} ({len(old_messages)} messages)")

    try:
        sweep_prompt = _load_sweep_prompt(config)
        flattened = flatten_messages(old_messages)
        task_prompt = _build_sweep_user_input(flattened)

        # Build an isolated child context. ``replace`` copies the config and
        # only the child's system prompt becomes the sweep prompt: the
        # prompt is static, so repeated sweeps share one warm prefix, and
        # the parent's own prompt prefix is never rewritten behind its back.
        child_config = replace(
            config,
            agent=replace(config.agent, max_tool_iterations=config.agent.child_max_tool_iterations),
            system_prompt=sweep_prompt,
        )
        child_ctx = Context.for_task(
            child_config,
            ctx.event_bus,
            user_id="memory-sweep",
            conv_id=conv_id,
            active_model=config.auxiliary_model or ctx.active_model or effective_default_model(config),
            task_mode=TaskMode.SCHEDULED,
            skip_reflection=True,
            skip_vault_retrieval=True,
            skip_archive=True,
        )
        child_ctx.is_child = True

        # Restricted surface (#2446): read-only vault lookups plus the
        # append-only journal writer. Preapproved so no confirmation prompts
        # can stall the flush; the writer is wrapped so success is verified.
        evidence = SweepEvidence()
        child_ctx.tools.allowed = set(_SWEEP_TOOL_NAMES)
        child_ctx.tools.extra = {
            name: (_make_sweep_tool(name, fn, evidence) if name in _SWEEP_PERSISTENCE_TOOLS else fn)
            for name, fn in VAULT_TOOLS.items()
            if name in _SWEEP_TOOL_NAMES
        }
        child_ctx.tools.extra_definitions = [
            td for td in VAULT_TOOL_DEFS if (td.get("function") or {}).get("name") in _SWEEP_TOOL_NAMES
        ]
        child_ctx.tools.preapproved = set(_SWEEP_TOOL_NAMES)

        result = await run_agent_turn(child_ctx, task_prompt, [])
        log.info(
            "Memory sweep completed for %s: %d chars response; persisted=%d failed_writes=%d",
            conv_id,
            len(result.text),
            evidence.persisted,
            len(evidence.failed),
        )
    except Exception as e:
        log.warning(f"Memory sweep failed for {conv_id}: {e}")


async def _await_memory_sweep(ctx: "Context", old_messages: list[dict]) -> None:
    """Await the memory sweep to completion, bounded by its timeout (#2446).

    Compaction awaits the sweep before summarization drops the raw turns:
    firing it unawaited raced teardown and lost unjournaled decisions. A
    timeout (``compaction.memory_sweep_timeout_sec``; <= 0 disables the
    bound) or a sweep error is logged and compaction proceeds — fail-open.
    """
    timeout_sec = float(ctx.config.compaction.memory_sweep_timeout_sec)
    try:
        await asyncio.wait_for(
            _run_memory_sweep(ctx, old_messages),
            timeout=timeout_sec if timeout_sec > 0 else None,
        )
    except asyncio.TimeoutError:
        log.warning(
            "Memory sweep for %s timed out after %.1fs; compaction proceeds without it",
            ctx.key(),
            timeout_sec,
        )


DEFAULT_COMPACTION_PROMPT = """\
Summarize the following conversation, preserving:
- Key facts and decisions made
- User preferences and corrections
- Important tool results and findings
- Approaches that were tried but didn't work, and why — this prevents re-exploration
- The current topic and any open questions

Be concise but don't lose critical details. Err on the side of including information
that would prevent duplicate work or repeated mistakes. Format as a brief narrative."""

INCREMENTAL_COMPACTION_PROMPT = """\
You have an existing conversation summary and new turns that need to be incorporated.
Update the summary to include the new information while preserving all important details
from the original summary. Do not lose any key facts, decisions, user preferences,
or failed approaches (and why they failed).

Be concise but don't lose critical details. Format as a brief narrative."""

# Appended to the compaction prompt when decisions_enabled is true.
# Asks the model to emit a fenced JSON block alongside its prose so a
# structured slice can be threaded forward through future compactions.
# See docs/architecture/context-composer.md and #302.
DECISIONS_PROMPT_ADDENDUM = """\

After your prose summary, append a JSON block in this exact shape:

```json
{
  "decisions": ["..."],
  "open_questions": ["..."],
  "artifacts": ["..."],
  "file_operations": ["<operation> <path> :: call <id> :: ok|failed", "..."]
}
```

Each list contains short strings (≤ 200 chars):
- decisions: choices made and still in effect (architecture, product,
  conventions, preferences locked in).
- open_questions: unresolved questions the agent should remember to
  follow up on. Drop entries that have been answered.
- artifacts: concrete things produced (files written, vault pages
  created, PRs opened, scripts shipped).
- file_operations: deterministic file-operation ledger entries
  (`"<operation> <path> :: call <id> :: ok|failed"`). Successful
  reads/writes/edits survive compactions with their path, call identity,
  and outcome; failed writes are never represented as successful
  modifications.

If a `<decision_slice>` block is provided in the input, **reuse existing
entries verbatim** when they still apply — do NOT paraphrase. Add new
entries for new info. Drop entries that have been obsoleted (e.g. a
decision was reversed, a question was resolved). The list you emit IS
the new state slice.

Empty lists are fine for any category. Use `[]` (not omitted) when
nothing belongs there."""

SUMMARY_PREFIX = "[Conversation summary]: "


def _load_compaction_prompt(config) -> str:
    """Load custom prompt from workspace, or use default."""
    prompt_path = config.agent_path / "COMPACTION.md"
    if prompt_path.exists():
        return prompt_path.read_text().strip()
    return DEFAULT_COMPACTION_PROMPT


def _with_decisions_addendum(prompt: str, config) -> str:
    """Append the structured-output addendum to a compaction prompt
    when ``decisions_enabled`` is true. See #302."""
    if config.compaction.decisions_enabled:
        return prompt + DECISIONS_PROMPT_ADDENDUM
    return prompt


# Built-in workspace file tools whose side effects are captured into the
# deterministic file-operation ledger during compaction (#924). Only these
# built-ins are in scope; arbitrary shell filesystem changes are not inferred.
_FILE_OPERATION_TOOLS = frozenset(
    {
        "workspace_read",
        "workspace_write",
        "workspace_append",
        "workspace_edit",
        "workspace_insert",
        "workspace_replace_lines",
        "workspace_move",
        "workspace_copy",
        "workspace_delete",
    }
)

_OPERATION_NAME_ALIASES = {
    "workspace_read": "read",
    "workspace_write": "write",
    "workspace_append": "append",
    "workspace_edit": "edit",
    "workspace_insert": "insert",
    "workspace_replace_lines": "replace_lines",
    "workspace_move": "move",
    "workspace_copy": "copy",
    "workspace_delete": "delete",
}


def _extract_file_operations(messages: list[dict]) -> list[str]:
    """Deterministically derive file-operation ledger entries from history.

    Scans flattened messages for built-in workspace file-tool calls and
    their outcomes, returning one deterministic op string per operation:

        ``"<operation> <path> :: call <tool_call_id> :: ok|failed"``

    Reads and writes/edits are outcome-tagged here so a failed write is
    never represented as a successful modification (#924).
    """
    calls: list[tuple[str, str, str]] = []
    results: dict[str, str] = {}
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            tool_calls = msg.get("tool_calls") or []
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name") or ""
                call_id = tc.get("id") or ""
                if name not in _FILE_OPERATION_TOOLS:
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}") if fn.get("arguments") else {}
                except (json.JSONDecodeError, TypeError, ValueError):
                    args = {}
                path = args.get("path") or args.get("file_path") or args.get("target_path") or ""
                calls.append((call_id, _OPERATION_NAME_ALIASES.get(name, name), str(path)))

        elif role == "tool":
            call_id = msg.get("tool_call_id") or ""
            results[call_id] = str(msg.get("content") or "")

    ops: list[str] = []
    for call_id, operation, path in calls:
        content = results.get(call_id, "")
        ok = not content.startswith("[error:")
        ops.append(f"{operation} {path} :: call {call_id} :: {'ok' if ok else 'failed'}")
    return ops


def _pre_compaction_clear(config, mode) -> list[dict] | None:
    """Zero-LLM-cost pre-pass: clear old giant tool results from a *copy* of
    the messages about to be summarized (#2440).

    Compaction rewrites the transcript and breaks the provider's prefix
    cache anyway, so this is the free moment to run ``clear_old_tool_results``
    even when ``cleanup.preserve_prompt_cache`` keeps interactive history
    untouched between compactions. The cleared list is a copy: the memory
    sweep snapshot and the security-flag scan keep reading the originals,
    while the summarization prompt only pays for the stubs (which retain a
    head+tail excerpt and any saved ``tool_output://`` handle).

    Returns the cleared list when something was cleared, else ``None``
    (callers then flatten the originals).
    """
    if not config.cleanup.enabled:
        return None
    source = [msg for turn in mode.newly_old_turns for msg in turn] if mode.incremental else mode.old_messages
    if not source:
        return None
    cleared = [dict(m) for m in source]
    try:
        delta = clear_old_tool_results(cleared, config)
    except Exception:
        # Fail-open: a clearing error must never block compaction.
        log.exception("Pre-compaction tool-result clear failed")
        return None
    if delta.cleared_count:
        log.info(
            "Pre-compaction clear: %d message(s), %d bytes reclaimed from summarization input",
            delta.cleared_count,
            delta.cleared_bytes,
        )
        return cleared
    return None


def _build_compaction_user_input(mode, old_slice_block: str = "", *, cleared_messages: list[dict] | None = None) -> str:
    """Assemble the user-message text fed to the compaction LLM.

    Sections, joined by ``\\n\\n``:
      - ``<decision_slice>``…``</decision_slice>`` (optional; pre-wrapped
        by :func:`decisions.format_slice`)
      - Incremental mode:
        ``<previous_summary>``…``</previous_summary>``,
        ``<new_messages>``…``</new_messages>``
      - Full mode:
        ``<messages_to_compact>``…``</messages_to_compact>``

    ``old_slice_block`` is the output of ``format_slice(slice_)`` when a
    non-empty slice exists, or ``""`` to omit the section.

    ``cleared_messages`` (optional, #2440) is a pre-cleared copy of the
    messages about to be summarized; when given, it replaces the mode's
    messages as the flattening source so old giant tool outputs shrink
    before summarization.
    """
    sections: list[str] = []
    slice_section = old_slice_block.strip()
    if slice_section:
        sections.append(slice_section)

    if cleared_messages is not None:
        flattened = flatten_messages(cleared_messages)
    elif mode.incremental:
        flattened = flatten_messages([msg for turn in mode.newly_old_turns for msg in turn])
    else:
        flattened = flatten_messages(mode.old_messages)

    if mode.incremental:
        sections.append(wrap_xml("previous_summary", mode.prev_summary))
        sections.append(wrap_xml("new_messages", flattened))
    else:
        sections.append(wrap_xml("messages_to_compact", flattened))

    return "\n\n".join(s for s in sections if s)


def _extract_previous_summary(config, conv_id: str) -> tuple[str | None, str | None]:
    """Extract the previous summary text and the last compacted timestamp.

    Returns (summary_text, last_timestamp) or (None, None) if no
    previous compaction exists.
    """
    compacted = read_compacted_history(config, conv_id)
    if not compacted:
        return None, None
    first = compacted[0]
    content = first.get("content", "")
    if first.get("role") == "user" and content.startswith(SUMMARY_PREFIX):
        summary_text = content[len(SUMMARY_PREFIX) :]
        last_ts = compacted[-1].get("timestamp", "")
        return summary_text, last_ts
    return None, None


def _split_into_turns(messages: list[dict]) -> list[list[dict]]:
    """Split a flat message list into turns.

    A turn starts with a user or vault_retrieval message and includes
    everything until the next turn boundary. vault_retrieval is treated
    as a turn start because it's injected before the user message it
    belongs to. Metadata messages (compaction, model, mode) are ignored.
    """
    turns = []
    current_turn = []
    for msg in messages:
        role = msg.get("role")
        if role in ("compaction", "model", "mode"):
            continue
        if role in ("user", "vault_retrieval") and current_turn:
            turns.append(current_turn)
            current_turn = []
        current_turn.append(msg)
    if current_turn:
        turns.append(current_turn)
    return turns


def flatten_messages(messages: list[dict]) -> str:
    """Flatten messages into a readable text format for the compaction LLM."""
    messages = normalize_suppressed_wakes(messages)
    lines = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content") or ""

        if role in ("compaction", "model", "mode"):
            continue
        elif role == "wake_trigger":
            # Synthetic wake prompts contain the literal BACKGROUND_WAKE_OK
            # instruction. Summarizing them teaches the model to emit the
            # sentinel more often (#1852).
            continue
        elif role == "user":
            lines.append(f"User: {content}")
        elif role == "assistant":
            if not content and msg.get("suppress_user_message"):
                content = "[silent wake]"
            tool_calls = msg.get("tool_calls")
            if tool_calls:
                names = [tc["function"]["name"] for tc in tool_calls]
                if content:
                    lines.append(f"Assistant: {content}")
                lines.append(f"Assistant: [called tools: {', '.join(names)}]")
            else:
                lines.append(f"Assistant: {content}")
        elif role == "tool":
            # Truncate long tool results
            preview = content[:500] + "..." if len(content) > 500 else content
            tool_id = msg.get("tool_call_id", "?")
            lines.append(f"Tool result ({tool_id}): {preview}")
        elif role in ("skill_hint", "context_status", "turn_error"):
            # Per-turn meta for the live agent; nothing worth summarizing.
            # `turn_error` carries the raw provider error text (#2188): it is
            # display-only and must never enter the compaction summarizer (or
            # the memory sweep that shares this flattening).
            continue
        elif role in ("vault_retrieval", "vault_references", "recent_journal", "conversation_notes"):
            preview = content[:500] + "..." if len(content) > 500 else content
            lines.append(f"{role}: {preview}")
        else:
            lines.append(f"{role}: {content}")
    return "\n".join(lines)


def estimate_history_tokens(messages: list[dict]) -> int:
    """Estimate the prompt size of preserved history, untruncated.

    ``flatten_messages`` truncates every tool result to 500 chars because it
    feeds the compaction summarizer. Using it to measure the rebuilt history
    under-reported the post-compaction prompt by roughly 10x — 330k tokens
    read as ~29k, a false ~10% meter reading (#1823). This walks the content
    the next turn actually sends. The two jobs stay separate on purpose.
    """
    total = 0
    for msg in messages:
        role = msg.get("role")
        if role in ("compaction", "model", "mode", "turn_error"):
            # `turn_error` is display-only (#2188); its text is never sent to
            # the model, so it must not inflate the context meter.
            continue
        total += estimate_tokens(str(msg.get("content") or ""))
        for tc in msg.get("tool_calls") or []:
            function = tc.get("function") or {}
            total += estimate_tokens(str(function.get("name") or ""))
            total += estimate_tokens(str(function.get("arguments") or ""))
    return total


async def _single_summarize(ctx: "Context", config, flattened_text: str, prompt: str) -> str:
    """Summarize a single block of flattened text."""
    summary_messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": flattened_text},
    ]
    response = await ctx.aux_llm()(summary_messages)
    return response.get("content", "")


async def _chunked_summarize(ctx: "Context", config, turns: list[list[dict]], prompt: str, budget: int) -> str:
    """Summarize turns in chunks that fit the compaction LLM's context window."""
    chunks = []
    current_chunk = []
    current_size = 0

    for turn in turns:
        turn_text = flatten_messages(turn)
        turn_size = estimate_tokens(turn_text)
        # Leave room for the prompt (~500 tokens)
        if current_size + turn_size > budget - 500 and current_chunk:
            chunks.append(current_chunk)
            current_chunk = []
            current_size = 0
        current_chunk.extend(turn)
        current_size += turn_size

    if current_chunk:
        chunks.append(current_chunk)

    # Summarize each chunk
    chunk_summaries = []
    for i, chunk in enumerate(chunks):
        flattened = flatten_messages(chunk)
        log.info(f"Summarizing chunk {i + 1}/{len(chunks)}")
        summary = await _single_summarize(ctx, config, flattened, prompt)
        if summary:
            chunk_summaries.append(summary)

    if not chunk_summaries:
        return ""

    # Combine chunk summaries
    combined = "\n\n---\n\n".join(chunk_summaries)

    # If combined summaries are still too long, do a final pass
    if estimate_tokens(combined) > budget:
        log.info("Combined summaries too long, doing final summarize pass")
        return await _single_summarize(ctx, config, combined, prompt)

    return combined


def _partition_turns(
    turns: list[list[dict]],
    config,
    preserve: int | None = None,
) -> tuple[list[list[dict]], list[list[dict]]]:
    """Partition turns into old and recent groups.

    Old turns will be summarized. Recent turns are the most recent N turns
    preserved as-is.

    Returns (old_turns, recent_turns).
    """
    if preserve is None:
        preserve = int(config.compaction.preserve_turns or 1)
    old_turns = turns[:-preserve]
    recent_turns = turns[-preserve:]
    return old_turns, recent_turns


class _CompactionMode:
    """Result of determining whether compaction is incremental or full."""

    __slots__ = ("incremental", "prev_summary", "newly_old_turns", "old_messages", "old_turns")

    def __init__(
        self,
        incremental: bool,
        prev_summary: str | None,
        newly_old_turns: list[list[dict]],
        old_messages: list[dict],
        old_turns: list[list[dict]],
    ):
        self.incremental = incremental
        self.prev_summary = prev_summary
        self.newly_old_turns = newly_old_turns
        self.old_messages = old_messages
        self.old_turns = old_turns


def _determine_compaction_mode(
    archive: list[dict],
    old_turns: list[list[dict]],
    config,
    conv_id: str,
) -> _CompactionMode | None:
    """Determine whether to do incremental or full compaction.

    Returns a _CompactionMode describing the approach, or None if
    compaction should be skipped (no newly-old turns in incremental case).
    """
    old_messages = [msg for turn in old_turns for msg in turn]

    prev_summary, prev_last_ts = _extract_previous_summary(config, conv_id)
    newly_old_turns: list[list[dict]] = []

    if prev_summary and prev_last_ts:
        # Find how many archive messages existed at the time of the last
        # compaction by finding the boundary using the last compacted timestamp.
        # Everything in the archive up to that timestamp was covered.
        #
        # Parse before comparing (#1829): the archive mixes naive-local and
        # UTC-offset stamps, and a string compare stops at the wrong row —
        # which silently changes which turns count as "newly old".
        prev_boundary = parse_timestamp(prev_last_ts)
        prev_archive_len = 0
        for i, msg in enumerate(archive):
            ts = parse_timestamp(msg.get("timestamp"))
            if ts is not None and prev_boundary is not None and ts <= prev_boundary:
                prev_archive_len = i + 1
            else:
                break

        # At the previous compaction, the old turns covered archive[0:prev_old_count].
        # The recent turns covered archive[prev_old_count:prev_archive_len].
        # Now old_turns may extend further. Newly-old turns are those whose
        # messages start at or after prev_old_count in the archive.
        # prev_old_count = prev_archive_len - prev_recent_count, but we don't
        # know prev_recent_count directly. However, the summary message in the
        # sidecar replaced everything before the recent window. The recent
        # messages in the sidecar correspond to the last N messages
        # of the archive at that time. We can count: the compacted sidecar had
        # (total_compacted - 1) recent messages covering archive positions
        # [prev_archive_len - (total_compacted - 1) : prev_archive_len].
        # Metadata records (model/mode/compaction) do not count.
        compacted = read_compacted_history(config, conv_id)
        if compacted:
            non_summary = compacted[1:]
            compacted_turns = _split_into_turns(non_summary)
            prev_recent_count = sum(len(turn) for turn in compacted_turns)
        else:
            prev_recent_count = 0
        prev_old_msg_count = prev_archive_len - prev_recent_count

        # Walk old_turns to find those with messages past the previous boundary
        msg_idx = 0
        for turn in old_turns:
            turn_end = msg_idx + len(turn)
            if turn_end > prev_old_msg_count:
                newly_old_turns.append(turn)
            msg_idx = turn_end

        if not newly_old_turns:
            log.info("No newly-old turns since last compaction, skipping")
            return None

        return _CompactionMode(
            incremental=True,
            prev_summary=prev_summary,
            newly_old_turns=newly_old_turns,
            old_messages=old_messages,
            old_turns=old_turns,
        )

    # Full compaction — no previous summary available
    return _CompactionMode(
        incremental=False,
        prev_summary=None,
        newly_old_turns=[],
        old_messages=old_messages,
        old_turns=old_turns,
    )


async def _emit_compaction_end(
    ctx: "Context",
    config,
    conv_id: str,
    *,
    success: bool,
    before_messages: int,
    after_messages: int,
    elapsed_sec: float,
    estimated_tokens_before: int | None,
    estimated_tokens_after: int | None,
    history_tokens_before: int | None,
    history_tokens_after: int | None,
) -> None:
    """Emit ``compaction_end`` and append the archive compaction record.

    Shared by ``compact_history`` and the eager-adoption path
    (:mod:`decafclaw.compaction.eager`) so both produce identical wire and
    archive output. Both steps are fail-open: a subscriber error or an
    archive-write failure is logged, never raised into the compaction.
    """
    await ctx.publish(
        "compaction_end",
        success=success,
        before_messages=before_messages,
        after_messages=after_messages,
        elapsed_sec=elapsed_sec,
        estimated_tokens_before=estimated_tokens_before,
        estimated_tokens_after=estimated_tokens_after,
        history_tokens_before=history_tokens_before,
        history_tokens_after=history_tokens_after,
    )
    try:
        from ..archive import append_message
        from ..compaction_display import compaction_notice

        notice_text = compaction_notice(
            success,
            before=before_messages,
            after=after_messages,
            elapsed=elapsed_sec,
            est_tokens=estimated_tokens_before,
        )
        compaction_record = {
            "role": "compaction",
            "content": notice_text,
            "data": {
                "before_messages": before_messages,
                "after_messages": after_messages,
                "history_tokens_before": history_tokens_before,
                "history_tokens_after": history_tokens_after,
                "estimated_tokens_before": estimated_tokens_before,
                "estimated_tokens_after": estimated_tokens_after,
                "elapsed_sec": elapsed_sec,
                "success": success,
            },
        }
        append_message(config, conv_id, compaction_record)
    except Exception as exc:
        log.warning("Failed to record compaction to archive for %s: %s", conv_id, exc)


def _rebuild_history(
    history: list,
    summary: str,
    recent_messages: list[dict],
    config,
    conv_id: str,
    *,
    slice_prefix: str = "",
    security_prefix: str = "",
) -> None:
    """Clear history and replace with summary + recent messages.

    Also persists the compacted history to the sidecar file.

    ``slice_prefix`` is the rendered structured decision slice (#302),
    prepended to the prose summary inside the same single user-role
    summary message. Empty string when the slice is empty or
    ``decisions_enabled`` is false.

    ``security_prefix`` is a deterministic notice carrying tool-result
    security flags across summarization (#2210). It is prepended alongside
    the slice so a flagged result cannot be laundered away.
    """
    body = f"{slice_prefix}{security_prefix}{summary}" if (slice_prefix or security_prefix) else summary
    summary_msg = {
        "role": "user",
        "content": f"{SUMMARY_PREFIX}{body}",
    }

    rebuilt = [summary_msg, *recent_messages]

    # Persist the rebuilt list to the sidecar *before* swapping the live
    # history. If the write fails (raised, caught by compact_history's handler),
    # the original history is left intact, so the compaction_end success flag and
    # the context meter reflect "no change" rather than a shortened in-memory
    # view the disk never actually got (#1005).
    write_compacted_history(config, conv_id, rebuilt)
    history.clear()
    history.extend(rebuilt)

    log.info(f"Compaction complete: 1 summary + {len(recent_messages)} recent = {len(history)} total")


async def compact_history(ctx: "Context", history: list) -> bool:
    """Compact conversation history using the archive as source.

    If a previous compaction exists, performs incremental compaction:
    folds only newly-old turns into the existing summary. Otherwise
    falls back to full compaction from scratch.

    Returns True if compaction was performed, False if skipped.
    """
    config = ctx.config
    conv_id = ctx.key()

    # Load and validate archive
    archive = read_archive(config, conv_id)
    if not archive:
        log.debug("No archive found, skipping compaction")
        return False

    # Filter out archive-level metadata that does not belong to conversation turns
    archive = [m for m in archive if m.get("role") not in ("compaction", "model", "mode")]
    if not archive:
        log.debug("No valid turn messages found, skipping compaction")
        return False

    # Split into turns
    turns = _split_into_turns(archive)
    preserve = config.compaction.preserve_turns

    if len(turns) <= 1:
        log.warning(f"Compaction skipped: only {len(turns)} turn(s), need >1 to compact")
        return False

    if len(turns) <= preserve:
        log.info(
            f"Compaction requested with {len(turns)} turns (preserve_turns={preserve}); "
            f"flooring preserved turns to 1 to compact older turns"
        )
        preserve = 1

    # Partition turns into old and recent
    old_turns, recent_turns = _partition_turns(turns, config, preserve=preserve)
    recent_messages = [msg for turn in recent_turns for msg in turn]

    # Determine compaction mode (incremental vs full)
    mode = _determine_compaction_mode(archive, old_turns, config, conv_id)
    if mode is None:
        return False

    # Pre-compaction prune (#2440): compaction rewrites the transcript and
    # breaks the provider's prefix cache anyway, so this is the free moment
    # to shrink old giant tool results even when
    # ``cleanup.preserve_prompt_cache`` keeps interactive history untouched
    # between compactions.
    summarize_messages = _pre_compaction_clear(config, mode)

    log.info(
        f"Compacting {len(mode.old_messages)} messages ({len(mode.old_turns)} turns) "
        f"into summary, preserving {len(recent_messages)} messages "
        f"({len(recent_turns)} turns)"
        f"{f', incremental ({len(mode.newly_old_turns)} new turns)' if mode.incremental else ''}"
    )

    # Memory sweep (#2446): awaited to completion — bounded by
    # ``memory_sweep_timeout_sec`` — before summarization drops the raw
    # turns, so persistence either finishes or records explicit failure
    # telemetry. Firing it unawaited raced teardown and lost unjournaled
    # decisions. Fail-open: a sweep timeout/error is logged and compaction
    # proceeds.
    if config.compaction.memory_sweep_enabled:
        sweep_messages = list(mode.old_messages)  # snapshot
        await _await_memory_sweep(ctx, sweep_messages)

    budget = config.compaction_context_budget
    estimated = 0

    import time as _time

    before_messages = len(history)
    history_tokens_before = estimate_history_tokens(history)
    compact_start_time = _time.monotonic()
    # #1005 — the context meter reads this as the post-compaction prompt
    # size. Set only on a successful compaction; a failed compaction leaves
    # the meter at its (correct) pre-compaction value.
    estimated_tokens_after = None

    # Load the existing structured slice (#302). When non-empty,
    # threaded into the prompt so the LLM sees what's already
    # captured. After summarization, the LLM's emitted slice replaces
    # this in the merge step.
    old_slice = load_slice(config, conv_id) if config.compaction.decisions_enabled else None
    old_slice_block = format_slice(old_slice) if old_slice and not old_slice.is_empty() else ""

    try:
        # Sibling extensions flush pending state immediately before the
        # transcript is summarized (#1490).
        await _dispatch_pre_compaction(ctx, history)

        await ctx.publish("compaction_start")

        # Summarize
        if mode.incremental:
            combined_input = _build_compaction_user_input(mode, old_slice_block, cleared_messages=summarize_messages)
            estimated = estimate_tokens(combined_input)
            log.info(f"Incremental summarization: ~{estimated} est. tokens")
            summary = await _single_summarize(
                ctx, config, combined_input, _with_decisions_addendum(INCREMENTAL_COMPACTION_PROMPT, config)
            )
        else:
            prompt = _with_decisions_addendum(_load_compaction_prompt(config), config)
            flattened_input = _build_compaction_user_input(mode, old_slice_block, cleared_messages=summarize_messages)
            estimated = estimate_tokens(flattened_input)
            if estimated > budget:
                log.info(
                    f"Flattened text ({estimated} est. tokens) exceeds budget ({budget}), using chunked compaction"
                )
                # Chunked path flattens per-chunk inside _chunked_summarize
                # and does not wrap in <messages_to_compact> — a rare
                # fallback for oversized inputs. The <decision_slice>
                # guidance still lives in the system prompt via the
                # addendum.
                summary = await _chunked_summarize(ctx, config, mode.old_turns, prompt, budget)
            else:
                summary = await _single_summarize(ctx, config, flattened_input, prompt)

        if not summary:
            log.warning("Compaction LLM returned empty summary, skipping")
            return False

        # Parse + merge the structured slice (#302). Best-effort:
        # parse failures fall through silently with the existing
        # slice unchanged.
        slice_prefix = ""
        clean_summary = summary
        if config.compaction.decisions_enabled:
            parsed = parse_slice_from_response(summary)
            if parsed is not None:
                source_messages = (
                    [m for turn in mode.newly_old_turns for m in turn] if mode.incremental else mode.old_messages
                )
                file_ops = _extract_file_operations(source_messages)
                new_lists: dict[str, list[str]] = {
                    "decisions": parsed.get("decisions", []) if parsed else [],
                    "open_questions": parsed.get("open_questions", []) if parsed else [],
                    "artifacts": parsed.get("artifacts", []) if parsed else [],
                    "file_operations": file_ops,
                }
                merged = merge_slice(
                    old_slice or load_slice(config, conv_id),
                    new_lists,
                    max_per_category=config.compaction.decisions_max_per_category,
                )
                save_slice(config, conv_id, merged)
                slice_prefix = format_slice(merged)
                # Strip the JSON block from the prose so the rebuilt
                # summary message doesn't carry redundant JSON.
                clean_summary = strip_json_block(summary)
            else:
                log.debug("Compaction response had no parseable slice; prose-only fallback")

        # Rebuild history with summary + recent. Security flags found in the
        # turns about to be summarized are carried forward deterministically so
        # summarization cannot launder them away (#2210).
        from ..extensions.output_guard import retained_security_notice

        security_prefix = retained_security_notice(mode.old_messages)
        _rebuild_history(
            history,
            clean_summary,
            recent_messages,
            config,
            conv_id,
            slice_prefix=slice_prefix,
            security_prefix=security_prefix,
        )

        # #1005 — the meter shows the prompt size of the last LLM call, which
        # by definition exceeded the compaction threshold (>100%) and is not
        # corrected after compaction. Measure the *post-compaction* history
        # the same way the reload path does (websocket.py), without the
        # summarizer's 500-char truncation (#1823), and hand it to the turn's
        # message_complete (via ctx.tokens.last_compaction_estimate) and the
        # COMPACTION_DONE wire message (via the event below).
        estimated_tokens_after = estimate_history_tokens(history)
        ctx.tokens.last_compaction_estimate = estimated_tokens_after
        ctx.tokens.post_compaction_estimate = estimated_tokens_after
        if hasattr(ctx, "composer") and ctx.composer is not None:
            ctx.composer.reset_for_compaction()
        return True

    except Exception as e:
        log.error(f"Compaction LLM call failed: {e}")
        return False
    finally:
        elapsed = _time.monotonic() - compact_start_time
        succeeded = estimated_tokens_after is not None
        await _emit_compaction_end(
            ctx,
            config,
            conv_id,
            success=succeeded,
            before_messages=before_messages,
            after_messages=len(history),
            elapsed_sec=round(elapsed, 1),
            estimated_tokens_before=estimated,
            estimated_tokens_after=estimated_tokens_after,
            history_tokens_before=history_tokens_before,
            history_tokens_after=estimated_tokens_after,
        )
