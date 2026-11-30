"""Tests for the sticky_set/sticky_clear WS forwarders in websocket.py."""

import pytest

from decafclaw.web import websocket as ws_mod
from decafclaw.web.message_types import WSMessageType


def _conv_event_forwarder(ws_send, conv_id="conv-x"):
    """Drive the conversation event registry for one socket, as production does."""
    conv_ctx = ws_mod._ConvEventContext(
        ws_send=ws_send,
        conv_id=conv_id,
        stream=ws_mod._StreamBuffer(),
        config=None,
        state={},
    )

    async def _forward(event):
        await ws_mod._dispatch_conv_event(conv_ctx, event)

    return _forward


@pytest.mark.asyncio
async def test_sticky_set_event_forwarded():
    sent = []

    async def ws_send(payload):
        sent.append(payload)

    callback = _conv_event_forwarder(ws_send)
    await callback(
        {
            "type": "sticky_set",
            "conv_id": "conv-x",
            "widget_type": "markdown_document",
            "data": {"content": "# hi"},
        }
    )
    assert sent[0]["type"] == WSMessageType.STICKY_SET
    assert sent[0]["conv_id"] == "conv-x"
    assert sent[0]["widget_type"] == "markdown_document"
    assert sent[0]["data"] == {"content": "# hi"}


@pytest.mark.asyncio
async def test_sticky_clear_event_forwarded():
    sent = []

    async def ws_send(payload):
        sent.append(payload)

    callback = _conv_event_forwarder(ws_send)
    await callback({"type": "sticky_clear", "conv_id": "conv-x"})
    assert sent[0]["type"] == WSMessageType.STICKY_CLEAR
    assert sent[0]["conv_id"] == "conv-x"


@pytest.mark.asyncio
async def test_sticky_event_skipped_for_other_conv():
    sent = []

    async def ws_send(payload):
        sent.append(payload)

    callback = _conv_event_forwarder(ws_send)
    await callback(
        {
            "type": "sticky_set",
            "conv_id": "other",
            "widget_type": "x",
            "data": {},
        }
    )
    assert sent == []


@pytest.mark.asyncio
async def test_unregistered_event_type_emits_nothing():
    sent = []

    async def ws_send(payload):
        sent.append(payload)

    callback = _conv_event_forwarder(ws_send)
    await callback({"type": "stream_done", "conv_id": "conv-x"})
    assert sent == []
