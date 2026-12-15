---
name: agent-creator
description: "How to author a specialist agent profile — agents/<name>.md frontmatter, the shell-free tool contract, trust tiers, paired skills, and validation. Activate BEFORE creating or editing an agents/<name>.md profile, or when asked to add or narrow a specialist."
user-invocable: true
---

# Authoring a specialist profile

A specialist is an `agents/<name>.md` profile: a narrow job, a fixed tool
set, and a body that carries judgment. Two doors run one profile:
`delegate_task(agent=...)` and `session_create(agent=...)`. A **skill**
(`SKILL.md`) is a capability package for the general conversation, not a
specialist. The two compose, but they are not interchangeable.

## Before you draft: the scope test

State the job in one sentence and list the tools the observed work needs.
If the list approaches the general surface, or the job spans unrelated
domains, write a skill for the general conversation instead of a profile.
Try a narrow bespoke tool set first; reposition as a skill only when the
scope test fails. Bundled profiles are hypotheses: keep, reshape,
reposition, or drop. Dropping is a successful outcome.

## Where profiles live and what they may grant

Discovery precedence: `workspace/agents/` > agent `agents/` > bundled
`src/decafclaw/agents/` > `extra_agent_paths`. First name wins.

- Workspace tier is agent-writable: discovery strips `tools`,
  `mcp-servers`, and `allow-shell`, and marks the profile
  `capability_restricted`. It can describe itself; it cannot pre-approve
  capability.
- Trusted tiers (admin, bundled, extra) may grant, but a trusted profile
  that lists a shell tool without `allow-shell: true` has the grant
  stripped at discovery.

## Frontmatter contract

Unknown keys are rejected — a typo like `tool: shell` fails the whole
profile, so check spelling against this list. Kebab-case and camelCase
spellings are accepted aliases (`allow-shell` / `allowShell` /
`allow_shell`). Fields: `name`, `description` (both required), `mode`
(subagent|session|all), `model`, `skills`, `tools`, `disallowed-tools`,
`allow-shell`, `mcp-servers`, `max-turns`, `background`, `initial-prompt`,
`standing-models`, `context`.

## Tools: definitive and declared

The profile's `tools` list is the entire surface. No `tools` and no
`mcp-servers` means no tools at all — not core, not skill-provided, not
`tool_search`. Children get no `tool_search`, so every tool the job needs
must be named in `tools`. A pinned skill supplies implementations for
declared names only; a tool it provides that the profile did not declare
is blocked at spawn. Never copy the authoring conversation's tool surface
into the new profile; choose its tools from the observed task.

## Shell is denied by default

The local shell family (`shell`, `shell_patterns`, `shell_guidance`,
`shell_background_*`) is denied to every specialist unless the profile
opts in with `allow-shell: true` — valid only at a trusted tier, and only
with a stated reason naming an operation that has no tool equivalent.
Never add shell just to run a project CLI: if a step is predictable, it
belongs in the paired skill's `tools.py` as a native tool, not in prose.
`ssh_exec` and `scavenger_env_exec` are separate command tools with their
own scope; they are not shell substitutes and follow the same rule — keep
one only when remote execution is the job.

## The paired-skill pattern

A specialist nearly always pairs with one skill that owns the domain
tools. The profile names the exact subset it needs from that skill; the
skill supplies the implementations. Predictable steps become skill tools;
the profile body keeps judgment, domain rules, and the safety barrier. A
body that says "run this command" is an unfinished design — if a skill
tool covers the same job, drop the prose; otherwise add a tool to the
skill.

## Other fields

- `model`: bundled profiles should use `inherit` so the caller's model
  wins. Miner drafts recommend a tier: `local-fast` for low-error routine
  clusters, `frontier` for high-error or high-ambiguity work. A pin that
  matches no configured model warns and falls back to the caller's.
- `context:` hooks default to false; opt in per hook.
- `disallowed-tools` wins over everything, including a shell opt-in.

## Source access stays in the workspace

A specialist reads source only within its workspace. Do not add tools
that reach the DecafClaw checkout; provide the needed source (or a scan
tool that summarizes it) in the workspace instead.

## Safety

Drafts only. Never install a profile into `bundled` or `admin` placement
yourself: write the draft under the workspace (or hand it to the operator)
and let a human review and promote it. The miner and reviewer write
drafts under `workspace/agent_candidates/` and `workspace/agent_reviews/`
for exactly this reason.

## Validate before you hand off

Call `agent_profile_validate` with `path=` or `text=`. It reports the
frontmatter checks, the resolved tool surface, trust-tier conflicts,
shell-grant and shell-prose advisories, and which pinned-skill tools are
declared versus blocked at spawn. A general conversation gets this tool
by activating this guide; a specialist gets it only when its own `tools`
names `agent_profile_validate` — pinning this guide does not add it.

See also: docs/agents/profiles.md.