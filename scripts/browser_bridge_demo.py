#!/usr/bin/env python3
"""Fake browser-extension client for the sensory bridge (#2152).

Connects to the daemon's ``/ws/browser`` WebSocket like the DecafClaw
browser companion extension does, and answers ``browser_get_active_tab`` /
``browser_read_selection`` requests with canned page data. Use it to verify
the browser tools live (web UI or Mattermost) without a browser extension:

    uv run python scripts/browser_bridge_demo.py \
        --uri ws://127.0.0.1:18880/ws/browser --token "$DFC_TOKEN"

Then ask the agent: "Summarize the page I'm reading right now."
"""

import argparse
import asyncio
import json
import os
import sys

import websockets
from websockets.exceptions import WebSocketException

DEFAULT_URI = "ws://127.0.0.1:18880/ws/browser"

SAMPLE_TAB = {
    "url": "https://example.com/articles/sensory-bridges",
    "title": "Sensory Bridges for Local Agents — Example Weekly",
    "byline": "Ada Lovelace",
    "published_date": "2026-12-15",
    "description": "How a browser extension can give a local agent situational awareness of the active tab.",
    "text": (
        "A sensory bridge turns the browser into a lens for a local agent: the "
        "extension keeps an ephemeral buffer of the active tab — canonical URL, "
        "title, description, byline — and answers on-demand queries instead of "
        "streaming everything. Nothing is tracked passively; the agent only "
        "sees the page when a tool call asks for it, or when the user "
        "highlights a passage and asks about the selection."
    ),
}

SAMPLE_SELECTION = {
    "text": "the agent only sees the page when a tool call asks for it",
    "before": "extension keeps an ephemeral buffer of the active tab and ",
    "after": ", or when the user highlights a passage",
    "url": SAMPLE_TAB["url"],
    "title": SAMPLE_TAB["title"],
}


async def serve(uri: str, token: str) -> None:
    async with websockets.connect(f"{uri}?token={token}") as ws:
        await ws.send(json.dumps({"type": "hello", "client": {"name": "browser-bridge-demo", "version": "0.1.0"}}))
        print(f"connected to {uri} — answering browser tool queries (Ctrl-C to stop)")
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "request":
                method = msg.get("method")
                rid = msg.get("id")
                if method == "get_active_tab":
                    result, ok = SAMPLE_TAB, True
                elif method == "read_selection":
                    result, ok = SAMPLE_SELECTION, True
                else:
                    result, ok = f"unknown method: {method}", False
                reply = {"type": "response", "id": rid, "ok": ok}
                if ok:
                    reply["result"] = result
                else:
                    reply["error"] = result
                await ws.send(json.dumps(reply))
                print(f"answered {method}")
            elif msg.get("type") == "ping":
                await ws.send(json.dumps({"type": "pong"}))


async def main() -> None:
    parser = argparse.ArgumentParser(description="Impersonate the browser extension on the sensory bridge")
    parser.add_argument("--uri", default=os.environ.get("DECAFCLAW_BRIDGE_URI", DEFAULT_URI))
    parser.add_argument(
        "--token", default=os.environ.get("DECAFCLAW_TOKEN", ""), help="dfc_ web token (or set DECAFCLAW_TOKEN)"
    )
    args = parser.parse_args()
    if not args.token:
        parser.error("a token is required: pass --token or set DECAFCLAW_TOKEN")
    while True:
        try:
            await serve(args.uri, args.token)
            return  # clean disconnect: daemon closed the socket
        except (OSError, WebSocketException) as e:
            print(f"bridge unavailable ({e}); retrying in 2s", file=sys.stderr)
            await asyncio.sleep(2)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
