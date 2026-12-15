---
name: agent-audit
description: Deterministic specialist audits — run the conversation miner or the specialist run reviewer as native tools. Use when a specialist needs candidate mining or profiled-run review without shell.
user-invocable: true
---

# Specialist audits

Two deterministic scans, exposed as tools so a specialist needs no shell.

## `agent_miner_scan`

Runs the conversation miner over the rolling window. It writes `report.md`,
`candidates.json`, and one bundle per candidate under
`workspace/agent_candidates/<stamp>/drafts/<name>/`, then returns the
Markdown summary and the artifact path. A bundle holds the profile draft,
a README, and — when a command-family tool was observed — a paired skill
with a `tools.py` stub.

- `write=false` for a dry run.
- `notify=true` to emit the inbox summary.
- `days=N` to widen or narrow the window.
- `as_json=true` for the machine payload.

## `agent_review_scan`

Runs the specialist run reviewer. It writes `report.md`, `review.json`, and
proposal diffs under `workspace/agent_reviews/<stamp>/`, then returns the
Markdown report and the artifact path.

- `profile="<name>"` to review one specialist.
- `write=false` for a dry run.
- `as_json=true` for the machine payload.

## Profile scoping

A specialist profile's `tools` list is definitive. Declare the scan tool it
needs; the other tool is not available unless declared. A general
conversation can call either tool.

## Safety

Both tools write only under the agent workspace. They never install or edit
`agents/<name>.md`. Proposals remain for operator review.
