"""Per-provider inline document capabilities and degradation (#2259).

The global candidate set (`decafclaw.attachments.INLINE_DOCUMENT_MIME_TYPES`)
grows with verified formats, but each provider declares the subset it can
represent and degrades `file_data` parts outside that subset to the canonical
text placeholder at request-translation time — never an unrecognised wire
payload that risks an HTTP 400.
"""

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from decafclaw.attachments import INLINE_DOCUMENT_MIME_TYPES
from decafclaw.llm.inline_documents import degrade_file_data_messages, degrade_file_data_parts
from decafclaw.llm.providers.fastembed import FastembedProvider
from decafclaw.llm.providers.openai import OpenAIProvider
from decafclaw.llm.providers.openai_compat import OpenAICompatProvider
from decafclaw.llm.providers.openai_responses import OpenAIResponsesProvider
from decafclaw.llm.providers.vertex import VertexProvider
from decafclaw.testing.scripted_provider import ScriptedProvider

# Bypass the unstubbed-LLM-call guard: the transports below are mocked.
pytestmark = pytest.mark.live_llm


def _file_data_part(mime: str = "application/pdf", filename: str = "report.pdf") -> dict:
    return {
        "type": "file_data",
        "file_data": {
            "mime_type": mime,
            "data": f"data:{mime};base64,aGVsbG8=",
            "filename": filename,
        },
    }


def _mock_http(payload, status=200):
    client = AsyncMock()
    client.post.return_value = httpx.Response(
        status, json=payload, request=httpx.Request("POST", "https://test/v1/chat/completions")
    )
    client.__aenter__.return_value = client
    return client


# -- Declarations ----------------------------------------------------------------


def test_every_provider_class_declares_its_inline_document_set():
    """Each registered provider class carries the capability declaration."""
    providers = [
        VertexProvider(project="test-project"),
        OpenAICompatProvider(url="https://test/v1"),
        OpenAIProvider(),
        OpenAIResponsesProvider(),
        FastembedProvider(),
        ScriptedProvider(),
    ]
    for provider in providers:
        assert isinstance(provider.inline_document_mime_types, frozenset), provider


def test_capability_declarations_match_the_verified_evidence():
    # Vertex represents every verified format as `inlineData` (#2255, #2259).
    assert VertexProvider.inline_document_mime_types == INLINE_DOCUMENT_MIME_TYPES
    # The Responses wire form carries PDFs as `input_file`; text/* is verified
    # on Vertex `inlineData` only, so it is not declared here (#2259).
    assert OpenAIResponsesProvider.inline_document_mime_types == frozenset({"application/pdf"})
    # Chat-completions-compatible endpoints have no representation for the
    # internal `file_data` part: every inline document degrades (#2259).
    assert OpenAICompatProvider.inline_document_mime_types == frozenset()
    assert OpenAIProvider.inline_document_mime_types == frozenset()
    # Non-chat providers declare nothing.
    assert FastembedProvider.inline_document_mime_types == frozenset()
    assert ScriptedProvider.inline_document_mime_types == frozenset()


# -- openai-compat degradation ----------------------------------------------------


async def test_compat_degrades_file_data_to_a_placeholder():
    provider = OpenAICompatProvider(url="https://test/v1")
    client = _mock_http({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "read this"},
                _file_data_part("text/plain", "notes.txt"),
            ],
        }
    ]
    with patch("httpx.AsyncClient", return_value=client):
        result = await provider.complete("test-model", messages)
    body = client.post.call_args.kwargs["json"]
    assert body["messages"][0]["content"] == [
        {"type": "text", "text": "read this"},
        {"type": "text", "text": "[file: notes.txt (text/plain)]"},
    ]
    assert result["content"] == "ok"


class _SSEEventSource:
    """Minimal chat-completions SSE stand-in (mirrors test_openai_responses.py)."""

    def __init__(self, events):
        self._events = events
        self.response = httpx.Response(200)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def aiter_sse(self):
        for event in self._events:
            yield type("Event", (), {"data": event})()


async def test_compat_streaming_degrades_file_data_to_a_placeholder():
    provider = OpenAICompatProvider(url="https://test/v1")
    events = [
        json.dumps({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}),
        "[DONE]",
    ]
    messages = [{"role": "user", "content": [_file_data_part("text/csv", "data.csv")]}]
    with patch("httpx_sse.aconnect_sse", return_value=_SSEEventSource(events)) as sse:
        result = await provider.complete("test-model", messages, streaming=True)
    body = sse.call_args.kwargs["json"]
    assert body["messages"][0]["content"] == [{"type": "text", "text": "[file: data.csv (text/csv)]"}]
    assert result["content"] == "ok"
    assert result["finish_reason"] == "stop"


# -- Shared degradation helpers ----------------------------------------------------


def test_degrade_preserves_identity_when_nothing_is_unsupported():
    """No degradation means the same list object — prompt-cache prefix intact."""
    parts = [{"type": "text", "text": "hi"}, _file_data_part()]
    assert degrade_file_data_parts(parts, INLINE_DOCUMENT_MIME_TYPES) is parts


def test_degrade_replaces_unsupported_and_keeps_supported_parts():
    parts = [_file_data_part("text/plain", "notes.txt"), _file_data_part("application/json", "data.json")]
    out = degrade_file_data_parts(parts, frozenset({"text/plain"}))
    assert out[0] is parts[0]
    assert out[1] == {"type": "text", "text": "[file: data.json (application/json)]"}


def test_degrade_messages_copies_only_affected_messages():
    supported = frozenset({"application/pdf"})
    plain = {"role": "user", "content": "hi"}
    multimodal = {"role": "user", "content": [{"type": "text", "text": "read"}]}
    with_unsupported_doc = {"role": "user", "content": [_file_data_part("application/json", "data.json")]}
    messages = [plain, multimodal, with_unsupported_doc]

    out = degrade_file_data_messages(messages, supported)

    assert out[0] is plain
    assert out[1] is multimodal
    assert out[2] is not with_unsupported_doc
    # The original message is never mutated.
    assert with_unsupported_doc["content"][0]["type"] == "file_data"
    assert out[2]["content"][0] == {"type": "text", "text": "[file: data.json (application/json)]"}


def test_degrade_messages_preserves_identity_when_supported():
    messages = [{"role": "user", "content": [_file_data_part()]}]
    assert degrade_file_data_messages(messages, INLINE_DOCUMENT_MIME_TYPES) is messages
