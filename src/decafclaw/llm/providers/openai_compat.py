"""OpenAI-compatible provider — raw HTTP to any OpenAI-compat endpoint.

Works with LiteLLM, Ollama, vLLM, OpenRouter, and any other service
that implements the OpenAI chat completions API.
"""

import asyncio
import json
import logging
from typing import Any, ClassVar

import httpx

from ..embed import post_embedding
from ..history import without_provider_data
from ..inline_documents import degrade_file_data_messages
from ..retry import MAX_RETRIES, RetryableError, cancellable_sleep, run_with_retries
from ..stream_state import StreamState
from ..types import (
    FINISH_REASON_CANCELLED,
    FINISH_REASON_ERROR,
    FINISH_REASON_STOP,
    FINISH_REASON_TOOL_CALLS,
    DiscoveredModel,
    ModelInfo,
    StreamCallback,
)
from .schema_canonical import canonicalize_tools

log = logging.getLogger(__name__)

# Backward-compat aliases of the retry primitives. vertex and openai_responses
# import from ..retry directly since #1313; these stay for outside callers until
# #1312 (3.2) removes them.
_MAX_RETRIES = MAX_RETRIES
_RetryableError = RetryableError
_cancellable_sleep = cancellable_sleep


def _sanitize_tool_call_id(tc_id: str) -> str:
    """Strip LiteLLM's embedded thinking data from tool call IDs.

    LiteLLM packs Gemini thinking tokens into tool_call_id fields as base64
    after a ``__thought__`` delimiter (e.g. ``call_abc123__thought__CiUB...``).
    These can be ~3KB+ each and bloat conversation history. The actual ID is
    just the part before ``__thought__``.
    """
    return tc_id.split("__thought__")[0]


def _clean_messages(messages: list) -> list:
    """Strip provider_data and internal UI/context keys before sending to OpenAI API."""
    return [{k: v for k, v in m.items() if k != "thinking"} for m in without_provider_data(messages)]


def _tool_image_turn(images: list[dict]) -> dict:
    """Transient user message carrying tool-result images (#2694).

    Most chat-completions endpoints accept tool content as text only, so tool
    frames are re-attached as an ordinary user image message immediately after
    the tool batch. Never archived; it lives only in this request.
    """
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "[images returned by the preceding tool result]"},
            *images,
        ],
    }


def _hoist_tool_images(messages: list) -> list:
    """Move tool-result image parts into a transient user message.

    Chat-completions tool messages carry a string body; image content parts are
    not universally supported on the ``tool`` role. A tool message whose
    content is a multimodal list (from ``resolve_tool_media``, #2694) is split
    into its text body plus a user image message placed after the tool batch,
    so vision-capable endpoints still receive the frames and text-only ones
    keep working. Messages without image parts pass through unchanged.
    """
    out: list = []
    pending: list[dict] = []
    for message in messages:
        if message.get("role") == "tool":
            # Tool messages of one batch stay contiguous; the image turn is
            # inserted only once the batch ends.
            content = message.get("content")
            if isinstance(content, list):
                texts = []
                for part in content:
                    if part.get("type") == "text":
                        texts.append(part.get("text") or "")
                    elif part.get("type") == "image_url":
                        pending.append(part)
                message = {**message, "content": "\n".join(t for t in texts if t)}
            out.append(message)
            continue
        if pending:
            out.append(_tool_image_turn(pending))
            pending = []
        out.append(message)
    if pending:
        out.append(_tool_image_turn(pending))
    return out


def _prepare_messages(messages: list, supported: frozenset[str]) -> list:
    """Outbound chat-completions message list: hoist tool images, clean, degrade."""
    return degrade_file_data_messages(_clean_messages(_hoist_tool_images(messages)), supported)


def _sampler_body(
    *,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    stop: list[str] | None = None,
    presence_penalty: float | None = None,
    frequency_penalty: float | None = None,
) -> dict[str, Any]:
    """Map per-call sampler overrides to OpenAI chat-completions fields."""
    body: dict[str, Any] = {}
    if temperature is not None:
        body["temperature"] = temperature
    if top_p is not None:
        body["top_p"] = top_p
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if stop is not None:
        body["stop"] = list(stop)
    # Penalties mitigate degenerate repetition loops on local MoE models
    # (#2436); omitted entirely when unset so endpoints keep their defaults.
    if presence_penalty is not None:
        body["presence_penalty"] = presence_penalty
    if frequency_penalty is not None:
        body["frequency_penalty"] = frequency_penalty
    return body


# ---------------------------------------------------------------------------
# Model-listing payload parsing (#1211)
# ---------------------------------------------------------------------------
#
# ``GET {base}/models`` metadata quality varies wildly across gateways:
# LiteLLM reports ``mode`` / ``supports_function_calling`` / ``max_input_tokens``,
# OpenRouter reports ``architecture.modality`` / ``supported_parameters`` /
# ``context_length``, Azure-style gateways report ``capabilities``, some
# LiteLLM deployments report a bare ``context_window``, and Ollama / vLLM /
# plain OpenAI return bare IDs. The parser normalizes the known shapes and
# leaves everything else as unknown (None) — unknown is never treated as
# capable.


def _as_positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _parse_litellm_capabilities(entry: dict, caps: dict) -> None:
    """LiteLLM proxy fields: mode, supports_function_calling, token limits."""
    mode = entry.get("mode")
    if isinstance(mode, str) and mode:
        caps["chat"] = mode == "chat"
    sfc = entry.get("supports_function_calling")
    if isinstance(sfc, bool):
        caps["tools"] = sfc
    ctx = _as_positive_int(entry.get("max_input_tokens"))
    if ctx:
        caps["context_window_size"] = ctx


def _modality_list(value: Any) -> tuple[str, ...]:
    """Normalize a modality list to non-empty strings (tuple for the catalog)."""
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)


def _parse_openrouter_capabilities(entry: dict, caps: dict) -> None:
    """OpenRouter/Otari fields: architecture, supported_parameters, context_length.

    OpenRouter reports modalities as a single ``architecture.modality``
    string (``text+image->text``); Otari reports them as
    ``architecture.input_modalities`` / ``architecture.output_modalities``
    lists. Both shapes feed the same normalized capability fields.
    """
    arch = entry.get("architecture")
    modality = arch.get("modality") if isinstance(arch, dict) else None
    if isinstance(modality, str) and "->" in modality:
        inputs, _, outputs = modality.partition("->")
        # Chat models emit text; audio-input models are transcription/speech.
        caps["chat"] = "text" in outputs.split("+") and "audio" not in inputs.split("+")
        caps["input_modalities"] = tuple(inputs.split("+"))
        caps["output_modalities"] = tuple(outputs.split("+"))
    elif isinstance(arch, dict):
        input_modalities = _modality_list(arch.get("input_modalities"))
        if input_modalities:
            caps["input_modalities"] = input_modalities
        output_modalities = _modality_list(arch.get("output_modalities"))
        if output_modalities:
            caps["output_modalities"] = output_modalities
    params = entry.get("supported_parameters")
    if isinstance(params, list):
        caps["tools"] = "tools" in params or "tool_choice" in params
    ctx = _as_positive_int(entry.get("context_length"))
    if ctx:
        caps["context_window_size"] = ctx


def _parse_otari_capabilities(entry: dict, caps: dict) -> None:
    """Otari's top-level ``type``: "chat", "embedding", "video", etc.

    Otari reports the model family directly, unlike LiteLLM's ``mode`` or
    OpenRouter's modality string. An explicit non-chat type must exclude
    the entry from the chat catalog just like a positive chat type includes
    it. ``setdefault`` keeps richer shapes authoritative when both appear.
    """
    model_type = entry.get("type")
    if isinstance(model_type, str) and model_type:
        caps.setdefault("chat", model_type == "chat")


def _parse_reasoning_capabilities(entry: dict, caps: dict) -> None:
    """Reasoning support from aggregators that publish it (#2319).

    Two shapes, in priority order:

    - ``supported_parameters`` list: ``"reasoning"`` present means the model
      reasons (True); the list published without it means it does not
      (False) — e.g. Otari's ``qwen3-coder`` omits the key.
    - top-level ``reasoning`` dict (e.g. ``{"default_enabled": true}``):
      presence means True.

    Neither shape enumerates which effort levels are accepted, so
    ``thinking_levels`` stays empty ("not enumerated by the gateway").
    Entries without either shape keep ``reasoning`` unset (None = unknown).
    """
    params = entry.get("supported_parameters")
    if isinstance(params, list):
        caps["reasoning"] = "reasoning" in params
        return
    reasoning = entry.get("reasoning")
    if isinstance(reasoning, dict):
        caps["reasoning"] = True


def _parse_context_window_field(entry: dict, caps: dict) -> None:
    """Bare ``context_window`` shape emitted by some LiteLLM gateways.

    Otari-local (``synobian:4100``) reports the limit under this key rather
    than ``max_input_tokens`` or ``context_length``. Also accepts the value
    nested under ``capabilities`` / ``model_info`` when a gateway wraps it.
    Lowest priority: only fills a window the richer shapes left unset.
    """
    if "context_window_size" in caps:
        return
    for container in (entry, entry.get("capabilities"), entry.get("model_info")):
        if not isinstance(container, dict):
            continue
        ctx = _as_positive_int(container.get("context_window"))
        if ctx:
            caps["context_window_size"] = ctx
            return


def _parse_azure_capabilities(entry: dict, caps: dict) -> None:
    """Azure OpenAI-style ``capabilities`` object (chat_completion flag)."""
    capabilities = entry.get("capabilities")
    if not isinstance(capabilities, dict):
        return
    flag = capabilities.get("chat_completion")
    if isinstance(flag, bool) and "chat" not in caps:
        caps["chat"] = flag


def parse_models_payload(payload: Any) -> list[DiscoveredModel]:
    """Parse a ``GET {base}/models`` response into normalized entries.

    Models the gateway positively identifies as non-chat (embeddings,
    image/audio/realtime endpoints) are dropped — only chat-capable
    candidates belong in the catalog (#1211). Bare-ID entries are kept
    with unknown capabilities so the user can opt in from the catalog UI.
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []

    result: list[DiscoveredModel] = []
    seen: set[str] = set()
    for entry in data:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id") or entry.get("name")
        if not isinstance(model_id, str) or not model_id or model_id in seen:
            continue
        seen.add(model_id)

        caps: dict = {}
        _parse_litellm_capabilities(entry, caps)
        _parse_openrouter_capabilities(entry, caps)
        _parse_otari_capabilities(entry, caps)
        _parse_reasoning_capabilities(entry, caps)
        _parse_context_window_field(entry, caps)
        _parse_azure_capabilities(entry, caps)

        # Positively non-chat (embedding, image, audio, realtime, legacy
        # completion endpoints) → excluded from the catalog. Unknown →
        # kept as a disabled candidate.
        if caps.get("chat") is False:
            continue

        owned_raw = entry.get("owned_by")
        result.append(
            DiscoveredModel(
                id=model_id,
                chat=caps.get("chat"),
                tools=caps.get("tools"),
                context_window_size=caps.get("context_window_size"),
                owned_by=owned_raw if isinstance(owned_raw, str) else "",
                input_modalities=caps.get("input_modalities") or (),
                reasoning=caps.get("reasoning"),
            )
        )
    return result


def _resolve_listed_model(models: list[DiscoveredModel], model: str) -> DiscoveredModel | None:
    """Find the listing entry for ``model``, tolerating a prefix mismatch.

    Config names and gateway ids can disagree: a config may use the bare
    ``claude-haiku-4.5`` while the gateway indexes the prefixed
    ``anthropic/claude-haiku-4.5``. Exact match wins. Then compare the final
    path segment, accepting only an unambiguous match so two providers
    serving the same bare id never resolve silently.
    """
    for entry in models:
        if entry.id == model:
            return entry
    bare = model.rsplit("/", 1)[-1]
    matches = [entry for entry in models if entry.id.rsplit("/", 1)[-1] == bare]
    return matches[0] if len(matches) == 1 else None


class OpenAICompatProvider:
    """Provider for OpenAI-compatible endpoints (LiteLLM, Ollama, vLLM, etc.)."""

    # Chat-completions-compatible endpoints have no representation for the
    # internal `file_data` part, and passing it through verbatim risks an HTTP
    # 400 (#2259). Declare no inline document support: every inline document
    # degrades to a text placeholder at request-translation time.
    inline_document_mime_types: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, url: str, api_key: str = ""):
        self.url = url
        self.api_key = api_key

    async def get_model_info(
        self,
        model: str,
        *,
        timeout: int = 30,
        **kwargs: Any,
    ) -> ModelInfo | None:
        """Get normalized model metadata (the context window), or None.

        Reuses ``discover_models`` — the same ``GET {base}/models`` listing
        the catalog uses — so there is no second HTTP path to keep in sync.
        Returns ``None`` when the listing is reachable but reports no window
        for ``model``; HTTP/network failures raise so the caller can tell
        "unsupported" from "unreachable".
        """
        entry = _resolve_listed_model(await self.discover_models(timeout=timeout), model)
        if entry is None or not entry.context_window_size:
            return None
        return ModelInfo(context_window_size=entry.context_window_size)

    def default_context_window(self, model: str) -> int | None:
        """No provider defaults table — discovery is the only source here."""
        return None

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def _completions_url(self) -> str:
        """Ensure the URL ends with /chat/completions."""
        url = self.url.rstrip("/")
        if not url.endswith("/chat/completions"):
            if url.endswith("/v1"):
                url += "/chat/completions"
            else:
                url += "/v1/chat/completions"
        return url

    def _embeddings_url(self) -> str:
        """Derive embeddings URL from the base URL."""
        url = self.url.rstrip("/")
        if url.endswith("/chat/completions"):
            return url.replace("/chat/completions", "/embeddings")
        if url.endswith("/v1"):
            return url + "/embeddings"
        return url + "/v1/embeddings"

    def _models_url(self) -> str:
        """Derive the model-listing URL from the base URL (#1211).

        Accepts the same shapes as ``_completions_url``/``_embeddings_url``:
        a bare base, a ``/v1`` base, or a full endpoint URL ending in
        ``/chat/completions``, ``/responses``, or ``/embeddings``.
        """
        url = self.url.rstrip("/")
        for suffix in ("/chat/completions", "/responses", "/embeddings"):
            if url.endswith(suffix):
                url = url[: -len(suffix)]
                break
        if url.endswith("/v1"):
            return url + "/models"
        return url + "/v1/models"

    async def discover_models(self, *, timeout: int = 30) -> list[DiscoveredModel]:
        """List models the gateway serves via ``GET {base}/models`` (#1211).

        Raises on HTTP/network errors — callers record the failure and fall
        back to the cached catalog.
        """
        url = self._models_url()
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers(), timeout=timeout)
        resp.raise_for_status()
        return parse_models_payload(resp.json())

    async def complete(
        self,
        model: str,
        messages: list,
        *,
        tools: list | None = None,
        streaming: bool = False,
        on_chunk: StreamCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout: int = 300,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        stop: list[str] | None = None,
        presence_penalty: float | None = None,
        frequency_penalty: float | None = None,
        reasoning_effort: str | None = None,
        **kwargs,
    ) -> dict:
        sampler = _sampler_body(
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            stop=stop,
            presence_penalty=presence_penalty,
            frequency_penalty=frequency_penalty,
        )
        if streaming:
            return await self._complete_streaming(
                model,
                messages,
                tools=tools,
                on_chunk=on_chunk,
                cancel_event=cancel_event,
                timeout=timeout,
                sampler=sampler,
                reasoning_effort=reasoning_effort,
            )
        return await self._complete_nonstreaming(
            model,
            messages,
            tools=tools,
            timeout=timeout,
            sampler=sampler,
            reasoning_effort=reasoning_effort,
        )

    async def _complete_nonstreaming(
        self,
        model,
        messages,
        *,
        tools=None,
        timeout=300,
        sampler: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> dict:
        url = self._completions_url()
        body: dict = {
            "model": model,
            "messages": _prepare_messages(messages, self.inline_document_mime_types),
        }
        if sampler:
            body.update(sampler)
        if reasoning_effort is not None:
            # Only an explicit level is sent; None means "Default" and the
            # endpoint applies its own native default (#2319).
            body["reasoning_effort"] = reasoning_effort
        if tools:
            body["tools"] = canonicalize_tools(tools)

        log.debug("LLM request: model=%s, messages=%d, tools=%d", model, len(messages), len(tools) if tools else 0)

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                json=body,
                headers=self._headers(),
                timeout=timeout,
            )
        resp.raise_for_status()
        data = resp.json()

        choices = data.get("choices", [])
        if choices:
            choice = choices[0]
            message = choice.get("message", {})
            finish_reason = choice.get("finish_reason")
        else:
            message = {}
            finish_reason = FINISH_REASON_ERROR
        usage = data.get("usage")

        if usage:
            usage["cached_tokens"] = _cached_tokens(usage)
            log.debug(
                "LLM usage: prompt=%s, completion=%s, cached=%s",
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                usage.get("cached_tokens"),
            )
        log.debug(
            "LLM response: content=%s, tool_calls=%d, finish_reason=%s",
            bool(message.get("content")),
            len(message.get("tool_calls", [])),
            finish_reason,
        )

        tool_calls = message.get("tool_calls")
        if tool_calls:
            for tc in tool_calls:
                tc["id"] = _sanitize_tool_call_id(tc.get("id", ""))

        thinking = message.get("reasoning_content") or message.get("reasoning") or message.get("thinking") or None
        return {
            "content": message.get("content"),
            "thinking": thinking,
            "tool_calls": tool_calls,
            "role": "assistant",
            "usage": usage,
            "finish_reason": finish_reason,
        }

    async def _complete_streaming(
        self,
        model,
        messages,
        *,
        tools=None,
        on_chunk=None,
        cancel_event=None,
        timeout=300,
        sampler: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> dict:
        url = self._completions_url()
        body: dict = {
            "model": model,
            "messages": _prepare_messages(messages, self.inline_document_mime_types),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if sampler:
            body.update(sampler)
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if tools:
            body["tools"] = canonicalize_tools(tools)

        log.debug(
            "LLM streaming request: model=%s, messages=%d, tools=%d", model, len(messages), len(tools) if tools else 0
        )

        state = _StreamState(on_chunk)

        await run_with_retries(
            lambda: self._stream_one_attempt(url, body, timeout, cancel_event, state),
            has_output=lambda s: bool(s.content_parts or s.thinking_parts or s.tool_calls_in_progress),
            state=state,
            cancel_event=cancel_event,
            on_partial_error=_mark_interrupted,
        )

        return await state.finalize()

    async def _stream_one_attempt(self, url, body, timeout, cancel_event, state):
        """Execute a single streaming attempt, raising RetryableError on 429/5xx."""
        from httpx_sse import aconnect_sse

        async with httpx.AsyncClient() as client:
            async with aconnect_sse(
                client,
                "POST",
                url,
                json=body,
                headers=self._headers(),
                timeout=httpx.Timeout(timeout),
            ) as event_source:
                status = event_source.response.status_code
                if 400 <= status < 500 and status != 429:
                    error_body = (await event_source.response.aread()).decode(errors="replace")[:500]
                    raise Exception(f"LLM API error ({status}): {error_body}")
                if status == 429 or status >= 500:
                    error_body = (await event_source.response.aread()).decode(errors="replace")[:500]
                    retry_after = event_source.response.headers.get("retry-after")
                    raise RetryableError(status, error_body, retry_after)

                await self._consume_sse_events(event_source, cancel_event, state)

    async def _consume_sse_events(self, event_source, cancel_event, state):
        """Read SSE events and update streaming state."""
        async for event in event_source.aiter_sse():
            if cancel_event and cancel_event.is_set():
                log.info("LLM streaming cancelled by user")
                state.finish_reason = FINISH_REASON_CANCELLED
                break
            if event.data == "[DONE]":
                state.saw_done = True
                break

            event_type = getattr(event, "event", None)
            if event_type and event_type != "message":
                log.warning("LLM SSE event type=%s: %s", event_type, event.data[:500])

            try:
                chunk = json.loads(event.data)
            except json.JSONDecodeError:
                log.debug("LLM non-JSON SSE data: %s", event.data[:200])
                continue

            state.record_event(chunk)
            await state.process_chunk(chunk)

    async def embed(
        self,
        model: str,
        text: str,
        *,
        timeout: int = 30,
        **kwargs,
    ) -> list[float] | None:
        url = self._embeddings_url()
        body = {"model": model, "input": text}

        return await post_embedding(
            url=url,
            body=body,
            headers=self._headers,
            extract=_extract_openai_embedding,
            timeout=timeout,
            log_label="OpenAI-compatible embedding",
        )


def _extract_openai_embedding(data: dict) -> list[float]:
    """Pull the vector out of an OpenAI-compatible embeddings response.

    Raises (KeyError/IndexError) when the shape is unexpected; the shared
    transport treats that as a failure and returns ``None``.
    """
    return data["data"][0]["embedding"]


# ---------------------------------------------------------------------------
# Streaming helpers
# ---------------------------------------------------------------------------


def _cached_tokens(usage: dict | None) -> int:
    """Prompt cache-hit token count from an OpenAI-compatible usage dict.

    OpenAI reports it under ``prompt_tokens_details.cached_tokens``; providers
    that don't cache omit it. Returns 0 when absent (#480)."""
    if not usage:
        return 0
    details = usage.get("prompt_tokens_details") or {}
    return details.get("cached_tokens", 0) or 0


class _StreamState(StreamState):
    """Accumulates OpenAI-compatible streaming state across SSE events.

    Shared callback/diagnostic behavior comes from :class:`StreamState`
    (#1316); this subclass adds the OpenAI chunk-normalization path.
    """

    def __init__(self, on_chunk: StreamCallback | None = None):
        super().__init__(on_chunk)
        self.content_parts: list[str] = []
        self.thinking_parts: list[str] = []
        self.tool_calls_in_progress: dict = {}
        self.saw_done: bool = False

    async def process_chunk(self, chunk: dict):
        """Process a single parsed SSE chunk."""
        chunk_usage = chunk.get("usage")
        if chunk_usage:
            chunk_usage["cached_tokens"] = _cached_tokens(chunk_usage)
            self.usage = chunk_usage

        choices = chunk.get("choices", [])
        if not choices:
            if chunk.get("error"):
                self.finish_reason = FINISH_REASON_ERROR
            elif not chunk.get("usage"):
                log.debug("LLM chunk with no choices: %s", json.dumps(chunk)[:500])
            return

        finish_reason = choices[0].get("finish_reason")
        if finish_reason:
            self.finish_reason = finish_reason
            if finish_reason not in (FINISH_REASON_STOP, FINISH_REASON_TOOL_CALLS):
                log.warning("LLM finish_reason: %s", finish_reason)

        delta = choices[0].get("delta", {})

        # Thinking / reasoning content
        thinking = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
        if thinking:
            self.thinking_parts.append(thinking)
            await self.emit("thinking", thinking)

        # Text content
        text = delta.get("content")
        if text:
            self.content_parts.append(text)
            await self.emit("text", text)
        # Tool calls
        tc_deltas = delta.get("tool_calls")
        if tc_deltas:
            await self._process_tool_call_deltas(tc_deltas)

    async def _process_tool_call_deltas(self, tc_deltas: list):
        for tc_delta in tc_deltas:
            idx = tc_delta.get("index", 0)
            func = tc_delta.get("function", {})

            if idx not in self.tool_calls_in_progress:
                raw_id = tc_delta.get("id", f"call_{idx}")
                self.tool_calls_in_progress[idx] = {
                    "id": _sanitize_tool_call_id(raw_id),
                    "type": "function",
                    "function": {
                        "name": func.get("name", ""),
                        "arguments": func.get("arguments", ""),
                    },
                }
                if func.get("name"):
                    await self.emit(
                        "tool_call_start",
                        {
                            "index": idx,
                            "name": func["name"],
                        },
                    )
            else:
                args_delta = func.get("arguments", "")
                if args_delta:
                    self.tool_calls_in_progress[idx]["function"]["arguments"] += args_delta
                    await self.emit(
                        "tool_call_delta",
                        {
                            "index": idx,
                            "arguments_delta": args_delta,
                        },
                    )
                name_delta = func.get("name", "")
                if name_delta:
                    self.tool_calls_in_progress[idx]["function"]["name"] += name_delta

    async def finalize(self) -> dict:
        """Build the final response dict and emit closing events."""
        tool_calls = None
        if self.tool_calls_in_progress:
            tool_calls = [self.tool_calls_in_progress[i] for i in sorted(self.tool_calls_in_progress.keys())]
            for idx, tc in enumerate(tool_calls):
                await self.emit(
                    "tool_call_end",
                    {
                        "index": idx,
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    },
                )

        content = "".join(self.content_parts) or None
        thinking = "".join(self.thinking_parts) or None
        finish_reason = self.finish_reason
        if finish_reason is None:
            if self.saw_done:
                finish_reason = FINISH_REASON_STOP
            elif content or thinking or self.tool_calls_in_progress:
                finish_reason = FINISH_REASON_ERROR

        await self.emit("done", {"usage": self.usage})

        if self.usage:
            log.debug(
                "LLM streaming usage: prompt=%s, completion=%s",
                self.usage.get("prompt_tokens"),
                self.usage.get("completion_tokens"),
            )
        log.debug(
            "LLM streaming response: content=%s, tool_calls=%d, finish_reason=%s",
            bool(content),
            len(tool_calls) if tool_calls else 0,
            finish_reason,
        )

        self._log_empty_dump(content=content, thinking=thinking, tool_calls=self.tool_calls_in_progress)

        return {
            "content": content,
            "thinking": thinking,
            "tool_calls": tool_calls,
            "role": "assistant",
            "usage": self.usage,
            "finish_reason": finish_reason,
        }


def _mark_interrupted(state: _StreamState) -> None:
    """Mark a partially-received stream as errored so finalize reports it (#1313)."""
    state.finish_reason = FINISH_REASON_ERROR
