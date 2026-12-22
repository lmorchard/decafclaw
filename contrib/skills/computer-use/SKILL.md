---
name: computer-use
description: Operate a shared Linux desktop (webtop) as a collaborative partner. Use when you need to drive GUI applications on the shared desktop while the user watches and can take over — opens the live desktop in a Canvas web_frame tab, then runs an observe-act-verify loop (screenshot, clipboard-first text entry, click/type/key) that pauses for credentials, 2FA, and destructive steps and yields when a human is steering.
allowed-tools: computer_use_open_desktop
---

# Computer use: shared desktop, shared control

The desktop is shared. The user watches the live webtop in a Canvas
`web_frame` tab and can grab the mouse and keyboard at any moment — for a
login, a 2FA code, or a manual tweak. Drive it as a careful partner: observe,
act, verify, and hand control back cleanly.

## Start of a session

Call `computer_use_open_desktop` before your first desktop action. It opens
the Selkies webtop URL in a Canvas `web_frame` tab so the user sees the live
desktop alongside the chat. If a desktop tab is already open (`canvas_read`
shows one), do not open another — reuse it.

The URL comes from configuration (`skills.computer-use.webtop_url`, env
`COMPUTER_USE_WEBTOP_URL`, default `https://mandelbrot3:13083`); pass `url`
only when the user names a different desktop for this session.

If the tab fails with "not in allowed web_frame origins", the desktop's
hostname is missing from the user's `widgets.web_frame.allowed_origins` —
tell them the exact config key to add and stop; do not retry blind. Tailscale
MagicDNS names (like `mandelbrot3`) need an explicit allowlist entry;
`100.64.0.0/10` IPs are allowed by default.

## Control surface

Drive the desktop with whatever control tools this conversation has:

- **Pelorus tools** (`pelorus_screenshot`, `pelorus_look`, `pelorus_click`,
  `pelorus_type`, `pelorus_key`, …) from the pelorus skill — text-first:
  read the window outline, click by reference.
- **Computer-Use MCP tools** (`mcp__<server>__screenshot`,
  `mcp__<server>__clipboard_set`, …) when a Computer-Use MCP server is
  registered. A server with `mode: "on_demand"` is pulled in with
  `tool_search` or `mcp_status(action="unsuppress")` before first use.

If no desktop control tools are available, say so and stop. Never invent
coordinates or claim an action landed when you did not take it.

## The loop

1. **Observe** — take a screenshot (or Pelorus `look`) to see the current
   state. Screenshots come back as tool media; read them, do not guess.
2. **Act** — one deliberate step: click, type, key, launch.
3. **Verify** — screenshot again. Do not assume an action landed; if the
   state is not what you expected, look before acting again rather than
   retrying blind.

For long text or URLs, prefer the surface's clipboard tool (`clipboard_set`)
followed by paste (`ctrl+v`) over typing character by character — typing long
strings is slow and drops characters on some X servers.

## Handoff

The human is a participant, not an audience:

- **Pause and ask** before entering credentials, 2FA codes, solving captchas,
  deleting anything (including host-mounted files), or any action with an
  external effect — sending messages, submitting forms, purchases.
- **Yield** when the surface reports human input: a small `human_idle_ms`, a
  yield message from the server, or the user saying they are taking over. Do
  not race a human for the cursor; wait for them to finish.
- **Resume fresh**: when the user says they are done or tells you to
  continue, take a new screenshot before your next action — the desktop may
  have moved while they were driving.
- **Hand back cleanly**: say which window you acted on and what you did, so
  the person can pick up exactly where you left off.

## Security

The desktop session carries its user's full authority. Do not store
credentials in the desktop session, do not point this workflow at an
internet-reachable host, and treat host-mounted files as production data.