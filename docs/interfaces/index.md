# Interfaces

- [Web UI](web-ui.md): Lit 3 + Pico CSS chat app, vault editor, folders, keyboard shortcuts, and API routes.
- [Web UI Design System](web-ui-design.md): CSS cascade rules, `primitives.css`, theme palettes, and typography.
- [Web UI on Mobile](web-ui-mobile.md): responsive breakpoints, tap targets, popover portals, and visual viewport.
- [Files Tab](files-tab.md): workspace file browser, preview/edit, and upload/download routes.
- [Web Terminal](web-terminal.md): human-only PTY shell rendered in a canvas tab via `/terminal`.
- [Widgets](widgets.md): `<dc-widget-host>` interactive tool widgets, input pauses, and `progress_tracker`.
- [Streaming](streaming.md): LLM token streaming, chunk buffering, and Mattermost/Web UI delivery.
- [HTTP Server](http-server.md): FastAPI lifecycle, auth tokens, and mounted routers.
- [WebSocket Messages](websocket-messages.md): generated client/server `/ws/chat` wire protocol.
- [Browser Sensory Bridge](browser-bridge.md): `/ws/browser` protocol between the browser companion extension and the daemon; `browser_*` page-sensing tools.
- [Browser Extension](browser-extension.md): the MV3 extension client — per-platform manifest pair, background WS client, options page, panel framing.
- [Headless Client CLI](client.md): `decafclaw-client` for scripted single-turn and interactive WebSocket runs.
- [Voice Self-Hearing (TTS Echo)](voice-self-hearing.md): Android voice client echo spike, options/trade-offs, and the hands-free precondition constraint.
- [Speakable Prose (TTS Normalizer)](speakable-prose.md): `speakable_prose()` — server-side markdown-to-prose sanitizer for TTS, in Python parity with the Android client.
