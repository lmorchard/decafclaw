# Toolsmith — Reusable Helper Scripts

DecafClaw's adaptation of the [toolsmith](https://github.com/prime-radiant-inc/toolsmith)
pattern: a persistent catalog of standalone CLI helper scripts, so recurring
one-off scripts get promoted instead of re-written. The operating rule is
**third time automate** — the first time a task needs a script, run it
inline; the second time, note it; the third time, promote it to the catalog.

The bundled **`toolsmith`** skill (`src/decafclaw/skills/toolsmith/`) carries
the in-context authoring guide and the `toolsmith_scan` tool. This page is
the reference: catalog schema, authoring standards, the delegation
workflow, and the audit/migration guide.

## Why

Coding agents repeatedly write throwaway helpers — log trawlers, data
mungers, schema inspectors, API probes — as shell one-liners or scratch
files in `tmp/`. They disappear into conversation history, and the next
conversation writes them again. The earlier `shell_tool_review` experiment
tried to capture tool gaps reactively and generated base-rate noise instead
of clustered, actionable needs. The toolsmith pattern makes promotion a
first-class, proactive step with a machine-readable catalog agents search
before writing code.

## Catalog layout

The default catalog root is the agent's workspace:

```text
data/{agent_id}/workspace/
  tools/
    CATALOG.md        # generated: human-readable table of tools
    catalog.json      # generated: machine-readable mirror (tools + violations)
    log-trawl         # a cataloged tool (executable, header-marked)
    fetch-jira        # another
```

- `CATALOG.md` and `catalog.json` are **generated** by `toolsmith_scan`;
  never hand-edit them. Fix the script headers and re-scan.
- A shared catalog outside the workspace (e.g.
  `~/.local/share/decafclaw-tools`) works via `toolsmith_scan(path=...)`
  with an absolute path. The scan is read-only against tool scripts; only
  the two generated files are written.
- Discovery is recursive (`rglob`), so subdirectories group tools freely.

## Header schema

A catalog candidate is any file carrying at least one metadata header
line. One key per line, comment style, near the top of the script:

```python
#!/usr/bin/env python3
# toolsmith-v1: name=log-trawl
# toolsmith-v1: purpose=Summarize error patterns in application logs
# toolsmith-v1: io=--path FILE -> stdout lines grouped by level
# toolsmith-v1: mutates=false
# toolsmith-v1: example=./log-trawl --path app.log --level ERROR
# toolsmith-v1: tags=logs,diagnostics
```

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | Unique tool name (lowercase-hyphen convention). Duplicates are a scan violation. |
| `purpose` | yes | One sentence: what it does and when to reach for it. This is the catalog's search surface. |
| `io` | no | Inputs → outputs summary (`--path FILE -> stdout`, `stdin JSON -> file`, …). |
| `mutates` | no | `true` when the tool has side effects (file modifications, network mutations). Triggers the `--dry-run` requirement. Default `false`. |
| `example` | no | A copy-pasteable invocation. |
| `tags` | no | Comma-separated discovery tags. |
| `version` | no | Free-form version string. |

Both `key=value` and `key: value` separators parse. Keys without a value
are ignored.

## Authoring standards

Every cataloged tool obeys the same contract, so an agent can use any of
them without reading source:

1. **Standalone executable.** Shebang + executable bit (`chmod +x`). Python,
   bash, or any language; stdlib-first, heavy dependencies only when the
   tool earns them.
2. **`--help` documents flags and when to use the tool.** argparse, click,
   typer, or an explicit `--help` branch all satisfy the scan check.
3. **`--dry-run` is mandatory for mutators.** Anything that modifies files
   or mutates network state must accept `--dry-run`, print the plan it
   would execute, and change nothing. Declare `mutates=true` in the header.
4. **Agent-readable failures.** Errors go to stderr with an `[error: ...]`
   prefix and a non-zero exit code. Success output goes to stdout. Silent
   failure is a bug.
5. **Deterministic output.** No timestamps or random values in stdout
   unless asked for; catalogs and tests depend on stable output.

`toolsmith_scan` validates 1 (executable bit), 2, 3, and unique names
statically and reports violations; it never executes a tool. Fix every
violation before considering a tool done.

## The scan tool

`toolsmith_scan(path="", write_catalog=True)`:

- Scans the catalog root (default `<workspace>/tools/`), parses headers,
  checks the contract, and regenerates `CATALOG.md` + `catalog.json`.
- `write_catalog=false` is an audit-only pass that changes nothing.
- Returns structured `data`: `{exists, scan_root, tools[], violations[],
  catalog_md, catalog_json}`. `violations[]` entries carry `{path,
  problem}`.

Search the catalog **before** writing a new helper: call `toolsmith_scan`
(or read `tools/CATALOG.md` with `workspace_read`). If a cataloged tool
covers ~80% of the job, extend it in place instead of writing a new one.

## Delegation workflow

Authoring a helper is self-contained work; delegate it with
`delegate_task` rather than burning the parent turn. The skill body carries
the brief template; the parts that matter:

- **Purpose** — one sentence, the same wording that goes in the header.
- **Inputs/outputs** — flags/args/stdin and where results land.
- **Example invocation** — the exact command a user would run.
- **Closest existing catalog tool** — so the child extends instead of
  duplicating.
- **Contract + verification** — header keys, `--help`, `--dry-run` for
  mutators, stderr/exit-code convention, and a fixture-based check before
  the child returns.

Children inherit the parent's activated skill tools (including
`toolsmith_scan`), cannot activate skills, cannot write the vault, and
cannot delegate further. The parent re-scans after the child returns so
the catalog reflects the final state.

## Escalation ladder

| Step | Form | When |
|---|---|---|
| 1. Inline | shell one-liner / scratch command | Genuine single-use probe. No ceremony. |
| 2. Toolsmith CLI | Executable in `workspace/tools/` with header metadata | Reusable or multi-step logic; the third time a pattern appears. |
| 3. DecafClaw skill | `workspace/skills/<name>/` (+ optional `tools.py`) | The helper matures into an interactive capability, or needs native tool calling / deep agent context. The `skill-creator` skill is the authoring guide. |

Promotion is one-directional by default: a CLI helper can be wrapped by a
skill's prose or kept beside it, but a skill should not regress into a
scratch script.

## Audit & migration guide

To find recurring scratch scripts worth promoting:

1. **Toil audit (systematic).** Run `decafclaw toil audit` (see
   [toil-audit](toil-audit.md)) — it mines conversation archives for
   repeated defensive shell sequences across distinct conversations
   (Three Strikes). Treat `defensive_shell` candidates as promotion
   shortlists: each strike is a conversation where the agent hand-rolled a
   pipeline a cataloged tool should have served. `--export` buffers
   candidates into the improvement inbox.
2. **Catalog diff (opportunistic).** When `toolsmith_scan` reports a new
   script someone added without a header, that script is already a
   migration candidate — add the header, fix violations, re-scan.
3. **Conversation recall (manual).** When a task "feels familiar" mid-turn,
   check `tools/CATALOG.md` first; if nothing matches but you have written
   similar logic before, promote the new one and backfill the old pattern's
   name/tags so future searches find it.

Migration rules of thumb:

- Promote the *parameterized* form, not the exact one-off: flags for the
  parts that varied between occurrences.
- Keep the original invocation working via defaults where practical.
- Record provenance in `purpose`/`tags` (what it replaced), not in code
  comments.

## Fleet note

Authoring, scanning, and catalog updates are lightweight and run anywhere
the agent runs. Do not pull heavy dependency syncs or compilation into the
orchestrator host — offload those to LAN scavenger hosts when a tool
genuinely needs them (see the scavenger runbook).