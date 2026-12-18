# Scavenger CLI (for shell-only agents)

Run heavy builds and tests on idle LAN machines over SSH. This file is for agents that only have a shell (Claude Code, Codex, OpenCode, a CI runner). It needs Python 3.9+ and `ssh`. It has no other dependencies and does not need decafclaw.

```sh
python3 path/to/scavenger.py [--config FLEET_JSON] <command> [--json] ...
```

## Setup

1. Write a fleet file at `~/.config/scavenger/fleet.json`, or pass `--config PATH`. Copy `fleet.example.json` and edit it. `ENROLLMENT.md` explains how to enroll a host.
2. Optional: add `"recipes_dir": "/path/to/recipes"` to `fleet.json`. A relative path is relative to `fleet.json`.
3. Lease state lives in `~/.config/scavenger/leases.json`.

## Rules

- Add `--json` to any command to get JSON on stdout. Without it you get text for people.
- Every command exits 0 on success and non-zero on failure. With `--json`, a failure prints `{"error": "..."}`.
- `run`, `exec-native`, and `env-exec` exit with the remote command's exit code.
- `env-create` always prints JSON.
- Environment ids must match `^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$`; they become container/volume names and remote workspace paths.
- Always `probe` first. Do not assume which hosts exist.
- Always `env-destroy` an environment when you finish. Leases also expire (`--ttl`, default 2h), and `reap` removes expired ones. For long or interactive jobs, `env-renew ID` extends the lease in place instead of over-allocating a big initial TTL; with `--idle-timeout`, renewing is also what keeps an idle-reaped environment alive.

## Commands

| Command | Purpose |
| --- | --- |
| `probe [--host H] [--no-wake]` | Check which hosts are online and eligible (battery, game streaming, host hold). |
| `wake HOST` | Send a Wake-on-LAN packet and wait for SSH. Exit 1 if the host stays asleep. |
| `hold HOST [--minutes N] [--reason TEXT]` | Place a temporary or indefinite hold flag (`~/.scavenger-hold`) on a host so probes skip it. |
| `release HOST` | Remove the hold flag from a host so it becomes eligible again. |
| `run CMD [--repo DIR] [--host H] [--arch A] [--image I] [--mem M] [--cpus N] [--timeout S] [--force]` | One-shot job in a throwaway container. `--repo` sends the git HEAD of DIR into `/workspace`. With `--json`, stdout and stderr come back in the JSON. |
| `exec-native HOST CMD [--timeout S]` | Run a command directly on the host OS as the scavenger user. |
| `env-create ID [--host H] [--kind container\|native] [--image I] [--recipe R] [--recipes-dir DIR] [--setup-script F] [--sync-dir DIR] [--ttl 2h] [--idle-timeout DUR] [--arch A] [--env K=V]...` | Reserve a stateful environment. `--env` variables are stored on the controller (0600) and passed to every later `env-exec`; they never reach container labels. `--idle-timeout DUR` (e.g. `30m`) reaps the environment when no exec/renew activity lands within the window. |
| `env-exec ID CMD [--timeout S]` | Run a command in the environment. |
| `env-renew ID [--ttl 2h]` | Extend an active lease in place (keep-awake) without destroying or restarting the environment; also resets an idle-timeout window. Refuses expired leases. |
| `env-info ID` | Show host, target, and remaining TTL. |
| `env-sync ID up\|down DIR` | Copy files into `/workspace` (`up`) or out of it (`down`). |
| `env-list` | List active leases. |
| `env-destroy ID` | Remove the environment and its lease. |
| `env-upgrade ID [--image I] [--recipe R] [--recipes-dir DIR] [--mem M] [--cpus N] [--network none\|default] [--ttl 2h] [--force]` | Upgrade a container environment in place: removes only the container and relaunches it on the same `scavenger-vol-ID` volume, so `/workspace` survives. `--recipe` builds/caches the new image first; omit both `--image` and `--recipe` to relaunch the current image. Refuses `kind=native` and active background jobs unless `--force`. Always prints JSON. |
| `env-checkpoint ID CKPT` | Snapshot a container environment: commits its rootfs layer to image `scavenger-ckpt-CKPT` on the host and archives `/workspace` to `~/.local/share/scavenger/checkpoints/CKPT/workspace.tar.gz` on the controller. Container environments only; `env_vars` are never baked in. |
| `checkpoint-list` | List saved checkpoints. |
| `env-fork CKPT NEW_ID [--ttl 2h] [--network none\|default] [--env K=V]...` | Materialize a fresh environment from a checkpoint on the checkpoint's host. Each fork gets its own container and volume, so `/workspace` edits stay isolated. |
| `checkpoint-delete CKPT` | Delete a checkpoint's image, workspace archive, and record. |
| `reap` | Destroy every expired lease. |
| `runner [--env-id ID] [ARGS...]` | Transparent OpenCode CLI runner proxy inside a remote container (for `ghflow --worker-cmd`). |

## Recipes

`--recipe NAME` looks for `NAME.Dockerfile` in this order:

1. `--recipes-dir`.
2. `recipes_dir` in `fleet.json`.
3. `./dockerfiles`.
4. The `dockerfiles/` directory next to `scavenger.py` (`node-dev`, `android-builder`).

Setup scripts (`NAME.sh` or `setup-NAME.sh`) are searched in `setup-scripts/` next to the recipes directory, then next to `scavenger.py`. An unknown recipe is an error.

## Example

```sh
S=path/to/scavenger.py
python3 $S probe --json
python3 $S env-create build1 --recipe node-dev --sync-dir . --ttl 1h
python3 $S env-exec build1 'cd /workspace && npm ci && npm test' --json
python3 $S env-renew build1 --ttl 2h        # keep-awake: extend the lease in place
python3 $S env-sync build1 down ./artifacts
python3 $S env-destroy build1
```

## Checkpoint and fast-fork

Warm an environment once, then fork it into independent environments in seconds — no re-cloning, no re-installing dependencies. Checkpoints capture both layers of a container environment: the rootfs (committed to image `scavenger-ckpt-<id>` on the host) and the `/workspace` volume (archived to `~/.local/share/scavenger/checkpoints/<id>/workspace.tar.gz` on the controller). `env_vars` live only in the controller's 0600 store and are never baked into an image or snapshot. Container environments only; `kind="native"` is refused.

```sh
python3 $S env-checkpoint build1 warm-v1        # snapshot the warmed environment
python3 $S checkpoint-list                      # see what is saved
python3 $S env-fork warm-v1 worker-1 --ttl 1h   # fork N independent environments
python3 $S env-fork warm-v1 worker-2 --ttl 1h
python3 $S env-exec worker-1 'cd /workspace && npm test'
python3 $S checkpoint-delete warm-v1            # clean up image + archive + record
```

Checkpoint metadata lives in `~/.config/scavenger/checkpoints.json` (0600). Checkpoints outlive the source environment; delete them when done so no orphaned image or archive remains.

## In-place upgrade

When a recipe changed (e.g. a rebuilt `opencode-dev:<new_hash>` image), upgrade the live environment instead of destroying and re-syncing it: `env-upgrade` removes only the container and relaunches it on the same volume, so `/workspace` (clones, worktrees, caches) survives and controller-side `--env` variables carry over without re-seeding.

```sh
python3 $S env-upgrade build1 --recipe opencode-dev --ttl 4h  # build the new recipe image, swap the container
python3 $S env-upgrade build1 --image opencode-dev:abc123     # or point at an already-present image
python3 $S env-upgrade build1 --force                         # upgrade even if background jobs are running
python3 $S env-exec build1 'cd /workspace && git status'     # /workspace is intact
```

Refusals: `kind=native` environments, missing/expired leases, and active background jobs (the check is a best-effort `ps` inside the container; `--force` overrides). Omitting both `--image` and `--recipe` relaunches the image the environment already runs. `--mem`/`--cpus`/`--network` default to the host's fleet values, so pass them to keep non-default settings.

## Not in the CLI

The decafclaw canvas terminal and `wake_on` background watches only exist as decafclaw tools (see `SKILL.md`). In a shell, run long jobs with `env-exec` and a generous `--timeout`.

## Container labels

Containers carry the labels `scavenger.env_id` and `scavenger.expires_at`. Containers made before the rename used `decafclaw.env_id` and `decafclaw.expires_at`. Tools that read labels must accept both.
