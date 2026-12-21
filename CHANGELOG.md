# Changelog

All notable changes to DecafClaw will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### ⚠️ Deployment Notes
<!--
When changes require manual pre- or post-deployment steps (e.g. systemd units,
migrations, new env vars, reindexing), document them here and add the git trailer:
  Deploy-Action: manual
  Deploy-Note: <short summary of action>
to the commit/PR. deploy_runner.py will refuse automated rollouts until acknowledged.
-->

### Added
- Browser extension (#2782): `contrib/browser-extension/` ships a per-platform MV3 manifest pair — Chrome `sidePanel` + `background.service_worker`, Firefox `sidebar_action` + `background.scripts` event page — with a working background: a `/ws/browser` client (token auth, hello/ping-pong, reconnect with backoff), debounced tab fingerprints to `POST /api/browser/tab`, and a Linkding-save button posting to `POST /api/browser/linkding/save`. The options page stores a loopback-only URL plus `dfc_` token; the panel frames the Web UI with a `#token=` fragment handoff and restores the active conversation via `?conv=`. Manifest-pair and socket-fake tests gate both sides (`tests/test_browser_extension.py`, `make test-js`).
- Eager background compaction (#2662): opt-in `compaction.eager_threshold_ratio` (default `null`, env `COMPACTION_EAGER_THRESHOLD_RATIO`, also an `extensions.compaction` option). A turn that settles above `ratio × threshold` but below the hard compaction threshold stages a summary in memory via an unawaited out-of-band task (`src/decafclaw/compaction/eager.py`) — no turn latency, no transcript-file writes. The next `maybe_compact` over the hard threshold adopts the staged summary when the live history prefix still matches (identity-checked: in-place tool-result clearing passes; manual compact/fork/restore invalidates), preserving delta turns appended after the snapshot boundary without re-running the summarizer; diverged histories fall back cleanly to synchronous `compact_history`. Staging is bounded by `EAGER_STAGE_TIMEOUT_SEC` and every staging/adoption failure is fail-open.
- The Files tab can edit `.md`/`.markdown` workspace files in the Milkdown WYSIWYG markdown editor used by Vault pages (#2699): a toolbar toggle (M↓) swaps between the raw CodeMirror editor and the rich editor, flushing pending edits and carrying live text across in both directions, with saves going to the same `PUT /api/workspace/{path}` endpoint and mtime conflict handling. View mode still shows raw text, and the mode preference is not persisted across page loads.
- The Chats sidebar's `+ New` menu groups specialist agents behind a single **Specialist** row with a nested flyout (#2622): the top-level popup stays two entries (Chat, Specialist) as the profile catalogue grows, and with no standalone profiles the popup holds Chat alone. The flyout opens on hover (150 ms intent with a safe-travel corridor so a diagonal move into it never dismisses), click, or keyboard (ArrowRight/Enter); ArrowDown/ArrowUp move between profiles, Escape closes only the flyout and returns focus to the Specialist row. It anchors beside the popup (`--sfly-*` variables), flipping to the popup's left side when the default placement would clip the viewport edge. Choosing a profile keeps the existing behaviour: create in the folder being viewed on the active model, pinned to the profile, with the visible kickoff turn.
- Browser sensory bridge and page-sensing tools (#2152): the daemon now serves `/ws/browser`, a local WebSocket the browser companion extension (#2151) connects to with its `dfc_` token (`?token=`, loopback-only on the extension side). Two new on-demand tools — `browser_get_active_tab` (URL, title, description, byline, published date, readable-text excerpt) and `browser_read_selection` (selected snippet plus anchor context) — query the extension's ephemeral active-tab buffer over that channel; reads are strictly tool-initiated, with no passive keystroke or form tracking. Timeout via `http.browser_bridge_timeout_sec` (default 10 s, `HTTP_BROWSER_BRIDGE_TIMEOUT_SEC`). `scripts/browser_bridge_demo.py` impersonates the extension so the tools can be verified live without a browser. Protocol spec: `docs/interfaces/browser-bridge.md`.
- Source-grounding reflection judge (#529): opt-in `reflection.grounding_check` (default `false`). When enabled, candidate responses on turns that used a retrieval tool (`vault_read`, `vault_search`, `workspace_read`, `workspace_search`) are judged by a dedicated grounding prompt (`src/decafclaw/prompts/REFLECTION_GROUNDING.md`, per-agent override `data/{agent_id}/REFLECTION_GROUNDING.md`) that verifies factual claims against the retrieved content, instead of the general response judge; other turns keep the general judge. Judge errors fail open and judge-model routing inherits the shared verifier ladder. New eval case in `evals/source_grounding.yaml` exercises the grounded-answer path with the judge enabled.
- Over-cap image attachments are downscaled before LLM embedding (#1011): an image over `http.max_image_embed_bytes` is resized with Pillow (new direct dependency `pillow`) into a copy that fits — longest edge at most `http.image_embed_max_dimension` (2048 px default), retrying in 0.75× steps down to 512 px — cached per conversation under `<conversation_dir>/embed_cache/`, with EXIF orientation applied, no EXIF written into the copy, ICC profile kept, and transparency preserved via PNG. The stored original is unchanged; if no copy fits, the #137 "too large" placeholder is emitted as before. Attachment resolution now runs off the event loop (`asyncio.to_thread`) so the resize never blocks it.
- `presence_penalty` and `frequency_penalty` on `ModelConfig` (validated finite floats in `[-2.0, 2.0]`), forwarded by openai-compat providers into the request body when configured — the sampler-side mitigation for token-repetition loops on local MoE models like qwen4 on llama.cpp gateways (#2436).
- Repetition guard for degenerate streaming/completed responses (`src/decafclaw/llm/repetition_guard.py`): conservative verbatim-repeat detection (60+ char window, ≥5 repeats covering ≥50% of the tail, distinct-line escape for tables/code) wired into the agent's LLM call. A tripped response aborts the stream early and is replaced with an explicit error notice, so looped text is never archived into history and re-seeds the loop on retry (#2436).
- Pre-dispatch argument validation for MCP tools: the registered JSON Schema is captured per tool, so calls with missing `required` arguments or undeclared keys on closed (`additionalProperties: false`) schemas are rejected locally with an actionable `[error: ...]` instead of burning an RPC on a server that would silently strip the bad keys (#2439). Open schemas pass through untouched.
- `shell.read_only_allowed_roots` scopes read-only shell inspection to operator-approved runtime/state directories outside the workspace, with built-in secret exclusions and symlink-resolved containment (#2290).
- External deploy runner guard refusing auto-updates when commits carry `Deploy-Action: manual` (#1860 follow-up).
- CLI flag `--ack-manual` on `deploy_runner.py` allowing manual overrides.
- CLI flag `--hooks-manifest` on `deploy_runner.py`: declared pre-start/post-start deployment hooks run between `uv sync`/start and after `/health` verification, with slot validation, rollback on pre-start failure, and record-not-rollback on post-start failure (#1984).
- `required` field on MCP server config (`mcp_servers.json`, default `false`) and `required_servers` in the `/health` MCP payload. An MCP server is an external resource, so only a server that declares itself required may fail a deploy gate; a non-boolean value reads as `false`.

### Fixed
- The remote scavenger worker no longer outlives its controller (#2411). `podman/docker exec -i` never signals the container process when the exec stream closes, so a worker whose controller died was orphaned and kept writing to GitHub for ~40 minutes. The adapter now holds a liveness pipe open for the ssh session's lifetime (any controller death closes it), and an in-container guard script terminates the worker — SIGTERM, escalating to SIGKILL after 5 seconds — when the stream's stdin hits EOF, recording the reason in `$TMPDIR/scavenger-worker-termination.log`.
- The MCP servers popover no longer floats at a hardcoded corner: it anchors near the control-strip plug button that summons it (#2351), and its "This chat" checkbox now reads as availability — checked means the server's tools are usable in this conversation, unchecked means suppressed. Global enable/disable moved to the settings surface (sidebar gear → Agent Config → MCP tab) (#2351).
- Deploy and rollback no longer fail on an unreachable MCP server (#2385). The forward gate now considers only servers that are `required` **and** were connected in the pre-deploy baseline — a server that was already down, or one that never claimed reliability, has no standing. Rollback verification skips the MCP comparison entirely: a restart drops every external connection by definition, so the condition that triggered a rollback previously also failed the rollback, reporting "deploy and rollback both failed" for a service that was actually healthy. Tool-count parity is now compared per gated server rather than on the aggregate, so an unrelated server returning fewer tools no longer reads as a release regression.

---

## [0.14.0] - 2026-11-26

### ⚠️ Deployment Notes
- **Scope**: Post-deploy
- **Manual Actions Required**:
  ```bash
  # Install external deploy runner systemd service & timer
  cp deploy/decafclaw-deploy.{service,timer} ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now decafclaw-deploy.timer
  ```
- **Context**: Issue #1647 / PR #1860 introduces an external runner to automatically poll, verify `/health`, and roll back broken deployments.

### Added
- External deploy runner script `scripts/deploy_runner.py` with flock, quiesced backup, fast-forward pull, and verify/rollback (#1860).
- Calendar view, editor, REST endpoints, and RRULE recurrence support (#1921, #1926, #1927).
- Native SSH execution and file copy tools with host approval rules (#1929, #1938, #1943, #1945).
- Compact sidebar section selector replacing button tabs (#1922, #1928).
- Host capacity gauges on web dashboard (#1924, #1925).
