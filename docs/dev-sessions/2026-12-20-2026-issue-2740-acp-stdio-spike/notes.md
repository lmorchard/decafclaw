# #2740 — Spike: ACP (agent-client-protocol) stdio transport fit

Date: 2026-12-20
Scope: read-only evaluation. No production code, dependencies, or config
changed. Doc-only change, so dependency setup and the test baseline were
skipped per project convention; no code paths were touched.

## TL;DR

- The ACP ecosystem is real and healthy (Zed + JetBrains co-development;
  Python SDK `agent-client-protocol` 1.1.0 shipped Nov 26, 2026), but
  **Les's active environment has no ACP client**: no Zed, no JetBrains
  IDEs, no Emacs; Neovim (LazyVim) drives Claude Code through
  `claudecode.nvim`, which is not ACP; VS Code.app is installed but has no
  `code` CLI on PATH and no agent-use evidence; marimo has a config dir
  with an empty `marimo.toml`.
- The adapter itself would be cheap: DecafClaw's surfaces map cleanly onto
  ACP's lifecycle (§2), and the existing headless-client transport
  (`client/transport.py`) proves the WS/REST surface an ACP bridge needs
  is small.
- But DecafClaw is an assistant agent (vault, schedules, notifications,
  Mattermost/web/TUI), not a project-rooted coding agent. ACP clients are
  coding-agent UIs: they expect diff review, cwd semantics, and
  fs/terminal delegation. An ACP front would deliver a degraded coding
  experience and duplicate what OpenCode/Claude Code already provide in
  Les's Neovim workflow.
- **Recommendation: close as unneeded for now** (defer with re-open
  triggers). If Les wants it anyway, minimal scope is in §4. The final
  confirmation is Les's — the issue's success conditions reserve it.

## 1. Client landscape

### Ecosystem (web research, Dec 2026)

- Protocol: JSON-RPC 2.0 over stdio; created by Zed (Aug 2025),
  co-developed with JetBrains (partnership announced Oct 2025). Spec is
  v1 with version/capability negotiation in `initialize`.
- Clients: Zed (reference), JetBrains IDEs (rolling out), Neovim
  (agentic.nvim, CodeCompanion.nvim, avante.nvim), Emacs (agent-shell),
  VS Code (community extension), plus AionUi, marimo, Obsidian, DeepChat,
  Tidewave, Sidequery, aizen, and web via the AI SDK.
- Agents: 18+; Gemini CLI is the reference implementation; Goose
  (`goose acp`) and Cline CLI are native; Claude Code and Codex work via
  adapters (Zed built the Claude Code bridge). Registry:
  agentclientprotocol.com.
- Python SDK: `agent-client-protocol` (package `acp`), 1.1.0 stable
  (Nov 26, 2026), 1.2.0rc1 (Nov 30, 2026); generated Pydantic schema,
  asyncio stdio transports, permission-broker helpers. This is the
  package behind `HKUDS/nanobot`'s `nanobot acp`.

### Les's environment (host probe, read-only)

| Client | Status | ACP? |
| --- | --- | --- |
| Neovim (LazyVim) | installed, active | No — uses `claudecode.nvim` (Claude Code's own IDE protocol, not ACP) |
| OpenCode | installed, active | No — an agent with its own protocol; already the coding-agent path |
| Claude Code | via claudecode.nvim in Neovim | Works in Zed only through Zed's bridge adapter |
| VS Code | app installed; no `code` CLI on PATH | Community ACP extension exists; no evidence of use |
| marimo | config dir present, `marimo.toml` empty | Listed as an ACP client; not configured |
| Zed / JetBrains / Emacs | not installed | — |

**(a) Answer:** no ACP client is actively used today. The only realistic
candidates, if one were adopted: Neovim via agentic.nvim/CodeCompanion.nvim
(one plugin away from the current setup), VS Code via the community
extension, or marimo. None is decisive — this matches the issue's
chicken-and-egg premise.

## 2. Architecture fit

DecafClaw's convention already anticipates this: "ConversationManager
owns every agent loop. Transports are thin adapters." An ACP front is
one more transport.

### Deployment shape: bridge, not embedded

- **Bridge (fits):** a `decafclaw-acp` stdio subprocess spawned by the
  editor, speaking ACP and driving the *running* DecafClaw server over
  the existing WS/REST API — exactly what `client/transport.py`
  (`WSTransport`) + `client/run.py` (`drive_turn`) already do for
  `decafclaw-client`. Preserves the single-daemon design: one bot per
  Mattermost account, schedules, vault, shared `data/{agent_id}`, and
  confirmation recovery across restarts.
- **Embedded (does not fit):** nanobot-style full agent inside the
  spawned subprocess. Conflicts with DecafClaw's daemon design (schedules,
  wakes, one-bot constraint, shared data dir, persistent confirmations).

### Mapping

| ACP (agent side) | DecafClaw surface |
| --- | --- |
| `initialize` | Static capability advertisement. No DecafClaw equivalent needed; auth is the existing cookie token (`decafclaw_session`, from `DECAFCLAW_TOKEN`/`web_tokens.json`), not ACP `authenticate`. |
| `session/new` | `POST /api/conversations` → conv_id. ACP session id ↔ conv_id. |
| `session/prompt` | WS `{"type":"send"}` → `ConversationManager.enqueue_turn(kind=TurnKind.USER)`; the `TurnFuture` resolves on `turn_complete` → prompt response with stop reason. |
| `session/update` (agent_message_chunk, tool_call, …) | WS streaming events (chat chunks, tool-call updates, status) fanned out via `manager.subscribe(conv_id, cb)`. |
| `session/cancel` | WS `{"type":"cancel_turn"}` → `manager.cancel_turn`. |
| `session/request_permission` (agent→client) | WS `confirm_request` event; options allow_once / allow_always / reject ↔ `ConfirmationResponse(approved, always, feedback)` (`confirmations.py`). DecafClaw's shell "always allow" patterns persist server-side (`_save_allow_pattern`). |
| `session/load` / history (optional) | `load_history` WS message + REST conversation listing. |
| Client `fs/read_text_file`, `fs/write_text_file`, `terminal/*` | **Not adopted** — advertise without these capabilities. DecafClaw's file/shell tools run server-side with workspace boundaries and the security monitor. |
| Widgets (`widget_response`, progress_tracker sticky) | No clean ACP analogue. Input widgets could map to `elicitation/create`; progress stickies have no mapping (gap — they would be lost). |
| Client-provided MCP servers | Not part of ACP v1 itself; some client SDKs can pass MCP config at session setup. **Reject by default** — see §3. |

Gaps needing work if built: widget/progress fidelity, multi-session
multiplexing (the WS protocol's `select_conv` binds one conversation per
connection), and a re-attach story for persistent confirmations across
server restart (ACP permission requests are per-connection).

## 3. Auth and approval story

**(c) Answer:**

- **Confirmation gates map cleanly.** They are persistent, typed
  `confirmation_request`/`confirmation_response` messages with registered
  handlers and post-restart recovery — a better substrate than ACP's
  per-connection permission requests. The editor's permission dialog
  becomes a remote control over the same persistent queue; the Web UI /
  Mattermost approval surfaces remain canonical.
- **Never auto-approve across the ACP boundary.** `--auto-confirm` stays
  an explicit operator flag; editor-driven sessions prompt by default.
  Confirmation types that do not map (widgets, `EndTurnConfirm` review
  gates) must be denied, not approved.
- **Client-provided MCP servers: reject by default.** DecafClaw's
  capability configuration is deliberately server-side: admin files are
  read-only to file tools, MCP servers are global admin config
  (`data/{agent_id}/mcp_servers.json`), skill trust flows through
  `grants_capability` tiers, and `secret_policy` redaction covers admin
  tools. Editor-provided MCP servers would bypass all of that. ACP v1 has
  no client→agent MCP channel anyway; the real risk is the bridge adopting
  the client's `fs/*`/`terminal/*` — it must not.
- **Workspace boundaries hold if the bridge maps sessions to DecafClaw
  conversations.** The editor's cwd must not become the agent's
  workspace: file tools enforce admin-read-only + workspace-writable, and
  `check_shell_approval()` enforces the workspace boundary via the
  security monitor and allow patterns. An ACP-driven turn gets exactly
  the treatment a Mattermost turn gets.
- Trust asymmetry: the ACP client is untrusted with respect to capability
  grants; it can propose, not grant.

## 4. Recommendation

**(d) Recommendation: close as unneeded for now** (defer with re-open
triggers):

1. No ACP client in the active environment (§1); building one entrenches
   the chicken-and-egg problem in code.
2. Fit mismatch: ACP clients are coding-agent UIs; DecafClaw's tool
   surface is assistant-oriented (vault, schedules, notifications, MCP).
   The adapter would deliver a degraded coding experience and duplicate
   OpenCode/Claude Code, which already cover the editor workflow.
3. Existing surfaces (Web UI, Mattermost, TUI, `decafclaw-client`,
   OpenCode/Claude Code) already cover every workflow Les actually uses.

**Re-open triggers:** Les installs Zed, or adopts an ACP-capable
Neovim/VS Code setup for a real task; or a concrete workflow emerges that
needs DecafClaw's assistant tools (vault/schedules/MCP) inside an editor.

**Minimal scope if built (for the record): S–M.**

- New `decafclaw-acp` entry point (stdio) using
  `agent-client-protocol>=1.1` (exact-pinned per dependency policy).
- Bridge over the existing WS/REST API (reuse the `WSTransport` pattern);
  session ↔ conversation.
- Permission mapping over `confirm_request`/`confirm_response`; no client
  fs/terminal adoption; no client MCP.
- Tests: fake-transport unit tests + golden JSON-RPC fixtures; wire types
  via `message_types.json` if new WS messages are needed.
- Estimate: one to two focused sessions; riskiest parts are widget /
  progress fidelity, cancel + restart semantics, and multi-session
  multiplexing.

**Question for Les (the issue's success conditions reserve the human
confirmation):** is there a concrete editor workflow — e.g., driving
DecafClaw from Neovim via agentic.nvim, or from Zed — that you would
actually use? If yes, file the implementation issue with the scope above;
if no, close this spike.

## Evidence limits

- Client landscape is from public web sources (Dec 2026) and read-only
  host probes (`/Applications`, `which`, `~/.config`); I cannot know
  which editors Les would adopt — that confirmation is reserved for him.
- No live ACP handshake test was run: that would require installing a
  client or the SDK dependency, which the spike's limits forbid.
- The mapping in §2 is verified by reading code
  (`conversation_manager.py`, `confirmations.py`, `client/transport.py`,
  `client/run.py`, `web/message_types.json`, `tools/shell_tools.py`), not
  by execution.