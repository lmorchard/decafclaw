"""LLM provider types — protocol and shared type definitions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Protocol

# Provider type constants — used in config.json "providers" section.
# Defined in the shared leaf (decafclaw.model_resolution) so importing them
# never triggers this package's __init__; re-exported here for backward
# compatibility with `from decafclaw.llm.types import PROVIDER_*` (#1329).
from ..model_resolution import (  # noqa: F401
    PROVIDER_FASTEMBED,
    PROVIDER_LITELLM,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPAT,
    PROVIDER_OPENAI_RESPONSES,
    PROVIDER_SCRIPTED,
    PROVIDER_VERTEX,
)

# Completion finish reason constants
FINISH_REASON_STOP = "stop"
FINISH_REASON_TOOL_CALLS = "tool_calls"
FINISH_REASON_LENGTH = "length"
FINISH_REASON_ERROR = "error"
FINISH_REASON_CANCELLED = "cancelled"

# Callback type for streaming chunks
# on_chunk(chunk_type, data) where chunk_type is one of:
#   "text", "thinking", "tool_call_start", "tool_call_delta", "tool_call_end", "done"
StreamCallback = Callable[[str, Any], Any]


class ContextLengthExceededError(Exception):
    """Raised when the LLM provider rejects the request due to token limits."""

    pass


class LLMRetryExhaustedError(Exception):
    """Raised when a provider adapter's bounded retry budget is fully spent.

    Carries the terminal retry status/body so the agent loop's recovery policy
    can distinguish "retries exhausted, nothing committed" (stop as an explicit
    uncertain outcome) from a live retry decision (#1144).
    """

    def __init__(
        self, message: str, *, status: int | None = None, body: str | None = None, retry_after: str | None = None
    ):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retry_after = retry_after


class ModelFallbackExhaustedError(LLMRetryExhaustedError):
    """Raised when every model in a configured fallback chain fails (#2737).

    Subclasses :class:`LLMRetryExhaustedError` so the agent loop's recovery
    policy settles the turn as an explicit error outcome (#1144) instead of
    re-entering the retry path. ``chain`` names every model tried, in order,
    so the turn's error record identifies the exhausted chain; ``last_error``
    carries the final failure for log tracebacks (``raise ... from``).
    """

    def __init__(
        self,
        message: str,
        *,
        chain: list[str],
        last_error: Exception | None = None,
        status: int | None = None,
        body: str | None = None,
        retry_after: str | None = None,
    ):
        super().__init__(message, status=status, body=body, retry_after=retry_after)
        self.chain = list(chain)
        self.last_error = last_error


@dataclass
class ModelInfo:
    """Normalized model metadata returned by a provider's ``get_model_info``.

    Each provider translates its own wire shape (Vertex metadata, a gateway
    listing entry, ...) into this type so generic consumers — the context-
    window resolver in particular — read one field instead of a fallback
    chain over provider-specific keys. ``None`` means "the gateway did not
    report this fact"; it never carries a guessed value.
    """

    context_window_size: int | None = None


class Provider(Protocol):
    """Interface for LLM providers.

    Each provider handles auth, request formatting, and response normalization
    for a specific API (OpenAI, Vertex/Gemini, etc.).

    All methods return data in the internal format:
    - complete() returns {"content", "tool_calls", "role", "usage", "finish_reason"}
    - optional provider_data carries private replay state into assistant history
    - embed() returns a list of floats or None
    """

    # MIME types this provider can represent as an inline document part
    # (`file_data`, produced by decafclaw.attachments.resolve_attachments).
    # Providers declare the verified subset they can represent; request
    # translation degrades `file_data` parts outside the subset to text
    # placeholders rather than sending a payload type the endpoint may reject
    # with HTTP 400 (#2259). An empty set means every inline document degrades.
    inline_document_mime_types: ClassVar[frozenset[str]]

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        streaming: bool = False,
        on_chunk: StreamCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        timeout: int = 300,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Call the LLM and return the response.

        Returns a dict with:
          - "content": str or None
          - "thinking": str or None
          - "tool_calls": list or None
          - "role": "assistant"
          - "usage": dict or None
          - "finish_reason": str | None (e.g. "stop", "length", "error", "cancelled")
        """
        ...

    async def embed(
        self,
        model: str,
        text: str,
        *,
        timeout: int = 30,
        **kwargs: Any,
    ) -> list[float] | None:
        """Embed text and return the vector, or None on failure."""
        ...

    async def get_model_info(
        self,
        model: str,
        *,
        timeout: int = 30,
        **kwargs: Any,
    ) -> ModelInfo | None:
        """Get normalized model metadata, or None if the provider reports none.

        Providers translate their own wire shapes into ``ModelInfo``; generic
        consumers read the fields and never see provider-specific keys.
        """
        return None

    def default_context_window(self, model: str) -> int | None:
        """Provider-maintained fallback window when discovery reports none.

        For providers that publish no machine-readable limit (Vertex). A
        configured ``model_configs.context_window_size`` still wins; this is
        consulted only after ``get_model_info`` returns nothing.
        """
        return None


@dataclass
class DiscoveredModel:
    """One model entry returned by a provider's model listing.

    Capability fields are tri-state: True/False when the gateway reports
    the fact, None when it does not. ``None`` never means "capable" —
    unknown capabilities gate auto-enablement and are surfaced to the
    catalog UI so the user can opt in deliberately (#1211).

    ``confirmed`` marks a live-confirmed id: True when the gateway itself
    listed the model (the default), False for curated static-list guesses
    no live listing has verified — those land disabled by default so an
    unserved id never surfaces enabled and fails on first use.
    """

    id: str
    chat: bool | None = None
    tools: bool | None = None
    context_window_size: int | None = None
    owned_by: str = ""
    input_modalities: tuple[str, ...] = ()
    reasoning: bool | None = None
    thinking_levels: tuple[str, ...] = ()
    confirmed: bool = True
