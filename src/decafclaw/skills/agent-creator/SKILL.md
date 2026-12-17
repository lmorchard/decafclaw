---
name: agent-creator
description: "Use this guide before writing ANY decafclaw specialist profile (agents/<name>.md). Profiles written without it routinely grant shell, declare tools a pinned skill does not provide, or fail discovery. Covers the frontmatter contract, tool scoping, the paired-skill pattern, shell policy, trust tiers, and agent_profile_validate."
user-invocable: true
---

# Authoring a specialist profile

Activate this guide before writing or editing a profile. Ask
`agent_profile_install_path(name)` for the typed admin and draft paths —
never reconstruct them with shell or string inference. Validate the draft
with `agent_profile_validate` before installing it.

A specialist is a stripped-context agent: a fixed narrow job, a fixed tool
set, and a short body of judgment. Most specialists pair with one skill that
owns the deterministic tools. Write the profile only after you can state its
job in one sentence.

## Specialist or skill?

Ask two questions before drafting:

1. What is the job, in one sentence?
2. Which tools does the *observed* work use?

If the job spans unrelated domains or the tool list approaches the general
surface, write a skill for the general conversation instead. If the list is
narrow and repeatable, keep the profile. Try a narrow bespoke tool set first;
reposition as a skill only when the scope test fails.

Bundled starters are hypotheses. Keeping, reshaping, repositioning, or
dropping one is a success when the evidence supports it.

## The two doors

- `delegate_task(agent="<name>")` spawns a child with the profile prompt and
  the declared tool set.
- `session_create(agent="<name>")` starts a standalone workbench session with
  the same profile and a persisted binding.

Both resolve the same profile. A workspace-tier profile cannot grant tools or
MCP servers; discovery strips those fields.

## Where profiles live and what each tier can do

| Tier | Location | Can grant tools? |
|---|---|---|
| workspace | `workspace/agents/<name>.md` | No — stripped at discovery |
| admin | `data/{agent_id}/agents/<name>.md` | Yes |
| bundled | `src/decafclaw/agents/<name>.md` | Yes |
| extra | configured extra agent paths | Yes |

Precedence is workspace > admin > bundled > extra.

### Drafting a profile that grants tools

Discovery scans only `workspace/agents/*.md`, not subdirectories. A draft
under `workspace/agents/drafts/<name>.md` is therefore inert: it cannot be
delegated to and cannot appear as a tool-less specialist.

1. Write the draft to the draft path reported by `agent_profile_install_path`
   (`workspace/agents/drafts/<name>.md`).
2. Validate it as the promoted form:
   `agent_profile_validate(path="agents/drafts/<name>.md", target_tier="admin")`.
   The target tier simulates the installed profile, so declared tools and a
   valid shell opt-in are checked as they will behave.
3. Ask the human to approve installation. Only after approval, write the same
   content to the install path reported by `agent_profile_install_path`
   (`data/{agent_id}/agents/<name>.md`) with `admin_write`, which requires
   confirmation.
4. Validate the installed profile with
   `agent_profile_validate(path=<install path>)`. Never install into admin or
   bundled silently.

## Frontmatter contract

Required: `name`, `description`. Common keys and aliases:

- `mode`: `subagent`, `session`, or `all` (default `all`).
- `model`: a model name, a preference list, or `inherit`. Bundled profiles
  ship `inherit`; they cannot know an instance's `model_configs` keys.
- `skills`: pinned skills. Pinning loads their bodies; it does **not** add
  their tools to the specialist's set.
- `tools`: the definitive allowlist. An absent list means **no tools at all**,
  not core tools and not skill tools.
- `disallowed-tools` / `disallowedTools`: per-profile exceptions.
- `allow-shell` / `allowShell`: boolean opt-in for the local shell family.
- `mcp-servers` / `mcpServers`: MCP servers. Names come from declared server
  entries (`mcp__<server>__*` wildcards supported).
- `context`: hook booleans; every hook defaults to false.
- `max-turns`, `background`, `initial-prompt`, `standing-models`.

Unknown keys are rejected. A typo like `tool:` never silently grants tools.

## Tool selection: observed, not copied

Start from the observed task. Never copy the authoring conversation's tool
surface into the new profile, and never add `shell` just to run a project CLI.

- Children get no `tool_search`, so every tool the specialist may call must be
  named in `tools`.
- A pinned skill supplies implementations for declared names. It cannot add a
  name; an undeclared skill tool is blocked and logged.
- The resolved set is definitive and fixed from turn zero. A dynamic
  `get_tools(ctx)` provider cannot widen it; give it stable declared names.
- A general conversation has the superset. A specialist gets the subset.

## Prose is for judgment; code is for determinism

If a step is predictable — run a scan, read a path, call an API — put it in the
paired skill's `tools.py` and name the tool. If the body says "run this
command," the design is not finished. The body describes when and why to use a
tool, not how to reproduce it by hand.

A specialist nearly always pairs with one skill. The skill owns the domain
tools; the profile declares the subset it needs. Deterministic tools get unit
tests; judgment gets evals.

## Shell policy

The local shell family — `shell`, `shell_patterns`, `shell_guidance`, and the
`shell_background_*` tools — is denied by default. Keep it denied. A profile
that genuinely needs open-ended local commands sets `allow-shell: true` (trusted
tiers only) **and** names the specific shell tools, with a stated reason in the
body. Predictable commands belong in a paired-skill tool instead.

`ssh_exec` and `scavenger_env_exec` are also command execution. Keep one only
when remote execution *is* the job, not as host-check plumbing.

## Source access

A specialist reads source only within its workspace. Do not add tools that
reach the checkout. Put the needed source in the workspace and use
`workspace_read` / `workspace_search`.

## Safety

- Write drafts; never auto-install into `admin` or `bundled`.
- Keep a specialist's body short: judgment, rules, and the safety barrier.
- Measure the pinned skill bodies' prompt cost. If a guide is too large for a
  low-frequency specialist, keep a short checklist in the profile body and pin
  the full guide only for interactive authoring.

## Validate before installing

`agent_profile_validate(path="agents/<name>.md")` checks a path, or pass
`text=` for inline Markdown. Pass `target_tier="admin"` on a workspace draft
to check the form it will have after promotion; pass the install path from
`agent_profile_install_path(name)` to validate the promoted profile. It reports:

- frontmatter checks and required fields;
- trust-tier conflicts (a workspace profile that grants tools, or a simulated
  tier that would strip them);
- a shell grant without `allow-shell: true`;
- pinned skill tools the profile declares and any the skill provides outside
  `tools`;
- prose that tells the model to run a command, with a suggestion to add a
  paired-skill tool.

Then run the project's profile tests. A draft is not installed until a human
promotes it to the admin or bundled tier.
