# Interfaces & Clients

- [Web UI](web-ui.md) — chat, side questions, sessions/folders/search, vault & schedule editors, canvas panel, Lit components, per-resource route modules, REST API
- [Web UI Design System](web-ui-design.md) — Pico-in-context variables, themes/palettes, `.dc-*` primitives, CSS cascade rules, Lit rendering traps
- [Web UI Mobile Conventions](web-ui-mobile.md) — mobile breakpoint (`≤639px`), tap-target floors, portal popovers, keyboard & viewport handling
- [Files Tab](files-tab.md) — workspace browser, permission layers, CodeMirror 6 editor, bookmarks, workspace REST API
- [Web Terminal](web-terminal.md) — human-only PTY canvas tab and visor pane, `pty.fork()`, security model, lifecycle
- [Widgets](widgets.md) — tool widgets, input widgets (`ask_user_*`), canvas tabs & durable artifacts, sticky slot
- [Streaming LLM Responses](streaming.md) — SSE token streaming, Mattermost edit throttling, WebSocket chunks
- [HTTP Server & Interactive Buttons](http-server.md) — Starlette/uvicorn server, `/health` probe, Mattermost callback buttons & gotchas
- [WebSocket Message Types](websocket-messages.md) — generated wire-protocol reference from `message_types.json`
- [Headless Client (`decafclaw-client`)](client.md) — JSON CLI for driving `/ws/chat` in scripts and smoke tests

## Companion Clients

- [TUI Client (`decafclaw-tui`)](../../tui/README.md) — Ink/React terminal client over `/ws/chat`
- [Android Voice Transceiver](../../contrib/android/README.md) — Expo/React Native push-to-talk client (`contrib/android/`)
