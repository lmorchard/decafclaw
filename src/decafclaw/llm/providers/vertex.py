"""Vertex AI Gemini provider — native REST API with ADC auth."""

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any, ClassVar

import httpx

from ...attachments import INLINE_DOCUMENT_MIME_TYPES
from ..embed import post_embedding
from ..inline_documents import degrade_file_data_parts
from ..retry import RetryableError, run_with_retries
from ..stream_state import StreamState
from ..types import (
    FINISH_REASON_ERROR,
    FINISH_REASON_LENGTH,
    FINISH_REASON_STOP,
    DiscoveredModel,
    ModelInfo,
    StreamCallback,
)
from ..vertex_docs import VertexModelsCache, refresh_vertex_models_cache

log = logging.getLogger(__name__)

_MAX_DIAGNOSTIC_EVENTS = 50

# Curated static fallback for model discovery (#1211). Vertex has no
# practical REST endpoint that lists Gemini models, so discovery returns
# this list instead of nothing. Chat + tools + context are reported for
# every entry; the third field marks whether the id is live-confirmed to
# be served. Retired ids are removed rather than kept disabled. Update as
# the Gemini lineup changes; flip confirmed=True only with live evidence
# the project serves the id. tests/test_model_catalog.py pins the current
# lineup and the retired-id exclusions.
_VERTEX_STATIC_MODELS: list[tuple[str, str, bool]] = [
    # (model id, owned_by label, live-confirmed)
    # Live-checked 2026-11-23 against this project's global endpoint.
    ("gemini-3.5-flash-lite", "Google", True),  # lightweight; retires 2027-07-21
    ("gemini-3.5-flash", "Google", True),  # retires 2027-05-19
    ("gemini-3.8-flash", "Google", True),  # retires 2027-09-02
    ("gemini-4-hydrogen", "Google", True),  # fast everyday; no retirement date
    ("gemini-4-carbon", "Google", True),  # no retirement date
    ("gemini-4-neon", "Google", True),  # no retirement date
    ("gemini-4-argon", "Google", True),  # retires 2027-10-13
]
_GEMINI_CONTEXT_WINDOW = 1_048_576

# Vertex's aiplatform metadata endpoint reports no token limits (verified
# 2026-11-25 across v1/v1beta1, publishers/google/models paths, @default,
# :getModel, and project-scoped variants — all return name/versionId/
# launchStage only). generativelanguage has inputTokenLimit but refuses
# service accounts. Google's model docs declare every Gemini 2.5 / 3 / 4
# model at 1M. Update when a family with a different window appears; the
# resolver warns loudly on a miss.
_VERTEX_CONTEXT_WINDOWS: dict[str, int] = {
    "gemini-4": 1_048_576,
    "gemini-3": 1_048_576,
    "gemini-2.5": 1_048_576,
}

# Curated thinking_level values per Google's verified model docs (#2319,
# fixtures in tests/fixtures/vertex_docs/). Exact model-id match — the docs
# enumerate levels per model, not per family. Only ids whose docs are
# committed as fixtures appear here; unknown ids stay () ("not enumerated"),
# which the UI renders as the standard effort ladder on a best-effort basis.
# Gemini 2.5-era ids are deliberately absent: they use ``thinking_budget``
# and reject ``thinking_level`` (HTTP 400). The docs-derived cache (#2320)
# supersedes this table when a usable scrape exists.
_VERTEX_THINKING_LEVELS: dict[str, tuple[str, ...]] = {
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-4-argon": ("low", "medium", "high"),
    "gemini-3.8-flash": ("low", "medium", "high"),
}

# Wire casing of the Vertex v1 ThinkingLevel enum: the docs publish the
# enum values as uppercase names (``MINIMAL``/``LOW``/``MEDIUM``/``HIGH``/
# ``XHIGH``), so the internal lowercase levels map onto those (#2319).
# ``max`` rides XHIGH (Vertex's ceiling); ``none`` has no Vertex equivalent
# — Gemini 3/4 cannot disable thinking — so it maps to None and sends
# nothing rather than risking a 400.
_VERTEX_THINKING_LEVEL_WIRE: dict[str, str] = {
    "minimal": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "XHIGH",
}


def _vertex_thinking_levels(model: str) -> tuple[str, ...]:
    """Curated thinking_level tuple for a Vertex model id, or () when unknown.

    Unknown does not mean "cannot think": ``_vertex_supports_thinking``
    reports the tri-state support separately. An empty tuple means "the
    provider does not enumerate levels for this id", so capability-aware
    UIs fall back to the standard effort ladder as best effort.
    """
    return _VERTEX_THINKING_LEVELS.get(model, ())


def _vertex_supports_thinking(model: str) -> bool | None:
    """Tri-state thinking support for a Vertex model id (#2319).

    True for the Gemini 3/4 families (every id thinks; levels may be
    enumerated per model) and for Gemini 2.5-era ids (thinking_budget);
    None for anything else, so an unknown id never blocks a capability.
    """
    if model.startswith(("gemini-4", "gemini-3", "gemini-2.5")):
        return True
    return None


def _vertex_thinking_wire_level(model: str, level: str | None) -> str | None:
    """Resolve an internal level to the Vertex wire enum value, or None.

    None (send nothing → native default) when: no level, a level Vertex
    has no equivalent for (``none``), or a model family that rejects
    ``thinkingLevel`` (Gemini 2.5-era uses ``thinking_budget``; passing
    ``thinking_level`` there returns 400). ``thinking_budget`` is never
    sent for Gemini 3/4 — Vertex rejects it on Gemini 4 (#2319).
    """
    if not level:
        return None
    wire = _VERTEX_THINKING_LEVEL_WIRE.get(level.lower())
    if wire is None:
        return None
    if not model.startswith(("gemini-3", "gemini-4")):
        return None
    return wire


def _vertex_default_context_window(model: str) -> int | None:
    """Longest-prefix match on the model id.

    ``gemini-3.8-flash``, ``gemini-3.1-pro-preview``, and ``gemini-4-argon``
    all resolve without a per-model entry.
    """
    best = ""
    for family in _VERTEX_CONTEXT_WINDOWS:
        if model.startswith(family) and len(family) > len(best):
            best = family
    return _VERTEX_CONTEXT_WINDOWS[best] if best else None


class VertexProvider:
    """Provider for Google Vertex AI Gemini models.

    Uses native Gemini REST API (not OpenAI-compat). ADC auth via google-auth.
    """

    # Vertex represents every globally verified inline document format as
    # `inlineData`: PDF round-tripped through the model returned its printed
    # text (#2255), and the text/* formats verified the same way (#2259).
    # Anything outside the candidate set degrades to a text placeholder at
    # translation time rather than risking a rejected request.
    inline_document_mime_types: ClassVar[frozenset[str]] = INLINE_DOCUMENT_MIME_TYPES

    def __init__(
        self,
        project: str,
        region: str = "us-central1",
        service_account_file: str = "",
        docs_cache_dir: Any = None,
    ):
        self.project = project
        self.region = region
        self._service_account_file = service_account_file
        self._credentials = None
        # Agent data directory (``data/{agent_id}``). When set, discovery
        # prefers the docs-derived capability cache in this directory
        # (``vertex_models_cache.json``, #2320) over the static list;
        # None keeps the static-only behavior.
        self._docs_cache_dir = Path(docs_cache_dir) if docs_cache_dir else None

    async def _get_token(self) -> str:
        """Get a valid access token, refreshing if needed.

        Auth priority:
        1. Service account JSON key file (if configured)
        2. ADC (gcloud auth application-default login, GOOGLE_APPLICATION_CREDENTIALS, etc.)

        Token refresh is run in a thread to avoid blocking the event loop.
        """
        import google.auth
        import google.auth.transport.requests

        if self._credentials is None:
            if self._service_account_file:
                from google.oauth2 import service_account

                self._credentials = service_account.Credentials.from_service_account_file(
                    self._service_account_file,
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
            else:
                self._credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
        if not self._credentials.valid:
            await asyncio.to_thread(
                self._credentials.refresh,
                google.auth.transport.requests.Request(),
            )
        return self._credentials.token

    def _base_url(self, model: str) -> str:
        # "global" is a location, not a regional host prefix — there is no
        # global-aiplatform.googleapis.com. Google serves it from the bare host.
        host = "aiplatform.googleapis.com" if self.region == "global" else f"{self.region}-aiplatform.googleapis.com"
        return f"https://{host}/v1/projects/{self.project}/locations/{self.region}/publishers/google/models/{model}"

    async def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {await self._get_token()}",
        }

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
        google_search: bool = False,
        reasoning_effort: str | None = None,
        **kwargs,
    ) -> dict:
        generation_config = _generation_config(
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            stop=stop,
            thinking_level=_vertex_thinking_wire_level(model, reasoning_effort),
        )
        if streaming:
            return await self._complete_streaming(
                model,
                messages,
                tools=tools,
                on_chunk=on_chunk,
                cancel_event=cancel_event,
                timeout=timeout,
                generation_config=generation_config,
                google_search=google_search,
            )
        return await self._complete_nonstreaming(
            model,
            messages,
            tools=tools,
            timeout=timeout,
            generation_config=generation_config,
            google_search=google_search,
        )

    async def _complete_nonstreaming(
        self,
        model,
        messages,
        *,
        tools=None,
        timeout=300,
        generation_config: dict | None = None,
        google_search: bool = False,
    ) -> dict:
        url = f"{self._base_url(model)}:generateContent"
        body = _build_request_body(
            messages,
            tools,
            generation_config=generation_config,
            inline_document_mime_types=self.inline_document_mime_types,
            google_search=google_search,
        )

        log.debug("Vertex request: model=%s, messages=%d, tools=%d", model, len(messages), len(tools) if tools else 0)
        log.debug("Vertex request body: %s", json.dumps(body)[:2000])

        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                json=body,
                headers=await self._headers(),
                timeout=timeout,
            )
        resp.raise_for_status()
        data = resp.json()

        log.debug("Vertex response: %s", json.dumps(data)[:2000])
        return _parse_response(data)

    async def _complete_streaming(
        self,
        model,
        messages,
        *,
        tools=None,
        on_chunk=None,
        cancel_event=None,
        timeout=300,
        generation_config: dict | None = None,
        google_search: bool = False,
    ) -> dict:
        url = f"{self._base_url(model)}:streamGenerateContent?alt=sse"
        body = _build_request_body(
            messages,
            tools,
            generation_config=generation_config,
            inline_document_mime_types=self.inline_document_mime_types,
            google_search=google_search,
        )

        log.debug(
            "Vertex streaming request: model=%s, messages=%d, tools=%d",
            model,
            len(messages),
            len(tools) if tools else 0,
        )
        log.debug("Vertex request body: %s", json.dumps(body)[:2000])

        state = _VertexStreamState(on_chunk)

        await run_with_retries(
            lambda: self._stream_one_attempt(url, body, timeout, cancel_event, state),
            has_output=lambda s: bool(s.all_text_parts or s.all_thinking_parts) or s.tool_calls_seen > 0,
            state=state,
            cancel_event=cancel_event,
            label="Vertex",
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
                headers=await self._headers(),
                timeout=httpx.Timeout(timeout),
            ) as event_source:
                status = event_source.response.status_code
                if 400 <= status < 500 and status != 429:
                    error_body = (await event_source.response.aread()).decode(errors="replace")[:500]
                    raise Exception(f"Vertex API error ({status}): {error_body}")
                if status == 429 or status >= 500:
                    error_body = (await event_source.response.aread()).decode(errors="replace")[:500]
                    retry_after = event_source.response.headers.get("retry-after")
                    raise RetryableError(status, error_body, retry_after)

                await self._consume_sse_events(event_source, cancel_event, state)

    async def _consume_sse_events(self, event_source, cancel_event, state):
        """Read SSE events and update streaming state."""
        async for event in event_source.aiter_sse():
            if cancel_event and cancel_event.is_set():
                log.info("Vertex streaming cancelled")
                break
            if event.data == "[DONE]":
                break

            try:
                chunk = json.loads(event.data)
            except json.JSONDecodeError:
                log.debug("Vertex non-JSON SSE: %s", event.data[:200])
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
        url = f"{self._base_url(model)}:predict"
        body = {"instances": [{"content": text}]}

        return await post_embedding(
            url=url,
            body=body,
            headers=self._headers,
            extract=_extract_vertex_embedding,
            timeout=timeout,
            log_label="Vertex embedding",
        )

    async def get_model_info(
        self,
        model: str,
        *,
        timeout: int = 30,
        **kwargs: Any,
    ) -> ModelInfo | None:
        """Vertex publishes no token limits in any reachable endpoint.

        Returning ``None`` (the Protocol's "unsupported" value) is the
        contract. The old implementation GET a URL that 404s, which the
        resolver negatively cached as a failure. ``default_context_window``
        supplies the family fallback.
        """
        return None

    def default_context_window(self, model: str) -> int | None:
        """Family-keyed fallback for a provider that will not report a limit."""
        return _vertex_default_context_window(model)

    async def discover_models(self, *, timeout: int = 30) -> list[DiscoveredModel]:
        """Return models from the docs-derived cache when usable (#2320).

        Vertex has no practical REST endpoint that lists Gemini models, so
        capability metadata is derived from Google's official ``.md.txt``
        docs instead (see ``llm/vertex_docs.py``). The cache is TTL-gated
        and fail-open: a fetch or parse failure keeps the previous cache,
        and with no usable cache discovery reports the curated static
        fallback (``_VERTEX_STATIC_MODELS``) rather than failing or
        returning an untyped catalog.
        """
        cache: VertexModelsCache | None = None
        if self._docs_cache_dir is not None:
            cache = await refresh_vertex_models_cache(self._docs_cache_dir, timeout=timeout)
        if cache is not None and cache.models:
            return _discovered_from_docs_cache(cache)
        return _static_discovered_models()


def _static_discovered_models() -> list[DiscoveredModel]:
    """The curated static Gemini list (#1211), the pre-#2320 discovery result.

    Carries curated thinking capability from ``_VERTEX_THINKING_LEVELS``
    (#2319) so the capability-aware UI works without a docs-cache scrape.
    """
    return [
        DiscoveredModel(
            id=model_id,
            chat=True,
            tools=True,
            context_window_size=_GEMINI_CONTEXT_WINDOW,
            owned_by=owned_by,
            confirmed=confirmed,
            reasoning=_vertex_supports_thinking(model_id),
            thinking_levels=_vertex_thinking_levels(model_id),
        )
        for model_id, owned_by, confirmed in _VERTEX_STATIC_MODELS
    ]


def _context_window_for(cache: VertexModelsCache, model_id: str) -> int:
    """Cached window first, then the family fallback, then the Gemini default."""
    model = cache.models.get(model_id)
    if model is not None and model.context_window:
        return model.context_window
    return _vertex_default_context_window(model_id) or _GEMINI_CONTEXT_WINDOW


def _discovered_from_docs_cache(cache: VertexModelsCache) -> list[DiscoveredModel]:
    """Build discovery results from the docs-derived cache.

    Static-list ids keep their live-confirmed status (the project verified
    them against its own endpoint) and gain cached capability metadata.
    Docs-only models join the list unconfirmed, so they land disabled by
    default and the user opts in — an official listing is not a live
    confirmation that this project serves the id.
    """
    out: list[DiscoveredModel] = []
    seen: set[str] = set()
    for model_id, owned_by, confirmed in _VERTEX_STATIC_MODELS:
        seen.add(model_id)
        model = cache.models.get(model_id)
        out.append(
            DiscoveredModel(
                id=model_id,
                chat=True,
                tools=True,
                context_window_size=_context_window_for(cache, model_id),
                owned_by=owned_by,
                confirmed=confirmed,
                input_modalities=model.input_modalities if model else (),
                reasoning=model.supports_thinking if model else None,
                thinking_levels=model.thinking_levels if model else (),
            )
        )
    for model_id in sorted(cache.models):
        if model_id in seen:
            continue
        model = cache.models[model_id]
        out.append(
            DiscoveredModel(
                id=model_id,
                chat=True,
                tools=model.supports_function_calling,
                context_window_size=_context_window_for(cache, model_id),
                owned_by="Google",
                confirmed=False,
                input_modalities=model.input_modalities,
                reasoning=model.supports_thinking,
                thinking_levels=model.thinking_levels,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Translation helpers (shared by the streaming and non-streaming paths; the
# thought-signature helper is also used when building request bodies)
# ---------------------------------------------------------------------------


def _finish_reason(raw: Any) -> str | None:
    """Map a Gemini ``finishReason`` to the internal finish reason.

    ``MAX_TOKENS`` and ``STOP`` map to their canonical values; any other
    non-empty value is lower-cased and passed through. An absent or empty
    reason maps to ``None`` so callers can keep a previously seen value.
    """
    if raw == "MAX_TOKENS":
        return FINISH_REASON_LENGTH
    elif raw == "STOP":
        return FINISH_REASON_STOP
    elif raw:
        return raw.lower()
    else:
        return None


def _thought_signature(outer: dict, inner: dict) -> str | None:
    """Resolve a thought signature from an outer dict and its nested call.

    Gemini has reported the signature in both camel and snake case, on either
    the outer dict (a content part or a tool call) or the nested call
    (functionCall / function). Check all four spellings: outer before inner,
    camel before snake.
    """
    return (
        outer.get("thoughtSignature")
        or outer.get("thought_signature")
        or inner.get("thoughtSignature")
        or inner.get("thought_signature")
    )


def _tool_call_from_fc(fc: dict) -> dict:
    """Build an internal tool-call dict from a Gemini ``functionCall``.

    Carries the thought signature (if present) onto the tool call so it can
    be echoed back on the next request.
    """
    tc = {
        "id": f"call_{uuid.uuid4().hex[:12]}",
        "type": "function",
        "function": {
            "name": fc.get("name", ""),
            "arguments": json.dumps(fc.get("args", {})),
        },
    }
    sig = fc.get("thought_signature") or fc.get("thoughtSignature")
    if sig:
        tc["thought_signature"] = sig
    return tc


# ---------------------------------------------------------------------------
# Grounding citations
# ---------------------------------------------------------------------------


def _merge_grounding_citations(target: list[dict], metadata: dict | None) -> None:
    """Append unique web/retrieved-context sources from ``groundingMetadata``.

    Gemini reports sources per chunk while streaming, so callers accumulate
    into one list. Entries are keyed by URI; the title falls back through the
    provider's ``title``/``domain`` fields so a source always has a label.
    """
    if not isinstance(metadata, dict):
        return
    seen = {citation.get("uri") for citation in target}
    for chunk in metadata.get("groundingChunks") or []:
        if not isinstance(chunk, dict):
            continue
        for key in ("web", "retrievedContext"):
            source = chunk.get(key)
            if not isinstance(source, dict):
                continue
            uri = source.get("uri")
            if not uri or uri in seen:
                continue
            seen.add(uri)
            target.append(
                {
                    "uri": uri,
                    "title": source.get("title") or source.get("domain") or uri,
                }
            )


# ---------------------------------------------------------------------------
# Streaming state
# ---------------------------------------------------------------------------


class _VertexStreamState(StreamState):
    """Accumulates Gemini streaming state across SSE events.

    Shared callback/diagnostic behavior comes from :class:`StreamState`
    (#1316); this subclass adds the Gemini chunk-normalization path.
    """

    def __init__(self, on_chunk: StreamCallback | None = None):
        super().__init__(on_chunk)
        self.all_text_parts: list[str] = []
        self.all_thinking_parts: list[str] = []
        self.all_tool_calls: list[dict] = []
        self.tool_calls_seen = 0
        self.candidates_seen = 0
        self.citations: list[dict] = []

    async def process_chunk(self, chunk: dict):
        """Process a single Gemini streaming chunk."""
        log.debug("Vertex chunk: %s", json.dumps(chunk)[:1000])

        # Extract usage
        chunk_usage = chunk.get("usageMetadata")
        if chunk_usage:
            self.usage = {
                "prompt_tokens": chunk_usage.get("promptTokenCount", 0),
                "completion_tokens": chunk_usage.get("candidatesTokenCount", 0),
                "total_tokens": chunk_usage.get("totalTokenCount", 0),
                "cached_tokens": chunk_usage.get("cachedContentTokenCount", 0),
            }

        # Grounding metadata rides a candidate (or, defensively, the top-level
        # response) when googleSearch is enabled; accumulate sources once per
        # stream.
        candidates = chunk.get("candidates", [])
        _merge_grounding_citations(self.citations, chunk.get("groundingMetadata"))
        for candidate in candidates:
            if isinstance(candidate, dict):
                _merge_grounding_citations(self.citations, candidate.get("groundingMetadata"))

        if not candidates:
            return
        self.candidates_seen += 1

        # A chunk without a finishReason must not clobber an earlier one.
        mapped = _finish_reason(candidates[0].get("finishReason"))
        if mapped is not None:
            self.finish_reason = mapped

        parts = candidates[0].get("content", {}).get("parts", [])

        # Gemini sends incremental text per chunk — emit directly
        chunk_text = ""
        chunk_thinking = ""
        chunk_tool_calls = []
        for part in parts:
            if part.get("thought") is True:
                chunk_thinking += part.get("text", "")
            elif "text" in part:
                chunk_text += part["text"]
            elif "functionCall" in part:
                fc = dict(part["functionCall"])
                sig = _thought_signature(part, fc)
                if sig:
                    fc["thought_signature"] = sig
                chunk_tool_calls.append(fc)

        if chunk_thinking:
            self.all_thinking_parts.append(chunk_thinking)
            await self.emit("thinking", chunk_thinking)

        if chunk_text:
            self.all_text_parts.append(chunk_text)
            await self.emit("text", chunk_text)
        # Tool calls arrive as complete calls (not deltas like OpenAI)
        for i, fc in enumerate(chunk_tool_calls):
            idx = self.tool_calls_seen + i
            args_json = json.dumps(fc.get("args", {}))
            await self.emit("tool_call_start", {"index": idx, "name": fc["name"]})
            await self.emit("tool_call_delta", {"index": idx, "arguments_delta": args_json})
            await self.emit("tool_call_end", {"index": idx, "name": fc["name"], "arguments": args_json})
        self.all_tool_calls.extend(chunk_tool_calls)
        self.tool_calls_seen += len(chunk_tool_calls)

    async def finalize(self) -> dict:
        """Build the final response dict and emit closing events."""
        content = "".join(self.all_text_parts) or None
        thinking = "".join(self.all_thinking_parts) or None
        tool_calls = None
        if self.all_tool_calls:
            tool_calls = [_tool_call_from_fc(fc) for fc in self.all_tool_calls]

        finish_reason = self.finish_reason
        if finish_reason is None:
            if content or thinking or tool_calls:
                finish_reason = FINISH_REASON_STOP
            elif self.candidates_seen == 0:
                # No candidate was ever delivered (e.g. safety-blocked) — classify
                # like _parse_response does for an empty response (#1325).
                finish_reason = FINISH_REASON_ERROR

        await self.emit("done", {"usage": self.usage})

        self._log_empty_dump(content=content, thinking=thinking, tool_calls=tool_calls)

        return {
            "content": content,
            "thinking": thinking,
            "tool_calls": tool_calls,
            "role": "assistant",
            "usage": self.usage,
            "finish_reason": finish_reason,
            "citations": list(self.citations) or None,
        }


# ---------------------------------------------------------------------------
# Tool schema normalization
# ---------------------------------------------------------------------------
#
# Vertex's FunctionDeclaration carries the parameter schema in one of two
# fields (see ``_build_request_body``):
#
#   ``parameters``           — $ref GoogleCloudAiplatformV1Schema, a 25-field
#                              OpenAPI-3.0-ish proto. Unknown keys are rejected
#                              with HTTP 400 ``Unknown name "X"``, which is why
#                              this file used to carry a growing denylist.
#   ``parametersJsonSchema`` — typed ``any``, "in JSON Schema format". Accepts
#                              the constructs the proto rejects: ``const``,
#                              ``oneOf``/``allOf``, ``exclusiveMinimum``,
#                              ``not``, ``$schema``, boolean ``items``,
#                              list-valued ``type``, ``prefixItems``, …
#
# We emit ``parametersJsonSchema`` (#2254). That retires the denylist and its
# transforms — but it also means Google validates *nothing* about the schema,
# so the checks below and the discovery-doc guard in
# ``tests/test_vertex_schema_contract.py`` are the only things catching a
# malformed declaration.
#
# Only three transformations remain load-bearing. They are about Vertex's
# *dialect* and a hard ref restriction, not about which keywords are allowed:
#
#   1. ``$defs``/``definitions`` -> root ``defs``, and ``$ref`` -> ``ref``.
#      Vertex's Schema type has neither ``$defs`` nor ``$ref``; it uses a
#      root-only ``defs`` map and ``ref: "#/defs/Name"``.
#   2. Required-field reference cycles are cut. Vertex accepts a ref loop only
#      when it flows through an optional or nullable property, or a
#      potentially-zero-length array. A loop through ``additionalProperties``
#      or a required property fails the entire request.
#   3. Refs Vertex cannot resolve are dropped and reported. Keeping one makes
#      the request fail; dropping it leaves the parameter unconstrained.

# Vertex allows ``defs`` only at the root of a schema.
_VERTEX_DEFS_KEY = "defs"
_VERTEX_REF_KEY = "ref"

# Which keywords hold schemas, and how. One table, because getting this wrong
# silently skips subtrees (and a skipped subtree is a 400 at request time).
_SCHEMA_MAP_KEYS = frozenset({"properties", "patternProperties", "$defs", "definitions"})
_SCHEMA_NODE_KEYS = frozenset(
    {
        "items",
        "additionalProperties",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "unevaluatedProperties",
        "unevaluatedItems",
        "contentSchema",
        "additionalItems",
    }
)
_SCHEMA_LIST_KEYS = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})

# Stands in for a reference that closes a required-field cycle: the outer
# shape still reaches the model, only the looping edge is dropped.
_RECURSIVE_STUB = "recursive; nested structure elided"

_REF_PREFIXES = ("#/defs/", "#/$defs/", "#/definitions/")


def _ref_name(ref: str) -> str | None:
    """Return the definition name a local ref points at, else ``None``."""
    for prefix in _REF_PREFIXES:
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return None


def _map_schema_children(node: dict, visit) -> dict:
    """Rebuild ``node``, passing each schema-valued child through ``visit``.

    Non-schema values (``description``, ``enum``, …) are copied untouched.
    """
    out: dict = {}
    for key, value in node.items():
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            out[key] = {sub_key: visit(sub) for sub_key, sub in value.items()}
        elif key in _SCHEMA_NODE_KEYS:
            out[key] = visit(value)
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            out[key] = [visit(item) for item in value]
        else:
            out[key] = value
    return out


def _collect_refs(node: object) -> set[str]:
    """Every local definition name referenced inside a schema subtree."""
    found: set[str] = set()
    if isinstance(node, list):
        for item in node:
            found |= _collect_refs(item)
        return found
    if not isinstance(node, dict):
        return found

    ref = node.get("$ref") or node.get(_VERTEX_REF_KEY)
    if isinstance(ref, str):
        name = _ref_name(ref)
        if name:
            found.add(name)
    for key, value in node.items():
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            for sub in value.values():
                found |= _collect_refs(sub)
        elif key in _SCHEMA_NODE_KEYS:
            found |= _collect_refs(value)
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            found |= _collect_refs(value)
    return found


def _is_nullable(node: object) -> bool:
    """True when a schema admits ``null`` (so a ref through it is optional)."""
    if not isinstance(node, dict):
        return False
    type_value = node.get("type")
    if type_value == "null":
        return True
    if isinstance(type_value, list) and "null" in type_value:
        return True
    if node.get("nullable") is True:
        return True
    return False


def _required_refs(node: object, defs: dict) -> set[str]:
    """Refs reachable from ``node`` along *required* paths only.

    Vertex refuses a ref loop only when it cannot be satisfied without
    recursing forever. A loop is therefore unsafe only if every step on it is
    mandatory: a required property, an ``additionalProperties`` map, a
    ``minItems``-bounded array body, or a non-nullable union branch. Optional
    properties, nullable branches, and potentially-empty arrays make the loop
    satisfiable, so Vertex accepts them and cutting them would discard real
    structure for nothing.
    """
    found: set[str] = set()

    def walk(current: object) -> None:
        if isinstance(current, list):
            for item in current:
                walk(item)
            return
        if not isinstance(current, dict):
            return

        ref = current.get("$ref") or current.get(_VERTEX_REF_KEY)
        if isinstance(ref, str):
            name = _ref_name(ref)
            if name:
                found.add(name)

        required = current.get("required")
        required_names = set(required) if isinstance(required, list) else set()
        for name, sub in (current.get("properties") or {}).items():
            if name in required_names:
                walk(sub)

        # An unrestricted map still has to hold a value, so it cannot be empty.
        if isinstance(current.get("additionalProperties"), dict):
            walk(current["additionalProperties"])

        # Array bodies are only mandatory when a minimum length forces entries.
        min_items = current.get("minItems")
        if isinstance(min_items, int) and min_items > 0 and isinstance(current.get("items"), dict):
            walk(current["items"])

        if isinstance(current.get("allOf"), list):
            for branch in current["allOf"]:
                walk(branch)

        for key in ("anyOf", "oneOf"):
            branches = current.get(key)
            if isinstance(branches, list) and not any(_is_nullable(b) for b in branches):
                for branch in branches:
                    walk(branch)

        # `prefixItems` positions are forced by `minItems`, handled above.

    walk(node)
    return found


def _unsafe_cycles(defs: dict) -> set[str]:
    """Definitions sitting on a *required-path* reference cycle.

    Only these need cutting. A cycle that passes through an optional or
    nullable edge is legal to Vertex and is left untouched.
    """
    reachable = {name: _required_refs(body, defs) & set(defs) for name, body in defs.items()}
    unsafe: set[str] = set()
    for start in defs:
        seen: set[str] = set()
        queue = [start]
        while queue:
            for nxt in reachable.get(queue.pop(), ()):
                if nxt == start:
                    unsafe.add(start)
                    queue.clear()
                    break
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
    return unsafe


def _cut_cycles(node: object, active: frozenset[str]) -> object:
    """Replace refs that would close a required-path cycle with a stub.

    ``active`` is the chain of defs being expanded on the current path. Only
    required-path children are followed, so an optional or nullable loop keeps
    its real structure and is left for Vertex to accept.
    """
    if isinstance(node, list):
        return [_cut_cycles(item, active) for item in node]
    if not isinstance(node, dict):
        return node

    ref = node.get("$ref") or node.get(_VERTEX_REF_KEY)
    if isinstance(ref, str):
        resolved = _ref_name(ref)
        if resolved is not None and resolved in active:
            base = node.get("description")
            stub: dict = {"type": "object", "description": _RECURSIVE_STUB}
            if isinstance(base, str) and base and base != _RECURSIVE_STUB:
                stub["description"] = f"{base}; {_RECURSIVE_STUB}"
            return stub

    # Extend the resolution path only when this node actually references a def,
    # so a sibling subtree is not mistaken for a loop.
    inner = active
    if isinstance(ref, str):
        resolved = _ref_name(ref)
        if resolved is not None:
            inner = active | {resolved}
    out: dict = {}
    required = node.get("required")
    required_names = set(required) if isinstance(required, list) else set()

    for key, value in node.items():
        if key == "properties" and isinstance(value, dict):
            out[key] = {
                sub_key: (_cut_cycles(sub, inner) if sub_key in required_names else sub)
                for sub_key, sub in value.items()
            }
        elif key == "additionalProperties" and isinstance(value, dict):
            out[key] = _cut_cycles(value, inner)
        elif key == "items" and isinstance(value, dict):
            min_items = node.get("minItems")
            out[key] = _cut_cycles(value, inner) if isinstance(min_items, int) and min_items > 0 else value
        elif key == "allOf" and isinstance(value, list):
            out[key] = [_cut_cycles(item, inner) for item in value]
        elif key in ("anyOf", "oneOf") and isinstance(value, list):
            if any(_is_nullable(branch) for branch in value):
                out[key] = value
            else:
                out[key] = [_cut_cycles(item, inner) for item in value]
        else:
            out[key] = value
    return out


def _relocate_defs(schema: dict) -> tuple[dict, list[str]]:
    """Move every ``$defs``/``definitions`` map to Vertex's root ``defs``.

    ``defs`` is root-only, so nested definition blocks are hoisted and renamed
    when a name would collide. Refs are rewritten to ``#/defs/<name>``.
    Returns ``(schema, diagnostics)``; the input is not mutated.
    """
    diags: list[str] = []
    hoisted: dict[str, object] = {}
    counter = 0

    def walk(node: object, renames: dict[str, str]) -> object:
        nonlocal counter
        if isinstance(node, list):
            return [walk(item, renames) for item in node]
        if not isinstance(node, dict):
            return node

        # Hoist this node's definition blocks first, so refs elsewhere in the
        # tree can be rewritten against the final name table.
        local = renames
        for block_key in ("$defs", "definitions"):
            block = node.get(block_key)
            if not isinstance(block, dict):
                continue
            local = dict(renames)
            for name, body in block.items():
                if name in hoisted and body != hoisted[name]:
                    counter += 1
                    unique = f"{name}__{counter}"
                    diags.append(f"hoisted colliding definition {name!r} as {unique!r}")
                    local[name] = unique
                    hoisted[unique] = walk(body, local)
                else:
                    hoisted[name] = walk(body, local)

        out: dict = {}
        for key, value in node.items():
            if key in ("$defs", "definitions"):
                continue
            if key in ("$ref", _VERTEX_REF_KEY) and isinstance(value, str):
                name = _ref_name(value)
                if name is None:
                    out[_VERTEX_REF_KEY] = value
                else:
                    target = local.get(name, name)
                    out[_VERTEX_REF_KEY] = f"#/{_VERTEX_DEFS_KEY}/{target}"
            elif key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
                out[key] = {sub_key: walk(sub, local) for sub_key, sub in value.items()}
            elif key in _SCHEMA_NODE_KEYS:
                out[key] = walk(value, local)
            elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
                out[key] = [walk(item, local) for item in value]
            else:
                out[key] = value
        return out

    root = walk(schema, {})
    if not isinstance(root, dict):
        # walk() returns the input unchanged for a non-dict schema; callers
        # only pass dicts, so this is a defensive fallback rather than a path.
        return dict(schema), diags
    if isinstance(schema.get(_VERTEX_DEFS_KEY), dict):
        diags.append("input already used Vertex 'defs'; merged into root defs")
    if hoisted:
        root[_VERTEX_DEFS_KEY] = hoisted
    return root, diags


def _prune_defs(schema: dict) -> dict:
    """Drop definitions nothing reaches, including ones orphaned by cycle cuts."""
    defs = schema.get(_VERTEX_DEFS_KEY)
    if not isinstance(defs, dict) or not defs:
        return schema

    body = {k: v for k, v in schema.items() if k != _VERTEX_DEFS_KEY}
    reachable: set[str] = set()
    queue = list(_collect_refs(body))
    while queue:
        name = queue.pop()
        if name in reachable or name not in defs:
            continue
        reachable.add(name)
        queue.extend(_collect_refs(defs[name]) - reachable)

    pruned = dict(schema)
    kept = {name: value for name, value in defs.items() if name in reachable}
    if kept:
        pruned[_VERTEX_DEFS_KEY] = kept
    else:
        pruned.pop(_VERTEX_DEFS_KEY, None)
    return pruned


def _external_refs(schema: dict) -> list[str]:
    """Diagnostics for refs Vertex cannot resolve."""
    defs = schema.get(_VERTEX_DEFS_KEY) or {}
    diags: list[str] = []

    def walk(node: object, path: str) -> None:
        if isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")
            return
        if not isinstance(node, dict):
            return
        ref = node.get(_VERTEX_REF_KEY) or node.get("$ref")
        if isinstance(ref, str):
            name = _ref_name(ref)
            where = path or "schema"
            if name is None:
                diags.append(f"{where}: dropped non-local ref {ref!r}; parameter left unconstrained")
            elif name not in defs:
                diags.append(f"{where}: ref {ref!r} has no matching def; parameter left unconstrained")
        for key, value in node.items():
            if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
                for sub_key, sub in value.items():
                    walk(sub, f"{path}.{key}.{sub_key}".strip("."))
            elif key in _SCHEMA_NODE_KEYS:
                walk(value, f"{path}.{key}".strip("."))
            elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
                for index, item in enumerate(value):
                    walk(item, f"{path}.{key}[{index}]".strip("."))

    walk(schema, "")
    return diags


def _drop_unresolvable_refs(schema: dict) -> dict:
    """Remove refs Vertex cannot resolve, keeping sibling keys as prose.

    The parameter stays present but unconstrained, rather than vanishing or
    failing the request.
    """
    defs = schema.get(_VERTEX_DEFS_KEY) or {}

    def walk(node: object) -> object:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node

        ref = node.get(_VERTEX_REF_KEY) or node.get("$ref")
        kept = node
        if isinstance(ref, str):
            name = _ref_name(ref)
            if name is None or name not in defs:
                kept = {k: v for k, v in node.items() if k not in (_VERTEX_REF_KEY, "$ref")}
        return _map_schema_children(kept, walk)

    result = _map_schema_children(schema, walk)
    if _VERTEX_DEFS_KEY in schema and _VERTEX_DEFS_KEY not in result:
        result[_VERTEX_DEFS_KEY] = schema[_VERTEX_DEFS_KEY]
    return result


def _normalize_tool_schema(schema: dict) -> tuple[dict, list[str]]:
    """Produce the ``parametersJsonSchema`` value Vertex accepts.

    Vertex takes full JSON Schema here, so this deliberately does **not**
    remove keywords. It rewrites the dialect (``defs``/``ref``) and removes the
    ref shapes Vertex refuses outright:

    - definition blocks are relocated to a root ``defs`` map;
    - required-field reference cycles are cut to a stub;
    - refs Vertex cannot resolve are dropped and reported.

    Returns ``(schema, diagnostics)``. The canonical registry schema is never
    mutated: every returned value is freshly constructed.
    """
    relocated, diags = _relocate_defs(schema)

    defs = relocated.get(_VERTEX_DEFS_KEY)
    if isinstance(defs, dict) and defs:
        unsafe = _unsafe_cycles(defs)
        if unsafe:
            cut_defs = dict(defs)
            for name in unsafe:
                cut_defs[name] = _cut_cycles(defs[name], frozenset({name}))
            relocated = dict(relocated)
            relocated[_VERTEX_DEFS_KEY] = cut_defs
            diags.append(
                "cut required-field reference cycle(s): "
                + ", ".join(sorted(unsafe))
                + " (looping edge replaced with a stub)"
            )

    diags.extend(_external_refs(relocated))
    cleaned = _drop_unresolvable_refs(relocated)
    return _prune_defs(cleaned), diags


# Tool names whose schema adaptations have already been warned about. Bounded by
# the number of distinct tool names; keeps per-request re-normalization from
# spamming the log with the same material transformation (#1147).
_warned_adaptations: set[str] = set()


def _log_schema_diagnostics(tool_name: str, diags: list[str]) -> None:
    """Report material schema transformations once per tool (then at debug)."""
    for diag in diags:
        if tool_name not in _warned_adaptations:
            log.warning("Vertex schema adaptation, tool %s: %s", tool_name, diag)
        else:
            log.debug("Vertex schema adaptation, tool %s: %s", tool_name, diag)
    if diags:
        _warned_adaptations.add(tool_name)


def _content_to_parts(content, supported: frozenset[str] = INLINE_DOCUMENT_MIME_TYPES) -> list[dict]:
    """Convert message content (string or multimodal list) to Vertex parts.

    Handles both plain string content and the OpenAI multimodal format
    produced by resolve_attachments: [{"type": "text", ...}, {"type": "image_url", ...}].
    `file_data` parts outside `supported` degrade to text placeholders so the
    caller's declared provider capability, not the global candidate set, drives
    translation (#2259).
    """
    if not content:
        return []
    if isinstance(content, str):
        return [{"text": content}]
    # Multimodal list (from resolve_attachments)
    parts = []
    for item in degrade_file_data_parts(content, supported):
        item_type = item.get("type", "")
        if item_type == "text":
            text = item.get("text", "")
            if text:
                parts.append({"text": text})
        elif item_type == "image_url":
            data_url = item.get("image_url", {}).get("url", "")
            # Parse data:mime;base64,payload
            if data_url.startswith("data:") and ";base64," in data_url:
                header, payload = data_url.split(";base64,", 1)
                mime_type = header[len("data:") :]
                parts.append(
                    {
                        "inlineData": {"mimeType": mime_type, "data": payload},
                    }
                )
            else:
                log.warning("Unsupported image_url format (not a data URI), skipping")
        elif item_type == "file_data":
            file_data = item.get("file_data", {})
            data_url = file_data.get("data", "")
            mime_type = file_data.get("mime_type", "application/octet-stream")
            # Vertex carries any non-image payload (PDF included) as inlineData.
            if data_url.startswith("data:") and ";base64," in data_url:
                _, payload = data_url.split(";base64,", 1)
                parts.append({"inlineData": {"mimeType": mime_type, "data": payload}})
            else:
                log.warning("Unsupported file_data payload (not a data URI), skipping")
    return parts


def _generation_config(
    *,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    stop: list[str] | None = None,
    thinking_level: str | None = None,
) -> dict:
    """Map per-call sampler overrides to Gemini generationConfig fields.

    ``thinking_level`` is the already-wire-cased enum value (see
    ``_vertex_thinking_wire_level``); None means "Default" — the field is
    omitted entirely so Vertex applies its native per-model default. Gemini
    3/4 only: ``thinking_budget`` is never sent (Vertex rejects it there),
    and Gemini 2.5-era models reject ``thinkingLevel`` with a 400, so
    ``_vertex_thinking_wire_level`` returns None for those families (#2319).
    """
    config: dict = {}
    if temperature is not None:
        config["temperature"] = temperature
    if top_p is not None:
        config["topP"] = top_p
    if max_tokens is not None:
        config["maxOutputTokens"] = max_tokens
    if stop is not None:
        config["stopSequences"] = list(stop)
    if thinking_level is not None:
        config["thinkingConfig"] = {"thinkingLevel": thinking_level}
    return config


def _tool_result_parts(
    msg: dict,
    tc_id_to_name: dict[str, str],
    inline_document_mime_types: frozenset[str],
) -> list[dict]:
    """Translate one OpenAI-format tool message to Gemini user parts.

    The ``functionResponse`` struct stays text-only. Tool-result images (#2694)
    arrive as multimodal content from ``resolve_tool_media`` and ride the same
    user ``Content`` as sibling ``inlineData`` parts, which is Gemini's
    multimodal function-response shape.
    """
    tool_call_id = msg.get("tool_call_id", "")
    tool_name = msg.get("name", "") or tc_id_to_name.get(tool_call_id, "")
    content = msg.get("content", "")
    response_text = content
    image_parts: list[dict] = []
    if isinstance(content, list):
        response_text = "\n".join(
            part.get("text", "") for part in content if part.get("type") == "text" and part.get("text")
        )
        image_parts = _content_to_parts(
            [part for part in content if part.get("type") != "text"],
            inline_document_mime_types,
        )
    try:
        response_obj = json.loads(response_text)
        # Vertex requires response to be a Struct (JSON object).
        # Wrap bare values (int, str, list, etc.) in an object.
        if not isinstance(response_obj, dict):
            response_obj = {"result": response_obj}
    except (json.JSONDecodeError, TypeError):
        response_obj = {"result": response_text}

    return [
        {
            "functionResponse": {
                "name": tool_name,
                "response": response_obj,
            },
        },
        *image_parts,
    ]


def _build_request_body(
    messages: list[dict],
    tools: list[dict] | None = None,
    generation_config: dict | None = None,
    inline_document_mime_types: frozenset[str] = INLINE_DOCUMENT_MIME_TYPES,
    google_search: bool = False,
) -> dict:
    """Translate OpenAI-format messages to Gemini request body."""
    contents = []
    system_parts = []

    # Build a lookup from tool_call_id → function name.
    tc_id_to_name: dict[str, str] = {}
    for msg in messages:
        for tc in msg.get("tool_calls", []):
            tc_id = tc.get("id", "")
            name = tc.get("function", {}).get("name", "")
            if tc_id and name:
                tc_id_to_name[tc_id] = name

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system":
            if content:
                system_parts.append({"text": content})

        elif role == "user":
            parts = _content_to_parts(content, inline_document_mime_types)
            if parts:
                contents.append({"role": "user", "parts": parts})

        elif role == "assistant":
            parts = []
            if content:
                parts.append({"text": content})
            for tc in msg.get("tool_calls", []):
                func = tc.get("function", {})
                name = func.get("name", "")
                try:
                    args = json.loads(func.get("arguments", "{}"))
                except json.JSONDecodeError:
                    args = {}
                part: dict[str, Any] = {"functionCall": {"name": name, "args": args}}
                sig = _thought_signature(tc, func)
                if sig:
                    part["thoughtSignature"] = sig
                parts.append(part)
            if parts:
                contents.append({"role": "model", "parts": parts})

        elif role == "tool":
            # Gemini requires ALL function responses for a multi-call turn
            # to be in a single user message.
            fr_parts = _tool_result_parts(msg, tc_id_to_name, inline_document_mime_types)
            # Merge into previous user message if it has functionResponse parts
            if (
                contents
                and contents[-1].get("role") == "user"
                and contents[-1]["parts"]
                and "functionResponse" in contents[-1]["parts"][0]
            ):
                contents[-1]["parts"].extend(fr_parts)
            else:
                contents.append({"role": "user", "parts": fr_parts})

    body: dict = {"contents": contents}

    if generation_config:
        body["generationConfig"] = generation_config

    if system_parts:
        body["systemInstruction"] = {"parts": system_parts}

    if tools:
        func_decls = []
        for tool_def in tools:
            func = tool_def.get("function", tool_def)
            decl: dict = {
                "name": func.get("name", ""),
                "description": func.get("description", ""),
            }
            params = func.get("parameters")
            if params:
                # parametersJsonSchema takes full JSON Schema, so the only
                # normalization left is Vertex's defs/ref dialect plus the ref
                # shapes it refuses outright. See _normalize_tool_schema (#2254).
                normalized, diags = _normalize_tool_schema(params)
                decl["parametersJsonSchema"] = normalized
                _log_schema_diagnostics(str(func.get("name") or "?"), diags)
            func_decls.append(decl)
        body["tools"] = [{"functionDeclarations": func_decls}]

    if google_search:
        # Grounding composes with function calling: Vertex accepts googleSearch
        # as its own Tool entry alongside the function declarations (#2255).
        body.setdefault("tools", []).append({"googleSearch": {}})

    return body


def _extract_vertex_embedding(data: dict) -> list[float]:
    """Pull the vector out of a ``:predict`` response.

    Raises (KeyError/IndexError) when the shape is unexpected; the shared
    transport treats that as a failure and returns ``None``.
    """
    return data["predictions"][0]["embeddings"]["values"]


def _parse_response(data: dict) -> dict:
    """Translate Gemini response to internal format."""
    citations: list[dict] = []
    _merge_grounding_citations(citations, data.get("groundingMetadata"))
    candidates = data.get("candidates", [])
    # Grounding metadata is a Candidate field in the REST schema; accept a
    # top-level copy too so fixtures and future wire shapes keep working.
    for candidate in candidates:
        if isinstance(candidate, dict):
            _merge_grounding_citations(citations, candidate.get("groundingMetadata"))
    if not candidates:
        return {
            "content": None,
            "tool_calls": None,
            "role": "assistant",
            "usage": _parse_usage(data),
            "finish_reason": FINISH_REASON_ERROR,
            "citations": citations or None,
        }

    finish_reason = _finish_reason(candidates[0].get("finishReason"))

    parts = candidates[0].get("content", {}).get("parts", [])

    text_parts = []
    thinking_parts = []
    tool_calls = []

    for part in parts:
        if part.get("thought") is True:
            thinking_parts.append(part.get("text", ""))
        elif "text" in part:
            text_parts.append(part["text"])
        elif "functionCall" in part:
            fc = dict(part["functionCall"])
            sig = _thought_signature(part, fc)
            if sig:
                fc["thought_signature"] = sig
            tool_calls.append(_tool_call_from_fc(fc))

    return {
        "content": "".join(text_parts) or None,
        "thinking": "".join(thinking_parts) or None,
        "tool_calls": tool_calls or None,
        "role": "assistant",
        "usage": _parse_usage(data),
        "finish_reason": finish_reason,
        "citations": citations or None,
    }


def _parse_usage(data: dict) -> dict | None:
    """Extract usage metadata from Gemini response."""
    meta = data.get("usageMetadata")
    if not meta:
        return None
    return {
        "prompt_tokens": meta.get("promptTokenCount", 0),
        "completion_tokens": meta.get("candidatesTokenCount", 0),
        "total_tokens": meta.get("totalTokenCount", 0),
        "cached_tokens": meta.get("cachedContentTokenCount", 0),
    }
