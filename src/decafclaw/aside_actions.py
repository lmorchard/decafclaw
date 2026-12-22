"""Bounded 1-turn micro-commit evaluation and execution for aside answers (#2667).

An aside answer is a one-line micro-commit. When the user replies with an
*instruction* ("Yes, file a stub tagged #metaphor") rather than a raw note,
the answer must actually carry out the lightweight vault/journal action —
not just append the literal instruction to the daily journal.

This module is the bounded evaluator/executor behind
``POST /api/asides/{id}/answer``:

- **Evaluate** — exactly one LLM call (:func:`decafclaw.llm.call_llm`)
  receives the aside's ``topic``, ``prompt``, ``origin_conv_id`` and the
  user's ``answer`` and returns a strict JSON decision: ``vault_page``
  (create/update a knowledge page), ``journal`` (append a tagged journal
  entry), or ``none`` (plain factual note).
- **Execute** — the decided write runs through the standard vault tools
  (:func:`~decafclaw.skills.vault.tools.tool_vault_write` /
  :func:`~decafclaw.skills.vault.tools.tool_vault_journal_append`) inside an
  isolated child Context (``skip_archive=True``), so the write is indexed for
  semantic search and the primary conversation's history and ``archive.jsonl``
  are never touched.

Every failure path — no model configured, provider error, unparseable
decision, tool error — falls back to the plain journal append
(:func:`decafclaw.asides.record_aside_answer`), so the user's answer is never
lost and the aside still closes. Nothing here ever raises into the caller.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from . import asides, llm
from .context import Context, TaskMode
from .media import ToolResult, ToolStatus
from .model_resolution import effective_default_model
from .skills.vault._gate import GateOutcome, _check_user_write_allowed
from .skills.vault._paths import _safe_write_path
from .skills.vault.tools import tool_vault_journal_append, tool_vault_write

log = logging.getLogger(__name__)

#: Actions the evaluator may decide. ``none`` means "plain note": no vault
#: action, the answer is journaled the pre-#2667 way.
MICRO_COMMIT_ACTIONS = ("vault_page", "journal", "none")

_SYSTEM_PROMPT = """\
You evaluate a one-line answer to an agent "aside" — a brief out-of-band
question the agent raised after a turn settled.

You receive the aside's topic, the question (prompt) the agent asked, the
origin conversation id, and the user's answer. Decide what the answer means:

- "vault_page": the answer instructs creating or updating a knowledge-base
  page (e.g. "Yes, file a stub tagged #metaphor"). Return the page title,
  the markdown body, and optional frontmatter (summary, keywords, tags).
- "journal": the answer is worth recording as a tagged journal entry
  (e.g. "Log that the CRT motif stays, tagged #aesthetics"). Return the
  entry text and its tags.
- "none": the answer is a plain factual reply or needs no vault action
  (e.g. "No thanks", "The build is fixed").

Respond with ONLY a JSON object, no prose:
{"action": "vault_page"|"journal"|"none", "page": "...", "content": "...", \
"tags": ["..."], "frontmatter": {"summary": "...", "keywords": ["..."]}}

Rules:
- "page" and "content" are required for vault_page; "content" is required
  for journal.
- Pages are created inside the agent's own vault folder; keep them concise
  (a stub is fine) and never invent facts the answer does not support.
- Tags are bare words without the leading "#".
- When unsure between journal and none, choose "none".
"""


@dataclass
class MicroCommitDecision:
    """The evaluator's verdict for one aside answer.

    - ``vault_page``: ``page`` + ``content`` (+ optional ``frontmatter``).
    - ``journal``: ``content`` + optional ``tags``.
    - ``none``: plain note; the answer is journaled the legacy way.
    """

    action: str = "none"
    content: str = ""
    tags: list[str] = field(default_factory=list)
    page: str = ""
    frontmatter: dict[str, Any] = field(default_factory=dict)


@dataclass
class MicroCommitOutcome:
    """What actually happened while resolving one aside answer.

    ``ok`` is True when the decided action ran (or a plain note was journaled
    by design); False when an executed action failed and the answer fell back
    to the plain journal append (``action="note"``, ``detail`` explains).
    """

    ok: bool
    action: str  # "vault_page" | "journal" | "note"
    detail: str = ""


# -- Evaluation ------------------------------------------------------------------


def _content_text(content: Any) -> str:
    """Flatten a model response's ``content`` (str or block list) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def _parse_payload(text: str) -> dict[str, Any] | None:
    """Parse model output into a JSON object dict, or ``None`` when unusable."""
    stripped = _strip_fences(text)
    if not stripped:
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            payload = json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _decision_from_payload(payload: dict[str, Any]) -> MicroCommitDecision:
    """Validate an evaluator payload; anything incomplete degrades to ``none``."""
    action = str(payload.get("action") or "").strip().lower()
    if action not in MICRO_COMMIT_ACTIONS:
        return MicroCommitDecision(action="none")
    content = str(payload.get("content") or "").strip()
    page = str(payload.get("page") or "").strip()
    raw_tags = payload.get("tags")
    tags = [str(t).lstrip("#").strip() for t in raw_tags if str(t).strip()] if isinstance(raw_tags, list) else []
    raw_fm = payload.get("frontmatter")
    frontmatter = dict(raw_fm) if isinstance(raw_fm, dict) else {}
    if action == "vault_page" and (not page or not content):
        return MicroCommitDecision(action="none")
    if action == "journal" and not content:
        return MicroCommitDecision(action="none")
    return MicroCommitDecision(action=action, content=content, tags=tags, page=page, frontmatter=frontmatter)


def _user_prompt(aside: dict[str, Any], answer: str) -> str:
    topic = str(aside.get("topic") or "").strip() or "(untitled)"
    prompt = str(aside.get("prompt") or "").strip() or "(none)"
    origin = str(aside.get("origin_conv_id") or "").strip() or "(unknown)"
    return (
        f"Aside topic: {topic}\nAside question: {prompt}\nOrigin conversation: {origin}\nUser answer: {answer.strip()}"
    )


async def evaluate_answer(
    config: Any, aside: dict[str, Any], answer: str, *, model: str | None = None
) -> MicroCommitDecision:
    """Run the bounded 1-turn evaluation of one aside answer.

    Exactly one :func:`decafclaw.llm.call_llm` call, or zero when no model is
    configured. Every failure path returns ``MicroCommitDecision(action="none")``
    (plain note) — evaluation never raises and never loses the answer.
    """
    model_name = model or effective_default_model(config) or ""
    if not model_name:
        log.debug("Aside micro-commit: no model configured; recording plain note")
        return MicroCommitDecision(action="none")
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": _user_prompt(aside, answer)},
    ]
    try:
        response = await llm.call_llm(config, messages, model_name=model_name)
    except Exception as e:  # noqa: BLE001 - evaluation is best-effort by contract
        log.warning("Aside micro-commit evaluation failed: %s", e)
        return MicroCommitDecision(action="none")
    if not isinstance(response, dict):
        return MicroCommitDecision(action="none")
    payload = _parse_payload(_content_text(response.get("content")))
    if payload is None:
        log.warning("Aside micro-commit evaluator output unusable; recording plain note")
        return MicroCommitDecision(action="none")
    return _decision_from_payload(payload)


# -- Execution -------------------------------------------------------------------


def _child_context(config: Any, event_bus: Any, conv_id: str) -> Context:
    """Isolated child context for the micro-commit write.

    ``skip_archive=True`` keeps the primary conversation's history and
    ``archive.jsonl`` untouched; reflection and vault retrieval are off
    because this is a bounded write, not a conversational turn.
    """
    return Context.for_task(
        config,
        event_bus,
        user_id="aside-micro-commit",
        conv_id=conv_id,
        task_mode=TaskMode.UNATTENDED,
        skip_reflection=True,
        skip_vault_retrieval=True,
        skip_archive=True,
    )


def _gate_safe_page(ctx: Context, page: str) -> str:
    """Relocate a page under the agent's vault folder when the raw name would
    require interactive confirmation.

    The micro-commit context has no UI, so a write outside the agent folder
    (and outside ``vault.user_writable_paths``/grants) would stall on a
    confirmation nobody can answer. Namespaces the page under the configured
    agent folder instead, where the vault write gate allows it.
    """
    path = _safe_write_path(ctx.config, page)
    if path is None:
        return page  # let vault_write produce its own invalid-name error
    if _check_user_write_allowed(ctx, path) is GateOutcome.ALLOW:
        return page
    folder = str(ctx.config.vault.agent_folder or "").strip("/")
    if not folder:
        return page
    return f"{folder}/{page}"


def _as_tool_result(result: Any) -> ToolResult:
    if isinstance(result, ToolResult):
        return result
    return ToolResult(text="" if result is None else str(result))


async def execute_micro_commit(
    config: Any,
    decision: MicroCommitDecision,
    *,
    event_bus: Any = None,
    conv_id: str = "",
) -> MicroCommitOutcome:
    """Execute a decided micro-commit through the standard vault tools.

    Never raises: a tool error, refusal, or unexpected exception becomes
    ``MicroCommitOutcome(ok=False, action="note", ...)`` so the caller can
    fall back to the plain journal append.
    """
    try:
        ctx = _child_context(config, event_bus, conv_id)
        if decision.action == "vault_page":
            result = await tool_vault_write(
                ctx,
                page=_gate_safe_page(ctx, decision.page),
                content=decision.content,
                frontmatter=decision.frontmatter or None,
            )
        elif decision.action == "journal":
            result = await tool_vault_journal_append(
                ctx,
                tags=list(decision.tags) or ["aside", "answered"],
                content=decision.content,
            )
        else:
            return MicroCommitOutcome(ok=False, action="note", detail=f"unknown action {decision.action!r}")
    except Exception as e:  # noqa: BLE001 - execution failure must fall back, not raise
        log.warning("Aside micro-commit %s execution raised: %s", decision.action, e)
        return MicroCommitOutcome(ok=False, action="note", detail=str(e))
    result = _as_tool_result(result)
    if result.status is ToolStatus.SUCCESS:
        return MicroCommitOutcome(ok=True, action=decision.action, detail=result.text)
    return MicroCommitOutcome(ok=False, action="note", detail=result.text)


async def run_micro_commit(
    config: Any, aside: dict[str, Any], answer: str, *, event_bus: Any = None
) -> MicroCommitOutcome:
    """Evaluate then execute one aside answer; always journals the answer.

    This is the whole #2667 contract in one call: an action-oriented answer
    creates/updates the vault page or tagged journal entry (indexed, via the
    standard vault helpers); a plain note — or any failure — journals cleanly
    through :func:`decafclaw.asides.record_aside_answer`, so the user's answer
    is never lost and the aside can close.
    """
    decision = await evaluate_answer(config, aside, answer)
    failure_detail = ""
    if decision.action in ("vault_page", "journal"):
        outcome = await execute_micro_commit(
            config,
            decision,
            event_bus=event_bus,
            conv_id=f"aside-answer:{aside.get('id', '')}",
        )
        if outcome.ok:
            return outcome
        failure_detail = outcome.detail
        log.warning(
            "Aside %s micro-commit (%s) failed: %s — falling back to plain journal",
            aside.get("id"),
            decision.action,
            failure_detail,
        )
    asides.record_aside_answer(config, aside, answer)
    return MicroCommitOutcome(ok=not failure_detail, action="note", detail=failure_detail)
