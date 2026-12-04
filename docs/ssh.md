# SSH tools

The bundled `ssh` skill (`src/decafclaw/skills/ssh/SKILL.md`) gives the agent the usage guidance: host resolution, the confirmation path, structured output, and how to inspect or change `ssh_rules.jsonl` through the admin tools.

`ssh_exec` and `ssh_copy` are native tools for remote commands and file transfer. They replace stringing `ssh`/`scp` through the generic shell tool, so the agent gets non-interactive safety and structured output instead of escaped shell text.

## Host resolution

Hosts must be concrete aliases in `~/.ssh/config` (the tool ignores wildcard, negation, and pattern entries). Raw IP addresses are never treated as aliases.

An unknown alias or raw IP returns an error and an explicit confirmation prompt. After approval, the model retries the same call with `allow_unlisted_host=True`. Do not set that flag without a human approving the host.

## `ssh_exec`

```text
ssh_exec(host, command, timeout=30, allow_unlisted_host=False)
```

Runs `ssh -o BatchMode=yes -o ConnectTimeout=5 <host> <command>` with a bounded wall-clock timeout. `BatchMode=yes` prevents password, host-key, and sudo prompts from hanging the turn; `ConnectTimeout=5` bounds the connection attempt. The wall-clock timeout is clamped to 1–300 seconds, and the tool opts out of the global per-call watchdog so its own `timeout` parameter governs the run.

The result carries structured data:

```json
{"host": "sandbox", "exit_code": 0, "stdout": "...", "stderr": ""}
```

A non-zero exit returns an `[error: ssh exited N ...]` text with the same data. A timeout kills the process and sets `timed_out: true`.

## Background execution

`ssh_background_start(host, command, cwd="", max_lifetime_sec=None, purpose="", allow_unlisted_host=False)` starts a long-running remote command and returns a job ID immediately. It targets commands that outlive `ssh_exec`'s 300-second ceiling: benchmarks, builds, headless recorders, or a remote server.

- The process is tracked by the conversation's `BackgroundJobManager`, the same manager behind `shell_background_*`. `ssh_background_status(job_id, wait=0, cursor="auto", from_start=False, tail_lines=None)` reads output and blocks with `wait`; `ssh_background_stop(job_id)` terminates the remote command; `ssh_background_list()` lists only SSH jobs.
- `cwd` is a **remote** working directory, prepended as `cd <cwd> && <command>`. The local process runs from the workspace root.
- `max_lifetime_sec` defaults to `config.background.default_max_lifetime_sec`; `0` disables expiry. On expiry or stop, partial stdout/stderr remains readable.
- Host validation and `ssh_rules.jsonl` are enforced **before** the process starts, with the same confirmation path as `ssh_exec`. Use `tool: "ssh_background_start"` in a rule to target only background starts, or `tool: "*"` to cover every SSH tool.

## `ssh_copy`

```text
ssh_copy(host, local_path, remote_path, direction="up"|"down", timeout=60, allow_unlisted_host=False)
```

Uses `scp` with the same `BatchMode`/`ConnectTimeout` options. `local_path` must resolve inside the agent workspace; absolute paths outside it are rejected. `direction="up"` sends the local file to `host:remote_path`; `"down"` fetches it.

## Rulebook integration

Admin rules live at `data/{agent_id}/ssh_rules.jsonl`, outside the agent-writable workspace. One JSON object per line:

```json
{"tool": "ssh_exec", "host": "scavenger-*", "action": "allow"}
{"tool": "ssh_copy", "host": "edge-*", "action": "deny"}
{"tool": "ssh_background_start", "host": "builder-*", "action": "allow"}
{"tool": "*", "host": "sandbox", "action": "ask"}
```

`tool` is `ssh_exec`, `ssh_copy`, `ssh_background_start`, or `*`. `host` is an `fnmatch` pattern over the alias. `action` is `allow`, `ask`, or `deny`.

Precedence is **deny > allow > ask** across all matching rules. `allow` runs the host without the unlisted-host confirmation; `deny` refuses; `ask` or no match keeps the normal behavior (known aliases run, unlisted aliases ask). A missing or malformed rulebook fails open to that normal behavior, and malformed lines are skipped — never treated as `allow`.

The tool-level confirmation above is the fallback when no rule matches.


Use `ssh_rule_list()`, `ssh_rule_add(tool, host, action)`, and `ssh_rule_remove(tool, host, action)`; they validate input and write through `admin_write` (diff + confirmation).
