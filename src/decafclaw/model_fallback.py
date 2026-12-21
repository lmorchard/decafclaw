"""Ordered provider fallback chains (#2737).

When the active model fails with a retry-exhausted, quota, or connection
error **before committing any output**, the agent fails over to the next
model in ``ModelConfig.fallback_models`` instead of failing the turn. The
reply is attributed to the model that actually answered
(``last_call.model`` / ``last_call.fallback``).

This module owns the failover mechanics so ``agent.py`` stays within its
code-health ratchet: chain eligibility, the per-attempt context-window
re-check, the bounded attempt loop, and the decode-rate helper the call
site uses for attribution. Chain *resolution* (ordering, cycle safety) and
load-time validation live in :mod:`decafclaw.model_resolution`; the
exception type lives in :mod:`decafclaw.llm.types` next to
``LLMRetryExhaustedError``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import httpx

from .llm.types import LLMRetryExhaustedError, ModelFallbackExhaustedError
from .loop_breaker import summarize_error
from .model_resolution import effective_context_window, fallback_chain

if TYPE_CHECKING:
    from .config import Config
    from .context import Context

log = logging.getLogger(__name__)


def llm_failure_summary(exc: Exception) -> str:
    """Render a concise, one-line cause for a terminal LLM failure (#2336).

    Provider errors can be generic exception text or an
    ``LLMRetryExhaustedError`` whose structured ``status``/``body`` carry the
    useful HTTP detail. Include whichever pieces the message does not already
    name, then flatten and length-cap the result so it is safe to archive and
    show in the transcript.
    """
    detail = summarize_error(str(exc)) or type(exc).__name__
    status = getattr(exc, "status", None)
    if status is not None and f"status {status}" not in detail.lower() and f"http {status}" not in detail.lower():
        detail = f"HTTP {status}: {detail}"
    body = getattr(exc, "body", None)
    if body:
        body_text = summarize_error(str(body))
        if body_text and body_text not in detail:
            detail = f"{detail}: {body_text}"
    return summarize_error(detail)


#: Error-text markers that mark a failure as quota/billing related (#2737):
#: providers surface these as generic 4xx exceptions whose only useful
#: detail is the body text.
_FAILOVER_QUOTA_MARKERS = ("quota", "billing")


def is_failover_eligible(exc: Exception) -> bool:
    """Whether an LLM-call failure may trigger fallback failover (#2737).

    Eligible: retry-budget exhaustion (429/5xx — including quota-driven
    429s), connection failures (refused/offline hosts), and quota/billing
    rejections. Everything else — context overflow, cancellation, auth
    errors — propagates unchanged to the recovery policy.
    """
    if isinstance(exc, LLMRetryExhaustedError):
        return True
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _FAILOVER_QUOTA_MARKERS)


def fallback_window_fits(config: "Config", name: str, messages: list, tools: list | None) -> bool:
    """Whether a fallback model's context window can hold this request (#2737).

    Re-checked before every fallback attempt so a smaller-window model is
    skipped rather than sent a request it would reject. An unconfigured
    window (non-positive) means "no known limit" — the model is tried.
    """
    from .compaction import estimate_history_tokens
    from .tools.tool_registry import estimate_tool_tokens

    window = effective_context_window(config, name)
    if not window or window <= 0:
        return True
    estimated = estimate_history_tokens(messages) + estimate_tool_tokens(tools or [])
    return estimated <= window


def fallback_models_for_call(
    ctx: "Context", config: "Config", model_name: str | None, *, legacy_override: bool
) -> list[str]:
    """The ordered, profile-constrained fallback chain for this call (#2737).

    Empty list when the call resolves through the legacy ``llm_url``/
    ``llm_api_key`` path or the requested model names no ``model_configs``
    entry. A bound agent profile with explicit ``model`` preferences narrows
    the chain to those models: fallbacks outside the profile's constraints
    are skipped, never appended (the requested model itself is untouched —
    it was chosen by the caller or the profile resolution).
    """
    if legacy_override and not model_name:
        return []
    chain = fallback_chain(config, model_name or "")
    if len(chain) <= 1:
        return chain
    profile = ctx.agent_profile
    if profile is None:
        return chain
    allowed = set(profile.model_preferences())
    if not allowed:
        return chain
    head, *rest = chain
    kept = [name for name in rest if name in allowed]
    skipped = [name for name in rest if name not in allowed]
    if skipped:
        log.info(
            "Fallback models %s skipped: outside agent profile '%s' model constraints %s",
            skipped,
            profile.name,
            sorted(allowed),
        )
    return [head, *kept]


def attempt_models(model_name: str | None, chain: list[str]) -> list[str | None]:
    """The model names to try, in order (#2737).

    The chain when one resolved; otherwise the requested model passed
    through verbatim (an unknown name keeps the LLM layer's own
    warn-and-fall-through behavior), or ``[None]`` for the legacy
    ``config.llm`` path.
    """
    if chain:
        return list(chain)
    return [model_name] if model_name else [None]


async def run_fallback_chain(
    attempts: list[str | None],
    invoke: Callable[[str | None], Awaitable[dict]],
    *,
    committed: Callable[[], bool],
    config: "Config | None" = None,
    messages: list | None = None,
    tools: list | None = None,
) -> tuple[dict, str | None]:
    """Run one LLM call across an ordered attempt list (#2737).

    ``invoke(name)`` performs one full attempt for the named model (``None``
    = legacy resolution). On a failover-eligible failure with nothing
    committed to the stream, the next attempt runs; when every attempt
    fails, raises :class:`ModelFallbackExhaustedError` naming the chain.
    Returns ``(response, answered_by)`` where ``answered_by`` is the model
    name whose call succeeded (``None`` on the legacy path).
    """
    response: dict | None = None
    answered_by: str | None = None
    last_exc: Exception | None = None
    for idx, name in enumerate(attempts):
        if idx > 0 and name and config is not None and not fallback_window_fits(config, name, messages or [], tools):
            log.warning("Skipping fallback model %r: its context window cannot hold this request", name)
            continue
        try:
            response = await invoke(name)
            answered_by = name
            break
        except Exception as exc:
            if not is_failover_eligible(exc) or committed() or len(attempts) <= 1:
                raise
            last_exc = exc
            remaining = len(attempts) - idx - 1
            log.warning(
                "Model %r failed before committing output (%s); %d model(s) remain in the fallback chain",
                name or "<default>",
                exc,
                remaining,
            )
    if response is None:
        chain_names = [name for name in attempts if name]
        if last_exc is not None:
            raise ModelFallbackExhaustedError(
                f"model fallback chain exhausted [{', '.join(chain_names)}]: {summarize_error(str(last_exc))}",
                chain=chain_names,
                last_error=last_exc,
                status=getattr(last_exc, "status", None),
                body=getattr(last_exc, "body", None),
                retry_after=getattr(last_exc, "retry_after", None),
            ) from last_exc
        raise ModelFallbackExhaustedError(
            f"model fallback chain exhausted [{', '.join(chain_names)}]: no model's context window fits the request",
            chain=chain_names,
        )
    return response, answered_by


def completion_tokens_per_second(response: dict, duration_ms: float, ttft_ms: float | None) -> float | None:
    """Decode-phase completion rate for one LLM call (#2189).

    Streaming calls divide completion tokens by the decode window
    (``duration_ms - ttft_ms``) so prefill cost lands in ``ttft_ms`` instead of
    dragging the rate down; non-streaming calls (and streaming calls that
    never showed a content chunk) fall back to the full call duration. Returns
    None when there is no meaningful rate: no usage tokens reported, or no
    positive time window to divide by.
    """
    usage = response.get("usage") or {}
    completion_tokens = usage.get("completion_tokens")
    if not completion_tokens:
        return None
    window_ms = duration_ms
    if ttft_ms is not None:
        decode_ms = duration_ms - ttft_ms
        if decode_ms > 0:
            window_ms = decode_ms
    if window_ms <= 0:
        return None
    return completion_tokens / (window_ms / 1000.0)


__all__ = [
    "attempt_models",
    "completion_tokens_per_second",
    "fallback_models_for_call",
    "fallback_window_fits",
    "is_failover_eligible",
    "run_fallback_chain",
]
