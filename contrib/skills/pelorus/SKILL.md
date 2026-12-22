---
name: pelorus
description: Drive a shared Linux desktop through Pelorus, the agentic interface built into Selkies. Use when you need to operate GUI applications on the webtop desktop — open an app, read a window's controls as text, click, type, press keys, or capture a screenshot — including when the user is watching the same live desktop and wants to take over some steps.
allowed-tools: pelorus_desktop, pelorus_look, pelorus_screenshot, pelorus_click, pelorus_type, pelorus_key, pelorus_launch, pelorus_window, pelorus_tool
---

# Pelorus desktop control

Operate a live Linux desktop that a human can watch and share. Pelorus describes
the desktop as **text** rather than pixels: the window manager reports exact
window geometry, and each application reports its controls over the accessibility
bus. You click a control by reference (`e41`), not by guessing coordinates from an
image.

The default endpoint is `https://mandelbrot3:13083` (a `linuxserver/webtop`
container running on Bazzite). Override with `PELORUS_URL`.

## The loop

1. **`pelorus_desktop()`** — which windows are open, with geometry and pids.
   If it reports `wm=false`, this desktop flavor cannot report positions; fall
   back to screenshots and stop expecting references to work.
2. **`pelorus_look(window_id)`** — that window's controls, one per line, each
   with a reference and a screen point. Text-bearing controls show their current
   text, so this doubles as a read.
3. **Act** — `pelorus_click(ref=...)`, `pelorus_type(text=..., ref=...)`,
   `pelorus_key(key=...)`, `pelorus_launch(app=...)`.
4. **Verify** — look again. Do not assume an action landed.

An outline looks like this:

```
window 1 "Terminal - @host:~"
button "Close" @1354,270
menu "File" @570,308
  terminal "Terminal" ="user@host:~$" [focused] @950,552
```

## Which observation tool

- **`pelorus_look` first.** It is cheaper and more precise than vision, and it
  works even for local models.
- **`pelorus_screenshot`** only when the content has no accessibility tree —
  games, canvases, some Electron apps — or when `pelorus_look` returns nothing.
  The image comes back as tool media, which vision models receive.

## Working alongside a person

The desktop is shared. A human may be typing or clicking at any moment.

- Before a step that changes state the person may care about — submitting a
  form, sending a message, deleting something, entering credentials — pause and
  confirm. Do not race a human for the cursor.
- If an action produces an unexpected desktop state, someone else may be
  driving. Look before acting again rather than retrying blind.
- Hand off cleanly: say which window and what you did, so the person can pick up.

## Tools

| Tool | Purpose |
|---|---|
| `pelorus_desktop()` | Windows with geometry, titles, pids, shell surfaces |
| `pelorus_look(window_id)` | One window's controls as a text outline |
| `pelorus_screenshot()` | Full desktop as an image for a vision model |
| `pelorus_click(ref?, at?, button?, count?)` | Click a control by reference, or a raw point |
| `pelorus_type(text, ref?)` | Type text, optionally focusing a control first |
| `pelorus_key(key)` | Press a key or chord (`Return`, `ctrl+a`) |
| `pelorus_launch(app)` | Start an installed application |
| `pelorus_window(window_id, verb)` | activate / close / minimize / restore / maximize / unmaximize |
| `pelorus_tool(name, arguments)` | Escape hatch: `scroll`, `drag`, `apps`, `wait`, `shell` |

## Prefer references over coordinates

`ref` is resolved against the live accessibility tree, so it survives a window
moving between the look and the click. `at=[x, y]` is for a point read off a
screenshot and is fragile. Reach for `ref` first.

## Security

The Pelorus API carries the desktop session user's full authority. Enabling
Pelorus also turns on the accessibility bridge for every application, so UI text
is readable by any process in the session. The endpoint is LAN-only and uses a
self-signed certificate; TLS verification is intentionally disabled. Do not point
this skill at an internet-reachable host, and do not store credentials in the
desktop session.
