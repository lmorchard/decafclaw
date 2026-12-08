---
name: toolsmith
description: "Catalog, author, and reuse standalone CLI helper scripts — the 'third time automate' pattern. Use when a one-off script you ran via shell keeps recurring (the third time it is needed, automate it), when a data-munging, log-parsing, schema-inspecting, or API-probing task would benefit from a reusable helper, or when asked to find, extend, or promote a helper tool. Search the tools catalog before writing any throwaway script."
user-invocable: true
---

# Toolsmith — reusable helper scripts

If `$ARGUMENTS` is set (the user invoked this as a command), treat it as
the brief for a helper: scan the catalog first, then author or delegate
per the contract below. If the arguments name an existing cataloged tool,
extend it instead.

Coding agents have a failure mode: they write throwaway helpers (log
trawlers, data mungers, schema inspectors, API probes) as one-liners or
scratch files, they vanish into conversation history, and the next
conversation writes them again. The toolsmith pattern fixes this with a
persistent catalog and an escalation ladder. **Third time automate**: the
first time, run it inline; the second time, note it; the third time,
promote it to a cataloged CLI helper.

## The escalation ladder

1. **Inline / one-off** — a genuine single-use probe: run it via `shell`,
   no ceremony.
2. **Toolsmith CLI** — reusable or multi-step logic: a standalone executable
   in the tools catalog (`workspace/tools/`), authored to the contract
   below. This skill.
3. **DecafClaw skill** — when the helper matures into an interactive
   conversational capability, or needs native tool calling / deep agent
   context, promote it into a real skill under `workspace/skills/`
   (the `skill-creator` skill is the authoring guide). A CLI helper can be
   wrapped by a skill's prose or kept beside it.

Do not jump to step 3 for small tasks; do not leave a proven helper at
step 1.

## Search the catalog first

Before writing a new helper script, call `toolsmith_scan` (default scan
root: the workspace `tools/` directory) and read the result — or read
`tools/CATALOG.md` with `workspace_read`. If a cataloged tool already does
80% of the job, **extend it** (edit in place, re-scan) instead of writing
a new one.

`toolsmith_scan(path=...)` also accepts an absolute path, so a shared
catalog outside the workspace (e.g. `~/.local/share/decafclaw-tools`)
works the same way. Pass `write_catalog=false` for an audit-only pass.

## Authoring contract

Every cataloged tool is a standalone executable script (Python, bash, or
anything with a shebang) that obeys:

| Rule | Why |
|---|---|
| Metadata header: one `# toolsmith-v1: key=value` line per key, near the top (`name` and `purpose` required; `io`, `mutates`, `example`, `tags`, `version` optional) | Machine-readable catalog; `toolsmith_scan` parses these |
| `--help` documents flags and when to use the tool | Agents discover usage without reading source |
| `--dry-run` is **mandatory** for anything with side effects (file modifications, network mutations); declare `mutates=true` in the header | Safe preview before mutating |
| Errors go to **stderr** with a `[error: ...]` prefix, exit code non-zero on failure; success output on stdout | Agents parse results reliably; silence on failure is a bug |
| Executable bit set (`chmod +x`) | The catalog runs tools as programs |
| Stdlib-first; heavy dependencies only when the tool earns them | Keeps authoring lightweight everywhere |

Header example:

```python
#!/usr/bin/env python3
# toolsmith-v1: name=log-trawl
# toolsmith-v1: purpose=Summarize error patterns in application logs
# toolsmith-v1: io=--path FILE -> stdout lines grouped by level
# toolsmith-v1: mutates=false
# toolsmith-v1: example=./log-trawl --path app.log --level ERROR
# toolsmith-v1: tags=logs,diagnostics
```

After authoring or editing, call `toolsmith_scan` to validate and
regenerate `CATALOG.md` + `catalog.json`. Fix every violation it reports
before considering the tool done.

## Delegating authorship

Writing a helper is self-contained work — delegate it with `delegate_task`
instead of burning the parent turn on it. Give the child a structured
brief with exactly these parts:

```text
Author a toolsmith CLI helper at workspace/tools/<name> (relative to the workspace root).

Purpose: <one sentence: what it does and when to use it>
Inputs/outputs: <flags/args/stdin -> stdout/stderr/files>
Example invocation: <the exact command a user would run>
Closest existing catalog tool: <name, or "none — search first">  # extend it if it covers 80%
Contract: toolsmith-v1 header (name+purpose required), --help, --dry-run if it mutates,
  errors as "[error: ...]" on stderr with non-zero exit, chmod +x, stdlib-first.
Verify before returning: run --help; run against a small fixture; for mutators,
  demonstrate --dry-run prints the plan without changing anything.
Return: the verified invocation line and anything the parent must know.
```

Children inherit the parent's activated skill tools, so the child can call
`toolsmith_scan` itself; regardless, the parent re-scans after the child
returns so the catalog reflects the final state. Children cannot activate
skills, write the vault, or delegate further — put everything they need in
the brief.

## Promoting and migrating

When you notice the same scratch pattern for the third time (a log trawl
you re-type, a JSON munging pipeline you re-build), stop and promote it:
author or delegate per above, catalog it, and mention the promotion in your
reply. For a systematic sweep of recurring scratch scripts across past
conversations, run the procedural toil audit (`decafclaw toil audit` —
Three Strikes mining of conversation archives) and treat `defensive_shell`
candidates as promotion shortlists. See docs/skills/toolsmith.md for the audit
and migration guide.

## Fleet note

Authoring and catalog updates are lightweight and run anywhere. Do not
pull heavy dependency syncs or compilation into the orchestrator host —
offload those to LAN scavenger hosts when a tool genuinely needs them.