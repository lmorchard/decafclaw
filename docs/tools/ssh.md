# SSH Tools

The bundled `ssh` skill (`src/decafclaw/skills/ssh/SKILL.md`) pairs with native SSH tools (`src/decafclaw/tools/ssh_tools.py`) for non-interactive remote commands and file transfers.

## Host resolution

Hosts must be concrete aliases in `~/.ssh/config`. Wildcards, negations, patterns, and raw IPs are not auto-trusted. Unknown aliases or raw IPs prompt for confirmation. After approval, retry with `allow_unlisted_host=True`.

## Tools

- **`ssh_exec(host, command, timeout=30, allow_unlisted_host=False)`**: runs `ssh -o BatchMode=yes -o ConnectTimeout=5 <host> <command>` (clamped 1–300s; opts out of global watchdog). Returns `{host, exit_code, stdout, stderr}` (`timed_out: true` on timeout).
- **`ssh_copy(host, local_path, remote_path, direction="up"|"down", timeout=60, allow_unlisted_host=False)`**: `scp` with `BatchMode` and `ConnectTimeout`. `local_path` must stay inside the agent workspace.
- **`ssh_background_start` / `status` / `stop` / `list`**: long-running remote commands tracked by `BackgroundJobManager` (`cwd` is a remote directory prepended via `cd <cwd> && ...`; `max_lifetime_sec` defaults to `background.default_max_lifetime_sec`). Host and rulebook checks run before process start.

## Rulebook (`data/{agent_id}/ssh_rules.jsonl`)

Admin-tier JSONL rules (`tool` in `ssh_exec | ssh_copy | ssh_background_start | *`, `host` fnmatch glob, `action` in `allow | ask | deny`), evaluated with `deny > allow > ask` precedence. Malformed lines are skipped.

Manage rules via `ssh_rule_list()`, `ssh_rule_add(tool, host, action)`, and `ssh_rule_remove(tool, host, action)`. Writes go through `admin_write` confirmation.
