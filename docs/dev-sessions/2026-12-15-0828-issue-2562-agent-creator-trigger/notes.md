# issue-2562-agent-creator-trigger

## Resume here

- Issue: https://github.com/lmorchard/decafclaw/issues/2562
- Worktree: /Users/lmorchard/devel/mine/decafclaw/.claude/worktrees/issue-2562-agent-creator-trigger
- Branch: issue-2562-agent-creator-trigger
- Base: origin/main at a98adbdea4ed29a25e9743b9eeef44aa9730966d
- Next action: read the issue and start.

## Log

## Diagnosis

The eval harness deliberately mounts only reflection and compaction, so
`preempt_hints` never runs there. Catalog-description rewrites could not help:
the model wrote `workspace_write` (or `admin_write`) directly on the first call.

## Fix

A hard precedence rule in the bundled `AGENT.md` Skills section:

> Do not create, edit, or install `agents/<name>.md` profiles with any file
> tool. Activate `agent-creator` first.

The rule names the file tools so the model cannot treat the direct write as
the documented route. It also directs skills through `skill-creator`.

## Verification

- `evals/agent-authoring.yaml` with `vertex-gemini-flash`: **5/5 pass**,
  every run calls `activate_skill`.
- `evals/skill-authoring.yaml` control: **4/4 pass**.
- `make check`: pass.
- Full suite: 10115 passed, 10 skipped; one unrelated local failure
  (`test_history_jsonl_is_not_gitignored` — this clone's `.git/info/exclude`).

The authoring case's call guard rose 15 -> 24: activation now leads to the
full guided workflow (observed 13-17 calls). The skill-authoring location
case rose 14 -> 24 after a 22-call recovery path; its workspace assertions
are unchanged.
