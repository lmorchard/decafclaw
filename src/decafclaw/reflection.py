"""Self-reflection — evaluate agent responses before delivery.

Uses the Reflexion pattern: a separate judge LLM call evaluates whether
the agent's response adequately addresses the user's request. If not,
a critique is returned for retry.

References:
  - Reflexion (Shinn et al., NeurIPS 2023): https://arxiv.org/abs/2303.11366
  - G-Eval chain-of-thought scoring: https://www.confident-ai.com/blog/g-eval
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .llm import call_llm
from .model_catalog import effective_judge_model

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

_BUNDLED_PROMPT = Path(__file__).parent / "prompts" / "REFLECTION.md"
_BUNDLED_GROUNDING_PROMPT = Path(__file__).parent / "prompts" / "REFLECTION_GROUNDING.md"

# Tools whose results carry source documents the response must stay grounded
# in (#529). A turn that used one of these is judged by the grounding judge
# when ``reflection.grounding_check`` is enabled.
RETRIEVAL_TOOL_NAMES = frozenset({"vault_read", "vault_search", "workspace_read", "workspace_search"})


@dataclass
class ReflectionResult:
    """Result of a reflection evaluation."""

    passed: bool
    critique: str = ""
    raw_response: str = ""  # full judge output for debug mode
    error: str = ""  # non-empty if the judge call failed
    # Judge LLM token cost for this round (#409 telemetry). 0 when the
    # provider reports no usage or the call errored before completing.
    prompt_tokens: int = 0
    completion_tokens: int = 0


# A judge callable: evaluate_response / evaluate_grounding share one signature.
JudgeFunction = Callable[..., Coroutine[Any, Any, ReflectionResult]]


def load_reflection_prompt(config) -> str:
    """Load the judge prompt template.

    Priority: agent-level override > bundled default.
    Override file: data/{agent_id}/REFLECTION.md
    Bundled default: src/decafclaw/prompts/REFLECTION.md
    """
    override_path = config.agent_path / "REFLECTION.md"
    if override_path.exists():
        try:
            return override_path.read_text()
        except OSError as exc:
            log.warning("Failed to read %s: %s", override_path, exc)
    return _BUNDLED_PROMPT.read_text()


def load_grounding_prompt(config) -> str:
    """Load the source-grounding judge prompt template (#529).

    Priority: agent-level override > bundled default.
    Override file: data/{agent_id}/REFLECTION_GROUNDING.md
    Bundled default: src/decafclaw/prompts/REFLECTION_GROUNDING.md
    """
    override_path = config.agent_path / "REFLECTION_GROUNDING.md"
    if override_path.exists():
        try:
            return override_path.read_text()
        except OSError as exc:
            log.warning("Failed to read %s: %s", override_path, exc)
    return _BUNDLED_GROUNDING_PROMPT.read_text()


def turn_used_retrieval_tools(history: list[dict[str, Any]], turn_start_index: int) -> bool:
    """Return True when this turn's assistant messages called a retrieval tool.

    Scans the turn's slice (from ``turn_start_index``) for assistant
    ``tool_calls`` whose name is in ``RETRIEVAL_TOOL_NAMES`` (#529).
    """
    for msg in history[turn_start_index:]:
        if msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            name = (tc.get("function") or {}).get("name", "")
            if name in RETRIEVAL_TOOL_NAMES:
                return True
    return False


def judge_for_turn(config: Config, history: list[dict[str, Any]], turn_start_index: int) -> JudgeFunction:
    """Pick the judge for this turn (#529).

    The grounding judge runs when ``reflection.grounding_check`` is enabled
    and the turn used a retrieval tool; every other turn keeps the general
    response judge. Both judges share the verifier-model routing ladder and
    the fail-open contract.
    """
    if config.reflection.grounding_check and turn_used_retrieval_tools(history, turn_start_index):
        return evaluate_grounding
    return evaluate_response


def _format_tool_args(fn: dict) -> str:
    """Format a tool_call function dict into a concise arg string."""
    name = fn.get("name", "unknown")
    args_str = fn.get("arguments", "")
    try:
        args = json.loads(args_str) if isinstance(args_str, str) else args_str
        if isinstance(args, dict):
            parts = []
            for k, v in list(args.items())[:3]:
                if isinstance(v, str) and len(v) > 100:
                    v = v[:100] + "..."
                parts.append(f'{k}="{v}"' if isinstance(v, str) else f"{k}={v}")
            key_args = ", ".join(parts)
        else:
            key_args = str(args)[:100]
    except (json.JSONDecodeError, TypeError):
        key_args = str(args_str)[:100]
    return f"Tool: {name}({key_args})"


def _summarize_tool_result(content: str, max_len: int) -> str:
    """Summarize a tool result, preserving key structure.

    Instead of blindly truncating, extract headings, tl;dr lines, and
    result counts so the reflection judge can verify the agent's response
    references real content. Non-structural body text fills remaining budget.
    """
    if len(content) <= max_len:
        return content

    lines = content.split("\n")

    # First pass: collect all structural lines (headings, tl;dr, separators)
    structural: list[str] = []
    body: list[str] = []
    for line in lines:
        stripped = line.strip()
        is_structural = (
            stripped.startswith("# ")
            or stripped.startswith("## ")
            or stripped.startswith("> tl;dr:")
            or (stripped.startswith("Found ") and "result" in stripped)
            or stripped.startswith("--- ")
        )
        if is_structural:
            structural.append(line)
        else:
            body.append(line)

    # Build result: all structural lines first, then fill with body
    # Reserve space for the omission note
    omission_reserve = 60  # "[... NNNNN chars of detail omitted]"
    budget = max_len - omission_reserve

    result_parts = list(structural)
    total_len = sum(len(s) + 1 for s in result_parts)

    if budget > total_len:
        for line in body:
            remaining = budget - total_len
            if remaining <= 0:
                break
            if len(line) + 1 <= remaining:
                result_parts.append(line)
                total_len += len(line) + 1
            else:
                # Truncate oversized body lines (e.g. minified JSON/HTML)
                snippet = line[: max(0, remaining - 1)]
                if snippet:
                    result_parts.append(snippet)
                    total_len += len(snippet) + 1
                break

    selected = "\n".join(result_parts)
    if len(selected) >= len(content):
        return selected

    omitted = len(content) - len(selected)
    return selected + f"\n[... {omitted} chars of detail omitted]"


def _extract_tool_lines(messages: list[dict[str, Any]], max_result_len: int) -> list[str]:
    """Extract tool call/result lines from a slice of history messages.

    Also surfaces user replies that came in via input widgets
    (``source: "widget_response"``) — these sit between a tool result
    and the next assistant turn and are essential context for the
    judge: without them, the judge thinks the user never answered.
    """
    tool_lines: list[str] = []
    for msg in messages:
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            for tc in msg["tool_calls"]:
                tool_lines.append(_format_tool_args(tc.get("function", {})))
        if msg.get("role") == "tool":
            content = msg.get("content", "")
            content = _summarize_tool_result(content, max_result_len)
            tool_lines.append(f"Result: {content}")
        if msg.get("role") == "user" and msg.get("source") == "widget_response":
            content = msg.get("content", "")
            tool_lines.append(f"User responded to widget: {content}")
    return tool_lines


def build_tool_summary(history: list[dict[str, Any]], turn_start_index: int, max_result_len: int = 2000) -> str:
    """Extract tool call/result pairs from this turn's history.

    Scans history from turn_start_index onward for assistant messages with
    tool_calls and their corresponding tool-role result messages.
    """
    tool_lines = _extract_tool_lines(history[turn_start_index:], max_result_len)
    if not tool_lines:
        return ""
    return "Tools used this turn:\n" + "\n".join(tool_lines)


def build_prior_turn_summary(
    history: list[dict[str, Any]],
    turn_start_index: int,
    max_turns: int = 3,
    max_result_len: int = 200,
) -> str:
    """Extract tool call/result pairs from prior turns.

    Scans history before turn_start_index, finds the last max_turns turns
    (bounded by user-role messages), and summarizes their tool usage.
    Returns empty string if no prior tools or on first turn.
    """
    if turn_start_index <= 0:
        return ""

    prior = history[:turn_start_index]

    # Find turn boundaries (indices of real user messages, not synthetic
    # responses like widget responses, reflection critiques, or system updates).
    turn_starts = [
        i
        for i, msg in enumerate(prior)
        if msg.get("role") == "user"
        and msg.get("source") not in ("widget_response", "reflection_retry", "system_update")
        and not str(msg.get("content", "")).startswith(("[reflection]", "[System Update:"))
    ]
    if not turn_starts:
        return ""

    # Take the last max_turns turns
    turn_starts = turn_starts[-max_turns:]

    # Extract tool lines from each turn's slice
    tool_lines: list[str] = []
    for idx, start in enumerate(turn_starts):
        end = turn_starts[idx + 1] if idx + 1 < len(turn_starts) else len(prior)
        tool_lines.extend(_extract_tool_lines(prior[start:end], max_result_len))

    if not tool_lines:
        return ""
    return "Tools used in prior turns:\n" + "\n".join(tool_lines)


def _coerce_bool(value: Any) -> bool | None:
    """Coerce a JSON value to bool. Returns None if not interpretable."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in ("true", "1", "yes"):
            return True
        if lower in ("false", "0", "no"):
            return False
    return None


def _extract_verdict(data: dict[str, Any]) -> tuple[bool | None, str]:
    """Extract pass/fail from a parsed JSON dict."""
    if "pass" not in data:
        return (None, "")
    passed = _coerce_bool(data["pass"])
    return (passed, data.get("critique", ""))


def _parse_verdict(text: str) -> tuple[bool | None, str]:
    """Extract pass/fail verdict and critique from judge response.

    Returns (passed, critique). passed is None if parsing fails.
    """
    # Try parsing the whole response as JSON
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            result = _extract_verdict(data)
            if result[0] is not None:
                return result
    except (json.JSONDecodeError, TypeError):
        pass

    # Search for JSON object in the response text
    for match in re.finditer(r"\{[^{}]*\}", text):
        try:
            data = json.loads(match.group())
            if isinstance(data, dict):
                result = _extract_verdict(data)
                if result[0] is not None:
                    return result
        except (json.JSONDecodeError, TypeError):
            continue

    return (None, "")


async def _judge_verdict(config: Config, prompt: str) -> ReflectionResult:
    """Send a formatted judge prompt to the judge model and parse its verdict.

    Shared by ``evaluate_response`` and ``evaluate_grounding`` so both reuse
    the same verifier-model routing ladder (#1360/#591). Fail-open: on any
    error returns ``passed=True`` with ``error`` set.
    """
    try:
        messages = [{"role": "user", "content": prompt}]

        # Judge-model resolution is owned by effective_judge_model (#1360):
        # selectable verifier -> selectable reflection model -> effective
        # default (only when no reflection model is set) -> the legacy
        # url/model/api_key from ReflectionConfig.resolved. A non-empty
        # model_name routes through a named model_configs entry; otherwise
        # the legacy override fields apply.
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
        judge_prompt = usage.get("prompt_tokens", 0)
        judge_completion = usage.get("completion_tokens", 0)
        passed, critique = _parse_verdict(raw)

        if passed is None:
            log.warning("Reflection judge returned unparseable output: %s", raw[:200])
            return ReflectionResult(
                passed=True,
                raw_response=raw,
                error="unparseable judge output",
                prompt_tokens=judge_prompt,
                completion_tokens=judge_completion,
            )

        return ReflectionResult(
            passed=passed,
            critique=critique,
            raw_response=raw,
            prompt_tokens=judge_prompt,
            completion_tokens=judge_completion,
        )

    except Exception as exc:
        log.error("Reflection judge call failed: %s", exc)
        return ReflectionResult(passed=True, error=str(exc))


async def evaluate_response(
    config: Config,
    user_message: str,
    agent_response: str,
    tool_summary: str,
    prior_turn_summary: str = "",
    retrieved_context: str = "",
) -> ReflectionResult:
    """Run the general judge LLM to evaluate the agent's response.

    Returns ReflectionResult. On any error, returns passed=True (fail-open).
    """
    try:
        prompt_template = load_reflection_prompt(config)
        # The <retrieved_context> tag in REFLECTION.md conveys the
        # "auto-injected before the user's message" semantic that the
        # legacy prose prefix used to carry.
        prompt = prompt_template.format(
            user_message=user_message,
            tool_results_summary=tool_summary or "(no tools used)",
            agent_response=agent_response,
            retrieved_context=retrieved_context,
            prior_turn_tools=prior_turn_summary,
        )
    except Exception as exc:
        log.error("Reflection judge call failed: %s", exc)
        return ReflectionResult(passed=True, error=str(exc))
    return await _judge_verdict(config, prompt)


async def evaluate_grounding(
    config: Config,
    user_message: str,
    agent_response: str,
    tool_summary: str,
    prior_turn_summary: str = "",
    retrieved_context: str = "",
) -> ReflectionResult:
    """Run the source-grounding judge (#529).

    Verifies that the response's factual claims match the retrieved vault /
    workspace content instead of grading general response quality. Same
    fail-open contract as ``evaluate_response``: on any judge error, returns
    ``passed=True``. ``judge_for_turn`` decides when this judge runs.
    """
    try:
        prompt_template = load_grounding_prompt(config)
        prompt = prompt_template.format(
            user_message=user_message,
            tool_results_summary=tool_summary or "(no tools used)",
            agent_response=agent_response,
            retrieved_context=retrieved_context,
            prior_turn_tools=prior_turn_summary,
        )
    except Exception as exc:
        log.error("Grounding judge call failed: %s", exc)
        return ReflectionResult(passed=True, error=str(exc))
    return await _judge_verdict(config, prompt)
