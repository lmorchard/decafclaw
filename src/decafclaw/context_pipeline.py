"""Composer lifecycle pipeline: system prompt, PRE_COMPOSE dispatch, mounting (#1491).

Owns how collector hooks become HEAD/DELTA/TAIL/EPILOGUE messages and source
entries. The orchestrator in ``context_composer.py`` calls these helpers;
extensions only see the lifecycle contract.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from typing import TYPE_CHECKING, Any

from .archive import LLM_ROLES, latest_background_event_indices
from .attachments import resolve_attachments, resolve_tool_media
from .context_messages import _expand_background_event, _reorder_tool_results
from .context_types import ROLE_REMAP, SourceEntry
from .events import TurnLifecycle
from .extensions import ContextContribution, ContextSlot
from .image_budget import apply_image_budget
from .util import estimate_tokens

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Roles used as working-memory sub-block tags; anything else is normalized.
_WORKING_MEMORY_TAG = re.compile(r"[^A-Za-z0-9_.-]+")

# ``source`` values marking a row as runtime-injected by session messaging
# rather than authored by the user. Both delivery modes name them so the
# transcript can attribute them, and both must be stripped before a provider
# request: ``session_note`` is a passive note (#2213), ``session_wake`` the
# assistant row closing a delivered peer wake turn (#2286).
RUNTIME_PROVENANCE_SOURCES = frozenset({"session_note", "session_wake"})


def compose_system_prompt(config, ctx: "Context | None" = None) -> tuple[str, SourceEntry]:
    """Build the system prompt message content and track it as a source.

    Uses the pre-assembled config.system_prompt (set at startup, includes
    always-loaded skill bodies). Per-conversation activated skill bodies
    are delivered as tool results, not injected into the system prompt.

    When ``ctx`` carries an active agent profile (#2299), the specialist base
    prompt replaces the global one: the profile body plus its pinned skill
    bodies, with ``AGENT.md``/``USER.md``/``CUSTOM.md``, the skill catalog,
    and always-loaded bundled skills omitted.
    """
    profile = getattr(ctx, "agent_profile", None) if ctx is not None else None
    if profile is not None:
        from .agents import render_specialist_system_prompt

        text = render_specialist_system_prompt(config, profile)
        tokens = estimate_tokens(text)
        entry = SourceEntry(
            source="agent_profile",
            tokens_estimated=tokens,
            items_included=1,
            details={"name": profile.name, "trust_tier": profile.trust_tier},
            slot=ContextSlot.HEAD.value,
        )
        return text, entry

    text = config.system_prompt
    tokens = estimate_tokens(text)
    entry = SourceEntry(
        source="system_prompt",
        tokens_estimated=tokens,
        items_included=1,
        slot=ContextSlot.HEAD.value,
    )
    return text, entry


def hook_consumes_dynamic_budget(hook: Any) -> bool:
    """Whether a ``PRE_COMPOSE`` hook trims to ``dynamic_token_budget``.

    Extensions opt in with ``BaseExtension.consumes_dynamic_budget``. The
    composer runs those hooks after the fixed-cost phase publishes the budget
    (#1365); every other hook is fixed-cost and runs first.
    """
    owner = getattr(hook, "__self__", None)
    declared = getattr(owner, "consumes_dynamic_budget", None)
    if declared is None:
        declared = getattr(hook, "consumes_dynamic_budget", False)
    return bool(declared)


def compute_fixed_tokens(sources: list[SourceEntry], history_tokens: int) -> int:
    """Token total reserved before the dynamic pool (#1365).

    Call this after the fixed-cost ``PRE_COMPOSE`` wave. ``sources`` must hold
    only fixed-cost entries at that point: the system prompt, tool
    definitions, the current user message, and the fixed-slot contributions
    already mounted (mentions, vault references, guide, hints, notes,
    journal). Archived history arrives separately because it has no source
    entry yet. Dynamic-pool contributions are excluded by construction: they
    are not dispatched until this total is published as the budget.
    """
    return history_tokens + sum(entry.tokens_estimated for entry in sources)


async def compose_pre_compose_hooks(
    ctx: "Context",
    config: Any,
    user_message: str,
    history: list,
    *,
    budget_consumers: bool | None = None,
) -> tuple[
    list[dict],
    list[dict],
    list[dict],
    list[dict],
    list[dict],
    list[SourceEntry],
    list[str],
    dict[str, list[dict]],
]:
    """Run PRE_COMPOSE lifecycle collector hooks concurrently.

    Hooks may return structured ``ContextContribution`` objects (or lists
    of them) for the HEAD, DELTA, TAIL, EPILOGUE, and WORKING_MEMORY slots,
    or legacy ``str`` / ``list[str]`` fact text. Legacy text is coerced to
    one ephemeral ``<recalled_facts>`` working-memory block under the
    configured timeout and token ceiling, exactly as before (#1454, #1486).
    Structured contributions carry their own messages and are not subject to
    that legacy ceiling.

    Returns ``(head, delta, tail, epilogue, working_memory, sources,
    recalled_facts, provenance)``. ``recalled_facts`` is the atomic fact list
    mounted in the legacy block, after the token-ceiling trim, so the web UI
    shows exactly what the model received (#1514). ``provenance`` merges the
    structured contributions' capsule items plus the trimmed legacy facts
    (#1563). ``working_memory`` messages are transient this-turn discovery:
    the caller bundles them and never archives them (#1574).
    Fails open: a raising or slow hook is logged and the turn still composes.

    ``budget_consumers`` selects the dispatch wave (#1365): ``False`` runs
    only fixed-cost hooks, ``True`` only hooks whose extension declares
    ``consumes_dynamic_budget``, and ``None`` runs every hook (one-shot
    callers). The composer uses two waves so fixed-slot contributions are
    charged in ``fixed_tokens`` before the dynamic budget is published.
    """
    hooks = ctx.get_interceptors(TurnLifecycle.PRE_COMPOSE)
    if budget_consumers is not None:
        hooks = [hook for hook in hooks if hook_consumes_dynamic_budget(hook) is budget_consumers]
    if not hooks:
        return [], [], [], [], [], [], [], {}

    lifecycle_cfg = getattr(config, "lifecycle", None)
    default_timeout = getattr(lifecycle_cfg, "pre_compose_timeout", 0.3)
    token_ceiling = getattr(lifecycle_cfg, "pre_compose_token_ceiling", 300)

    def _hook_timeout(hook) -> float:
        """Per-hook bound; extensions may declare a larger one (#1489)."""
        owner = getattr(hook, "__self__", None)
        declared = getattr(owner, "pre_compose_timeout", None)
        if declared is None:
            declared = getattr(hook, "pre_compose_timeout", None)
        if isinstance(declared, (int, float)) and declared > 0:
            return float(declared)
        return float(default_timeout)

    async def _call_hook(hook):
        sig = inspect.signature(hook)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        if has_varargs or len(params) >= 3:
            res = hook(ctx, user_message, history)
        elif len(params) == 2:
            res = hook(ctx, user_message)
        elif len(params) == 1:
            p_name = params[0].name
            if p_name in ("user_message", "message", "msg"):
                res = hook(user_message)
            else:
                res = hook(ctx)
        else:
            res = hook()
        if inspect.iscoroutine(res):
            res = await res
        return res

    async def _safe_call_hook(hook):
        try:
            return await asyncio.wait_for(_call_hook(hook), timeout=_hook_timeout(hook))
        except asyncio.TimeoutError:
            log.warning("PRE_COMPOSE hook %s timed out after %.3fs", hook, _hook_timeout(hook))
            return None
        except Exception as e:
            log.warning("PRE_COMPOSE hook %s failed: %s", hook, e)
            return None

    tasks = [asyncio.ensure_future(_safe_call_hook(h)) for h in hooks]
    outer_timeout = max(_hook_timeout(h) for h in hooks) + 0.05
    try:
        done, pending = await asyncio.wait(tasks, timeout=outer_timeout)
    except Exception as e:
        log.warning("PRE_COMPOSE gathering failed: %s", e)
        return [], [], [], [], [], [], [], {}
    if pending:
        # Keep what finished inside the bound and drop only the slow hooks.
        # Discarding completed contributions would silently lose context
        # that a hook already advanced cursors for (scratchpad notes,
        # #1487) whenever a sibling hook is slow.
        log.warning("PRE_COMPOSE hook exceeded its bound and ignored cancellation")
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    results: list[tuple[Any, Any]] = []
    for hook, task in zip(hooks, tasks, strict=True):
        if task not in done:
            continue
        if task.cancelled():
            # A hook that received cancellation (user cancel, shutdown)
            # must not have that swallowed by the fail-open collector.
            raise asyncio.CancelledError()
        try:
            results.append((hook, task.result()))
        except Exception as e:
            log.warning("PRE_COMPOSE hook failed: %s", e)

    head: list[dict] = []
    delta: list[dict] = []
    tail: list[dict] = []
    epilogue: list[dict] = []
    working_memory: list[dict] = []
    sources: list[SourceEntry] = []
    fact_texts: list[str] = []
    fact_owners: list[str] = []
    recalled_facts: list[str] = []
    provenance: dict[str, list[dict]] = {}

    for hook, r in results:
        extension = hook_extension_name(hook)
        if r is None:
            continue
        if isinstance(r, ContextContribution):
            mount_context_contribution(r, head, delta, tail, epilogue, working_memory, sources, extension=extension)
            merge_provenance(r.provenance, provenance)
        elif isinstance(r, str):
            if r.strip():
                fact_texts.append(r.strip())
                fact_owners.append(extension)
        elif isinstance(r, (list, tuple)):
            for item in r:
                if isinstance(item, ContextContribution):
                    mount_context_contribution(
                        item, head, delta, tail, epilogue, working_memory, sources, extension=extension
                    )
                    merge_provenance(item.provenance, provenance)
                elif isinstance(item, str):
                    if item.strip():
                        fact_texts.append(item.strip())
                        fact_owners.append(extension)
                else:
                    log.warning(
                        "PRE_COMPOSE hook returned unsupported item %s; ignoring",
                        type(item).__name__,
                    )
        else:
            log.warning(
                "PRE_COMPOSE hook returned unsupported result %s; ignoring",
                type(r).__name__,
            )

    if fact_texts:
        block, recalled_facts = legacy_recalled_facts_message(fact_texts, token_ceiling)
        working_memory.append(block)
        sources.append(
            SourceEntry(
                source="recalled_facts",
                tokens_estimated=estimate_tokens(block["content"]),
                items_included=len(fact_texts),
                slot=ContextSlot.WORKING_MEMORY.value,
                extension=", ".join(sorted(set(fact_owners) - {""})),
            )
        )
        if recalled_facts:
            provenance.setdefault("facts", []).extend({"fact": fact} for fact in recalled_facts)

    return head, delta, tail, epilogue, working_memory, sources, recalled_facts, provenance


def hook_extension_name(hook: Any) -> str:
    """Return the extension name owning a bound ``PRE_COMPOSE`` hook.

    Extensions are bound methods on ``BaseExtension`` instances, whose
    ``name`` attributes the Context Inspector as the contribution's origin
    (#1509). Plain function hooks have no owner and report an empty string.
    """
    owner = getattr(hook, "__self__", None)
    name = getattr(owner, "name", "")
    return name if isinstance(name, str) else ""


def merge_provenance(contribution: dict[str, list[dict]] | None, into: dict[str, list[dict]]) -> None:
    """Merge one contribution's provenance items into the turn's payload.

    Fail open per entry: a non-dict provenance, a non-string key, or a value
    that is not a list of dicts is logged and skipped so one malformed
    extension cannot break the turn or the capsule row (#1563).
    """
    if contribution is None:
        return
    if not isinstance(contribution, dict):
        log.warning("PRE_COMPOSE contribution provenance is %s; ignoring", type(contribution).__name__)
        return
    for key, items in contribution.items():
        if not isinstance(key, str) or not key:
            log.warning("PRE_COMPOSE contribution provenance has invalid key %r; ignoring", key)
            continue
        if not isinstance(items, (list, tuple)):
            log.warning("PRE_COMPOSE contribution provenance %r is not a list; ignoring", key)
            continue
        clean = [item for item in items if isinstance(item, dict)]
        if len(clean) != len(items):
            log.warning("PRE_COMPOSE contribution provenance %r has non-dict items; dropping them", key)
        if clean:
            into.setdefault(key, []).extend(clean)


def mount_context_contribution(
    contribution: ContextContribution,
    head: list[dict],
    delta: list[dict],
    tail: list[dict],
    epilogue: list[dict],
    working_memory: list[dict],
    sources: list[SourceEntry],
    *,
    extension: str = "",
) -> None:
    """Validate and mount one structured contribution; fail open.

    ``extension`` names the hook's owner so the contribution's ``SourceEntry``
    can attribute its origin to the Context Inspector (#1509). The mounted
    slot is authoritative: attribution follows where the messages actually
    went even if the entry carried a stale slot.
    """
    if not isinstance(contribution.slot, ContextSlot):
        log.warning("PRE_COMPOSE contribution has unknown slot %r; ignoring", contribution.slot)
        return
    messages = contribution.messages
    if not isinstance(messages, (list, tuple)) or any(not isinstance(m, dict) for m in messages):
        log.warning(
            "PRE_COMPOSE contribution for slot %s has malformed messages; ignoring",
            contribution.slot.value,
        )
        return

    target = {
        ContextSlot.HEAD: head,
        ContextSlot.DELTA: delta,
        ContextSlot.TAIL: tail,
        ContextSlot.EPILOGUE: epilogue,
        ContextSlot.WORKING_MEMORY: working_memory,
    }[contribution.slot]
    target.extend(messages)

    if contribution.source_entry is None:
        return
    if isinstance(contribution.source_entry, SourceEntry):
        entry = contribution.source_entry
        entry.slot = contribution.slot.value
        if not entry.extension:
            entry.extension = extension
        sources.append(entry)
    else:
        log.warning(
            "PRE_COMPOSE contribution for slot %s has malformed source_entry; ignoring",
            contribution.slot.value,
        )


def legacy_recalled_facts_message(fact_texts: list[str], token_ceiling: int) -> tuple[dict, list[str]]:
    """Coerce legacy ``str``/``list[str]`` hook results into one fact block.

    Returns the unwrapped block message and the atomic fact lines it actually
    carries. ``working_memory_envelope`` adds the ``<recalled_facts>`` tag
    when it bundles the block into the turn's working memory (#1574). When
    the ceiling trims the block, the returned list drops the lines the model
    never received, so the web UI's recalled-facts disclosure matches the
    prompt (#1514).
    """
    combined_text = "\n".join(fact_texts)
    # A hook may have pre-wrapped its own text. Unwrap it so the working
    # memory envelope's own <recalled_facts> tag is not nested twice.
    body = combined_text.replace("<recalled_facts>", "").replace("</recalled_facts>", "").strip()

    facts = _recalled_fact_lines(body)
    envelope_text = f"<recalled_facts>\n{body}\n</recalled_facts>"
    if estimate_tokens(envelope_text) > token_ceiling:
        lines = body.splitlines()
        trimmed_lines = []
        current_tokens = estimate_tokens("<recalled_facts>\n\n</recalled_facts>")
        for line in lines:
            line_tokens = estimate_tokens(line + "\n")
            if current_tokens + line_tokens > token_ceiling:
                break
            trimmed_lines.append(line)
            current_tokens += line_tokens
        trimmed_body = "\n".join(trimmed_lines)
        if not trimmed_body:
            trimmed_body = body[: token_ceiling * 4]
        body = trimmed_body
        facts = _recalled_fact_lines(body)

    return {"role": "recalled_facts", "content": body}, facts


def working_memory_envelope(messages: list[dict]) -> dict | None:
    """Bundle transient discovery messages into one ``<working_memory>`` block.

    Each message's content is wrapped in a tag named after its role, so the
    model can attribute retrieval, notes, journal, and recalled facts. Returns
    ``None`` when no message has content. The caller mounts the block after
    the user message and never archives it (#1574).
    """
    blocks = []
    for message in messages:
        content = str(message.get("content") or "")
        if not content.strip():
            continue
        tag = _WORKING_MEMORY_TAG.sub("_", str(message.get("role") or "context")).strip("_") or "context"
        if not (tag[0].isalpha() or tag[0] == "_"):
            tag = f"_{tag}"
        blocks.append(f"<{tag}>\n{content}\n</{tag}>")
    if not blocks:
        return None
    body = "\n".join(blocks)
    return {"role": "working_memory", "content": f"<working_memory>\n{body}\n</working_memory>"}


def _recalled_fact_lines(text: str) -> list[str]:
    """Split hook fact text into the atomic lines the UI lists."""
    body = text.replace("<recalled_facts>", "").replace("</recalled_facts>", "")
    return [line.strip() for line in body.splitlines() if line.strip()]


def account_history_tokens(history: list) -> tuple[int, int]:
    """Count LLM-visible archived history tokens and messages.

    Counts roles sent directly (``LLM_ROLES``), after remap (``ROLE_REMAP``), or
    after expansion (``background_event`` -> synthetic tool-call pair). Other
    archive-only roles are skipped. A job's pre-dispatch intent record
    (#2212) is superseded by its terminal record, so only the latest record
    per job_id counts — otherwise a normally completed job would be
    accounted twice.
    """
    countable_roles = LLM_ROLES | ROLE_REMAP.keys()
    latest_bg = latest_background_event_indices(history)
    history_tokens = 0
    history_msg_count = 0
    for i, message in enumerate(history):
        role = message.get("role")
        if role == "background_event":
            if message.get("job_id") and i not in latest_bg:
                continue  # superseded by a later record for the same job (#2212)
            expanded = _expand_background_event(message)
            history_tokens += sum(estimate_tokens(str(m.get("content", ""))) for m in expanded)
            history_msg_count += len(expanded)
        elif role in countable_roles:
            history_tokens += estimate_tokens(str(message.get("content", "")))
            history_msg_count += 1
    return history_tokens, history_msg_count


def _strip_archive_metadata(message: dict) -> dict:
    """Drop archive-only metadata before a provider request (#1574, #1852, #2213).

    ``working_memory`` references ride on archived user rows for restart
    dedupe. ``suppress_user_message`` records a silent wake for replay.
    ``last_call`` records the turn's LLM performance for the web footer
    (#2253). ``citations`` carries grounded-answer sources for the transcript
    (#2255). ``session_note`` / ``session_wake`` provenance (``source``/
    ``source_conv_id``/``source_title``/``cross_session``) marks a
    runtime-injected peer message for the transcript and the turn counter;
    none of it belongs to a provider message, and stricter endpoints reject
    unknown keys.
    """
    archive_keys = {
        "working_memory",
        "suppress_user_message",
        "last_call",
        "citations",
        "source_conv_id",
        "source_title",
        "cross_session",
    }
    if message.get("source") in RUNTIME_PROVENANCE_SOURCES:
        archive_keys.add("source")
    if not archive_keys.intersection(message):
        return message
    return {k: v for k, v in message.items() if k not in archive_keys}


def assemble_provider_history(combined: list, config: Any, ctx: "Context", active_tools: list[dict]):
    """Filter, remap, reorder, resolve media, and apply the image budget.

    Two resolution passes build the outbound view without touching archived
    rows: ``resolve_attachments`` inlines user uploads, and
    ``resolve_tool_media`` turns tool-result image descriptors (saved by
    ``process_tool_media``) back into image parts so vision models see tool
    output (#2694). ``apply_image_budget`` then clamps the whole request,
    including the rolling retention of the newest tool screenshots.
    """
    llm_history = []
    # A job's pre-dispatch intent record (#2212) is superseded by the terminal
    # record _finalize_job appends on exit; expanding both would put two
    # status cards for the same job into every subsequent turn. Keep only the
    # latest record per job_id (terminal on normal completion, the unresolved
    # intent when the daemon died mid-job).
    latest_bg = latest_background_event_indices(combined)
    for i, message in enumerate(combined):
        role = message.get("role")
        if role == "background_event":
            if message.get("job_id") and i not in latest_bg:
                continue  # superseded by a later record for the same job (#2212)
            llm_history.extend(_expand_background_event(message))
        elif role in LLM_ROLES:
            llm_history.append(_strip_archive_metadata(message))
        elif role in ROLE_REMAP:
            llm_history.append({**_strip_archive_metadata(message), "role": ROLE_REMAP[role]})
    llm_history = _reorder_tool_results(llm_history)
    llm_history_originals = llm_history
    llm_history = [resolve_attachments(config, m) for m in llm_history]
    llm_history = [resolve_tool_media(config, m) for m in llm_history]
    llm_history, image_report = apply_image_budget(
        config,
        ctx.active_model,
        llm_history,
        originals=llm_history_originals,
        tools=active_tools,
    )
    return llm_history, image_report


async def assemble_provider_history_async(combined: list, config: Any, ctx: "Context", active_tools: list[dict]):
    """``assemble_provider_history`` in a worker thread, for async callers.

    Resolving an over-cap image attachment downscales it with Pillow (#1011)
    — hundreds of milliseconds of file work — so the synchronous assembly
    must never run on the event loop.
    """
    return await asyncio.to_thread(assemble_provider_history, combined, config, ctx, active_tools)
