# Shell Execution and Approval

The `shell` tool (`src/decafclaw/tools/shell_tools.py`) runs commands under `/bin/sh` (or verbatim scripts via `code` + `interpreter`), gated by a layered security and approval pipeline (`check_shell_approval()`).

## How it works

Commands run under `/bin/sh` (or verbatim scripts via `code` + `interpreter`) through a layered gate: a catastrophic-pattern blocklist, an auxiliary-LLM pre-approval for low-risk commands, and interactive user confirmation otherwise. The shared `check_shell_approval()` owns that logic; refusals are classified so the circuit breaker ignores them.

## Invocation contract

### `/bin/sh` command mode (`command`)

- Commands run under `/bin/sh` (`dash` on Debian/Ubuntu, **not** `bash`). Use `bash -c '...'` when bash syntax is needed.
- Pre-flight rejects bash-only forms outside quotes, comments, heredocs, and arithmetic (`[[ ]]`, `<<<`, `<(...)`/`>(...)`, `name=(...)`, `set -o pipefail`) and annotates `sh: 1:` syntax errors with `/bin/sh` guidance.
- **`cwd`**: pass `cwd` (workspace-relative or inside workspace) instead of `cd <dir> && ...`. Leading or standalone `cd` is rejected.
- **`;` chaining**: top-level `;` chains are rejected before approval, naming the first chained segment and suggesting `&&` or separate calls. A `;` inside a compound command (`for`/`while`/`until`/`select`/`if`/`case`/`{`) separates the construct's own statements and is allowed (#2472); refusals classify as `ToolStatus.REFUSED`, which the per-tool circuit breaker ignores.
- **`purpose`**: optional untrusted summary shown to the auxiliary judge, security classifier, and human confirmation card.

### Verbatim inline code (`code` + `interpreter`)

Pass `code` and `interpreter` (`python3`/`python` using `sys.executable`, or `bash`/`sh`) instead of `command` to write scripts verbatim to a temporary file under `{conv_dir}/tool_code/` without shell or JSON quoting mangling. It is rendered to reviewers as a quoted heredoc, is mutually exclusive with `command`, is refused in read-only mode, and runs in the foreground with `shell.max_runtime_sec`.

In `command` mode, `python -c` payloads containing mangled escapes (`\x27`/`\x22`/`\x5c` before identifiers) or calling `decafclaw` on a `PATH` python different from `sys.executable` are rejected before approval.

Under the `python3`/`python` default, the payload is compiled as Python before any subprocess runs (#2500): shell command text that Python cannot parse (`curl` one-liners, `&&`/`||` chains, pipes, heredocs, JavaScript) or that merely parses but starts with a shell command word (`cd /tmp`, `curl -s`) is refused with `ToolStatus.REFUSED`, naming the two fixes — `command=...` for a command line, `interpreter="bash"` for a shell script. The refusal fires before the approval gate, so no human is asked to confirm a payload that would die with a `SyntaxError`, and the circuit breaker does not count it as a tool failure.

## Approval pipeline (`check_shell_approval()`)

1. **Tier 1 catastrophic filter (`SecurityStatus.BLOCK`)**: destructive patterns (`rm -rf /`, `rm -rf ~`, `mkfs`, fork bombs) are always blocked.
2. **Scoped skill allowlist**: matches `allowed-tools: shell(...)` from a trusted skill or schedule.
3. **Persisted pattern allowlist**: matches `data/{agent_id}/shell_allow_patterns.json` (`shell_patterns` tool). This is an explicit operator bypass: it is written only by the `shell_patterns` tool or by manual edit, never by a human confirmation (#2352).
4. **Deterministic read-only tier (`shell.read_only_enabled: true`)**: `shell_readonly.is_read_only_command` approves provably read-only pipelines (bare PATH verbs from `ls`, `cat`, `head`, `tail`, `grep`, `rg`, `find`, `fd`, `jq`, non-mutating `git` queries including `git -C <dir>`, `gh ... list|view|diff|checks`, `curl -I`). All paths must stay inside the workspace or a configured `shell.read_only_allowed_roots` directory, with no redirects, substitutions, symlink-following flags, or `git status`/`diff` textconv vectors. Reads inside an allowed external root still refuse built-in secret names and `secret_policy.refuse_paths`.
5. **Security monitor (`evaluate_command_llm`)**: Tier 1 sensitive commands (`npm/pip/cargo install`, `git push`, out-of-workspace paths) and Tier 2 LLM classification require confirmation (`SecurityStatus.ASK`) or block (`BLOCK`). It understands `sed`/`awk`/`grep`/`perl -e` pattern args, masked heredoc bodies, inline `NAME=value` variables, `shell.opaque_arg_commands`, and leading env assignments. Out-of-workspace `.venv/bin/*` executables trigger a one-shot redirect suggesting `uv run`.
6. **Blanket tool pre-approval**: `shell` in `ctx.tools.preapproved` (checked *after* the security monitor so blanket grants cannot bypass sensitive or out-of-workspace checks).
7. **Direction-aware activity tier (`shell.activity_window: 50`)**: `activity.derive_activity` tags each command with domains from `data/{agent_id}/activity_domains.jsonl`. Commands introducing a new domain prompt once interactively (or deny unattended) instead of hitting the judge. Set `activity_window <= 0` to disable direction checks.
8. **Auxiliary LLM judge (`shell.aux_approval_enabled`)**: screens in-direction commands using `SHELL_APPROVAL.md` and `shell_scope_rules.jsonl`, declining only for concrete risk categories (`data_loss`, `exfiltration`, `privilege_escalation`, `outside_workspace`, `irreversible`).
9. **Human confirmation**: interactive prompt showing command, `cwd`, `purpose`, and any judge feedback (`Approve` / `Deny`). Unattended turns (`UNATTENDED`, `SCHEDULED`, `BACKGROUND_WAKE`) are denied outright. Human verdicts are evidence for the scope-keyed rulebook below, not writes to `shell_allow_patterns.json`; recurring approvals are handled by scope-rule promotion or the `shell_patterns` tool.

### Redirect before interrupting

When the auxiliary judge declines with a concrete risk category and actionable `feedback` (or a venv binary triggers the redirect), `check_shell_approval` returns one redirect error per `(command, cwd, purpose)` fingerprint (max 3 per turn) so the agent can self-correct without interrupting the user. A repeat falls through to confirmation or unattended denial. The redirect text is attendance-aware (#2289): on an interactive turn it invites the agent to revise per the feedback or repeat as-is to ask a human for confirmation; on an unattended turn it states that no human confirmation is available and repeating will be denied unless the command is revised or a native tool is used.

### Wildcard allow patterns

`_command_matches_pattern` refuses wildcard (`*`, `?`, `[`) matches against commands containing unquoted chaining tokens (`;`, `&`, `|`, `` ` ``, `$(`, `<(`, `>(`, `\n`). `_suggest_pattern()` never wildcards interpreters or wrappers (`sh`, `bash`, `python`, `sudo`, `env`).

### Global scope-keyed rulebook and telemetry

- `data/{agent_id}/shell_scope_ledger.jsonl` records human verdicts.
- `data/{agent_id}/shell_scope_rules.jsonl` stores scope-keyed rules (`admin_*` writable only).
- `shell_guidance(action="list"|"promote_scope_rules"|"condense_scope_rules")` drafts rule updates for human-confirmed `admin_write`.
- CLI inspection: `decafclaw approvals report`, `decafclaw approvals calibration`, and `decafclaw approvals replay` (`--check-denials`).

## Parser budget and output secret scrubbing (#2444)

- `security_monitor.evaluate_command` and the read-only classifier check a character budget (`parser_budget.DEFAULT_MAX_COMMAND_CHARS`, 64 KiB) *before* any regex or lexer pass. Oversized or deeply nested commands fail closed in bounded time: `evaluate_command` returns an ASK naming the budget, and the read-only classifier refuses to prove them read-only.
- Tool results, saved `tool_outputs` artifacts, and shell stdout/stderr spill artifacts are scrubbed for high-confidence secrets by `output_redaction` (URL userinfo credentials, HTTP Authorization headers, runtime-configured secret values — credential-shaped `env` keys plus operator corrections via `secret_policy.env_secret_keys`/`env_non_secret_keys` (#2607) — partial-prefix-safe whole-token matching). Like `secret_policy`, this is harm reduction, not a watertight secret boundary.

## TTY redraw collapsing (#2777)

Captured stdout/stderr is normalized by `TtyRedrawCollapser` (`src/decafclaw/tty_output.py`) before it is counted, spilled, or previewed:

- Carriage returns overwrite the current line buffer like a terminal, so a progress bar or status tree that repaints one line keeps only its settled frame (a shorter final frame keeps the older frame's tail unless the command erases it with `\x1b[K`/`\x1b[2K`, which is applied).
- ANSI escape sequences are consumed: erase (`K`/`J`) and cursor-position (`G`/`H`/`f`) sequences update the line model; colors, cursor movement, and mode switches are stripped.
- Consecutive identical finished lines collapse (`uniq`-style), so a watcher that prints the same status block repeatedly keeps one copy.

The full (collapsed) output still spills to the `tool_outputs` artifact when limits are exceeded. Note the collapsing is unconditional: a command that legitimately prints the same line many times in a row will show it once per run.

Guidance for long-running CI commands: prefer non-interactive bounded queries over TUI watchers. For GitHub Actions, `gh run view <id> --json status,conclusion` (or `gh run list`) returns one settled result, while `gh run watch` repaints a full status tree on every poll; even with collapsing, a watch command spends its runtime polling instead of returning.

## Foreground time budget and auto-backgrounding

By default `shell` blocks up to `shell.max_runtime_sec` (30s). When `shell.foreground_wait_budget_sec` is greater than 0, commands start via the shared background runner and await up to that budget:
- If it finishes in time, it returns a normal foreground result (no wake or archive event).
- If it exceeds the budget, it hands off to `BackgroundJobManager` (`background.default_max_lifetime_sec`, default 3600s, starting at handoff) and returns the job ID and PID. See [Background Job Agent Wake](../behavior/background-wake.md).

## Configuration

Commands run in transient systemd scopes (`MemoryMax=40%`, `MemorySwapMax=0`, `CPUWeight=50`, `TasksMax=512`). See [Deployment](../setup/deployment.md#shell-command-limits) and [Configuration](../setup/config.md#shell).

## See also

- [Deployment](../setup/deployment.md)
- [Configuration Reference](../setup/config.md)
- [Tool Reference](reference.md)
- Tests: [`tests/test_shell_approval.py`](../../tests/test_shell_approval.py), [`tests/test_shell_dialect.py`](../../tests/test_shell_dialect.py), [`tests/test_shell_tty_output.py`](../../tests/test_shell_tty_output.py)
