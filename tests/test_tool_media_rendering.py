"""Tool media render descriptors (#2044).

`ToolResult.media` carries raw bytes for channel upload. Channels that render
in place (web, terminal) save the file and used to discard the reference, so a
`file_share` artifact never reached the transcript. `process_tool_media` now
records a serializable descriptor on `ToolResult.media_items`; these tests pin
that descriptor through the tool row, the archive, and the WebSocket payload.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.archive import read_archive
from decafclaw.media import LocalFileMediaHandler, ToolResult
from decafclaw.tool_execution import execute_single_tool
from decafclaw.web.websocket import _project_tool_end


def _capture_events(ctx):
    events: list[dict] = []

    async def _capture(event):
        events.append(event)

    ctx.event_bus.subscribe(_capture)
    return events


async def _run_tool(ctx, result, tool_call_id="tc_media", tool_name="file_share"):
    ctx.media_handler = LocalFileMediaHandler(ctx.config)
    tool_call = {"id": tool_call_id, "function": {"name": tool_name, "arguments": "{}"}}
    with patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=result):
        return await execute_single_tool(ctx, tool_call, asyncio.Semaphore(1))


@pytest.mark.asyncio
async def test_image_media_becomes_an_image_descriptor(ctx):
    ctx.conv_id = "media-image"
    events = _capture_events(ctx)
    tool_msg, _ = await _run_tool(
        ctx,
        ToolResult(
            text="Sharing chart.png",
            media=[{"type": "file", "filename": "chart.png", "data": b"png!", "content_type": "image/png"}],
        ),
    )

    assert len(tool_msg["media"]) == 1
    descriptor = tool_msg["media"][0]
    assert descriptor["type"] == "image"
    assert descriptor["filename"] == "chart.png"
    assert descriptor["content_type"] == "image/png"
    assert descriptor["size"] == 4
    assert descriptor["path"].startswith("sessions/media-image/uploads/")
    assert descriptor["path"].endswith(".png")

    tool_end = [e for e in events if e.get("type") == "tool_end"]
    assert tool_end and tool_end[0]["media"] == tool_msg["media"]

    archived = [m for m in read_archive(ctx.config, ctx.conv_id) if m.get("role") == "tool"]
    assert archived and archived[0]["media"] == tool_msg["media"]


@pytest.mark.asyncio
async def test_non_image_media_becomes_a_file_descriptor(ctx):
    ctx.conv_id = "media-file"
    tool_msg, _ = await _run_tool(
        ctx,
        ToolResult(
            text="Sharing report.pdf",
            media=[
                {
                    "type": "file",
                    "filename": "report.pdf",
                    "data": b"%PDF",
                    "content_type": "application/pdf",
                }
            ],
        ),
    )

    assert tool_msg["media"][0]["type"] == "file"
    assert tool_msg["media"][0]["filename"] == "report.pdf"


@pytest.mark.asyncio
async def test_file_share_descriptor_points_at_the_original_workspace_file(ctx):
    ctx.conv_id = "media-workspace"
    ctx.media_handler = LocalFileMediaHandler(ctx.config)
    image = ctx.config.workspace_path / "charts" / "daily.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(b"png!")

    from decafclaw.tools.workspace_tools import tool_file_share

    tool_msg, _ = await _run_tool(ctx, tool_file_share(ctx, "charts/daily.png"))

    assert tool_msg["media"] == [
        {
            "type": "image",
            "filename": "daily.png",
            "content_type": "image/png",
            "path": "charts/daily.png",
            "size": 4,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "expected_type"),
    [("audio/mpeg", "audio"), ("video/mp4", "video")],
)
async def test_audio_and_video_media_become_embeddable_descriptors(ctx, content_type, expected_type):
    ctx.conv_id = "media-av"
    tool_msg, _ = await _run_tool(
        ctx,
        ToolResult(
            text="Sharing media",
            media=[{"type": "file", "filename": "clip", "data": b"data", "content_type": content_type}],
        ),
    )

    assert tool_msg["media"][0]["type"] == expected_type


@pytest.mark.asyncio
async def test_svg_is_not_rendered_as_an_image(ctx):
    """The workspace route refuses inline display for SVG (XSS); mirror that."""
    ctx.conv_id = "media-svg"
    tool_msg, _ = await _run_tool(
        ctx,
        ToolResult(
            text="Sharing logo.svg",
            media=[{"type": "file", "filename": "logo.svg", "data": b"<svg/>", "content_type": "image/svg+xml"}],
        ),
    )

    assert tool_msg["media"][0]["type"] == "file"


@pytest.mark.asyncio
async def test_no_media_leaves_the_tool_row_unchanged(ctx):
    ctx.conv_id = "media-none"
    tool_msg, _ = await _run_tool(ctx, ToolResult(text="ok"), tool_name="shell")

    assert "media" not in tool_msg


@pytest.mark.asyncio
async def test_failed_save_surfaces_an_error_in_the_tool_result(ctx):
    ctx.conv_id = "media-fail"
    ctx.media_handler = LocalFileMediaHandler(ctx.config)
    tool_call = {"id": "tc_fail", "function": {"name": "file_share", "arguments": "{}"}}
    result = ToolResult(
        text="Sharing chart.png",
        media=[{"type": "file", "filename": "chart.png", "data": b"png!", "content_type": "image/png"}],
    )
    with (
        patch("decafclaw.tool_execution.execute_tool", new_callable=AsyncMock, return_value=result),
        patch.object(ctx.media_handler, "save_media", AsyncMock(side_effect=OSError("disk full"))),
    ):
        tool_msg, _ = await execute_single_tool(ctx, tool_call, asyncio.Semaphore(1))

    assert "[error:" in tool_msg["content"]
    assert "chart.png" in tool_msg["content"]
    assert "disk full" in tool_msg["content"]
    assert "media" not in tool_msg


def test_tool_end_projection_forwards_media():
    media = [
        {
            "type": "image",
            "filename": "chart.png",
            "content_type": "image/png",
            "path": "sessions/c/uploads/chart-1.png",
            "size": 4,
        }
    ]
    out = _project_tool_end(
        {"tool": "file_share", "result_text": "Sharing chart.png", "tool_call_id": "tc1", "media": media},
        "conv-1",
    )

    assert out["media"] == media


def test_tool_end_projection_omits_empty_media():
    out = _project_tool_end(
        {"tool": "shell", "result_text": "ok", "tool_call_id": "tc2", "media": []},
        "conv-1",
    )

    assert "media" not in out
