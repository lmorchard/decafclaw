"""LLM client — multi-provider abstraction for LLM completions and embeddings.

Public API:
  from decafclaw.llm import call_llm, call_llm_streaming, embed_text

Call sites can use either:
  - model_name="gemini-flash" (new: resolves through config.model_configs)
  - llm_url/llm_model/llm_api_key overrides (legacy: creates one-off provider)
"""

import logging
from dataclasses import dataclass
from typing import Any

from ..model_resolution import (  # noqa: F401  shared leaf for the config ↔ llm boundary (#1329)
    effective_context_window,
    effective_default_model,
    resolve_model,
)
from ..telemetry import get_tracer
from .registry import (  # noqa: F401
    _failed_model_info,
    clear_providers,
    get_provider,
    init_providers,
    list_providers,
    register_provider,
    unregister_provider,
)
from .types import (  # noqa: F401
    FINISH_REASON_CANCELLED,
    FINISH_REASON_ERROR,
    FINISH_REASON_LENGTH,
    FINISH_REASON_STOP,
    FINISH_REASON_TOOL_CALLS,
    PROVIDER_LITELLM,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPAT,
    PROVIDER_OPENAI_RESPONSES,
    PROVIDER_VERTEX,
    ModelInfo,
    Provider,
    StreamCallback,
)

_tracer = get_tracer(__name__)

log = logging.getLogger(__name__)


async def call_llm(
    config: Any,
    messages: list,
    tools: list | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    model_name: str | None = None,
    thinking_level: str | None = None,
) -> dict:
    with _tracer.start_as_current_span("call_llm") as span:
        span.set_attribute("llm.model_name", model_name or "")
        return await _call_llm_impl(
            config, messages, tools, llm_url, llm_model, llm_api_key, model_name, thinking_level
        )


async def _call_llm_impl(
    config: Any,
    messages: list,
    tools: list | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    model_name: str | None = None,
    thinking_level: str | None = None,
) -> dict:
    """Call the LLM and return the response message.

    Use model_name to resolve through the provider/model config system.
    Or use llm_url/llm_model/llm_api_key for legacy override behavior.
    ``thinking_level`` is a per-call override that wins over the model
    config's ``reasoning_effort`` (#2319).
    """
    resolved = _resolve(
        config,
        model_name=model_name,
        llm_url=llm_url,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        thinking_level=thinking_level,
    )
    return await resolved.provider.complete(
        resolved.model,
        messages,
        tools=tools,
        streaming=False,
        timeout=resolved.timeout,
        **resolved.completion_options(),
    )


async def call_llm_streaming(
    config: Any,
    messages: list,
    tools: list | None = None,
    on_chunk: Any = None,
    cancel_event: Any = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    model_name: str | None = None,
    thinking_level: str | None = None,
) -> dict:
    with _tracer.start_as_current_span("call_llm_streaming") as span:
        span.set_attribute("llm.model_name", model_name or "")
        return await _call_llm_streaming_impl(
            config, messages, tools, on_chunk, cancel_event, llm_url, llm_model, llm_api_key, model_name, thinking_level
        )


async def _call_llm_streaming_impl(
    config: Any,
    messages: list,
    tools: list | None = None,
    on_chunk: Any = None,
    cancel_event: Any = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    model_name: str | None = None,
    thinking_level: str | None = None,
) -> dict:
    """Call the LLM with streaming.

    Use model_name to resolve through the provider/model config system.
    Or use llm_url/llm_model/llm_api_key for legacy override behavior.
    ``thinking_level`` is a per-call override that wins over the model
    config's ``reasoning_effort`` (#2319).
    """
    resolved = _resolve(
        config,
        model_name=model_name,
        llm_url=llm_url,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        thinking_level=thinking_level,
    )
    return await resolved.provider.complete(
        resolved.model,
        messages,
        tools=tools,
        streaming=True,
        on_chunk=on_chunk,
        cancel_event=cancel_event,
        timeout=resolved.timeout,
        **resolved.completion_options(),
    )


async def embed_text(config: Any, text: str, model_name: str | None = None) -> list[float] | None:
    """Embed text using a named model config.

    Falls back to the default model's provider if model_name is not given.
    """
    resolved = _resolve(config, model_name=model_name)
    return await resolved.provider.embed(resolved.model, text)


@dataclass
class ResolvedModel:
    provider: Provider
    model: str
    timeout: int
    # The effective thinking/reasoning level: the per-call ``thinking_level``
    # override when set, else ``ModelConfig.reasoning_effort``, else None
    # ("Default" — providers omit the field entirely) (#2319).
    reasoning_effort: str | None = None
    google_search: bool = False
    # Sampler penalties from ModelConfig (#2436); None = not configured,
    # providers omit the field entirely.
    presence_penalty: float | None = None
    frequency_penalty: float | None = None

    def completion_options(self) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if self.reasoning_effort is not None:
            options["reasoning_effort"] = self.reasoning_effort
        if self.google_search:
            options["google_search"] = True
        if self.presence_penalty is not None:
            options["presence_penalty"] = self.presence_penalty
        if self.frequency_penalty is not None:
            options["frequency_penalty"] = self.frequency_penalty
        return options


def _check_model_options(config: Any, mc: Any) -> None:
    """Reject provider/model option combinations the adapter cannot honor."""
    provider_type = config.providers[mc.provider].type
    # reasoning_effort/thinking_level is forwarded by every completion
    # provider that declares support (openai-responses ``reasoning.effort``,
    # vertex ``thinkingConfig.thinkingLevel``, openai-compat
    # ``reasoning_effort``); providers without a reasoning knob ignore the
    # kwarg, so no provider-type restriction remains (#2319).
    if mc.google_search and provider_type != PROVIDER_VERTEX:
        raise ValueError("google_search requires a vertex provider")


def _resolve(
    config: Any,
    model_name: str | None = None,
    llm_url: str | None = None,
    llm_model: str | None = None,
    llm_api_key: str | None = None,
    thinking_level: str | None = None,
) -> ResolvedModel:
    """Resolve a provider, model name, and timeout.

    Priority:
    1. model_name — resolve through config.model_configs/providers
    2. llm_url/llm_model/llm_api_key — legacy overrides (one-off provider)
    3. Default provider from registry

    ``thinking_level`` is a per-call override: when non-empty it wins over
    the resolved ``ModelConfig.reasoning_effort``; when empty the config
    value (or None → "send nothing") applies (#2319).
    """
    from .providers.openai_compat import OpenAICompatProvider

    # Path 1: Named model config
    if model_name:
        try:
            pc, mc = resolve_model(config, model_name)
            provider = get_provider(mc.provider)
            _check_model_options(config, mc)
            effort = thinking_level or mc.reasoning_effort
            return ResolvedModel(
                provider,
                mc.model,
                mc.timeout,
                effort,
                mc.google_search,
                mc.presence_penalty,
                mc.frequency_penalty,
            )
        except KeyError as e:
            log.warning("Model resolution failed: %s; falling back to default", e)

    # Path 2: Legacy overrides
    if llm_url or llm_api_key:
        url = llm_url or config.llm.url
        model = llm_model or config.llm.model
        api_key = llm_api_key or config.llm.api_key
        timeout = getattr(config.llm, "timeout", 300)
        return ResolvedModel(OpenAICompatProvider(url=url, api_key=api_key), model, timeout, thinking_level or None)

    # Path 3: Default from registry (model from config.llm or default_model)
    model = llm_model or config.llm.model
    timeout = getattr(config.llm, "timeout", 300)

    # Try named default first
    default_name = effective_default_model(config)
    if default_name and default_name in config.model_configs:
        try:
            mc = config.model_configs[default_name]
            provider = get_provider(mc.provider)
            _check_model_options(config, mc)
            effort = thinking_level or mc.reasoning_effort
            return ResolvedModel(
                provider,
                mc.model,
                mc.timeout,
                effort,
                mc.google_search,
                mc.presence_penalty,
                mc.frequency_penalty,
            )
        except KeyError as exc:
            log.debug("default model %r not in provider registry: %s; falling through", default_name, exc)

    # Fall back to "default" provider in registry
    try:
        provider = get_provider("default")
    except KeyError:
        provider = OpenAICompatProvider(url=config.llm.url, api_key=config.llm.api_key)

    return ResolvedModel(provider, model, timeout, thinking_level or None)


def _warn_no_context_window(config: Any, mc: Any) -> None:
    """Warn once per model when no window was discovered or defaulted.

    Two messages on purpose: a Vertex miss is a hole in our family table
    (we fix it), while an OpenAI-compatible miss is an upstream gateway
    config gap (Otari's model map). Collapsing them makes the warning noise,
    and noise gets ignored.
    """
    legacy_window = int(getattr(getattr(config, "llm", None), "context_window_size", 0) or 0)
    if legacy_window > 0:
        return  # the ladder resolves config.llm.context_window_size, not the proxy
    proxy = int(getattr(getattr(config, "compaction", None), "max_tokens", 0) or 0)
    provider_cfg = (getattr(config, "providers", None) or {}).get(mc.provider)
    provider_type = getattr(provider_cfg, "type", "")
    if provider_type == PROVIDER_VERTEX:
        log.warning(
            "Vertex model %r has no defaults entry and no configured window — using the %s proxy",
            mc.model,
            f"{proxy:,}",
        )
    else:
        log.warning(
            "Model %r (%s) reported no context window — using the %s proxy",
            mc.model,
            mc.provider,
            f"{proxy:,}",
        )


async def ensure_model_context_window(config: Any, model_name: str | None = None) -> int:
    """Get context window size for a model, resolving in this order:

    1. ``model_configs.context_window_size`` — always wins, so a stale table
       entry can be overridden without a release.
    2. provider ``get_model_info()`` — the normalized window discovery reports.
    3. provider ``default_context_window()`` — Vertex's family table.
    4. ``effective_context_window`` — legacy config window, else the proxy.

    Failed lookups are negatively cached per (provider, model) until the
    provider registry is re-initialized on a config reload, so a model that
    becomes resolvable later is retried without a process restart (#1304).
    A model that resolves nothing warns once per cache lifetime.
    """
    model_name = model_name or getattr(config, "default_model", "")
    if model_name and model_name in config.model_configs:
        mc = config.model_configs[model_name]
        if mc.context_window_size and mc.context_window_size > 0:
            return mc.context_window_size

        cache_key = (mc.provider, mc.model)
        if cache_key not in _failed_model_info:
            provider = None
            try:
                provider = get_provider(mc.provider)
                if hasattr(provider, "get_model_info"):
                    info = await provider.get_model_info(mc.model)
                    if info is not None and info.context_window_size:
                        mc.context_window_size = int(info.context_window_size)
                        log.info(
                            "Auto-detected context window size for model %r (%r): %d",
                            model_name,
                            mc.model,
                            mc.context_window_size,
                        )
                        return mc.context_window_size
            except Exception as e:
                log.debug("Failed to auto-detect context window size for %r: %s", model_name, e)
            # The defaults table is independent of discovery: a raise in
            # get_model_info must not hide it (#1830).
            if provider is not None:
                default_window = getattr(provider, "default_context_window", None)
                if default_window is not None:
                    window = default_window(mc.model)
                    if window:
                        mc.context_window_size = int(window)
                        log.info(
                            "Using provider defaults for context window of model %r (%r): %d",
                            model_name,
                            mc.model,
                            mc.context_window_size,
                        )
                        return mc.context_window_size
            _failed_model_info.add(cache_key)
            _warn_no_context_window(config, mc)

        if mc.context_window_size and mc.context_window_size > 0:
            return mc.context_window_size

    # Shared ladder (#1360): configured model window → legacy llm window →
    # compaction cap. Detection above only populates the first rung.
    return effective_context_window(config, model_name or "")
