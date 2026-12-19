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
- [Headless Client CLI](client.md): `decafclaw-client` for scripted single-turn and interactive WebSocket runs.
- [Voice Self-Hearing (TTS Echo)](voice-self-hearing.md): Android voice client echo spike, options/trade-offs, and the hands-free precondition constraint.
- [Speakable Prose (TTS Normalizer)](speakable-prose.md): `speakable_prose()` — server-side markdown-to-prose sanitizer for TTS, in Python parity with the Android client.
- [Browser Capture Verbs](browser-capture-verbs.md): sidecar action chips (Rhyme, Spark, Who) — `GET /api/browser/verbs` catalog + `POST /api/browser/verbs/{verb}` chip trigger composing one agent turn from the active tab's context (#2155).
