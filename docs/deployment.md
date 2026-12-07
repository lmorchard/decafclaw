# Deployment

Deploy DecafClaw as a persistent systemd service on a Debian VM.

## Prerequisites

- Debian 12+ VM (tested on Proxmox)
- Network access to your Mattermost server and LLM endpoint
- SSH access as a regular user

## Quick Start

### 1. Initial setup

SSH to the VM and run the setup script:

```bash
# Clone the repo first (or scp the script over)
git clone https://github.com/lmorchard/decafclaw.git ~/decafclaw
cd ~/decafclaw
./scripts/setup-vm.sh
```

This installs Python, uv, Node.js, clones the repo, installs dependencies, and sets up the systemd service.

### 2. Configure

Edit `~/decafclaw/.env` with your settings:

```bash
vim ~/decafclaw/.env
```

Required:
- LLM connection — either a `providers` + `model_configs` block in `config.json` (preferred, see [installation.md](installation.md) and [providers.md](providers.md)) or the legacy `LLM_URL` / `LLM_MODEL` / `LLM_API_KEY` env vars
- `MATTERMOST_URL`, `MATTERMOST_TOKEN`, `MATTERMOST_BOT_USERNAME`

Optional:
- `TABSTACK_API_KEY` — for web browsing tools (via tabstack skill)
- `HEARTBEAT_INTERVAL`, `HEARTBEAT_CHANNEL` — for periodic tasks
- See [installation.md](installation.md) for full config reference

### 3. Start

```bash
systemctl --user start decafclaw
systemctl --user enable decafclaw   # start on boot
```

### 4. Verify

```bash
systemctl --user status decafclaw
journalctl --user -u decafclaw -f   # live logs
```

## Deploying Updates

### Via Chat Command (/update)

You can check for and apply updates directly from the web chat interface (or Mattermost via `!update`):

1. **Check for updates:** Type `/update` in the chat input. DecafClaw fetches and resolves the deploy candidate (`origin/production` when it exists, else the current branch's upstream) and displays incoming commits. If already up to date, it lets you know and stops. The preview also notes that the automated deploy timer will pick the commits up on its own within one interval.
2. **Safety guards:**
   - **Active turns:** If any conversation is currently running an active turn, `/update` refuses and names the busy conversations. Nothing is deployed.
   - **Dirty working tree:** If the working tree has uncommitted modifications or staged changes, `/update` aborts.
   - **Fast-forward only:** The candidate must be a fast-forward of `HEAD`.
3. **Start the deploy:** Type `/update confirm` (or `/update --yes`). DecafClaw starts the same unit the timer uses (`systemctl --user start --no-block decafclaw-deploy.service`) and returns immediately. The external deploy runner owns the stop, backup, fast-forward, `uv sync`, start, `/health` verification, and rollback. Its result is delivered back to the conversation through a post-restart wake.

The automated timer (`decafclaw-deploy.timer`) is the other trigger for exactly this path; manual and automatic deploys cannot run twice because the runner holds a `flock`.

*Note:* `/update` is a human-only side-effect command — it initiates no LLM turn, writes no archive entry, and is strictly inaccessible to agent tools and skills.

### Via SSH

After pushing changes to the repo:

```bash
ssh vm
cd ~/decafclaw
./scripts/deploy.sh
```

Prefer the same unit the timer and `/update` use, so the backup and health gate
run:

```bash
systemctl --user start decafclaw-deploy.service
```

`scripts/deploy.sh` remains a manual fallback; it takes a backup before pulling
but does not verify `/health` or roll back.

### External deploy runner

`scripts/deploy_runner.py` performs the whole deploy from outside the agent
process: lock, resolve a candidate, wait for idle, back up, stop, fast-forward,
`uv sync`, start, verify `/health`, and roll back on failure. It runs under the
system Python and never imports the `decafclaw` package, so a broken deploy
cannot take the rollback logic down with it.

```bash
# Manual run (also how the systemd oneshot invokes it)
/usr/bin/python3 ~/decafclaw/scripts/deploy_runner.py \
    --repo-dir ~/decafclaw \
    --ref origin/production \
    --health-url http://127.0.0.1:18880/health \
    --backup-cmd ~/decafclaw/scripts/backup.sh \
    --notify-file ~/.decafclaw/decafclaw/workspace/notifications/inbox.jsonl
```

The runner refuses to stop the service when `--backup-cmd` is missing or fails;
`--allow-no-backup` exists for hosts where no data restore is possible. The
backup command is the deployment's own shared script — the runner does not
ship one, because a data backup is site-specific.

**Units.** `deploy/decafclaw-deploy.service` is the oneshot; install it next to
the app unit and enable `deploy/decafclaw-deploy.timer` to check every five
minutes:

```bash
cp deploy/decafclaw-deploy.service deploy/decafclaw-deploy.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now decafclaw-deploy.timer
```

**Guard and poll policy.** The candidate is `origin/production` when it is
ahead of `HEAD` and its SHA is not quarantined. The runner compares SHA
membership, never commit timestamps: rebases preserve author dates, so a
timestamp rule can starve a genuine fix forever. With `--defer-busy` (the
timer's mode) a busy turn skips the tick and the next tick re-derives
everything; a manual run without it waits up to `--idle-timeout`. A candidate
that stays busy past `--deferral-cap-hours` (default 6) produces exactly one
notification, so starvation is loud rather than silent.

**Manual intervention guard.** When changes require pre- or post-deployment steps
(migrations, systemd unit updates, new credentials, embedding reindexing), the
runner halts before stopping the service:
- **Git Commit Trailer**: Any commit in `HEAD..candidate` carrying `Deploy-Action: manual`
  causes the runner to return exit code 5 (`EXIT_BLOCKED`) and emit a high-priority
  alert with the `Deploy-Note` and `CHANGELOG.md` notes.
- **CHANGELOG.md**: Steps must be documented under `### ⚠️ Deployment Notes` in `CHANGELOG.md`.
- **Throttling**: The alert is posted once per candidate SHA in `state.json`'s `manual_notified`.
- **Overriding**: Run `./scripts/deploy.sh` or `deploy_runner.py --ack-manual` to proceed with deployment once manual steps are completed.

**Deployment hooks.** Changes that need recurring, automatable deployment steps
declare them per-repo in a JSON manifest passed with `--hooks-manifest`; the
runner executes them itself between the documented steps. There is deliberately
no tier or classification field: with no observed `Deploy-Action` trailers yet,
any rule deciding which changes are "truly breaking" would be speculation
(#1984).

```json
{
  "pre_start": [
    {"name": "vault-migration", "when": "pre-start",
     "command": "uv run scripts/migrate_vault_root.py --from ... --to ... --apply"}
  ],
  "post_start": [
    {"name": "reindex", "when": "post-start", "command": "make reindex"}
  ]
}
```

Idempotent migration scripts such as `scripts/migrate_vault_root.py` and
`scripts/migrate_to_vault.py` are the canonical pre-start hooks; `make
reindex`-style warm-up is the canonical post-start hook. Each entry declares
`when` and must sit in the slot matching that declaration; a `post-start` hook
listed under `pre_start` (or any other manifest error: unreadable file,
unknown top-level key, missing `command`) is rejected with exit `1` before any
deploy step runs, rather than executing in the wrong slot. Hooks run in
declared order within each slot, and the first non-zero exit stops the rest:

- **Pre-start** hooks run between `uv sync` and `systemctl --user start`
  (migrations, schema changes). A failure aborts the deploy and takes the
  existing rollback path to `last_good` (exit `3`): a failed migration is the
  failure mode the runner already handles, triggered one step earlier.
- **Post-start** hooks run after `/health` verification succeeds, before
  `last_good` updates (reindex, cache warm, smoke tests). A failure there must
  not roll back — the service is already healthy and serving, so rolling back
  would convert a partial success into an outage. The runner records the
  failure (high-priority notification), leaves `last_good` unset for that
  attempt, and exits `0`.
- Every hook inherits the command watchdog, so a hook wedged in a `hard` NFS
  mount is abandoned with exit `124` like any other child command instead of
  holding the deploy lock.
- **Idempotency is the hook author's contract, documented, not enforced.** The
  runner re-runs pre-start hooks on the next attempt after a rollback, so a
  hook that is not idempotent corrupts state on retry; the runner cannot prove
  idempotency.

`~/.local/state/decafclaw-deploy/state.json` holds `last_good` (the rollback
target), `quarantined` (SHA → reason), `last_attempt` (SHA + consecutive
failures), `first_seen` (when a busy candidate was first skipped), and
`deferral_notified` (which candidates have already been surfaced). A corrupt
or unreadable state file refuses to deploy and notifies; it never silently
resets, which would clear the quarantine and re-deploy a known-bad commit.
After `--max-attempts` failures (default 2: one retry) the SHA is quarantined;
delete its entry to retry.

**Production branch and timer.** Create `production` from `main`, protect it
(require review, no direct pushes), and check the live checkout out on
`production` tracking `origin/production`. Pushing to `production` then
becomes the deploy capability: the human checkpoint moves from `/update
confirm` to the PR merge. Do not enable the timer on a repository where the
deploy branch is unprotected.

```bash
git switch -c production main
git push -u origin production
# Protect `production` in the repository settings before enabling this.
systemctl --user enable --now decafclaw-deploy.timer
systemctl --user disable --now decafclaw-deploy.timer   # stop polling
```

The timer fires every five minutes with up to a minute of jitter and is
`Persistent=false`: a missed tick is recovered by the next one. With no
candidate the run is silent (no notification, no journal noise beyond the
fetch).

**Verification.** The deploy gate requires the serving process to report the
target commit, `status: "ok"`, and no regression in the MCP connected-server
set or total tool count compared with the pre-deploy snapshot. The commit
field and MCP set/count come from the deploy-grade `/health` payload
([http-server.md](http-server.md#get-health)); a stale process is detected by
the SHA mismatch. Both timeout paths are separate code paths: no answer
*before* the deploy refuses to deploy; no answer *after* the deploy rolls back.

**Exit codes.** `0` success or already at the candidate — including a deploy
whose post-start hook failed, which is reported, not rolled back; `1`
configuration error (including an unreadable or mis-slotted hook manifest);
`2` refused before stopping the service (guard, health, backup); `3`
deployed and rolled back; `4` deploy and rollback both failed (a human is
needed); `5` blocked by another run's lock, a quarantined SHA, or required
manual action.

### Bounding a child command

Every command the runner shells out to — `git`, `systemctl`, `uv sync`, the
backup — can block on a `hard` NFS mount. Such a process sits in *uninterruptible
sleep* (D-state), where SIGTERM, SIGINT and even SIGKILL are only recorded as
pending until the syscall returns. That is what froze the `decafclaw` host on
2026-11-26.

**`subprocess.run(timeout=...)` does not fix this, and reaching for it is the
trap.** On expiry python calls `kill()` and then `wait()`, and that `wait()`
blocks forever on a D-state child. It presents a bound that does not exist —
worse than none, because it looks solved.

What works is never blocking on the child at all. `_run_command` starts it with
`start_new_session=True` so it owns a process group, waits with
`communicate(timeout=...)`, and on expiry signals the group with `killpg` and
**does not wait**. It returns `COMMAND_TIMEOUT_EXIT` (`124`) with a message
naming the command. A wedged child may outlive the runner; the runner records a
failure and moves on instead of holding the deploy lock forever.

Two details that are easy to get wrong:

- **The timeout path must return no output.** Reading `child.stdout` to salvage
  partial output blocks on a wedged child, because that child still holds the
  pipe open. Recovering output here just relocates the hang.
- **`124` is treated as a refusal by the backup step.** A backup watchdog hit
  returns `EXIT_REFUSED` and never reaches `systemctl stop`. Deploying past an
  unreachable backup directory would stop a healthy service with no recovery
  point.

The bound is `DECAFCLAW_DEPLOY_COMMAND_TIMEOUT`, default **1800 s**. Sizing is
from measurement, not taste: a real pre-deploy backup is ~11 minutes here, so a
tighter bound would kill healthy deploys. `0` disables the watchdog for hand
debugging, and an unparseable value falls back to the default rather than
silently disabling it.

### Backups

`scripts/backup.py` archives the data that is not reproducible. It runs
standalone under the system Python, takes a `flock`, and writes
`backups/decafclaw-YYYYMMDD-HHMMSS.tar.gz` plus a `.json` manifest under the
data home.

```bash
# Manual run — the same unit the timer invokes
systemctl --user start decafclaw-backup.service

# Or directly
/usr/bin/python3 ~/decafclaw/scripts/backup.py \
    --data-home ~/.decafclaw/decafclaw \
    --repo-dir ~/decafclaw \
    --backup-dir /mnt/decafclaw-backups
```

Install the daily timer:

```bash
cp deploy/decafclaw-backup.service deploy/decafclaw-backup.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now decafclaw-backup.timer
```

**The unit is bounded on purpose.** `--backup-dir` points at a `hard` NFS mount,
so a run that starts while the export is unreachable blocks in uninterruptible
sleep, where signals are deferred. systemd's default `TimeoutStartSec` is
`infinity`, which would leave the unit hung forever with nothing in
`systemctl --user --failed` to find. `TimeoutStartSec=45min` turns that into a
visible failure. It is four times the measured cost of a real backup: the data
home is ~16 GB and gzip runs ~25 MB/s single-threaded, so a full archive is
~11 minutes. Do not tighten it toward that figure — a bound that kills healthy
backups is its own outage.

**Child commands are bounded too.** See
[Bounding a child command](#bounding-a-child-command).

**Scope.** Included: `workspace/sessions/`, `workspace/drafts/`,
`workspace/todos/`, `workspace/notifications/`, `workspace/newsletter/`,
`config.json`, `USER.md`, `CUSTOM.md`, `skills/`, `approval_state/`,
`schedules/`, `scheduled_wakes/`, `file_watches/`, `secrets/`, `web/`,
`web_conversations.json`, and `workspace_index.json`. Excluded: git checkouts,
`.venv`, `workspace/embeddings.db` (and its `-wal`/`-shm` siblings),
`workspace/telemetry/`, `workspace/audit.jsonl`, `workspace/tool_usage.jsonl`,
and prior backups. The embedding index is derived: `make reindex` rebuilds it
after a restore.

**`.env`.** The repository's `.env` (credentials) is outside the data home and
is archived as a separate `env` member with mode `0600`. The archive itself is
written `0600`.

**Manifest.** `timestamp`, `status` (`ok`/`deferred`/`locked`/`failed`),
archive name, size, file count, included paths, excluded paths, the
`config.json` SHA-256, deferral count, and any error. A deferred or failed run
still writes a manifest, so a persistently failing backup is visible.

**Idle policy.** If `/health` reports an active turn, the run writes a
`deferred` manifest and exits 0 so the timer retries. After four consecutive
deferrals it backs up anyway. An unreachable `/health` does not defer: the
service is already down, and the backup is still useful. `--force` skips the
check.

**Retention.** After a successful write, keep the 5 newest archives; the
archive just written is never pruned. Manifests are kept to the newest 30.

**Restore.**

```bash
systemctl --user stop decafclaw
mv ~/.decafclaw/decafclaw ~/.decafclaw/decafclaw.pre-restore
mkdir -p ~/.decafclaw/decafclaw
tar -xzf ~/.decafclaw/decafclaw.pre-restore/backups/decafclaw-YYYYMMDD-HHMMSS.tar.gz \
    -C ~/.decafclaw/decafclaw
# The .env member is the repo's .env, not part of the data home.
tar -xzf ~/.decafclaw/decafclaw.pre-restore/backups/decafclaw-YYYYMMDD-HHMMSS.tar.gz \
    -C ~/decafclaw env && mv ~/decafclaw/env ~/decafclaw/.env && chmod 600 ~/decafclaw/.env
systemctl --user start decafclaw
make reindex
```

The restore path is exercised by extracting an archive into a scratch
directory and booting the ephemeral instance against it:
`scripts/ephemeral_instance.py --seed-data <scratch> ...`.

## Service Management

```bash
# Status
systemctl --user status decafclaw

# Logs (live)
journalctl --user -u decafclaw -f

# Logs (last 100 lines)
journalctl --user -u decafclaw -n 100

# Restart
systemctl --user restart decafclaw

# Stop
systemctl --user stop decafclaw

# Disable auto-start
systemctl --user disable decafclaw
```

## How It Works

### Systemd user service

The service runs as your user (not root) via `systemctl --user`. The unit file is at `~/.config/systemd/user/decafclaw.service`.

Key settings:
- `Restart=always` — systemd restarts the process if it exits
- `StartLimitBurst=5` / `StartLimitIntervalSec=300` — a repeatedly failing
  start lands in `failed` instead of crash-looping forever
- `RestartSec=5` — 5 second delay between restarts
- `TimeoutStopSec` — graceful shutdown budget before SIGKILL. **Derived, not
  hand-written** (#1800): it is rendered from the same setting that bounds the
  on-idle restart drain. See [Stop budget](#stop-budget-and-the-on-idle-drain).
- `KillMode=mixed` — SIGTERM goes to the daemon only, so it can drain
  in-flight turns and close MCP children and background jobs itself; at the
  deadline SIGKILL still takes the whole cgroup so nothing can keep the port
  bound.
- `EnvironmentFile` — loads `.env` for configuration

### Stop budget and the on-idle drain

An on-idle restart (`RestartCoordinator`, #1533) waits up to
`restart.on_idle_max_wait_sec` — env `RESTART_ON_IDLE_MAX_WAIT_SEC`, default
`120` seconds — for active turns to finish before it forces shutdown. The unit's
`TimeoutStopSec` must cover that whole drain plus the shutdown that follows it,
or systemd SIGKILLs the daemon mid-drain and the journal reports
`State 'stop-sigterm' timed out` / `status=9/KILL` / `Result=timeout` — which
looks like a crash or an OOM kill rather than the graceful restart it was
(#1800).

So the two values **derive from one knob**. `deploy/decafclaw.service` carries a
placeholder instead of a literal:

```ini
TimeoutStopSec=${DECAFCLAW_TIMEOUT_STOP_SEC}
```

`scripts/install-systemd-unit.py` renders it as

```
TimeoutStopSec = RESTART_ON_IDLE_MAX_WAIT_SEC + 30s shutdown headroom
```

giving `150s` at the defaults. Install or verify with:

```bash
python3 scripts/install-systemd-unit.py install   # render + daemon-reload
python3 scripts/install-systemd-unit.py check     # exit 1 if the live unit is too small
python3 scripts/install-systemd-unit.py print     # show the rendered unit
```

`check` fails when the installed unit still has the unrendered placeholder or
a `TimeoutStopSec` below the configured drain, so a unit copied by hand from an
old checkout is caught instead of silently falling back to systemd's default.
If you raise `RESTART_ON_IDLE_MAX_WAIT_SEC`, re-run `install` (and
`daemon-reload` + `restart`) so the budget grows with it. Lowering it is safe:
the budget only ever has to be at least the drain.

Combined with DecafClaw's built-in auto-restart loop (10 attempts with backoff), the service is very resilient: the app tries to recover internally first, and if it still crashes, systemd brings it back.

### Boot persistence

`loginctl enable-linger` allows the user service to start at boot without an active login session.

## MCP Servers and Skills

MCP server subprocesses (stdio) are managed by DecafClaw and start/stop with the service. Configure them in `data/decafclaw/mcp_servers.json`.

Skills in `data/decafclaw/workspace/skills/` are discovered on startup. Community skills from ClawHub can be installed there.

## Subagent Memory Limits

The `opencode_send` and `claude_code_send` subagent CLIs run as child processes of the daemon. A runaway subagent (an LSP index, a test run) can otherwise exhaust host memory, and the kernel OOM killer can then select the daemon itself. Each subagent process therefore runs in its own transient systemd scope with a memory cap:

```
systemd-run --user --scope --quiet -p MemoryMax=50% -p MemoryHigh=40% -- <cli>
```

When the subagent goes over `MemoryMax`, the kernel's cgroup OOM killer kills the subagent's processes, and the daemon — outside the scope — keeps running. The tool call that started the killed process returns an error result that names the kill.

**Defaults** (percentages of host memory, so they do not depend on VM size):

| Setting | Default | Env var |
|---|---|---|
| `opencode` cap enabled | `true` | `OPENCODE_MEMORY_CAP_ENABLED` |
| `opencode` memory cap (hard) | `50%` | `OPENCODE_MEMORY_MAX` |
| `opencode` memory threshold (soft) | `40%` | `OPENCODE_MEMORY_HIGH` |
| `claude_code` cap enabled | `true` | `CLAUDE_CODE_MEMORY_CAP_ENABLED` |
| `claude_code` memory cap (hard) | `50%` | `CLAUDE_CODE_MEMORY_MAX` |
| `claude_code` memory threshold (soft) | `40%` | `CLAUDE_CODE_MEMORY_HIGH` |

Values are systemd memory specs: a percentage of physical memory or an absolute size (e.g. `2G`, `300M`). `MemoryHigh` is the soft threshold where the kernel starts reclaiming pressure; `MemoryMax` is the hard limit where the OOM killer fires.

**Turning the cap off.** The canonical switch is `memory_cap_enabled`, per skill, in `config.json` or via its env var:

```json
{
  "skills": {
    "opencode": { "memory_cap_enabled": false }
  }
}
```

(`OPENCODE_MEMORY_CAP_ENABLED=false` / `CLAUDE_CODE_MEMORY_CAP_ENABLED=false` work from the environment as well.) An explicitly disabled cap runs the CLI uncapped with no warning. As an alternative, set both limit values to empty in `config.json` per skill (e.g. `"memory_max": "", "memory_high": ""`); an empty *env var* is treated as unset by the config layer (project-wide convention), so the config.json form is the way to disable via empty limits.

**Examining delegation.** The cap only applies when the user systemd instance has delegated the memory controller:

```bash
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
```

`memory` should be listed. If it is not, delegation is a host setup task (out of scope for this repo); DecafClaw logs one warning and runs the subagent uncapped. If you see the warning on a host where `memory` *is* listed, check that `XDG_RUNTIME_DIR` is set in the service environment (the user manager bus that `systemd-run --user` needs).

**Why the service unit has no `MemoryMax`.** Setting `MemoryMax` on `decafclaw.service` would put the daemon inside the same cap as its subagents: the cgroup OOM killer could then select the daemon, and the default `OOMPolicy=stop` would stop the whole unit. Per-child scopes keep the daemon outside every cap.

## Shell Command Limits

Agent-authored shell commands — the `shell` tool and every background job — are the least predictable child processes in the system. A build, an LSP index, a runaway script, or a fork bomb can outgrow the host, and when it does the VM usually stops answering SSH before the OOM killer selects anything. Each shell command therefore runs in its own transient systemd scope:

```
systemd-run --user --scope --quiet \
  -p MemoryMax=40% -p MemorySwapMax=0 -p CPUWeight=50 -p TasksMax=512 -- \
  /bin/sh -c <command>
```

**Defaults** (`config.shell`, overridable per-key in `config.json` or via env):

| Setting | Default | Env var | Effect |
|---|---|---|---|
| `resource_limits_enabled` | `true` | `SHELL_RESOURCE_LIMITS_ENABLED` | master switch |
| `memory_max` | `40%` | `SHELL_MEMORY_MAX` | hard cap; cgroup OOM killer fires here |
| `memory_high` | empty | `SHELL_MEMORY_HIGH` | soft reclaim threshold — see below |
| `memory_swap_max` | `0` | `SHELL_MEMORY_SWAP_MAX` | swap available to the command |
| `cpu_weight` | `50` | `SHELL_CPU_WEIGHT` | relative CPU share (systemd default is 100) |
| `tasks_max` | `512` | `SHELL_TASKS_MAX` | hard task/process count |

Set `cpu_weight` or `tasks_max` to `none` (env) or `null` (config.json) to drop that individual limit. An explicitly disabled cap (`resource_limits_enabled: false`) runs commands uncapped and logs nothing — an intentional disable is not a missing capability.

**`memory_swap_max` defaults to `0` for a reason.** A cgroup's `memory.swap.max` is `max` by default, so a `MemoryMax` alone lets a runaway spill into swap instead of dying — which reproduces the exact thrash the cap exists to prevent on a host given swap as a shock absorber. `MemoryMax` therefore implies `MemorySwapMax=0` unless you set `memory_swap_max` explicitly.

**Why `memory_high` is empty by default.** `MemoryHigh` is a *soft* threshold: the kernel reclaims instead of killing. With swap available that means "page out and survive". With `memory_swap_max: 0` there is nowhere to reclaim to, so the kernel instead **throttles** the allocating process — it slows to near-zero progress, holds its memory, and never trips `MemoryMax`. The command burns its whole timeout and the agent sees a timeout rather than "you hit your memory cap". A hard cap plus swap disabled gives a fast, unambiguous kill. Set `memory_high` only if you also allow swapping and want graceful reclaim.

**Reporting.** A command killed by its cap says so instead of returning a bare `-9`. Note that when the kernel OOM-kills something *inside* a scope, the victim is usually a child of `sh` rather than `sh` itself, and systemd's default `OOMPolicy=stop` then stops the scope — so the process the caller waited on reports SIGTERM (`-15`), not SIGKILL. That case is reported as a *possible* cap kill with a pointer at `journalctl --user`, since a deliberate kill looks identical.

**Graceful degradation.** Limits are applied per controller and degrade independently: on a host that delegates `cpu` and `pids` but not `memory`, commands still get `CPUWeight` and `TasksMax`, and the missing memory cap is logged once. When no requested controller is delegated — or `systemd-run` is absent, as on macOS development — commands run uncapped exactly as before.

**Examining delegation.** Same probe as the subagent caps; `cpu`, `memory`, and `pids` should all be listed:

```bash
cat /sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers
```

**Host precondition: swap.** Caps bound a single command, not the host's total footprint. On a small VM, give the kernel somewhere to put cold pages so a near-miss is a slowdown rather than a lockup — see `lmorchard-homelab`'s `decafclaw_host` role (`decafclaw_host_swap_*`), which provisions a 4 GB swapfile at `vm.swappiness=20`. Swap is a shock absorber here, never a substitute for `memory_max`: with `memory_swap_max: 0` a capped command cannot use it at all.

## Updating the Systemd Unit

If you modify `deploy/decafclaw.service`:

```bash
python3 scripts/install-systemd-unit.py install
systemctl --user restart decafclaw
```

`install` renders `TimeoutStopSec` from `RESTART_ON_IDLE_MAX_WAIT_SEC`, so
never copy the template unrendered — the placeholder would land in the live
unit and systemd would fall back to its own default. `python3
scripts/install-systemd-unit.py check` reports a live unit whose stop budget is
too small for the configured drain (see
[Stop budget and the on-idle drain](#stop-budget-and-the-on-idle-drain)).

## Troubleshooting

### Service won't start

```bash
journalctl --user -u decafclaw -n 50   # check logs
uv run decafclaw                         # try running manually
```

### Bot connects but doesn't respond

- Check that only one instance is running (second instance silently misses websocket events)
- Check `MATTERMOST_REQUIRE_MENTION` — in channels, the bot only responds to @-mentions by default

### MCP servers failing

```bash
journalctl --user -u decafclaw | grep "MCP server"
```

MCP servers need their binaries available (node/npx for JS servers, python/uvx for Python servers). The setup script installs Node.js; Python MCP servers may need additional setup.

### Heartbeat not firing

- Check `HEARTBEAT_INTERVAL` is set (not empty)
- Check `HEARTBEAT_CHANNEL` or `HEARTBEAT_USER` is set for Mattermost reporting
- Check `data/decafclaw/HEARTBEAT.md` exists with content
