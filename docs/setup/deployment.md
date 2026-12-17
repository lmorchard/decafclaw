# Deployment

Deploy DecafClaw as a persistent systemd user service on a Debian 12+ VM.

## How it works

Deploy runs as a systemd user service: `scripts/deploy.sh` applies updates, the unit carries the stop budget and resource limits, and post-start hooks (like the deploy watch) extend the chain. Subagent memory limits and shell scope limits keep a runaway child from taking the host down.

## Quick Start

1. Clone the repository and run the VM setup script:
   ```bash
   git clone https://github.com/lmorchard/decafclaw.git ~/decafclaw
   cd ~/decafclaw
   ./scripts/setup-vm.sh
   ```
2. Configure `~/decafclaw/.env` (or `data/{agent_id}/config.json` with `${VAR}` references in `.env`) with your LLM provider, optional Mattermost credentials, `HTTP_ENABLED` and `HTTP_SECRET`, and `TABSTACK_API_KEY`. See [Installation](installation.md) and [LLM Providers](providers.md).
3. Start the service and check logs:
   ```bash
   systemctl --user enable --now decafclaw
   systemctl --user status decafclaw
   journalctl --user -u decafclaw -f
   ```

## Deploying Updates

### Via chat (`/update` / `!update`)

`/update` is a human-only side-effect command with no LLM turn or archive write:
1. `/update` fetches and previews incoming commits against `origin/production` (or upstream).
2. The command refuses if any conversation has an active turn, the working tree is dirty, or the target is not a fast-forward.
3. `/update confirm` (or `--yes`) starts `decafclaw-deploy.service` and reports the result after restart via a wake turn.

### External deploy runner (`scripts/deploy_runner.py`)

The runner executes under system Python (never importing `decafclaw` so a broken checkout cannot break rollback) under a `flock`, invoked by `decafclaw-deploy.service` and `decafclaw-deploy.timer` (5-minute poll) or manually:

```bash
/usr/bin/python3 ~/decafclaw/scripts/deploy_runner.py \
    --repo-dir ~/decafclaw \
    --ref origin/production \
    --health-url http://127.0.0.1:18880/health \
    --backup-cmd ~/decafclaw/scripts/backup.sh \
    --notify-file ~/.decafclaw/decafclaw/workspace/notifications/inbox.jsonl
```

The runner executes this sequence: lock → resolve non-quarantined candidate SHA ahead of `HEAD` → idle check (`--defer-busy` skips busy ticks and notifies once past `--deferral-cap-hours`, default 6) → manual-action guard (`Deploy-Action: manual` trailer or `### ⚠️ Deployment Notes` in `CHANGELOG.md` blocks with exit 5 unless `--ack-manual`) → backup (refuses stop on failure unless `--allow-no-backup`) → stop → fast-forward → `uv sync` → `pre_start` hooks → start → check `/health` (matching commit SHA, `status == "ok"`, no MCP connected-server or tool-count regression; rolls back to `last_good` on failure) → `post_start` hooks (failure notifies without rollback).

- State and quarantine: `~/.local/state/decafclaw-deploy/state.json` tracks `last_good`, `quarantined` (after `--max-attempts`, default 2), `last_attempt`, `first_seen`, `deferral_notified`, and `manual_notified`. Corrupt state refuses to deploy rather than resetting.
- Hooks manifest (`--hooks-manifest`): JSON with `pre_start` (`when: "pre-start"`) and `post_start` (`when: "post-start"`) arrays. Hooks must be idempotent (safe to run twice). Hook commands may carry deploy facts via `{{prev_sha}}`, `{{new_sha}}`, and `{{deployed_at}}` placeholders, substituted at execution time; unknown placeholder names are rejected at manifest load. Example: a `post_start` hook running `scripts/deploy_watch.py --prev-sha {{prev_sha}} --new-sha {{new_sha}} --deployed-at {{deployed_at}}` arms the [post-deploy health watch](../behavior/deploy-watch.md) (#2334) — a delayed wake turn in a dedicated conversation that inspects the runtime window and alerts only on subtle regressions. The watch helper resolves its token from `--token`, `DECAFCLAW_WEB_TOKEN`, or the agent's `web_tokens.json`; a systemd hook running with neither `DECAFCLAW_AGENT_ID` nor `DATA_HOME` set looks for the token file under `<cwd>/data/decafclaw/`, so deployments with a non-default agent ID or data home must pass `--tokens-file` or set `DECAFCLAW_WEB_TOKEN`.
- Branch protection: create and protect `production` (`git switch -c production main && git push -u origin production`) before enabling `decafclaw-deploy.timer`.
- Exit codes: `0` success, up-to-date, or post-start-hook-failed; `1` configuration or manifest error; `2` refused before stop (guard, health, backup); `3` rolled back; `4` deploy and rollback both failed; `5` lock, quarantined, or manual-action blocked.
- Manual fallback: `scripts/deploy.sh` backs up and pulls without `/health` verification or rollback.

### Bounding child commands

Child commands (`git`, `systemctl`, `uv sync`, backup) can block in uninterruptible D-state on a `hard` NFS mount, where `subprocess.run(timeout=...)` hangs in `wait()`. `_run_command` spawns each child in its own session (`start_new_session=True`), uses `communicate(timeout=...)`, calls `killpg` without waiting on expiry, and returns exit `124` without reading partial output. `DECAFCLAW_DEPLOY_COMMAND_TIMEOUT` defaults to `1800` seconds (`0` disables). A backup timeout (`124`) returns `EXIT_REFUSED` (`2`).

### Backups (`scripts/backup.py`)

`scripts/backup.py` archives non-reproducible state (`workspace/sessions/`, `drafts/`, `todos/`, `notifications/`, `newsletter/`, `config.json`, `USER.md`, `CUSTOM.md`, `skills/`, `approval_state/`, `schedules/`, `scheduled_wakes/`, `file_watches/`, `secrets/`, `web/`, `web_conversations.json`, `workspace_index.json`, plus repo `.env` as `env` with mode `0600`) to `backups/decafclaw-YYYYMMDD-HHMMSS.tar.gz` and a `.json` manifest. It excludes git checkouts, `.venv`, `embeddings.db*`, telemetry and audit logs, and prior backups. It retains 5 archives and 30 manifests, and defers when `/health` reports an active turn (up to 4 deferrals; `--force` overrides).

Install via `deploy/decafclaw-backup.{service,timer}` (`TimeoutStartSec=45min`). To restore: stop the service, extract the archive into a fresh data directory, extract `env` to `~/decafclaw/.env`, restart, and run `make reindex`.

## Systemd Unit and Stop Budget

`~/.config/systemd/user/decafclaw.service` runs as a user service (`Restart=always`, `StartLimitBurst=5`, `StartLimitIntervalSec=300`, `KillMode=mixed`). Enable boot persistence with `loginctl enable-linger`.

`deploy/decafclaw.service` uses `TimeoutStopSec=${DECAFCLAW_TIMEOUT_STOP_SEC}` so systemd's stop timeout equals `RESTART_ON_IDLE_MAX_WAIT_SEC + 30s` (default `150s`). This prevents systemd from sending `SIGKILL` during on-idle restart drains:

```bash
python3 scripts/install-systemd-unit.py install   # render and daemon-reload
python3 scripts/install-systemd-unit.py check     # exit 1 if live unit is too small
python3 scripts/install-systemd-unit.py print     # inspect rendered unit
```

## Subagent Memory Limits

`opencode_send` and `claude_code_send` run inside transient systemd user scopes (`systemd-run --user --scope --quiet -p MemoryMax=50% -p MemoryHigh=40% -- <cli>`) when the user systemd instance delegates the `memory` cgroup controller (`cgroup.controllers`). Disable per skill via `skills.<name>.memory_cap_enabled: false` (or `OPENCODE_MEMORY_CAP_ENABLED=false` / `CLAUDE_CODE_MEMORY_CAP_ENABLED=false`), or set empty `memory_max` and `memory_high` in `config.json`. Keep `MemoryMax` off the main `decafclaw.service` unit so subagent OOMs never kill the daemon.

## Shell Command Limits

`shell` commands and background jobs run in transient systemd scopes:

```
systemd-run --user --scope --quiet -p MemoryMax=40% -p MemorySwapMax=0 -p CPUWeight=50 -p TasksMax=512 -- /bin/sh -c <command>
```

Defaults (`config.shell` / `SHELL_*`): `resource_limits_enabled: true`, `memory_max: "40%"`, `memory_high: ""`, `memory_swap_max: "0"`, `cpu_weight: 50`, `tasks_max: 512`. `memory_swap_max: "0"` stops capped commands from thrashing into swap. `memory_high` stays empty so capped processes hit a fast OOM kill instead of throttling until timeout. Missing controllers or macOS degrade per controller cleanly.

## HTTPS Callback Endpoint for Notification Actions

The ntfy web client (`https://ntfy.lmorchard.com`) fetches its Approve/Deny
action URLs from a browser document. An `http://` callback URL is blocked as
mixed content before the request leaves the browser (bare
`TypeError: NetworkError`, nothing in the server log), and even with a
matching scheme the browser enforces CORS and — from a public page to a
private tailnet address — Chrome's Private Network Access rule. Native apps
(OkHttp, URLSession) perform the request outside a document and are
unaffected.

Serve the HTTP listener over the tailnet's MagicDNS name with `tailscale
serve`, which reuses the already-provisioned tailnet certificate, adds no new
server, and keeps the callback off the public internet:

```bash
tailscale serve --bg --https=443 18880
```

Point `http.base_url` at the HTTPS endpoint (`HTTP_BASE_URL=https://decafclaw.bun-velociraptor.ts.net`,
or `"http": {"base_url": ...}` in `data/{agent_id}/config.json`), and allowlist
the page origin so the server answers its preflights:

```bash
HTTP_ALLOWED_ORIGINS='["https://ntfy.lmorchard.com"]'
```

(`"allowed_origins": ["https://ntfy.lmorchard.com"]` in `config.json` works
the same.) Only the `/actions/*` callback routes are affected — the web UI is
same-origin and needs no entry. The default empty allowlist emits no CORS
headers at all. Server-side delivery to ntfy keeps verifying TLS; nothing in
this setup disables certificate validation. See
[HTTP Server](../interfaces/http-server.md) for the middleware behavior.

## Troubleshooting

- Service fails: run `journalctl --user -u decafclaw -n 50` or `uv run decafclaw`.
- Bot silent in Mattermost: make sure that only one instance is running, and check `MATTERMOST_REQUIRE_MENTION`.
- MCP failures: run `journalctl --user -u decafclaw | grep "MCP server"`, and make sure that `npx` and `uvx` are on `PATH`.

## Configuration

Runtime knobs live in the app config, not the unit — see the [Configuration Reference](config.md); systemd-level limits are documented above.

## See also

- [Installation](installation.md)
- [Deploy Watch](../behavior/deploy-watch.md)
- [Notifications](../behavior/notifications.md)
- Tests: [`tests/test_stop_budget.py`](../../tests/test_stop_budget.py)
