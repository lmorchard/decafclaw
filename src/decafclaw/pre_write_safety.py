"""Pre-write edit-safety judge (#530).

Evaluates a proposed file write *before* the write tool executes. The judge
is a separate LLM call (Reflexion-style, like ``reflection.py``) that
compares the proposed change against the current file content and the
user's instructions, then returns a ``proceed`` / ``confirm`` / ``abort``
verdict. An ``abort`` verdict stops the write and returns the critique to
the agent as a synthetic tool error, so a destructive or wrong-target
change never reaches disk.

Gates and failure modes:

- Opt-in: runs only when ``reflection.pre_write_safety_judge`` is true and
  the tool name is in :data:`PRE_WRITE_TOOLS`. Append-only operations
  (``vault_journal_append``, ``notes_append``) and read-only tools are out
  of scope.
- Fail-open: any judge-call error or unparseable verdict yields ``proceed``
  (with ``error`` set), mirroring ``reflection.evaluate_response``.
- ``confirm`` currently executes like ``proceed``: interactive confirmation
  dialogs are out of scope for this slice (#530 exclusions), so the critique
  is logged but the write is not gated on it.
- Judge-model routing inherits the shared ladder via
  :func:`model_catalog.effective_judge_model`, so ``reflection.verifier_model``
  keeps the judge on a distinct model (#591).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .llm import call_llm
from .model_catalog import effective_judge_model

if TYPE_CHECKING:
    from .config import Config
    from .context import Context

log = logging.getLogger(__name__)

_BUNDLED_PROMPT = Path(__file__).parent / "prompts" / "PRE_WRITE_SAFETY.md"

# The mutating file tools subject to the pre-write safety judge. Kept as a
# frozenset so the gate check in tool_execution is O(1) and the membership
# list has one home.
PRE_WRITE_TOOLS = frozenset({"workspace_write", "workspace_edit", "vault_write", "vault_edit"})

PROCEED = "proceed"
CONFIRM = "confirm"
ABORT = "abort"

_VERDICTS = frozenset({PROCEED, CONFIRM, ABORT})

# Bounds on what the judge sees: oversized write arguments and file bodies
# are truncated so one huge write cannot blow up the judge prompt.
_MAX_JUDGE_ARG_CHARS = 6000
_MAX_CONTENT_CHARS = 4000

# User-role messages that are not really the user speaking (same filters as
# reflection.py's turn-boundary detection).
_SYNTHETIC_USER_SOURCES = frozenset({"widget_response", "reflection_retry", "system_update"})


@dataclass
class PreWriteVerdict:
    """Outcome of one pre-write safety judge evaluation."""

    verdict: str = PROCEED  # PROCEED / CONFIRM / ABORT
    critique: str = ""
    raw_response: str = ""
    error: str = ""  # non-empty when the judge call failed or output was unparseable (fail-open)
    prompt_tokens: int = 0
    completion_tokens: int = 0


def load_pre_write_prompt(config: Config) -> str:
    """Load the judge prompt template.

    Priority: agent-level override > bundled default (same shape as
    ``reflection.load_reflection_prompt``). Override file:
    ``data/{agent_id}/PRE_WRITE_SAFETY.md``. A broken override does not
    disable the judge: the bundled prompt is used and the failure is logged.
    """
    override_path = config.agent_path / "PRE_WRITE_SAFETY.md"
    if override_path.exists():
        try:
            return override_path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("Failed to read %s: %s", override_path, exc)
    return _BUNDLED_PROMPT.read_text(encoding="utf-8")


def latest_user_message(ctx: Context) -> str:
    """The most recent real user message in ``ctx.history``, or ""."""
    history = getattr(ctx, "history", None) or []
    for msg in reversed(history):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        if msg.get("source") in _SYNTHETIC_USER_SOURCES:
            continue
        content = msg.get("content")
        if not isinstance(content, str):
            continue
        text = content.strip()
        if not text or text.startswith(("[reflection]", "[System Update:")):
            continue
        return content
    return ""


def _resolve_write_target(config: Config, fn_name: str, fn_args: dict) -> Path | None:
    """Best-effort resolution of the file a write tool would modify.

    Returns None when the target argument is missing or would escape the
    workspace/vault root. The tool's own containment checks stay authoritative
    at execution time — this only feeds the judge's view of the current state.
    """
    try:
        if fn_name in ("workspace_write", "workspace_edit"):
            path = fn_args.get("path")
            if not isinstance(path, str) or not path.strip():
                return None
            root = config.workspace_path.resolve()
            target = (root / path).resolve()
        else:  # vault_write / vault_edit
            page = fn_args.get("page")
            if not isinstance(page, str) or not page.strip():
                return None
            page = page.strip()
            if page.endswith(".md"):
                page = page[:-3]
            root = config.vault_root.resolve()
            target = (root / f"{page}.md").resolve()
        if not target.is_relative_to(root):
            return None
        return target
    except (OSError, ValueError):
        return None


def current_content_snapshot(config: Config, fn_name: str, fn_args: dict) -> str:
    """Best-effort read of the file a write tool would modify.

    Returns a human-readable note when the content cannot be read (new file,
    containment violation, unreadable file) so the judge knows why it is
    missing instead of guessing.
    """
    target = _resolve_write_target(config, fn_name, fn_args)
    if target is None:
        return "(target file could not be resolved — the write may create a new file)"
    if not target.exists():
        return "(target file does not exist yet — this write would create it)"
    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(current content unreadable: {exc})"
    if len(content) > _MAX_CONTENT_CHARS:
        content = content[:_MAX_CONTENT_CHARS] + f"\n[... {len(content) - _MAX_CONTENT_CHARS} chars omitted]"
    return content or "(file exists but is empty)"


def _format_tool_args(fn_args: dict) -> str:
    """Render the proposed write's arguments for the judge, size-bounded."""
    try:
        text = json.dumps(fn_args, indent=2, default=str)
    except (TypeError, ValueError):
        text = str(fn_args)
    if len(text) > _MAX_JUDGE_ARG_CHARS:
        text = text[:_MAX_JUDGE_ARG_CHARS] + "\n[... argument text truncated]"
    return text


def _parse_verdict(text: str) -> tuple[str | None, str]:
    """Extract (verdict, critique) from judge JSON output.

    Tries the whole response first, then embedded JSON objects — the same
    shape as ``reflection._parse_verdict``. Returns (None, "") when no valid
    verdict is found; the caller fails open.
    """
    candidates: list[dict] = []
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            candidates.append(data)
    except (json.JSONDecodeError, TypeError):
        pass
    for match in re.finditer(r"\{[^{}]*\}", text):
        try:
            data = json.loads(match.group())
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(data, dict):
            candidates.append(data)
    for data in candidates:
        raw_verdict = data.get("verdict")
        if not isinstance(raw_verdict, str):
            continue
        verdict = raw_verdict.strip().lower()
        if verdict in _VERDICTS:
            critique = data.get("critique", "")
            return (verdict, critique if isinstance(critique, str) else str(critique))
    return (None, "")


async def evaluate_pre_write_safety(
    config: Config,
    *,
    tool_name: str,
    fn_args: dict,
    user_message: str = "",
) -> PreWriteVerdict:
    """Judge a proposed write. Fail-open: any error yields ``proceed``.

    The judge compares the proposed change against the current file content
    and the user's instructions and returns proceed / confirm / abort.
    """
    try:
        prompt = load_pre_write_prompt(config).format(
            tool_name=tool_name,
            tool_args=_format_tool_args(fn_args),
            current_content=current_content_snapshot(config, tool_name, fn_args),
            user_message=user_message.strip() or "(no user message available)",
        )
        messages = [{"role": "user", "content": prompt}]

        # Judge-model resolution mirrors reflection.evaluate_response: the
        # shared ladder (#1360/#591) keeps the judge on a distinct verifier
        # model when one is configured.
        target = effective_judge_model(config)
        if target.model_name:
            response = await call_llm(config, messages, model_name=target.model_name)
        else:
            response = await call_llm(
                config,
                messages,
                llm_url=target.llm_url,
                llm_model=target.llm_model,
                llm_api_key=target.llm_api_key,
            )

        raw = response.get("content", "")
        usage = response.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)

        verdict, critique = _parse_verdict(raw)
        if verdict is None:
            log.warning("Pre-write safety judge returned unparseable output: %s", raw[:200])
            return PreWriteVerdict(
                verdict=PROCEED,
                error="unparseable judge output",
                raw_response=raw,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
        if verdict == CONFIRM and critique:
            # No interactive confirmation in this slice (#530 exclusion):
            # record the concern, execute anyway.
            log.info("Pre-write safety judge asked for confirmation on %s: %s", tool_name, critique[:200])
        return PreWriteVerdict(
            verdict=verdict,
            critique=critique,
            raw_response=raw,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )

    except Exception as exc:
        log.error("Pre-write safety judge call failed: %s", exc)
        return PreWriteVerdict(verdict=PROCEED, error=str(exc))
