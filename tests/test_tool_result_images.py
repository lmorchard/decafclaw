"""Tool-result images on the outbound provider request (#2694).

Tools (including MCP servers) save produced images as workspace files and
archive a render descriptor on the tool message's ``media`` list. These tests
cover the outbound assembly that turns those descriptors into multimodal
content, and the rolling retention policy that keeps only the newest tool
screenshots in active context. The archived history must never change.
"""

import copy

from decafclaw.config import Config
from decafclaw.config_types import AgentConfig, ModelConfig, ProviderConfig
from decafclaw.context import Context
from decafclaw.context_pipeline import assemble_provider_history
from decafclaw.events import EventBus

PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PNG_DATA = PNG_HEADER + b"fake screenshot bytes"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(tmp_path, *, supports_vision=True):
    return Config(
        agent=AgentConfig(data_home=str(tmp_path), id="test-agent"),
        providers={"v": ProviderConfig(type="vertex", project="p")},
        model_configs={
            "m": ModelConfig(provider="v", model="gemini-2.5-flash", supports_vision=supports_vision),
        },
        default_model="m",
    )


def _ctx(config, model="m") -> Context:
    context = Context(config=config, event_bus=EventBus())
    context.conv_id = "test-conv"
    context.active_model = model
    return context


def _write_png(config, name: str) -> str:
    """Write a PNG into the agent workspace and return its relative path."""
    rel = f"sessions/test-conv/uploads/{name}"
    path = config.workspace_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG_DATA)
    return rel


def _tool_message(call_id: str, text: str, rel_path: str, filename: str) -> dict:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": text,
        "media": [
            {
                "type": "image",
                "filename": filename,
                "content_type": "image/png",
                "path": rel_path,
                "size": len(PNG_DATA),
            }
        ],
    }


def _assistant_call(call_id: str, name: str = "screenshot") -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}},
        ],
    }


def _image_parts(message: dict) -> list[dict]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]


def _notice_texts(message: dict) -> list[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [
        p["text"]
        for p in content
        if isinstance(p, dict) and p.get("type") == "text" and p.get("text", "").startswith("[image omitted:")
    ]


# ---------------------------------------------------------------------------
# Outbound assembly
# ---------------------------------------------------------------------------


def test_tool_result_image_reaches_provider_payload(tmp_path):
    """A tool image archived on ``media`` arrives as inline image bytes."""
    config = _config(tmp_path)
    rel = _write_png(config, "shot-1.png")
    history = [
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", rel, "shot-1.png"),
    ]

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    images = _image_parts(tool_msg)
    assert len(images) == 1
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")
    # The text body survives alongside the image.
    assert any(p.get("type") == "text" and p["text"] == "Screenshot taken." for p in tool_msg["content"])
    assert report.tool_images_included == 1
    assert report.tool_images_omitted == 0
    # ``media`` is an archive-only descriptor; it is not sent to the provider.
    assert "media" not in tool_msg


def test_tool_result_image_does_not_mutate_archived_history(tmp_path):
    """Assembly copies the tool message; the archived row is untouched."""
    config = _config(tmp_path)
    rel = _write_png(config, "shot-1.png")
    history = [
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", rel, "shot-1.png"),
    ]
    before = copy.deepcopy(history)

    llm_history, _ = assemble_provider_history(history, config, _ctx(config), [])

    assert history == before
    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert tool_msg is not history[1]


def test_tool_result_non_image_media_stays_text(tmp_path):
    """Audio/video/file media keep their existing text representation."""
    config = _config(tmp_path)
    rel = "sessions/test-conv/uploads/report.pdf"
    path = config.workspace_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake")
    history = [
        _assistant_call("call_1", "make_report"),
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "[report.pdf](workspace://sessions/test-conv/uploads/report.pdf)",
            "media": [
                {
                    "type": "file",
                    "filename": "report.pdf",
                    "content_type": "application/pdf",
                    "path": rel,
                    "size": 14,
                }
            ],
        },
    ]

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert isinstance(tool_msg["content"], str)
    assert report.tool_images_included == 0


def test_tool_result_missing_file_degrades_to_placeholder(tmp_path):
    """A media descriptor whose file disappeared fails open to text."""
    config = _config(tmp_path)
    history = [
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", "sessions/test-conv/uploads/gone.png", "gone.png"),
    ]

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert _image_parts(tool_msg) == []
    assert report.tool_images_included == 0
    content = tool_msg["content"]
    assert isinstance(content, list)
    assert any("attachment missing" in p.get("text", "") for p in content if p.get("type") == "text")


def test_vision_unsupported_tool_image_becomes_notice(tmp_path):
    """supports_vision=False never sends tool-result image bytes."""
    config = _config(tmp_path, supports_vision=False)
    rel = _write_png(config, "shot-1.png")
    history = [
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", rel, "shot-1.png"),
    ]

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert _image_parts(tool_msg) == []
    assert report.vision_unsupported is True
    assert report.tool_images_omitted == 1
    notices = _notice_texts(tool_msg)
    assert len(notices) == 1
    assert notices[0].startswith("[image omitted:")


# ---------------------------------------------------------------------------
# Rolling retention for multi-step tool loops
# ---------------------------------------------------------------------------


def _five_screenshot_history(config) -> list[dict]:
    history: list[dict] = []
    for i in range(5):
        call_id = f"call_{i}"
        rel = _write_png(config, f"shot-{i}.png")
        history.append(_assistant_call(call_id))
        history.append(_tool_message(call_id, f"Screenshot {i}.", rel, f"shot-{i}.png"))
    return history


def test_tool_image_retention_default_keeps_newest_two(tmp_path):
    """Five screenshots across five iterations keep only the newest two."""
    config = _config(tmp_path)
    history = _five_screenshot_history(config)
    before = copy.deepcopy(history)

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tools = [m for m in llm_history if m.get("role") == "tool"]
    assert [len(_image_parts(m)) for m in tools] == [0, 0, 0, 1, 1]
    assert report.tool_images_included == 2
    assert report.tool_images_omitted == 3
    assert report.max_tool_images == 2
    # Older frames are replaced by concise, file-attributed notices.
    for message, i in zip(tools[:3], range(3), strict=True):
        assert _notice_texts(message) == [f"[image omitted: tool-result retention (shot-{i}.png)]"]
    # Archived history is still intact.
    assert history == before


def test_tool_image_retention_is_configurable(tmp_path):
    """The rolling limit honors ``image_budget.tool_result_max_images``."""
    config = _config(tmp_path)
    config.image_budget.tool_result_max_images = 1
    history = _five_screenshot_history(config)

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tools = [m for m in llm_history if m.get("role") == "tool"]
    assert [len(_image_parts(m)) for m in tools] == [0, 0, 0, 0, 1]
    assert report.max_tool_images == 1
    assert report.tool_images_included == 1
    assert report.tool_images_omitted == 4


def test_tool_image_retention_disabled_by_null(tmp_path):
    """``tool_result_max_images: null`` leaves every tool image in the request."""
    config = _config(tmp_path)
    config.image_budget.tool_result_max_images = None
    history = _five_screenshot_history(config)

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tools = [m for m in llm_history if m.get("role") == "tool"]
    assert [len(_image_parts(m)) for m in tools] == [1, 1, 1, 1, 1]
    assert report.max_tool_images is None
    assert report.tool_images_included == 5
    assert report.tool_images_omitted == 0


def test_user_attachment_behavior_unchanged(tmp_path):
    """Existing user-attachment image budgeting still applies alongside tools."""
    config = _config(tmp_path)
    config.image_budget.tool_result_max_images = None
    # A tiny count cap: the user image is older than the tool image, so it is
    # the one evicted (oldest-first across every replayed input image).
    config.image_budget.providers["vertex"] = {"max_images": 1, "max_request_bytes": None}
    rel = _write_png(config, "shot-0.png")
    history = [
        {"role": "user", "content": "compare", "attachments": [{"filename": "cat.png", "mime_type": "image/png"}]},
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", rel, "shot-0.png"),
    ]
    cat = _write_png(config, "cat.png")
    history[0]["attachments"][0]["path"] = cat

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    user_msg = next(m for m in llm_history if m.get("role") == "user")
    assert _image_parts(user_msg) == []
    assert report.images_omitted >= 1
    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert len(_image_parts(tool_msg)) == 1


# ---------------------------------------------------------------------------
# Provider payload formatting
# ---------------------------------------------------------------------------

_IMAGE_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}


def _multimodal_tool_message(call_id: str = "call_1") -> dict:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "content": [{"type": "text", "text": "Screenshot taken."}, _IMAGE_PART],
    }


def test_vertex_payload_puts_tool_image_alongside_function_response():
    """Gemini gets inlineData parts in the user Content carrying functionResponse."""
    from decafclaw.llm.providers.vertex import _build_request_body

    body = _build_request_body([_assistant_call("call_1"), _multimodal_tool_message()])
    tool_content = body["contents"][-1]
    assert tool_content["role"] == "user"
    assert tool_content["parts"][0]["functionResponse"]["response"] == {"result": "Screenshot taken."}
    assert tool_content["parts"][1] == {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}


def test_vertex_payload_keeps_parallel_tool_responses_merged():
    """A batch with one image still merges every functionResponse into one Content."""
    from decafclaw.llm.providers.vertex import _build_request_body

    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "shot", "arguments": "{}"}},
                {"id": "call_2", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
            ],
        },
        _multimodal_tool_message("call_1"),
        {"role": "tool", "tool_call_id": "call_2", "content": "found"},
    ]
    body = _build_request_body(messages)
    tool_contents = [c for c in body["contents"] if any("functionResponse" in p for p in c["parts"])]
    assert len(tool_contents) == 1
    assert [next(iter(p)) for p in tool_contents[0]["parts"]] == [
        "functionResponse",
        "inlineData",
        "functionResponse",
    ]


def test_openai_responses_payload_maps_tool_image_to_input_image():
    """function_call_output carries input_text + input_image items."""
    from decafclaw.llm.providers.openai_responses import OpenAIResponsesProvider

    provider = OpenAIResponsesProvider(api_key="k")
    items = provider._input("gpt-4o", [_multimodal_tool_message()])

    assert items == [
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": [
                {"type": "input_text", "text": "Screenshot taken."},
                {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo=", "detail": "auto"},
            ],
        }
    ]


def test_openai_compat_hoists_tool_image_after_the_batch():
    """Chat-completions keeps a string tool body and appends a user image turn."""
    from decafclaw.llm.providers.openai_compat import _prepare_messages

    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "shot", "arguments": "{}"}},
                {"id": "call_2", "type": "function", "function": {"name": "lookup", "arguments": "{}"}},
            ],
        },
        {**_multimodal_tool_message("call_1"), "name": "shot"},
        {"role": "tool", "tool_call_id": "call_2", "content": "done"},
    ]
    prepared = _prepare_messages(messages, frozenset())

    # Both tool bodies stay string-typed...
    assert [m["role"] for m in prepared[:3]] == ["assistant", "tool", "tool"]
    assert prepared[1]["content"] == "Screenshot taken."
    assert prepared[2]["content"] == "done"
    # ...and the image rides a transient user message after the whole batch.
    assert prepared[3]["role"] == "user"
    assert prepared[3]["content"][0]["type"] == "text"
    assert prepared[3]["content"][1] == _IMAGE_PART
    # The archived input list is untouched.
    assert isinstance(messages[1]["content"], list)


def test_tool_image_retention_zero_omits_every_tool_image(tmp_path):
    """A zero limit turns every tool-result image into a notice."""
    config = _config(tmp_path)
    config.image_budget.tool_result_max_images = 0
    rel = _write_png(config, "shot-0.png")
    history = [
        _assistant_call("call_1"),
        _tool_message("call_1", "Screenshot taken.", rel, "shot-0.png"),
    ]

    llm_history, report = assemble_provider_history(history, config, _ctx(config), [])

    tool_msg = next(m for m in llm_history if m.get("role") == "tool")
    assert _image_parts(tool_msg) == []
    assert _notice_texts(tool_msg) == ["[image omitted: tool-result retention (shot-0.png)]"]
    assert report.tool_images_omitted == 1
