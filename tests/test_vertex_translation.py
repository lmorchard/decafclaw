"""Tests for Vertex/Gemini message and tool format translation."""

import json

import pytest

from decafclaw.llm.providers.vertex import (
    _build_request_body,
    _finish_reason,
    _generation_config,
    _parse_response,
    _parse_usage,
    _thought_signature,
    _tool_call_from_fc,
    _VertexStreamState,
)

# -- Request body translation --------------------------------------------------


def test_basic_user_message():
    messages = [{"role": "user", "content": "Hello"}]
    body = _build_request_body(messages)
    assert body == {
        "contents": [{"role": "user", "parts": [{"text": "Hello"}]}],
    }


def test_system_message_becomes_instruction():
    messages = [
        {"role": "system", "content": "You are a bot."},
        {"role": "user", "content": "Hi"},
    ]
    body = _build_request_body(messages)
    assert body["systemInstruction"] == {
        "parts": [{"text": "You are a bot."}],
    }
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "Hi"}]},
    ]


def test_assistant_message_becomes_model():
    messages = [
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello!"},
    ]
    body = _build_request_body(messages)
    assert body["contents"][1] == {
        "role": "model",
        "parts": [{"text": "Hello!"}],
    }


def test_tool_call_translation():
    """Assistant tool call → model functionCall."""
    messages = [
        {"role": "user", "content": "Search for cats"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_123",
                    "type": "function",
                    "function": {
                        "name": "search",
                        "arguments": '{"query": "cats"}',
                    },
                }
            ],
        },
    ]
    body = _build_request_body(messages)
    model_msg = body["contents"][1]
    assert model_msg["role"] == "model"
    assert model_msg["parts"] == [
        {
            "functionCall": {"name": "search", "args": {"query": "cats"}},
        }
    ]


def test_tool_response_translation():
    """Tool response → user functionResponse."""
    messages = [
        {"role": "tool", "name": "search", "content": '{"results": ["cat1"]}'},
    ]
    body = _build_request_body(messages)
    user_msg = body["contents"][0]
    assert user_msg["role"] == "user"
    assert user_msg["parts"] == [
        {
            "functionResponse": {
                "name": "search",
                "response": {"results": ["cat1"]},
            },
        }
    ]


def test_parallel_tool_responses_merged():
    """Multiple consecutive tool responses merge into one user message."""
    messages = [
        {"role": "user", "content": "Do two things"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "search", "arguments": '{"q":"a"}'}},
                {"id": "call_2", "type": "function", "function": {"name": "lookup", "arguments": '{"id":1}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "result A"},
        {"role": "tool", "tool_call_id": "call_2", "content": "result B"},
    ]
    body = _build_request_body(messages)
    # The two tool responses should be merged into a single user message
    # with 2 functionResponse parts
    tool_response_msgs = [
        c for c in body["contents"] if c["role"] == "user" and any("functionResponse" in p for p in c["parts"])
    ]
    assert len(tool_response_msgs) == 1, f"Expected 1 merged user message, got {len(tool_response_msgs)}"
    parts = tool_response_msgs[0]["parts"]
    assert len(parts) == 2
    assert parts[0]["functionResponse"]["name"] == "search"
    assert parts[1]["functionResponse"]["name"] == "lookup"


def test_tool_response_plain_string():
    """Non-JSON tool response gets wrapped in {result: ...}."""
    messages = [
        {"role": "tool", "name": "echo", "content": "hello world"},
    ]
    body = _build_request_body(messages)
    fr = body["contents"][0]["parts"][0]["functionResponse"]
    assert fr["response"] == {"result": "hello world"}


def test_tool_response_name_from_tool_call_id():
    """Tool response without name resolves name from preceding tool_call_id."""
    messages = [
        {"role": "user", "content": "Do it"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_abc",
                    "type": "function",
                    "function": {"name": "activate_skill", "arguments": '{"name": "tabstack"}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_abc",
            "content": "Skill activated.",
        },
    ]
    body = _build_request_body(messages)
    # The tool response should have the function name resolved from tool_call_id
    fr = body["contents"][2]["parts"][0]["functionResponse"]
    assert fr["name"] == "activate_skill"


def test_tool_definitions_translation():
    """OpenAI tool format → Gemini functionDeclarations."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "Search things",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        }
    ]
    body = _build_request_body([], tools=tools)
    decls = body["tools"][0]["functionDeclarations"]
    assert len(decls) == 1
    assert decls[0]["name"] == "search"
    assert decls[0]["description"] == "Search things"
    # parametersJsonSchema, not the narrow `parameters` proto (#2254).
    assert "parameters" not in decls[0]
    assert decls[0]["parametersJsonSchema"]["type"] == "object"


def test_vertex_adaptation_does_not_mutate_canonical_schema():
    """The canonical registry schema survives provider adaptation unchanged (#1147).

    Adaptation must derive a wire copy, never mutate the registry contract or
    other providers' inputs — even with refs, constraints, and structural keys.
    """
    tools = [
        {
            "type": "function",
            "function": {
                "name": "everything",
                "description": "Exercises refs, constraints, and structural keys",
                "parameters": {
                    "type": "object",
                    "$defs": {"Name": {"type": "string"}},
                    "properties": {
                        "name": {"$ref": "#/$defs/Name"},
                        "n": {"type": "number", "multipleOf": 5},
                        "kw": {
                            "type": "object",
                            "propertyNames": {"pattern": "^[a-z]+$"},
                            "patternProperties": {"^x_": {"type": "string"}},
                        },
                    },
                },
            },
        }
    ]
    canonical = json.loads(json.dumps(tools[0]["function"]["parameters"]))
    _build_request_body([], tools=tools)
    assert tools[0]["function"]["parameters"] == canonical


def test_multiple_system_messages_concatenated():
    messages = [
        {"role": "system", "content": "Rule 1."},
        {"role": "system", "content": "Rule 2."},
        {"role": "user", "content": "Hi"},
    ]
    body = _build_request_body(messages)
    parts = body["systemInstruction"]["parts"]
    assert len(parts) == 2
    assert parts[0]["text"] == "Rule 1."
    assert parts[1]["text"] == "Rule 2."


def test_mixed_text_and_tool_calls():
    """Assistant with both text and tool calls."""
    messages = [
        {
            "role": "assistant",
            "content": "Let me search that.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": "{}"},
                }
            ],
        }
    ]
    body = _build_request_body(messages)
    parts = body["contents"][0]["parts"]
    assert parts[0] == {"text": "Let me search that."}
    assert parts[1] == {"functionCall": {"name": "search", "args": {}}}


# -- Response parsing ----------------------------------------------------------


def test_parse_text_response():
    data = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "Hello!"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 5,
            "totalTokenCount": 15,
        },
    }
    result = _parse_response(data)
    assert result["content"] == "Hello!"
    assert result["tool_calls"] is None
    assert result["role"] == "assistant"
    assert result["usage"]["prompt_tokens"] == 10
    assert result["usage"]["completion_tokens"] == 5


def test_parse_function_call_response():
    data = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "search",
                                "args": {"query": "cats"},
                            },
                        }
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 20,
            "candidatesTokenCount": 10,
            "totalTokenCount": 30,
        },
    }
    result = _parse_response(data)
    assert result["content"] is None
    assert len(result["tool_calls"]) == 1
    tc = result["tool_calls"][0]
    assert tc["function"]["name"] == "search"
    assert json.loads(tc["function"]["arguments"]) == {"query": "cats"}
    assert tc["id"].startswith("call_")


def test_parse_multiple_function_calls():
    data = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "search", "args": {"q": "a"}}},
                        {"functionCall": {"name": "lookup", "args": {"id": 1}}},
                    ],
                },
            }
        ],
    }
    result = _parse_response(data)
    assert len(result["tool_calls"]) == 2
    assert result["tool_calls"][0]["function"]["name"] == "search"
    assert result["tool_calls"][1]["function"]["name"] == "lookup"


def test_parse_empty_response():
    data = {"candidates": []}
    result = _parse_response(data)
    assert result["content"] is None
    assert result["tool_calls"] is None
    # A no-candidate response is an error, not a silent success (#1325).
    assert result["finish_reason"] == "error"


def test_parse_usage():
    data = {
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 50,
            "totalTokenCount": 150,
        },
    }
    usage = _parse_usage(data)
    assert usage == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "cached_tokens": 0,
    }


def test_parse_usage_missing():
    assert _parse_usage({}) is None


# -- Streaming finish-reason classification ------------------------------------


async def test_streaming_empty_response_matches_nonstreaming():
    """A stream that delivers no candidates classifies like the non-streaming path (#1325)."""
    nonstreaming = _parse_response({"candidates": []})

    # e.g. a safety-blocked response: usage and prompt feedback, no candidates
    state = _VertexStreamState()
    await state.process_chunk(
        {
            "promptFeedback": {"blockReason": "PROBABILITY"},
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 0,
                "totalTokenCount": 10,
            },
        }
    )
    streaming = await state.finalize()

    assert nonstreaming["finish_reason"] == "error"
    assert streaming["finish_reason"] == nonstreaming["finish_reason"]


async def test_streaming_zero_chunks_matches_nonstreaming():
    """A stream that delivers no events at all is also an empty response (#1325)."""
    nonstreaming = _parse_response({"candidates": []})

    state = _VertexStreamState()
    streaming = await state.finalize()

    assert nonstreaming["finish_reason"] == "error"
    assert streaming["finish_reason"] == nonstreaming["finish_reason"]


async def test_streaming_content_without_reason_still_stop():
    """Content without an explicit finish reason stays "stop" — only candidate-less
    streams are classified as errors (#1325)."""
    state = _VertexStreamState()
    await state.process_chunk({"candidates": [{"content": {"role": "model", "parts": [{"text": "Hello!"}]}}]})
    result = await state.finalize()
    assert result["content"] == "Hello!"
    assert result["finish_reason"] == "stop"


# -- Multimodal content (image attachments) ------------------------------------


def test_user_message_with_image_attachment():
    """Multimodal user content (from resolve_attachments) → Vertex inlineData."""
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What's in this image?"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                },
            ],
        }
    ]
    body = _build_request_body(messages)
    parts = body["contents"][0]["parts"]
    assert len(parts) == 2
    assert parts[0] == {"text": "What's in this image?"}
    assert parts[1] == {
        "inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="},
    }


def test_user_message_with_image_only():
    """Multimodal content with no text, just an image."""
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQ="},
                },
            ],
        }
    ]
    body = _build_request_body(messages)
    parts = body["contents"][0]["parts"]
    assert len(parts) == 1
    assert parts[0] == {
        "inlineData": {"mimeType": "image/jpeg", "data": "/9j/4AAQ="},
    }


def test_user_message_with_multiple_images():
    """Multiple images in one message."""
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Compare these:"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,BBBB"},
                },
            ],
        }
    ]
    body = _build_request_body(messages)
    parts = body["contents"][0]["parts"]
    assert len(parts) == 3
    assert parts[0] == {"text": "Compare these:"}
    assert parts[1]["inlineData"]["data"] == "AAAA"
    assert parts[2]["inlineData"]["data"] == "BBBB"


def test_parse_response_preserves_thought_signature():
    data = {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "name": "vault_search",
                                "args": {"query": "test"},
                            },
                            "thoughtSignature": "sig_abc123",
                        }
                    ],
                },
            }
        ],
    }
    result = _parse_response(data)
    tc = result["tool_calls"][0]
    assert tc["thought_signature"] == "sig_abc123"


def test_build_request_body_preserves_thought_signature():
    messages = [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "vault_search",
                        "arguments": '{"query": "test"}',
                    },
                    "thought_signature": "sig_abc123",
                }
            ],
        },
    ]
    body = _build_request_body(messages)
    model_msg = body["contents"][0]
    assert model_msg["role"] == "model"
    part = model_msg["parts"][0]
    assert part["functionCall"] == {"name": "vault_search", "args": {"query": "test"}}
    assert part["thoughtSignature"] == "sig_abc123"
    assert "thoughtSignature" not in part["functionCall"]
    assert "thought_signature" not in part["functionCall"]


def test_build_request_body_resolves_all_thought_signature_spellings():
    """The request path resolves the signature from all four spellings, like
    the shared helper used by the response paths."""
    placements = [
        ("thought_signature", None),
        ("thoughtSignature", None),
        (None, "thought_signature"),
        (None, "thoughtSignature"),
    ]
    for tc_key, func_key in placements:
        tc = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "vault_search", "arguments": "{}"},
        }
        if tc_key:
            tc[tc_key] = "sig_abc123"
        if func_key:
            tc["function"][func_key] = "sig_abc123"
        body = _build_request_body([{"role": "assistant", "content": None, "tool_calls": [tc]}])
        part = body["contents"][0]["parts"][0]
        assert part["thoughtSignature"] == "sig_abc123", (tc_key, func_key)


def test_build_request_body_follows_shared_signature_precedence():
    """With both spellings present, the request path follows the shared helper's
    precedence (outer before inner, camel before snake) rather than a private
    chain."""
    tc = {
        "id": "call_1",
        "type": "function",
        "function": {
            "name": "vault_search",
            "arguments": "{}",
            "thoughtSignature": "func_camel",
            "thought_signature": "func_snake",
        },
        "thoughtSignature": "tc_camel",
        "thought_signature": "tc_snake",
    }
    body = _build_request_body([{"role": "assistant", "content": None, "tool_calls": [tc]}])
    part = body["contents"][0]["parts"][0]
    assert part["thoughtSignature"] == "tc_camel"


# -- Shared response-translation helpers (#1323) ------------------------------


def test_finish_reason_maps_max_tokens_and_stop():
    assert _finish_reason("MAX_TOKENS") == "length"
    assert _finish_reason("STOP") == "stop"


def test_finish_reason_lowercases_other_values():
    assert _finish_reason("SAFETY") == "safety"


def test_finish_reason_absent_or_empty_is_none():
    assert _finish_reason(None) is None
    assert _finish_reason("") is None


async def test_streaming_keeps_last_finish_reason_when_later_chunk_has_none():
    """A later chunk without a finishReason must not clobber an earlier one."""
    state = _VertexStreamState()
    await state.process_chunk(
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": "hi"}]}, "finishReason": "MAX_TOKENS"},
            ]
        }
    )
    await state.process_chunk({"candidates": [{"content": {"role": "model", "parts": [{"text": " more"}]}}]})
    result = await state.finalize()
    assert result["finish_reason"] == "length"


def test_tool_call_from_fc_builds_internal_shape():
    tc = _tool_call_from_fc({"name": "search", "args": {"q": "cats"}})
    assert tc["id"].startswith("call_")
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "search"
    assert json.loads(tc["function"]["arguments"]) == {"q": "cats"}
    assert "thought_signature" not in tc


def test_tool_call_from_fc_carries_thought_signature():
    snake = _tool_call_from_fc({"name": "s", "args": {}, "thought_signature": "sig_a"})
    assert snake["thought_signature"] == "sig_a"
    camel = _tool_call_from_fc({"name": "s", "args": {}, "thoughtSignature": "sig_b"})
    assert camel["thought_signature"] == "sig_b"


def test_thought_signature_checks_part_then_call_in_camel_then_snake_order():
    fc = {"name": "s", "thoughtSignature": "f-camel", "thought_signature": "f-snake"}
    # Part-level camel wins over everything else.
    assert _thought_signature({"thoughtSignature": "p-camel", "thought_signature": "p-snake"}, fc) == "p-camel"
    # Part-level snake wins over call-level.
    assert _thought_signature({"thought_signature": "p-snake"}, fc) == "p-snake"
    # Call-level camel wins over call-level snake.
    assert _thought_signature({}, fc) == "f-camel"
    # Call-level snake is the last resort.
    assert _thought_signature({}, {"name": "s", "thought_signature": "f-snake"}) == "f-snake"
    # Absent everywhere.
    assert _thought_signature({}, {"name": "s"}) is None


async def test_streaming_tool_call_preserves_thought_signature():
    """The streaming path resolves the signature onto the call, then carries it into the tool call."""
    state = _VertexStreamState()
    await state.process_chunk(
        {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {"name": "vault_search", "args": {"query": "test"}},
                                "thoughtSignature": "sig_abc123",
                            }
                        ],
                    },
                }
            ]
        }
    )
    result = await state.finalize()
    tc = result["tool_calls"][0]
    assert tc["function"]["name"] == "vault_search"
    assert tc["thought_signature"] == "sig_abc123"


# -- Generation config ---------------------------------------------------------


def test_generation_config_maps_sampler_overrides():
    config = _generation_config(
        temperature=0.2,
        top_p=0.9,
        max_tokens=64,
        stop=["\nUser:", "\nKorrine:"],
    )

    assert config == {
        "temperature": 0.2,
        "topP": 0.9,
        "maxOutputTokens": 64,
        "stopSequences": ["\nUser:", "\nKorrine:"],
    }


def test_generation_config_omits_unset_values():
    assert _generation_config() == {}


def test_request_body_includes_generation_config():
    body = _build_request_body(
        [{"role": "user", "content": "Hi"}],
        generation_config={"temperature": 0.2},
    )

    assert body["generationConfig"] == {"temperature": 0.2}


def test_homarr_rgb_schema_survives_intact():
    """The verbatim Homarr v2.15.0 ``smartHome_executeAction`` ``rgb`` parameter.

    Regression fixture for #2214: this exact schema once failed every Vertex
    turn with ``has an invalid parameters schema: Input should be a valid
    dictionary...`` because the tuple form had to be rewritten for the narrow
    ``parameters`` proto.

    Under ``parametersJsonSchema`` (#2254) Vertex takes the full spec, so the
    tuple form must reach the wire unchanged — ``prefixItems`` and boolean
    ``items`` included. Rewriting it now would be a lossy no-op.
    """
    schema = {
        "type": "array",
        "prefixItems": [
            {"type": "integer", "minimum": 0, "maximum": 255},
            {"type": "integer", "minimum": 0, "maximum": 255},
            {"type": "integer", "minimum": 0, "maximum": 255},
        ],
        "items": False,
        "minItems": 3,
        "maxItems": 3,
    }
    body = _build_request_body(
        [],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "smartHome_executeAction",
                    "description": "Control one Home Assistant entity",
                    "parameters": {"type": "object", "properties": {"rgb": schema}},
                },
            }
        ],
    )
    emitted = body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"]["properties"]["rgb"]

    assert emitted == schema, "tuple constraints must not be rewritten (#2254)"


# -- Inline documents in user messages (#2255) --------------------------------
#
# resolve_attachments emits a canonical `file_data` part for documents. Each
# provider maps it to its own wire form; a PDF must not be silently dropped.


def test_user_message_with_pdf_attachment():
    from decafclaw.llm.providers.vertex import _content_to_parts

    content = [
        {"type": "text", "text": "summarize this"},
        {
            "type": "file_data",
            "file_data": {
                "mime_type": "application/pdf",
                "data": "data:application/pdf;base64,JVBERi0xLjQK",
                "filename": "report.pdf",
            },
        },
    ]
    parts = _content_to_parts(content)

    assert parts[0] == {"text": "summarize this"}
    # Vertex carries documents as inlineData, same field as images.
    assert parts[1] == {"inlineData": {"mimeType": "application/pdf", "data": "JVBERi0xLjQK"}}


def test_file_data_without_a_data_uri_is_skipped():
    from decafclaw.llm.providers.vertex import _content_to_parts

    content = [
        {
            "type": "file_data",
            "file_data": {"mime_type": "application/pdf", "data": "not-a-data-uri"},
        }
    ]
    assert _content_to_parts(content) == []


def test_user_message_with_text_format_attachment():
    """The text/* formats verified via `inlineData` ride the same path as PDFs (#2259)."""
    from decafclaw.llm.providers.vertex import _content_to_parts

    content = [
        {"type": "text", "text": "summarize this"},
        {
            "type": "file_data",
            "file_data": {
                "mime_type": "text/markdown",
                "data": "data:text/markdown;base64,IyBUaXRsZQ==",
                "filename": "notes.md",
            },
        },
    ]
    parts = _content_to_parts(content)

    assert parts[0] == {"text": "summarize this"}
    assert parts[1] == {"inlineData": {"mimeType": "text/markdown", "data": "IyBUaXRsZQ=="}}


def test_file_data_outside_the_declared_set_degrades_to_a_placeholder():
    """A payload type Vertex did not verify degrades to the text placeholder
    instead of riding `inlineData` and risking a rejected request (#2259)."""
    from decafclaw.llm.providers.vertex import _content_to_parts

    content = [
        {
            "type": "file_data",
            "file_data": {
                "mime_type": "application/json",
                "data": "data:application/json;base64,e30=",
                "filename": "data.json",
            },
        }
    ]
    parts = _content_to_parts(content)

    # The placeholder rides the text branch and reaches the model as a
    # Vertex text part.
    assert parts == [{"text": "[file: data.json (application/json)]"}]


def test_vertex_declares_every_verified_inline_document_format():
    """Vertex's declared capability is the full verified candidate set."""
    from decafclaw.attachments import INLINE_DOCUMENT_MIME_TYPES
    from decafclaw.llm.providers.vertex import VertexProvider

    assert VertexProvider.inline_document_mime_types == INLINE_DOCUMENT_MIME_TYPES


def test_request_body_uses_the_declared_inline_document_set():
    """The provider's declaration drives degradation, not the global candidate
    set — a provider that narrows its capability must not ride `inlineData` for
    the excluded formats (#2259)."""
    from decafclaw.llm.providers.vertex import VertexProvider

    class PdfOnlyVertex(VertexProvider):
        inline_document_mime_types = frozenset({"application/pdf"})

    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "file_data",
                    "file_data": {
                        "mime_type": "text/plain",
                        "data": "data:text/plain;base64,aGk=",
                        "filename": "notes.txt",
                    },
                }
            ],
        }
    ]
    body = _build_request_body(
        messages,
        inline_document_mime_types=PdfOnlyVertex.inline_document_mime_types,
    )
    assert body["contents"][0]["parts"] == [{"text": "[file: notes.txt (text/plain)]"}]


# -- Google Search grounding (#2255) ------------------------------------------

GROUNDING_CHUNK = {
    "candidates": [
        {
            "content": {"parts": [{"text": "Answer."}]},
            "finishReason": "STOP",
            "groundingMetadata": {
                "webSearchQueries": ["time in japan"],
                "groundingChunks": [
                    {"web": {"uri": "https://example.com/a", "title": "Example A"}},
                    {"web": {"uri": "https://example.com/b"}},
                    {"web": {"uri": "https://example.com/a", "title": "Example A again"}},
                    {"retrievedContext": {"uri": "gs://bucket/doc", "title": "Stored doc"}},
                ],
            },
        }
    ],
}


def test_google_search_tool_absent_by_default():
    body = _build_request_body([{"role": "user", "content": "hi"}])
    assert "tools" not in body


def test_google_search_tool_without_function_declarations():
    body = _build_request_body([{"role": "user", "content": "hi"}], google_search=True)
    assert body["tools"] == [{"googleSearch": {}}]


def test_google_search_composes_with_function_declarations():
    tools = [{"function": {"name": "search", "description": "d", "parameters": {"type": "object"}}}]
    body = _build_request_body([{"role": "user", "content": "hi"}], tools=tools, google_search=True)
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "search"
    assert body["tools"][1] == {"googleSearch": {}}


def test_parse_response_carries_grounding_citations():
    result = _parse_response(GROUNDING_CHUNK)
    assert result["citations"] == [
        {"uri": "https://example.com/a", "title": "Example A"},
        {"uri": "https://example.com/b", "title": "https://example.com/b"},
        {"uri": "gs://bucket/doc", "title": "Stored doc"},
    ]


def test_parse_response_without_grounding_has_no_citations():
    result = _parse_response({"candidates": [{"content": {"parts": [{"text": "plain"}]}}]})
    assert result["citations"] is None


@pytest.mark.asyncio
async def test_streaming_accumulates_grounding_citations_across_chunks():
    first = {
        "candidates": [
            {
                "content": {"parts": [{"text": "Jap"}]},
                "groundingMetadata": {"groundingChunks": [{"web": {"uri": "https://example.com/a", "title": "A"}}]},
            }
        ],
    }
    second = {
        "candidates": [
            {
                "content": {"parts": [{"text": "an"}]},
                "finishReason": "STOP",
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"uri": "https://example.com/a", "title": "A"}},
                        {"web": {"uri": "https://example.com/c", "title": "C"}},
                    ]
                },
            }
        ],
    }
    state = _VertexStreamState()
    await state.process_chunk(first)
    await state.process_chunk(second)

    result = await state.finalize()
    assert result["citations"] == [
        {"uri": "https://example.com/a", "title": "A"},
        {"uri": "https://example.com/c", "title": "C"},
    ]
