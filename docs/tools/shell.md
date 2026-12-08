# Shell Execution & Approval

The `shell` tool (`src/decafclaw/tools/shell_tools.py`) executes commands under `/bin/sh` (or verbatim scripts via `code` + `interpreter`), gated by a layered security and approval pipeline (`check_shell_approval()`).

## Invocation contract

### `/bin/sh` command mode (`command`)

- Commands run under `/bin/sh` (dash on Debian/Ubuntu, **not** bash). Use `bash -c '...'` when bash syntax is needed.
- Pre-flight rejects bash-only forms outside quotes/comments/heredocs/arithmetic (`[[ ]]`, `<<<`, `<(...)`/`>(...)`, `name=(...)`, `set -o pipefail`) and annotates `sh: 1:` syntax errors with `/bin/sh` guidance.
- **`cwd`:** Always pass `cwd` (workspace-relative or inside workspace) instead of `cd <dir> && ...`; leading/standalone `cd` is rejected fail-fast.
- **`;` chaining:** Rejected before approval (naming the first chained segment and suggesting `&&` or separate calls).
- **`purpose`:** Optional untrusted summary shown to the aux judge, security classifier, and human confirmation card.

### Verbatim inline code (`code` + `interpreter`)

Pass `code` and `interpreter` (`python3`/`python` using `sys.executable`, or `bash`/`sh`) instead of `command` to write scripts verbatim to a temporary file under `{conv_dir}/tool_code/` without shell/JSON quoting mangling. Rendered to reviewers as a quoted heredoc; mutually exclusive with `command`, refused in read-only mode, runs in foreground with `shell.max_runtime_sec`.

In `command` mode, `python -c` payloads containing mangled escapes (`\x27`/`\x22`/`\x5c` before identifiers) or calling `decafclaw` on a `PATH` python different from `sys.executable` are rejected before approval.

## Approval pipeline (`check_shell_approval()`)

1. **Tier 1 catastrophic filter (`SecurityStatus.BLOCK`):** Destructive patterns (`rm -rf /`, `rm -rf ~`, `mkfs`, fork bombs, etc.) are always blocked.
2. **Scoped skill allowlist:** Matches `allowed-tools: shell(...)` from a trusted skill or schedule.
3. **Persisted pattern allowlist:** Matches `data/{agent_id}/shell_allow_patterns.json` (`shell_patterns` tool).
4. **Deterministic read-only tier (`shell.read_only_enabled: true`):** `shell_readonly.is_read_only_command` approves provably read-only pipelines (bare PATH verbs from `ls`, `cat`, `head`, `tail`, `grep`, `rg`, `find`, `fd`, `jq`, non-mutating `git` queries, `gh … list|view|diff|checks`, `curl -I`, etc.; all paths inside workspace; no redirects, substitutions, symlink-following flags, or `git status`/`diff` textconv vectors).
5. **Security monitor (`evaluate_command_llm`):**
   - Tier 1 sensitive commands (`npm/pip/cargo install`, `git push`, out-of-workspace paths) and Tier 2 LLM classification require confirmation (`SecurityStatus.ASK`) or block (`BLOCK`).
   - Understands context: pattern args of `sed`/`awk`/`grep`/`perl -e`, heredoc bodies (masked before path checks; interpreter heredocs remain ambiguous for Tier 2), inline `NAME=value` variable resolution, `shell.opaque_arg_commands` bare positionals, and leading env assignments. Out-of-workspace `.venv/bin/*` executables trigger a one-shot redirect suggesting `uv run`.
6. **Blanket tool pre-approval:** `shell` in `ctx.tools.preapproved` (placed *after* the security monitor so blanket grants cannot bypass sensitive/out-of-workspace checks).
7. **Direction-aware activity tier (`shell.activity_window: 50`):** `activity.derive_activity` tags each command with domains from `data/{agent_id}/activity_domains.jsonl` (seeded from `src/decafclaw/activity_domains.jsonl`). Commands introducing a new domain prompt once interactively (or deny unattended) instead of hitting the judge. Set `activity_window <= 0` to disable direction checks.
8. **Auxiliary LLM judge (`shell.aux_approval_enabled`):** Screens in-direction commands using `SHELL_APPROVAL.md` and `shell_scope_rules.jsonl`, declining only for concrete risk categories (`data_loss`, `exfiltration`, `privilege_escalation`, `outside_workspace`, `irreversible`).
9. **Human confirmation:** Interactive prompt showing command, `cwd`, `purpose`, and any judge feedback (`Approve` / `Deny` / `Allow Pattern`). Unattended turns (`HEARTBEAT`, `SCHEDULED`, `BACKGROUND_WAKE`) are denied outright here.

### Redirect before interrupting

When the aux judge declines with a concrete risk category and actionable `feedback` (or a venv binary triggers the redirect), `check_shell_approval` returns one redirect error per `(command, cwd, purpose)` fingerprint (max 3 per turn) so the agent can self-correct without interrupting the human. A repeat falls through to confirmation (or unattended denial).

### Wildcard allow patterns

`_command_matches_pattern` refuses wildcard (`*`, `?`, `[`) matches against commands containing unquoted chaining tokens (`;`, `&`, `|`, `` ` ``, `$(`, `<(`, `>(`, `\n`). `_suggest_pattern()` never wildcards interpreters/wrappers (`sh`, `bash`, `python`, `sudo`, `env`, etc.).

### Global scope-keyed rulebook & telemetry

- `data/{agent_id}/shell_scope_ledger.jsonl` records human verdicts (evidence).
- `data/{agent_id}/shell_scope_rules.jsonl` stores scope-keyed rules (`admin_*` writable only).
- `shell_guidance(action="list"|"promote_scope_rules"|"condense_scope_rules")` drafts rule updates for human-confirmed `admin_write`.
- CLI inspection: `decafclaw approvals report`, `decafclaw approvals calibration` (joins `approval_decision` + `approval_human` by `call_id`), and `decafclaw approvals replay` (golden-corpus dry run; `--check-denials`).

## Foreground time budget & auto-backgrounding

By default `shell` blocks up to `shell.max_runtime_sec` (30s). When `shell.foreground_wait_budget_sec` is set (> 0), commands start via the shared background runner and await up to that budget:
- Finishes in time → normal foreground result (no wake/archive event).
- Exceeds budget → hands off seamlessly to `BackgroundJobManager` (`background.default_max_lifetime_sec`, default 3600s, starting at handoff) and returns the job ID/PID. See [Background Job Agent Wake](../behavior/background-wake.md).

## Resource limits & Configuration

Commands run in transient systemd scopes (`MemoryMax=40%`, `MemorySwapMax=0`, `CPUWeight=50`, `TasksMax=512`); see [Deployment — Shell Command Limits](../setup/deployment.md#shell-command-limits) and [Configuration — `shell`](../setup/config.md#shell).
