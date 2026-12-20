# Agent Profiles

Agent profiles are Markdown files at `agents/<name>.md`. They describe a
specialist turn's base prompt and its optional tool/model/hook policy, and are
the specialist analogue of a skill.

## Authoring

Activate the bundled **`agent-creator`** skill before creating or editing a
profile. It carries the authoring guide and two tools:
`agent_profile_validate`, which accepts a profile path or inline Markdown and
reports frontmatter checks, trust-tier conflicts, shell grants, pinned-skill
tools outside `tools`, and prose that tells the model to run a command; and
`agent_profile_install_path(name)`, which returns the typed absolute paths —
the admin install destination and the workspace draft path — so the authoring
loop never reconstructs them with shell or string inference.

`agent_profile_validate` lives in the guide's `tools.py`, not the core
registry. A general conversation gets it by activating the guide. A
specialist gets it only when its `tools` names it; pinning the guide alone
does not add the tool.

## Discovery

Profiles are scanned in the same trust-tier order as skills, highest
precedence first:

| Tier | Location | Trust |
|---|---|---|
| `workspace` | `data/{agent_id}/workspace/agents/` | Agent-writable |
| `admin` | `data/{agent_id}/agents/` | User placed |
| `bundled` | `src/decafclaw/agents/` | Ships with the project |
| `extra` | `config.extra_agent_paths` | User configured |

The first profile with a given `name` wins. Invalid files are reported as
`AgentRejection` entries rather than silently dropped.

Startup creates `workspace/agents/`, so an authoring turn can list the
writable profile directory instead of searching the checkout.

A workspace-tier profile cannot grant tools, MCP servers, or a shell opt-in;
discovery strips those fields. Drafts therefore belong in
`workspace/agents/drafts/`, which discovery does not scan because it reads
only `workspace/agents/*.md`. Validate a draft against its intended tier with
`agent_profile_validate(..., target_tier="admin")`. The `admin_write`
destination and the promoted `agent_profile_validate` path come from
`agent_profile_install_path(name)` — typed paths, never reconstructed with
shell — and a human approves before promotion to `data/{agent_id}/agents/`.
An unfinished draft never runs as a tool-less specialist.

## Frontmatter

Required:

- `name` — profile identifier
- `description` — short routing blurb (only this rides in any parent catalog)

Optional:

- `mode` — `subagent`, `session`, or `all` (default `all`)
- `model` — a model name, the sentinel `inherit`, or an ordered preference list
- `skills` — skill names pinned into the specialist prompt
- `tools` / `allowed-tools` — the definitive allowlist; an absent list grants
  no tools at all
- `disallowedTools` / `disallowed-tools` — per-profile denied tool names
- `allowShell` / `allow-shell` — boolean opt-in for the local shell family
  (trusted tiers only; default `false`)
- `mcpServers` / `mcp-servers` — MCP servers available to the profile
- `maxTurns` / `max-iterations` / `max-turns` — per-turn iteration cap
- `background` — boolean
- `initialPrompt` / `initial-prompt` — opening prompt
- `standing-models` — vault page paths/globs injected as L1 abstracts
- `context` — facility opt-in map (`false` by default for interactive-only
  hooks/sources like `preempt_hints`, `reflection`, `improvement_scout`,
  `aside_observer`, `context_status`, `vault_retrieval`, `vault_guide`,
  `vault_references`, `mentions`, `recent_journal`, `scratchpad_notes`,
  `mem0`; `standing_models` is active by default and may be opted out)

**Unknown keys are a discovery rejection.** Claude Code silently ignores
unrecognized fields; DecafClaw refuses to load the profile, so a typo like
`tool: shell` can never grant unrestricted tools.

## Specialist tool policy

A specialist's `tools` list is its entire tool surface. A profile with no
`tools` and no `mcp-servers` gets no tools at all — not core tools, not
pinned-skill tools, not `tool_search`. A pinned skill supplies
implementations for names the profile declares; it cannot widen the set.

The local command family — `shell`, `shell_patterns`, `shell_guidance`, and
the `shell_background_*` tools — is denied by default. A profile that needs it
sets `allow-shell: true` (trusted tiers only) **and** names the specific shell
tools in `tools`. A trusted profile that lists a shell tool without the
opt-in has that grant rejected at discovery; a workspace-tier profile cannot
set the opt-in.

`disallowed-tools` is for per-profile exceptions. It is not how the default
shell policy is expressed.

## Model resolution

`agents.resolve_profile_model` is the single resolver for both doors —
`delegate_task(agent=...)` and `session_create(agent=...)`. An explicit
`model=` on the caller wins; otherwise the profile's ordered preferences
resolve to the first entry present in `config.model_configs`, and `inherit`
selects the caller's model.

A preference list that matches nothing **falls back to the caller's model** —
a stale pin must never hard-fail a specialist — but it logs a warning naming
the profile, every candidate it tried, and the configured keys. The fallback
is deliberately loud: a silently-inherited model looks identical to a
working pin, and the whole point of a specialist model preference is to run
focused work on a cheaper local model.

**Bundled profiles must not pin model keys.** A bundled starter ships to
every instance and cannot know that instance's `config.model_configs` keys —
`qwen4-35b-a3b-256k` here is `portia-llamacpp/qwen/qwen4-35b-a3b-256k`. Pin
`inherit` (or omit `model:`) at the bundled tier; pin real keys only in an
admin/workspace/extra-tier override, where the file belongs to one instance.

## Trust

Workspace-tier profiles are agent-writable. Through
`skills.grants_capability`, discovery strips their `tools` and `mcp_servers`,
and pinned skill bodies are injected only when the *skill's* placement is
trusted (`admin`, `bundled`, or `extra`). A trusted profile is additionally
filtered per pinned skill, so a workspace-tier skill body is never treated as
instructions in force.

## Specialist composer mode

A turn with `ctx.agent_profile` set switches to `ComposerMode.SPECIALIST`:

- Base system prompt: profile Markdown body plus pinned skill bodies only.
  `AGENT.md`, `USER.md`, `CUSTOM.md`, `<skill_catalog>`, and always-loaded
  bundled skills are omitted.
- Interactive-only extensions and `context_status` stay off unless the
  profile's `context` block opts in (enforced centrally through
  `ctx.facility_enabled()` and `ctx.get_interceptors()`).
- Global `standing_models` are bypassed; the profile's `standing-models` list
  is used instead (same L1 extraction and token budget).
- `diagnostics_and_telemetry`, `compaction`, and `output_guard` remain active
  unconditionally.
- Skill auto-rediscovery is skipped so it cannot overwrite the specialist
  prompt mid-conversation.

## Delegation

`delegate_task(agent="<name>", task="...")` spawns a child turn as that
profile: the child receives ONLY the profile's prompt, its trusted pinned
skills, and the profile's declared tool/MCP/model/iteration policy — never
the parent's activated skills or `tools.extra`, and nothing leaks back into
the parent. The parent's `delegate_task` guidance lists every
delegation-eligible profile (names + one-line descriptions, wrapped as
`<agent_catalog>` in the system prompt), so the orchestrator can target a
specialist without loading any of its context.

Scoping rules enforced at spawn time:

- `mode: session` profiles are rejected — delegation cannot run a session
  turn.
- `agent=` naming an undiscovered profile is a hard error
  (`[error: unknown agent profile ...]`), not a silent downgrade to a generic
  child; a caller that must run without a profile drops the `agent=` argument.
- The profile's `tools` list is the definitive allowlist. It names every
  tool the specialist may call: core tools, plus tools its pinned skills
  provide. A pinned skill supplies implementations for declared names; it
  cannot add a name. MCP access comes solely from the profile's
  `mcp-servers` / `mcp__…` entries (`mcp__<server>__*` and `mcp__*`
  wildcards supported). A child without declared MCP access gets no MCP
  tools, matching historical children.
- A profile that declares no `tools` and no `mcp-servers` gets no tools.
- The `<mcp_catalog>` prompt block follows the profile's MCP grant (#2605):
  a profile with no `mcp-servers` grant gets no catalog block (the child has
  no `tool_search`/`mcp_status` to act on it), and a profile with declared
  servers sees only those servers' entries. Delegated children carry the
  grant on `ctx.specialist_mcp_servers`; see
  [MCP servers](../tools/mcp-servers.md#on-demand-servers).
- The local shell family is denied by default unless the profile sets
  `allow-shell: true` and names the shell tools in `tools`.
- The resolved set is intersected with the caller's
  `tools.allowed`, so a specialist cannot escalate past its caller's
  bounds. Workspace-tier profiles cannot pre-approve tools or MCP servers
  (discovery strips them). The profile's own `disallowed-tools` deny list
  wins over everything it (or a pinned skill) granted. Categorical child
  exclusions (`delegate_task`, `subagent_list`/`subagent_cancel`,
  `activate_skill`, `refresh_skills`, `tool_search`, vault/admin writes)
  still apply.
- The parent conversation's MCP server suppression (#2263) is inherited,
  so a specialist cannot reach a server the user hid from the conversation
  that spawned it.
- Pinned skills are pre-activated on the child context only, through
  `resolve_profile_skills`' `grants_capability` filter; the child's
  `skills.activated` is emptied afterward so pinned bodies are not injected
  twice. A pinned skill supplies implementations for names the profile
  declared in `tools`; it cannot add a name.
- Ordered `model` preferences resolve to the first entry present in
  `config.model_configs` when the caller omits `model`; the sentinel
  `inherit` means the parent's active model. An explicit `model=` on
  `delegate_task` overrides upward.
- `max-turns` applies when the caller omits `max_iterations`; both clamp to
  the parent's `agent.max_tool_iterations`.

## Standalone sessions

`session_create(agent="<name>")` launches a standalone interactive session
pinned to a profile (#2301) — a lean workbench the user steps into directly,
surviving daemon restarts:

- `mode: subagent` profiles are rejected — delegation cannot run them and a
  session cannot boot as one; use `delegate_task(agent=...)` for those.
  `mode: session` and `mode: all` profiles are accepted.
- The web UI launches the same sessions through the REST API (#2339):
  `GET /api/agents` lists the standalone-capable profiles (name, description,
  preferred model, `has_initial_prompt`, trust tier, and a
  `capability_granted` flag from `skills.grants_capability`), and
  `POST /api/conversations` accepts an `agent` name — 404 for an unknown
  profile, 400 for a `subagent`-only one — then delegates to the same
  sidecar/skill-pinning persistence path as `session_create`. The sidebar's
  new-session menu (`+ New`) offers ordinary Chat first and the specialist
  profiles after it, so the creator is available on every instance; picking a
  profile creates its session from there and sends one visible kickoff user
  turn ("Introduce yourself, explain what you can do, and tell me what
  information you need to get started.") so the session opens with the
  specialist's introduction instead of sitting idle (#2520) — ordinary Chat
  creation sends no kickoff, and a specialist launched from a parent
  conversation supplies its own context instead (#2492). Specialist session
  rows carry an `agent_profile` badge.
- Before the kickoff turn queues, the spawn-time resolution is persisted as
  the same per-conversation binding sidecar `delegate.py` writes (#2300),
  with `is_child=False`: profile name, resolved tool allowlist, resolved
  deny list, and resolved model. Every later turn — the kickoff, a `session_send` WAKE, a resume, or
  a process restart — restores it through `agent.py`'s `_setup_turn_state`,
  so the session never reverts to the global `AGENT.md` / `USER.md` /
  `<skill_catalog>`.
- The profile's `initialPrompt` follows Claude Code semantics: it is
  prepended to a caller-supplied `initial_prompt`, or used as the kickoff
  default when the caller passes none.
- Pinned skills are resolved through `resolve_profile_skills`'
  `grants_capability` filter and recorded in the conversation's skills
  sidecar (`write_skills_state`); their bodies ride in the specialist prompt
  (`body_in_prompt`), so the composer never renders them twice. Each turn
  pre-activates them for their tools, exactly like a delegated child. A
  pinned skill supplies implementations for names the profile declared in
  `tools`; it cannot add a name.
- Unlike a delegated child (`is_child=True`), the workbench keeps the
  interactive user-facing tools its `allowed-tools` permit (`ask_user_*`,
  `canvas_*`, …) and streams normally to the web UI. The declared `tools`
  list is resolved against core and pinned skill tools; a profile that
  declares none gets no tools. Declared `mcp-servers` add MCP names. The
  profile's `disallowed-tools` plus the default shell deny are recorded in
  the binding and applied on every turn. Workspace-tier profiles cannot
  pre-approve tools — discovery strips those fields.
- The ordered `model` preferences resolve to the first entry present in
  `config.model_configs`; the sentinel `inherit` takes the launching
  conversation's active model. The resolved model is recorded on the binding,
  the manager's per-conversation flags, and an archive `model` row, so the
  UI and the reload path agree from the first turn.
- `ConversationIndex` records the profile name as a badge (`agent_profile`),
  which `session_list` surfaces; the binding sidecar remains the source of
  truth for restoring the session.
- Nothing activates in the launching conversation: the caller's activated
  skills, tools, and prompt are untouched.

## Persistent binding (multi-turn consultation)

The spawn-time resolution above is persisted as a per-conversation
sidecar (`agent_profile.json`, written by `delegate.py`, read by
`agent.py`'s `_setup_turn_state`): profile name, `is_child`, parent conv
id, the resolved tool allowlist, and the resolved model (#2300). Every
later turn targeting that conversation restores it — including turns
without the delegate setup closure:

- `delegate_task(conv_id=...)` continues the same child across turns:
  prior archive history loads, and the profile is restored even when the
  caller omits `agent=` (a stale profile name is a loud error, not a
  silent downgrade to a generic child).
- A `session_send` WAKE on a child conversation runs the child with its
  specialist prompt, tools, and model intact instead of booting it with
  the global prompt and full toolset. Child-to-sibling wakes carry a
  ping-pong guard (see [Delegation](../behavior/delegation.md)).

Example:

```markdown
---
name: fleet-auditor
description: Audits homelab service inventory against the vault
mode: subagent
model: [smart, fast]
skills: [vault]
standing-models:
  - agent/pages/standing/fleet.md
context:
  reflection: true
---

You are a fleet auditor. Read the standing model, compare it with the
requested inventory, and report only discrepancies.
```

## Bundled starter profiles

The bundled tier ships starter profiles encoding the empirical audit
(#2303): 78k+ tool calls across 250 interactive sessions showed the
dominant context cost is 141–351 active tool schemas (~38k tokens of fixed
prefix rent per call), and scoping a specialist to its empirical 8–14
tools cuts that by ~85–90%. Each starter pins exactly the tool set its
session cluster actually used:

| Profile | Specialist shape |
|---|---|
| `homelab-ops` | SSH fleet operations, triage, backups, deploys (local shell explicit opt-in) |
| `publishing` | Blog/prose editing from vault + blog workspace (no local shell) |
| `research-ingest` | Web research and ingestion into the vault (no local shell) |
| `browser-qa` | Playwright browser QA via MCP (isolates schema bloat; no shell or SSH) |
| `agent-reviewer` | Reviews completed specialist runs; proposes profile-tuning diffs (#2304) |
| `ghflow-burndown` | ghflow queue burndown: typed queue preflight/launch/status, scavenger reservation/smoke-test, and observation (#2338, #2531) |
| `source-ingest` | One source per child: workspace search/read, vault research, web_research page fetches, returns a vault-write plan (#2490; no shell) |

The former `decafclaw-dev` starter was dropped (#2530): its work spans repo
edits, tests, PRs, and fleet execution, which the general conversation serves
with the `decafclaw`, `ghflow`, and `scavenger` skills and the project
instructions.

The former `cad-television` starter was dropped (#2529): its CAD/build123d
skills live in an external repository, and the general conversation serves
the work with those skills and shell.

Pinned skills that are not installed on an instance are skipped with a
warning (`resolve_profile_skills`), so starters degrade gracefully; add
fleet-specific `standing-models` and hooks through a higher-trust tier
(workspace/admin/extra) rather than editing the bundled bodies.

The `ghflow-burndown` starter (#2338) scopes ghflow queue burndown turns —
preflight, scavenger container reservation/smoke-test, detached queue
launch, and observation — to a fixed tool set so those sessions carry no
orchestrator prefix bloat. As reworked in #2531 it has no shell: queue work
requires the typed `ghflow_queue_preflight`, `ghflow_queue_launch`, and
`ghflow_queue_status` tools. Until the ghflow skill provides them, the
profile fails closed and reports the missing capability rather than falling
back to commands. Like all bundled starters it pins `model: inherit`
(#2489) — an operator who wants a cheap-model preference list pins one at
an admin/workspace/extra-tier copy of the profile.

## Fixed toolsets for heavy toolboxes (#2382)

A `tools` array that grows mid-conversation invalidates the provider's KV
cache from that turn onward and can break preserved-thinking history checks
on newer Claude models. Beyond the tail-append ordering rules in
[tool search](../tools/tool-search.md#ordering-rules-and-the-promotion-ledger-2382),
the strongest mitigation is quarantine: route heavy domain toolboxes into
specialist profiles whose `tools` array is **fixed from turn zero**.

- **CAD** (`build123d` tooling) — no bundled starter; the CAD skills live in
  an external repository.
- **Firefox BiDi / browser automation** — `browser-qa` starter (isolates MCP
  schema bloat); add a BiDi-specific profile the same way.
- **Home Assistant** — declare a profile pinning exactly the HA MCP server(s)
  the session cluster actually uses.

Each pinned profile declares its empirical tool set in `tools` /
`allowed-tools` plus `mcp-servers`, so the child's tools array never grows:
no `tool_search` promotions, no skill activations adding tools, no MCP
unsuppress churn. The primary conversation's tools prefix stays untouched
while the heavy toolbox lives inside the specialist. Author new heavy-domain
profiles in a higher-trust tier (workspace/admin/extra) rather than editing
bundled bodies; the specialist run reviewer (#2304) proposes tuning diffs
when telemetry shows a pinned set drifted from real usage.

## Specialist run review (#2304)

Stripped specialists run without the per-turn observers (`improvement_scout`,
`reflection`) that keep interactive friction visible. The **specialist run
reviewer** closes that observability gap after the fact: it inspects
completed runs of `agents/<name>.md` profiles and turns friction into
reviewable proposals — never in-place edits.

**Engine** — `decafclaw/agent_review.py` is deterministic and read-only:

- Profiled runs are discovered through the `agent_profile.json` binding
  sidecar (#2300): every conversation carrying a binding is a run of the
  named profile.
- Per profile it attributes, from read-only sources: tool errors and error
  hotspots (`workspace/tool_usage.jsonl` filtered by `conv_id`), iteration-cap
  truncations and loop-breaker trips (archived termination notes in
  `archive.jsonl`), unused declared tools (profile `tools:` minus observed
  calls), model-tier error rates (the binding's resolved `model`), and
  fixed-prefix rent estimates (`context.json` diagnostics, #2283).
- Output lands in `workspace/agent_reviews/<stamp>/`: `report.md`
  (human summary), `review.json` (machine payload), and
  `<profile>.<kind>.diff` files — proposed unified diffs against
  `agents/<name>.md`. A diff proposal is only generated with at least
  `MIN_RUNS_FOR_PROPOSAL` runs of telemetry behind it, and never empties a
  profile's whole tool list. Nothing writes to `agents/` — applying a
  proposal is a human decision (the supervised meditation pattern shared
  with the skill meditation pass, #2170).

**Running it:**

- `make agent-review` (or `uv run python -m decafclaw.agent_review --write`;
  add `--profile <name>` or `--json`).
- On demand: `delegate_task(agent="agent-reviewer", task="...")` — the
  bundled `agent-reviewer` profile calls the pinned `agent-audit` skill's
  `agent_review_scan` tool and reports the findings and proposed diffs for
  approval. It has no shell.
- Periodic: any schedule can delegate to the profile (e.g. an admin
  schedule at `data/{agent_id}/schedules/agent-review.md` whose body says
  "Delegate to the agent-reviewer specialist and present the proposals for
  approval"), or cron can run `make agent-review` directly.

## Auditing conversation history

`make audit-conversation-history` (or
`uv run python scripts/audit_conversation_history.py`) repeats the audit
read-only over the live data home: per-conversation message/skill/context
sidecars from `sessions/`, plus `workspace/tool_usage.jsonl` for per-tool
call and error rates, pure tool-footprint clusters (specialist candidates),
unused-tool consolidation candidates, and fixed-prefix rent estimates.
`--json` prints machine-readable findings; `--top N` sizes the ranked
sections. It also prints the roster-expansion gate comparison below
(`--schedule`, `--since`, and `--calls-per-month` tune it).

## Roster-expansion gate: measured prefix rent (#2491)

The specialist composer's premise — scoping a child to a specialist's
tools cuts the ~38k-token fixed prefix rent by 85–90% — was measured
across generic interactive sessions (#2303). Issue #2491 gates roster
expansion on re-measuring it against actual profiled child turns. The
audit script now answers that question read-only: conversations split by
their `agent_profile.json` binding sidecar (#2300) into profiled runs and
generic children, per-call prefix rent compared from each conversation's
latest `context.json` compose diagnostics, monthly savings projected at
~300 calls/month (`--calls-per-month`), and an explicit GO/NO-GO verdict.
The verdict fails closed: **NO-GO** while no profiled run has been
recorded, or when the profiled median rent is less than
`GO_REDUCTION_THRESHOLD` (50%) below the generic-children median — the
conservative bar, since a composer whose tool filter silently fails to
apply would pay full rent and could never clear half.

**Finding (this instance, measured 2026-12-18):**

- **Profiled runs recorded: 0.** No `agent_profile.json` binding sidecar
  exists anywhere under the data home; the specialist run reviewer's
  2026-12-12 report confirms it ("No profiled runs found"). The
  `source-ingest` profile (#2490/#2544, merged 2026-12-15) has had no
  traffic because no schedule on this instance invokes it: the admin
  `schedules/` directory holds only `newsletter.md` (plus a disabled
  `workspace/schedules/hello.md`), and real conversation data ends
  2026-11-05.
- **Generic-children baseline:** 361 child conversations, 149 with
  `context.json` diagnostics; per-call fixed-prefix rent median **4,581**
  tokens (p90 5,132; max 12,477). Median by source: `system_prompt`
  2,225, `tools` 2,823.
- **Delta per call: not measurable** — no profiled sample exists to
  compare against. Projected monthly savings: 0.
- **Verdict: NO-GO.** Roster expansion stays blocked. There is no
  measured delta yet, so the gate cannot certify the composer; it also
  cannot condemn it. The gate reopens when profiled children exist.

**To re-run the gate:** let profiled runs accumulate (a schedule that
delegates to a profile, e.g. meta-ingest passing `agent="source-ingest"`),
then `make audit-conversation-history` — add
`--schedule meta-ingest --since <first-profiled-date>` to pin the
comparison to the harness's schedule and window. A GO verdict requires the
profiled median to sit at least 50% below the generic-children median;
anything less means debug the composer, not expand the roster.


## Mining new candidates

The periodic conversation miner (#2305) turns the one-off audit into a
standing, low-cost scan for NET-NEW specialist candidates. It has two
halves:

**Deterministic pre-pass** (`src/decafclaw/agent_miner.py`, zero LLM
cost). `make agent-miner` (or `uv run python -m decafclaw.agent_miner`)
streams the rolling window (default 45 days, `--days N`) of
`workspace/tool_usage.jsonl` and the per-conversation sidecars, then:

- computes **skill co-occurrence pairs** between on-demand skills (the
  same two skills carrying ≥ 3 in-window sessions —
  `MIN_COOCCURRENCE_SESSIONS`). Guards (#2525): always-loaded baseline
  skills never pair; recurring schedule wakeups collapse to one entity
  per schedule name; a pair must co-occur at least `MIN_PAIR_LIFT` (1.5×)
  more often than its independent marginal frequencies predict; and a
  pair whose sessions recorded no tool calls is **withheld** (no tool
  allowlist to draft) and reported under `Withheld`,
- reports the **always-loaded baseline** (`baseline_skills`) in the
  summary, so the synthesis pass can judge it without reading source,
- carries **per-candidate evidence** for every candidate, including pairs:
  the top tools by call count with per-tool error rates, total calls and
  errors, and the share of sessions that came from scheduled turns
  (`schedule-` conversation prefix),
- clusters high-call **skill-less interactive sessions** by identical
  tool footprint — a session whose only skills are always-loaded baseline
  counts as skill-less (#2525); `MIN_CLUSTER_CONVERSATIONS` sessions per
  theme, `SKILLESS_MIN_CALLS` calls to qualify; single high-call sessions
  are kept as solo observations),
- derives the **empirical 90%-coverage minimal toolset** (the smallest
  call-ranked prefix covering ≥ 90% of recorded calls),
- carries the in-window **fixed-prefix rent** context from
  ``sessions/*/context.json`` (median/p90/max token estimates) so the
  synthesis pass knows what a scoped specialist cuts,
- **suppresses** any pattern an existing `agents/<name>.md` profile
  already covers (a profile whose declared `tools` are a superset of the
  cluster's, or whose pinned `skills` cover the pair), so only net-new
  recurring patterns surface,
- flags enabled schedules missing `required-skills`.

Memory is bounded: telemetry is streamed line-by-line
(`tool_telemetry.iter_records`), session recency is sidecar mtimes (no
archive reads), so it runs cleanly on a 3 GB VM.

Output is reviewable artifacts, never installs: `--write` persists
`report.md` (the condensed summary), `candidates.json` (machine payload),
and one bundle per candidate under
`workspace/agent_candidates/<stamp>/drafts/<name>/`. A bundle holds
`agents/<name>.md` (an evidence-backed tool allowlist and a model-tier
recommendation comment), a `README.md`, and, when the observed sessions
used a command-family tool, `skills/<skill>/SKILL.md` plus a `tools.py`
stub. The profile pins that skill and declares the stub tool; it never
declares the command tool. A candidate with no command evidence gets no
invented skill, and its README says why. `--notify` emits an inbox
notification summary (fail-open).

**LLM synthesis pass** (bundled `agents/agent-miner.md`). A stripped
specialist that reviews ONLY the condensed aggregation summary — never
raw mega-transcripts — confirms candidate names, recommends a `model`
tier (`local-fast` vs `frontier`, driven by the observed error rate), and
drafts starter `agents/<name>.md` definitions from the observed tool
evidence, plus the paired skill when a deterministic step needs one. Pair
candidates carry the same tool and error evidence as footprint candidates.
The specialist calls `agent_miner_scan` from the pinned `agent-audit`
skill; it has no shell. It pins the `agent-creator` guide and validates
each profile draft with `agent_profile_validate`.
Run it on demand with `delegate_task(agent="agent-miner", task=...)`; the
`<agent_catalog>` rides in the orchestrator's prompt, so no profile
context is loaded until a child spawns.

### Scheduling

The miner is schedule-agnostic. Any low-frequency schedule works, e.g.
an admin `data/{agent_id}/schedules/agent-miner.md`:

```markdown
---
schedule: "0 4 1 * *"
heavy: true
---

Run the periodic specialist miner: execute `uv run python -m
decafclaw.agent_miner --write --notify`, then review the drafted
candidates in the report and delegate synthesis to
delegate_task(agent="agent-miner") if net-new candidates surfaced.
```

Note: this schedule declares no `required-skills`, so the miner's
schedule-gap flag will list it — that flag is the advisory nudge to
declare the skills a scheduled turn should run with, or to migrate the
recurring work into a specialist profile.

Or cron can run `uv run python -m decafclaw.agent_miner --write --notify`
directly on the host — no LLM pass required for the deterministic
drafts. The specialist itself never uses the CLI; it calls
`agent_miner_scan`.

### Safety barrier

Drafts are proposals for operator review only. The miner never creates,
edits, or installs `agents/<name>.md` profiles (bundled or admin), and
the `agent-miner` profile itself is instructed to never do so either —
a human copies an approved draft into a higher-trust tier.
