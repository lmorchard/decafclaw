---
name: scavenger
description: Offload heavy compilation, test suites, subagents, and ML/GPU workloads to an operator's LAN scavenger compute fleet over SSH. Replaces cloud VMs with zero-cost local compute.
---

# LAN Scavenger Compute Fleet

Use this skill whenever you need to run resource-intensive work (test suites, language server indexing, compilation, deep subagent turns, or local ML/LLM inference) without exhausting memory or CPU on the DecafClaw host.

The scavenger fleet borrows compute from idle LAN workstations and laptops over Tailscale/SSH configured in `~/.config/scavenger/fleet.json`.

All remote execution runs under a dedicated, unprivileged **`scavenger`** account with no sudo rights and automatic ephemeral cleanup. The operator's home directory is locked down with `chmod 700`.

**What the isolation covers, and what it does not.** It guards against accidents, not against a job set on reading the host.
- Container jobs (`scavenger_run`, `kind="container"`) mount only the job workspace. On Linux with a rootless engine, the container cannot see the operator's files.
- On macOS with Docker Desktop, `scavenger` talks to a Docker socket shared with the operator's Docker Desktop. Docker Desktop shares `/Users` with its VM by default and reads it as the operator's user, so a job that runs `docker run -v /Users/<operator>:/h ...` may read files that `chmod 700` protects (other default shares such as `/Volumes` and `/var/folders` are exposed the same way). Unless the operator has narrowed Docker Desktop file sharing (see `ENROLLMENT.md`), treat macOS container jobs as able to read the operator's files.
- `scavenger_exec_native` and `kind="native"` environments run with no sandbox as `scavenger`. They can read anything on the host that is readable by `scavenger`, including world-readable files outside the operator's home, and they have full network access.
- Do not send secrets or private data to a scavenger host that you would not give to the `scavenger` account.

---

## 1. Dynamic Fleet Discovery

**Always probe before assuming what hardware exists.** Fleet inventory is defined by the operator in `~/.config/scavenger/fleet.json`. Call `scavenger_probe()` to discover available nodes, their CPU architectures (`arm64` vs `x86_64`), container engines (`podman` vs `docker`), power state (AC vs battery), and courtesy eligibility:

```python
scavenger_probe()
```

Output reports which nodes are online, their architecture, and whether courtesy guards (battery power or active game streaming) flag them as busy.

Probing also reaps expired environments first: any reservation past its TTL is destroyed and its lease released before the probe runs. A host that cannot be reached is skipped with a warning (its lease is retained for the next sweep) and does not block the probe.

---

## 2. Ephemeral One-Shot Jobs

For quick test runs, builds, or linting without maintaining state across turns:

### `scavenger_run(command, repo_path="", host="", arch="", image="alpine:latest", mem="16g", cpus=8, network="default")`
- **`command`**: Shell command to run inside the container (e.g. `pytest tests/`, `cargo test`).
- **`repo_path`**: Local git directory to bundle and mount at `/workspace` (e.g. `.` or relative path).
- **`arch`**: Optional architecture filter (`"arm64"` or `"x86_64"`). Scavenger automatically steers the job to an eligible host matching this architecture.
- **`host`**: Optional specific host name discovered from `scavenger_probe()`.
- **`image`**: Container image (default: `"alpine:latest"`).
- **`mem`** / **`cpus`**: Resource limits (default: `"16g"`, `8`).
- **`network`**: Container network mode, `"none"` or `"default"` (default: `"default"`). **Prefer `"none"` for test runs that need no downloads** — it blocks all container network access, including the LAN. Only use `"default"` when the job must fetch dependencies or reach external hosts.

### `scavenger_exec_native(host, command)`
Runs a command natively on the target host OS under the `scavenger` user account.
- **Primary Use Case:** Apple Silicon GPU/Metal workloads via `uv` (e.g. MLX fine-tuning, PyTorch MPS, Whisper), because Linux container engines on macOS cannot access host Metal drivers.

### `scavenger_wake(host)`
Sends a Wake-on-LAN magic packet to a sleep-capable host (such as an S3 desktop or an AC-connected MacBook in DarkWake) and waits for it to come online.

### Stage pipeline integration (#2169)
When this skill's tools module loads, it registers the `runtime: scavenger` executor with `decafclaw.schedule_stages.register_stage_runtime` — the same cross-module pattern as its `scavenger` capacity probe. A schedule stage declaring `runtime: scavenger` is then dispatched as a one-shot fleet job: the stage's `prompt` is the job command, run on the best eligible host under the same 1800s ceiling `scavenger_run` applies. Every dispatch failure (no fleet configured, no eligible host, timeout, non-zero exit) raises an explicit `StageFailure` that halts the pipeline with the stage's failure context — a scavenger stage never falls back to local execution. While the skill is not loaded, scavenger stages fail with an explicit "no stage runtime executor registered" error. See `docs/behavior/schedules.md` → "Stage pipelines".

---

## 3. Stateful / Long-Running Environment Tools

For multi-turn subagent sessions, full build pipelines, or dev environments where toolchains, `node_modules/`, Gradle caches, or virtualenvs must stay preserved across turns:

### `scavenger_env_create(env_id, host="", kind="container", image="alpine:latest", recipe="", setup_script="", sync_dir="", mem="16g", cpus=8, network="default", ttl="2h", idle_timeout="", arch="", env_vars={}, providers=[], include_gh_token=False)`
Reserves a warm, isolated environment across turns:
- **`env_id`**: Must match `^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$`. It becomes part of the container name, volume name, and remote workspace path, so an invalid id is refused before any remote command runs.
- **`recipe`**: Pre-configured build recipe from the recipe directory (`recipes_dir` in `fleet.json`, else the workspace `dockerfiles/`) or the skill's bundled `dockerfiles/` (e.g. `"android-builder"`, `"node-dev"`, `"rust-builder"`). Automatically builds and caches the remote container image on the target host.
- **`setup_script`**: Idempotent setup script executed once inside the workspace (e.g. `skills/scavenger/setup-scripts/setup-darwin-mlx.sh`). Essential for native Darwin nodes.
- **`kind="container"`**: Creates a named container with a persistent volume (`/workspace`) on the chosen host.
- **`kind="native"`**: Creates a scoped workspace directory (`~scavenger/workspaces/<env_id>`) on an Apple Silicon Mac with an exclusive single-occupancy lease. The workspace holds a `.scavenger-lease.json` (env id, expiry) that the host check reads.
- **`sync_dir`**: Optional local directory path initial-synced into the workspace via compressed tar stream.
- **`network`**: Container network mode, `"none"` or `"default"` (default: `"default"`). Use `"none"` when the environment needs no downloads — it blocks all container network access, including the LAN.
- **`ttl`**: Automatic expiry time (e.g. `"2h"`, `"30m"`). Expired environments are reaped automatically before the new reservation is made, so stale containers and native slots do not linger.
- **`idle_timeout`**: Optional idle window (e.g. `"30m"`). The environment is reaped when no `scavenger_env_exec` / background exec / `scavenger_env_renew` activity lands within the window, even while its TTL is still active — abandoned environments free their container, volume, or native slot early. Omit to disable idle reaping. Long-running background jobs should be kept alive with `scavenger_env_renew` (keep-awake), which also resets the idle window.
- **`env_vars` / `providers` / `include_gh_token`**: Seed the environment's credential store (a 0600 file on the controller, forwarded to every later exec in memory — never container labels, never tool output values). Prefer `providers=["otari-homelab", ...]` and `include_gh_token=True` over hand-passing `env_vars` with secret values: the controller resolves the credentials itself, so keys never travel through tool arguments. Known provider names: `openai`/`otari-homelab` (seed `OPENAI_API_KEY`/`OPENAI_BASE_URL`), `portia-llamacpp` (`PORTIA_API_KEY`/`PORTIA_BASE_URL`), `anthropic` (`ANTHROPIC_API_KEY`/`ANTHROPIC_BASE_URL`). An unknown name or a provider without an `api_key` is a hard error. Explicit `env_vars` win over seeded values for the same key. `scavenger_env_set` accepts the same seeding parameters (merge by default, replace with `clear=True`).

**Container security limits.** Every container is created with a real init as PID 1 (`--init`), a process-table cap (`--pids-limit`, default `16384`) and a bounded json-file log size (default `10m` × 3 files) so a fork bomb or runaway build cannot exhaust the host. Both limits are configurable per host in `fleet.json` under `limits` (`pids_limit`, `log_max_size`, `log_max_file`).

`--init` is not optional decoration. Without it PID 1 is the entrypoint (usually a bare `sleep`), which never reaps orphans: a worker that spawns git subprocesses whose parent dies leaves them reparented to PID 1 as zombies, and they accumulate until `fork` fails. On 2026-12-08 a burndown container reached **16,321 zombies (16,170 of them `[git]`)**; once the table filled, Bun/opencode panicked, four sessions died without emitting an error event, and the runner recorded them as `session failed: .` with an empty reason. Raising `pids_limit` only postpones that; `--init` removes the cause.

### `scavenger_env_renew(env_id, ttl="2h")`
Extends an active lease in place — keep-awake for long or interactive jobs (#2614). The environment is neither destroyed nor restarted: container labels are immutable, so the renewed expiry is written to a host-side override file (`~/.local/share/scavenger/overrides/<env_id>.json` on the host) that listing/reconcile reads alongside the labels, and native environments update their `.scavenger-lease.json` atomically. Renewing also stamps the host-side activity file, so an `idle_timeout` window is deferred and `env_reap` never reaps before the renewed time. Renewal of an expired lease is refused (destroy and recreate instead); returns the new expiration timestamp.

### `scavenger_env_exec(env_id, command, timeout=1800, bg=False, wake_on="")`
Executes a command inside the warm environment with sub-second launch latency.
- **`bg=True`**: Runs command asynchronously in the background.
- **`wake_on`**: Automated wake trigger (`"exit"`, `"pattern:<regex>"`, or `"file:<path>"`). Arms an event watch and automatically wakes DecafClaw via `watch_file` when the trigger condition fires.

### `scavenger_env_watch(env_id, watch_type="exit", target=".scavenger_exec.log", pattern="", timeout=3600, reason="")`
Arms an independent event trigger on an environment (monitoring log patterns, exit codes, or generated artifacts) and wires it into DecafClaw's autonomous wake loop.

### `scavenger_env_info(env_id)`
Inspects the status, host, target container/volume, remaining TTL, and idle-timeout window for a specific reservation.

### `scavenger_env_terminal(env_id, shell="sh")`
Opens an interactive live xterm.js terminal tab in the Canvas connected directly into the remote container or workspace over SSH.

### `scavenger_env_sync(env_id, direction="up"|"down", local_path="...")`
Transfers files up to or down from the reserved workspace via fast compressed tar stream. A sync-down reports how many entries landed and fails with a named `EmptySyncError` (carrying the ssh/untar exit codes and remote stderr) when the stream produced zero files, so a silent no-op can never be reported as success. `local_path` resolves against the agent workspace even when it does not exist yet, so syncing down into a new directory lands it under the workspace; paths escaping the workspace (e.g. `..`) are refused.

### `scavenger_env_destroy(env_id)`
Tears down the container and volume (or removes the native workspace directory) and releases the lease lock.

### `scavenger_env_upgrade(env_id, image="", recipe="", mem="", cpus=0, network="default", ttl="", force=False)`
Upgrades a live container environment **in place** to a new image or rebuilt recipe (#2627): it removes only `scavenger-env-<env_id>` and relaunches it attached to the existing `scavenger-vol-<env_id>` volume, so every file, git checkout, and cache inside `/workspace` survives. Prefer this over `env_destroy` + `env_create` when a recipe changed (e.g. a rebuilt `opencode-dev:<new_hash>` image) — no re-cloning, no re-syncing.

- **`image` / `recipe`**: the new image, or a recipe Dockerfile to resolve and build/cache on the host (its content-addressed tag becomes the new image). Omit both to relaunch the image the environment already runs (the lease record, or an inspect of the running container, supplies it). A setup-script recipe is refused — upgrades swap container images, not host setup.
- **`mem` / `cpus` / `network`**: limits for the new container; omitted values fall back to the host's fleet defaults (`default_memory`, `default_cpus`) and `"default"` network. Pass them explicitly to keep non-default settings.
- **`ttl`**: resets the expiry (e.g. `"2h"`); omitted keeps the current expiry. Creation time and lease identity are preserved.
- **Refusals**: `kind="native"` environments (container-only), missing/expired leases, unknown hosts, and active background jobs — the last unless `force=True` (running jobs die with the old container; the check is best-effort `ps` inside the container, so an image without `ps` degrades to "no jobs detected").
- **`env_vars` carry over**: the controller-side 0600 store is keyed by `env_id` and never touched, so later `scavenger_env_exec` calls receive the same variables without re-seeding. Nothing secret reaches container labels or the new image.
- A launch failure leaves the lease in place; retrying `scavenger_env_upgrade` (or destroy + create) recovers the environment.

### `scavenger_env_list()` / `scavenger_reap()`
Lists active reservations with remaining TTL; `scavenger_reap()` cleans up any expired leases across the fleet. Expired environments are also reaped automatically by `scavenger_probe()` and `scavenger_env_create()`, so a manual reap is only needed to force an immediate sweep.

### `scavenger_env_checkpoint(env_id, checkpoint_id)` / `scavenger_env_fork(checkpoint_id, new_env_id, ttl="2h", network="default", env_vars={}, providers=[], include_gh_token=False)`
Checkpoint + fast-fork for warm container environments: snapshot a warmed environment once, then fork it into N independent environments in seconds — no re-cloning, no re-installing dependencies (#2612).

- **`scavenger_env_checkpoint`** captures both layers of a container environment:
  1. The container's writable rootfs layer, committed to the local image tag `scavenger-ckpt-<checkpoint_id>` on the environment's host.
  2. The `/workspace` volume, streamed to a compressed archive at `~/.local/share/scavenger/checkpoints/<checkpoint_id>/workspace.tar.gz` on the controller.
  Container environments only: `kind="native"` is refused (a native workspace has no rootfs layer to commit). Controller-side `env_vars` are never read during checkpointing, so no secret value is baked into the image or the snapshot — they stay in the 0600 env_vars store and are forwarded per-exec.
- **`scavenger_env_fork`** materializes a fresh `scavenger-env-<new_env_id>` + `scavenger-vol-<new_env_id>` from the checkpoint on the checkpoint's host. Each fork gets its own volume, so `/workspace` edits stay isolated between forks and from the source environment. Accepts the same `env_vars` / `providers` / `include_gh_token` seeding as `scavenger_env_create`; partial failures roll back the container and volume they created, so no orphans are left behind.
- **`scavenger_checkpoint_list()`** / **`scavenger_checkpoint_delete(checkpoint_id)`**: list saved checkpoints; delete removes both layers (image on the host, archive + record on the controller) so no orphaned image or archive remains. A delete that cannot remove the image (unreachable host) still removes the archive and record, and returns a warning naming the orphan.
- Checkpoint metadata lives in `~/.config/scavenger/checkpoints.json` (mode 0600), like the env_vars store.

Typical flow: warm an environment with `scavenger_env_create` + `scavenger_env_exec` (install deps, clone repos), `scavenger_env_checkpoint("warm-build", "warm-v1")`, then fork as many workers as needed: `scavenger_env_fork("warm-v1", "worker-1")`, `scavenger_env_fork("warm-v1", "worker-2")`. Checkpoints outlive the source environment; delete them with `scavenger_checkpoint_delete` when done.

Each host is the record of its environments. Listing and reaping read the `decafclaw.*` labels on containers and volumes (and the native lease files) on every reachable host. Mutable lease state that labels cannot express lives in host-side files under `~/.local/share/scavenger/` on the host: `overrides/<env_id>.json` carries a renewed expiry (container labels are immutable after `run`) and `activity/<env_id>` carries the last exec/renew timestamp that idle reaping measures (#2614). `~/.config/scavenger/leases.json` is only a cache: it is rebuilt from the hosts, a corrupt copy is logged and moved aside as `leases.json.corrupt-<time>`, and writes take a file lock. A host that cannot be listed keeps its cached records and is skipped by reap; the listing caveat names only the hosts whose listing actually failed. A cached record whose host is absent from `fleet.json` is unreachable by construction, so it is dropped on the next sweep and the removal is reported (logged, and noted by `scavenger_env_list`/`env-list`) rather than silently retained.

### `scavenger_runner_path()`
Returns the absolute path to the bundled OpenCode scavenger runner adapter (`contrib/skills/scavenger/runners/opencode_scavenger_runner.py`). Use this to configure external workflow runners (such as `ghflow` with `--worker-cmd` or `GHFLOW_WORKER_CMD`) to execute tasks transparently inside a Scavenger container on the LAN compute fleet.

---

## 4. OpenCode & External Task Runner Integration

Scavenger provides an OpenCode CLI-compatible runner adapter at `contrib/skills/scavenger/runners/opencode_scavenger_runner.py` (also callable as `python3 contrib/skills/scavenger/scavenger.py runner`).

This adapter allows DecafClaw and external orchestrators like `ghflow` to offload resource-intensive coding agent sessions to a remote container:
- Translates `opencode run --dir <dir> --model <model> --auto --format json "<prompt>"` into `podman exec` / `docker exec` over SSH into a reserved container (default `SCAVENGER_ENV_ID="ghflow-worker"`).
- Injects provider credentials (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GH_TOKEN`) dynamically into the remote container process without persisting secrets to remote storage.
- Resolves credentials from the environment's `env_vars` store first, then the controller process environment, then provider keys in `~/.decafclaw/decafclaw/config.json` (with `otari-homelab` as an `OPENAI_API_KEY` fallback when no `openai` provider key exists). A run satisfied entirely from `env_vars` is quiet.
- Logs every implicit fallback with its source and destination: a `gh auth token` fallback warns with the borrowed `gh` identity, and a provider key read from `config.json` warns with the file path and receiving host (plus its mode when group- or world-readable).
- Streams real-time JSON events (`step_start`, `tool`, `step_finish`, `text`) back on standard output for live progress tracking.

### Driving with ghflow

`--worker-cmd` takes a **single executable path** passed straight to `Popen`, so the adapter must have its exec bit set (it carries a `#!/usr/bin/env python3` shebang):

```bash
chmod +x contrib/skills/scavenger/runners/opencode_scavenger_runner.py
```

This is arrangement **(A)**: `run_queue` on the controller, the adapter reaching into a container over SSH. If you are running `run_queue` *inside* the container instead (arrangement B), pass plain `opencode` and skip the adapter entirely — see §5.

```bash
python3 projects/ghflow/scripts/run_queue.py \
  --worker-cmd "$(python3 -c 'import decafclaw; from contrib.skills.scavenger.tools import scavenger_runner_path; print(scavenger_runner_path(None))')" \
  --worker-skill-dir /workspace/ghflow \
  --model openai/gpt-5.4
```
Or via environment variable:
```bash
export GHFLOW_WORKER_CMD="/path/to/decafclaw/contrib/skills/scavenger/runners/opencode_scavenger_runner.py"
python3 projects/ghflow/scripts/run_queue.py --model openai/gpt-5.4
```

### Smoke-testing a reserved environment

Before dispatching worker sessions, verify the leased container end to end:

```bash
python3 contrib/skills/scavenger/runners/opencode_scavenger_runner.py --smoke-test \
  --env-id ghflow-worker --models otari/deepseek-v4-pro,google/gemini-3.8-flash
```

The smoke test fails closed (non-zero exit, no partial success) when: the environment is not leased (exit 2), credentials are missing (`GH_TOKEN` plus at least one provider key), `ghflow identity` inside the container does not report `"ready": true`, a requested model is absent from `opencode models`, or a generation round-trip does not return the `SMOKE_OK` marker from the target model. `--models` defaults to `OPENCODE_MODEL` when omitted. Secret values are never echoed; failures name the check, not the credential.

---

## 5. Remote Burndown Composition

Running a whole unattended delivery loop (`ghflow`'s `run_queue.py`) with the worker's filesystem somewhere other than where `run_queue` runs.

**Decide which arrangement you are in before writing a single flag.** They need different `--worker-cmd` values, and mixing them produces confusing failures rather than a cleanup error.

| | (A) Runner on the controller | (B) Runner inside the container |
|---|---|---|
| `run_queue.py` runs | on the controller (this VM) | inside the scavenger container |
| `--worker-cmd` | the **adapter** (`opencode_scavenger_runner.py`) | plain **`opencode`** |
| `--worker-skill-dir` | set — path to ghflow *inside the container* | **omit** |
| Worker's filesystem | disjoint from the runner's | the same one the runner sees |
| Worktree created by | the worker, via the `worktree ensure` bookend | the runner (local mode) |
| Needs ghflow ≥ | #297 (worker owns its workspace) | any version with `--skill-dir` |

Symptom of mixing them: choosing (B) but configuring (A) makes the adapter try to `ssh <host>` **from inside the container**, where there is no route. It also reports itself as OpenCode 1.x, because the version probe could not reach a container.

Arrangement (A) is the one that needs the bookends from ghflow#293/#297. Arrangement (B) is simpler and is what the tool sequence below shows.

### Prerequisites

- An `opencode-dev` container recipe, already cached on the target host.
- A model id the container's `opencode.json` knows about; the bundled recipe ships one that resolves its API key from `OPENAI_API_KEY` at runtime.
- A ghflow identity, in the container, **before the first run** (see below).
- A **full-history** checkout of the target repo. A `--depth 1` clone breaks `ghflow worktree ensure`: `git merge origin/main` aborts with "refusing to merge unrelated histories", `git fetch` fails on a missing `origin/<branch>`, and worktree creation dies (#2113). The `opencode-dev` image seeds a `post-checkout` hook into git's **template directory** (`/usr/share/git-core/templates/hooks`) that runs `git fetch --unshallow`, so every clone made from that image deepens itself; the image also sets `user.name`/`user.email` and `init.defaultBranch=main` at the system level so commits do not fail on identity detection and throwaway repos branch as `main`. Only a checkout made **outside** such a container is still at risk, so clone without `--depth` there.

  The hook goes in the template directory rather than a system `core.hooksPath` on purpose: a global `core.hooksPath` *replaces* `.git/hooks` for every repository, so a repo's own pre-commit hook silently stops running — which breaks ghflow's `test_hook_adds_trailer_and_keeps_repository_hooks` and any project that ships its own hooks.

### Seed the ghflow identity

`run_queue` refuses to start when `ghflow identity` reports `ready: false`:

```
Monitor stop: identity: The configured identity is not ready.
```

It resolves from `<repo>/.ghflow/identity.json`, then `~/.config/ghflow/identity.json`. A container has neither, so write the second one. **Omit `token_file`** so the token falls back to `GH_TOKEN` in the environment and no secret is written to the target disk:

```json
{ "login": "MokaGnome", "name": "MokaGnome", "email": "me+mokagnome@lmorchard.com" }
```

Verify with `python3 /workspace/ghflow/cli/ghflow.py identity` — it must report `"ready": true` and `"token_file": null`.

### Tool sequence — arrangement (B)

```
scavenger_env_create(env_id="ghflow-1940", recipe="opencode-dev",
                     recipes_dir="<workspace>/decafclaw/contrib/skills/scavenger/dockerfiles",
                     env_vars={"OPENAI_API_KEY": ..., "OPENAI_BASE_URL": ..., "GH_TOKEN": ...})
scavenger_env_exec("ghflow-1940", "git clone … /workspace/decafclaw && git clone … /workspace/ghflow")
scavenger_env_exec("ghflow-1940", "mkdir -p ~/.config/ghflow && cat > ~/.config/ghflow/identity.json …")
scavenger_env_exec("ghflow-1940", "cd /workspace/decafclaw && python3 /workspace/ghflow/scripts/run_queue.py "
                                 "--issue <url> --skill-dir /workspace/ghflow --worker-cmd opencode …",
                   bg=True, wake_on="exit")
scavenger_env_sync("ghflow-1940", direction="down", local_path="tmp/run-1940")   # when you want the logs
scavenger_env_destroy("ghflow-1940")
```

`--recipes-dir` matters: recipes resolve from the flag, then `fleet.json`, then `./dockerfiles`, then the **installed** skill directory. A workspace checkout is never searched implicitly, so an edited Dockerfile silently does not build — the create succeeds, reusing the previously cached image digest. **Confirm the tag digest changed** before trusting the edit; an unchanged digest means your Dockerfile was never read.

The CLI (`python3 scavenger.py env-create …`) applies the same resolution. Prefer it when you have just edited `scavenger.py` itself: the running daemon holds the module in memory, so a tool call keeps using the code loaded at import time while the CLI reads the file fresh.

### Gotchas worth knowing up front

- **Verify `make check` is green on clean `main` inside the image before launching a burndown.** A worker refuses `build finish` when the gate fails, so a red base costs the whole run in wasted turns. Run the gate once, by hand, on an unmodified clone.
- **Do not bisect a flaky gate by re-running it in the container.** Each `make check` forks hundreds of git subprocesses and the image's `post-checkout` hook forks more; the container's `--pids-limit` (default 16384) fills with `[git] <defunct>` and every git call then fails with `Cannot fork`, which reads exactly like a test failure. Check `/sys/fs/cgroup/pids.current` before blaming the tests.
- **The gate must not depend on ambient credentials.** A burndown session always has `GH_TOKEN` and `OPENAI_API_KEY`; a test that asserts their absence (or presence) passes locally and fails in the container. Scrub or stub the variable inside the test.
- **Credentials go in `env_vars`, never in the volume.** A shell script that re-exports from a file in `/workspace` defeats the point: the volume outlives the run and holds secrets on the target disk. `env_vars` is stored on the *controller* in a 0600 file and passed to each exec.
- **`bg=True` needs a wake condition.** Without `wake_on="exit"` (or `env_watch`), the turn ends and nothing notices the run finished.
- **Scope the run.** Use `--issue N` (ghflow ≥ #266) for a single issue. `--exclude` denylists go stale.
- **The runner needs both checkouts.** `run_queue.py --skill-dir /workspace/ghflow` reads its own skill directory; the target repo is a separate clone under `/workspace`.
- **`--review-model` is required**, not optional, even when it equals `--model`.
- **Remote models need `--allow-remote-models`.** The runner prefers local providers by design and refuses otherwise.
- **Destroy on failure too.** A lease left behind holds a container and a volume until TTL expiry.
- **A host blip kills the orchestrator, not the state.** The container, volume, and worktree survive an SSH outage. Before concluding a run was lost, check `git log` in the worktree — a session can finish and commit while the runner dies before publishing.
- **An empty exec log is not evidence of inactivity.** Confirm with `opencode session list` timestamps, the session log under `~/.local/state/ghflow/notes/`, or `git status` in the worktree.

### Failure modes

| Symptom | Cause |
|---|---|
| `Environment 'x' is not active` | Lease missing, expired, or reaped; re-create it. |
| `identity: The configured identity is not ready.` | No `~/.config/ghflow/identity.json` in the container; see above. |
| Adapter reports "OpenCode 1.x" inside a container | Arrangement (A) configured while running (B), or no lease for the version probe. |
| `PermissionError` on `--worker-cmd <runner>` | Adapter lacks the exec bit (`chmod +x`); `worker_cmd` is a single string passed to `Popen`. |
| `.env is not a file in the primary checkout` | Project facts declare a `.env` copy; a fresh container clone has none. Non-fatal — the worktree is created anyway. |
| `fatal: refusing to merge unrelated histories` / `Not a valid object name origin/<branch>` | The checkout is shallow, so there is no merge-base with `main`. Clone without `--depth` or run `git fetch --unshallow`; the `opencode-dev` image's `post-checkout` hook handles this for clones it creates (#2113). |
| `fatal: unable to auto-detect email address` on commit | git has no committer identity. The `opencode-dev` image sets one at the system level; outside it, run `git config user.name` / `git config user.email` (#2113). |
| Image pull at create time | Recipe not cached on that host yet; the first create builds it. |
| Run exits 0 but no PR appears | Agent produced no commits, or `build complete` failed at publish. Read the session log before assuming success. |
| Stopping the runner leaves an `opencode run` alive | Fixed in ghflow: workers now start in their own session and are reaped as a group on SIGTERM/SIGINT. On an older ghflow, kill the worker tree by hand (`pkill -f 'opencode run'`) — `kill <runner pid>` reaches only the runner. |
| Wake never fires | `env_exec` without `wake_on`; re-arm with `env_watch`. |

---

## 6. Recipe & Setup Libraries

- **Workspace Custom Recipes (`dockerfiles/`)**: Operators and agents can author custom Dockerfiles in `dockerfiles/<name>.Dockerfile` in the workspace root.
- **Bundled Container Recipes (`dockerfiles/` in skill)**:
  - `android-builder.Dockerfile`: Android SDK 35, OpenJDK 17, Node 22 LTS, Gradle.
  - `node-dev.Dockerfile`: Node 22 Bookworm with C/C++ compilation tools.
- **Bundled Native Darwin Scripts (`setup-scripts/` in skill)**:
  - `setup-darwin-mlx.sh`: Idempotent `uv` virtualenv and Apple Silicon Metal MLX setup.

---

## 7. CLI Alternative

The underlying deterministic Python CLI is available directly within the skill. It uses only the standard library and works outside decafclaw. Every command accepts `--json` and exits non-zero on failure. See `SKILL-cli.md` for the full command list (including `wake`, `exec-native`, and `env-info`).

```bash
# Probe fleet:
python contrib/skills/scavenger/scavenger.py probe --json

# End-to-end check of one real host (run after enrolling it):
python contrib/skills/scavenger/scavenger.py selfcheck desktop-linux

# Run one-shot job:
python contrib/skills/scavenger/scavenger.py run --repo . 'pytest tests/'

# Stateful environments:
python contrib/skills/scavenger/scavenger.py env-create my-env --image node:22-alpine --sync-dir decafclaw/contrib/android
python contrib/skills/scavenger/scavenger.py env-exec my-env 'npm test'
python contrib/skills/scavenger/scavenger.py env-renew my-env --ttl 2h
python contrib/skills/scavenger/scavenger.py env-destroy my-env

# In-place upgrade of a live container environment (keeps /workspace):
python contrib/skills/scavenger/scavenger.py env-upgrade my-env --recipe opencode-dev --ttl 4h
python contrib/skills/scavenger/scavenger.py env-upgrade my-env --image opencode-dev:newhash --force

# Checkpoint + fast-fork (container environments only):
python contrib/skills/scavenger/scavenger.py env-checkpoint my-env warm-v1
python contrib/skills/scavenger/scavenger.py checkpoint-list
python contrib/skills/scavenger/scavenger.py env-fork warm-v1 worker-1 --ttl 1h
python contrib/skills/scavenger/scavenger.py env-fork warm-v1 worker-2 --ttl 1h
python contrib/skills/scavenger/scavenger.py checkpoint-delete warm-v1

# OpenCode Scavenger runner (external orchestrator bridge):
python contrib/skills/scavenger/scavenger.py runner --env-id my-env -- run --dir /workspace --format json "make test"
```

Operator configuration is loaded from `~/.config/scavenger/fleet.json`. See `fleet.example.json` and `ENROLLMENT.md` for enrollment instructions.
