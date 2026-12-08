# Heartbeat

Periodic timer (`src/decafclaw/heartbeat.py`) that reads `HEARTBEAT.md` files, splits on `##` headers, and runs each section as an isolated `TurnKind.HEARTBEAT_SECTION` (`TaskMode.HEARTBEAT`) turn.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `HEARTBEAT_INTERVAL` | `30m` | Interval (`30m`, `1h`, `1h30m`, or seconds). Empty or `0` disables |
| `HEARTBEAT_USER` | `""` | Mattermost user ID for DM reports |
| `HEARTBEAT_CHANNEL` | `""` | Mattermost channel ID for reports (overrides `HEARTBEAT_USER`) |
| `HEARTBEAT_SUPPRESS_OK` | `true` | Collapse sections starting with `HEARTBEAT_OK` |

Reporting is optional: tasks still execute and emit inbox notifications (`category="heartbeat"`) even when Mattermost destination settings are empty.

## `HEARTBEAT.md`

Two files merge at runtime (admin sections first, then workspace):
- `data/{agent_id}/HEARTBEAT.md` — admin-managed (read-only to workspace tools)
- `data/{agent_id}/workspace/HEARTBEAT.md` — agent-managed

Content before the first `##` runs as `"General"`. Each `## Section` runs in its own isolated turn. Sections may begin with optional YAML frontmatter specifying `allowed-tools` and `disallowed-tools` to scope available tools for that section.

**Security model:** Heartbeat turns are **unattended** (`TaskMode.HEARTBEAT`) and do **not** bypass shell or skill-activation confirmation rules — any un-allowlisted shell command or workspace skill activation is denied outright rather than prompted. Grant shell access explicitly via `shell_allow_patterns.json`.

## `HEARTBEAT_OK` & Reporting

Sections with nothing to report should start their reply with `HEARTBEAT_OK` (start-anchored, case-insensitive, first 300 chars via `sentinels.response_starts_with_sentinel`). Abnormally terminated turns (`max_iterations` or `loop_breaker`) never count as OK even if `HEARTBEAT_OK` appears in a preamble.

- **Mattermost:** Posts a thread marker, updates per-section placeholders (`⏳` → result or `✅ Title — OK`), and edits the summary marker (`all OK` / `done`).
- **Manual trigger:** `heartbeat_trigger` tool runs a cycle immediately.
- **Overlap protection:** Skips a tick with a warning if the previous cycle is still running.
