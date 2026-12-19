# Skills System

DecafClaw implements the [Agent Skills](https://agentskills.io) standard for modular capability packages, extended with optional native Python tools (`tools.py`).

## How it works

1. **Discovery**: startup scans skill directories for `SKILL.md` files and assigns a `trust_tier` based on location.
2. **Catalog**: `<skill_catalog>` in the system prompt exposes only names and short summaries.
3. **Activation**: the agent calls `activate_skill(name)`. Confirmation is required for `workspace` tier, and automatic for trusted tiers.
4. **Loading**: activated skills register native tools in `ctx.tools.extra` and inject their `SKILL.md` bodies into the ephemeral `<activated_skills>` block ([Context Composer](../architecture/context-composer.md#activated-skills-block)).

## Trust tiers

| Tier | Location | Trust source | Activation |
|---|---|---|---|
| `bundled` | `src/decafclaw/skills/` | Project author | No confirmation |
| `admin` | `data/{agent_id}/skills/` | Operator placed | No confirmation |
| `extra` | `extra_skill_paths` config | Operator configured | No confirmation |
| `workspace` | `data/{agent_id}/workspace/skills/` | Agent-writable | Confirmation required |

Higher-precedence tiers override lower ones (`workspace > admin > bundled > extra`). `extra` cannot shadow `bundled`.

### Capability gating (`grants_capability` and `grants_schedule_capability`)

Every capability-granting consumer of `discovered_skills` must call `skills.grants_capability(info)` (`bundled`, `admin`, `extra`), pinned by `tests/test_discovered_skills_consumers.py`:
- `workspace` skills cannot activate without confirmation, activate on unattended turns, honor `always-loaded` or `auto-approve` (stripped at discovery), pre-import `tools.py` before activation, pre-approve tools or patterns as `!command`, anchor `$SKILL_DIR` in schedules, or contribute `prompt_guidelines`.
- **Scheduled-turn promotion (`config.trusted_workspace_skills`)**: workspace skill names listed here pass `skills.grants_schedule_capability(info)` so a schedule's `required-skills` can activate them and inject `<loaded_skills>`. Interactive confirmation, lazy `tools.py` import, `$SKILL_DIR` refusal, and `always-loaded`/`auto-approve` stripping remain unchanged.
- `config.skills_always_loaded` (env `SKILLS_ALWAYS_LOADED`) marks trusted-tier skills as always-loaded without editing their `SKILL.md`.

## Skill format

```
my-skill/
  SKILL.md            # Required: YAML frontmatter + instructions
  tools.py            # Optional: native Python tool functions
  SCHEDULE.md         # Optional: cron schedule sidecar (see schedules.md)
  scripts/            # Optional: CLI helpers for shell execution
```

### `SKILL.md` frontmatter

| Field | Required | Description |
|---|---|---|
| `name` | Yes | Lowercase alphanumeric + hyphens, max 64 chars |
| `description` | Yes | Full catalog description, max 1024 chars |
| `summary` | No | Up to 15 words for `<skill_catalog>` (defaults to first sentence of `description`) |
| `requires.env` | No | Required env vars; skill is hidden if unset |
| `user-invocable` | No | Bool (default `true`): exposes `!name` / `/name` command ([Commands](commands.md)) |
| `context` | No | `inline` (default) or `fork` (isolated child turn) |
| `allowed-tools` | No | Comma-separated pre-approved tools (e.g. `shell(...)`) |
| `model` | No | Named `model_configs` key (used only with `context: fork`) |
| `argument-hint` | No | Shown in `!help` and Web UI command autocomplete |
| `always-loaded` | No | Trusted-tier only; auto-activated at startup into `<loaded_skills>` |
| `auto-approve` | No | Trusted-tier only |

Use a `SCHEDULE.md` sidecar for scheduled execution. `schedule:` and `enabled:` in `SKILL.md` frontmatter are no longer used.

### Native Python tools (`tools.py`)

`tools.py` exports `TOOLS` (`dict[str, callable]`) and `TOOL_DEFINITIONS` (`list[dict]`), plus optional `get_tools(ctx) -> (dict, list)` (called per loop iteration), `init(config, skill_config)` (sync or async), `async def shutdown()`, and a `SkillConfig` dataclass.

**Critical rules:**
- **Every tool takes `ctx: "Context"` first**: quote the annotation and import `Context` under `if TYPE_CHECKING:`.
- **Do not add `from __future__ import annotations`** to `tools.py`: postponed annotations break `typing.get_type_hints` on `SkillConfig` when executed outside `sys.modules` (`make check-skill-annotations` enforces this for bundled skills).
- **Use absolute imports** (`from decafclaw.skills.my_skill.helpers import ...`), never relative imports.
- **Shared module globals** across instances or static importers belong in a `_`-prefixed sibling module (for example `skills/background/_registry.py`), mutated in place rather than rebound.
- **Do not collide with core tool names** unnecessarily (`execute_tool` gives `ctx.tools.extra` precedence and deduplicates definitions).
- **Return `ToolResult(end_turn=True)`** or **`EndTurnConfirm(...)`** (`decafclaw.media`) for phase stops and review gates.

### Skill-owned configuration (`SkillConfig` and `SkillState`)

`SkillConfig` fields must have defaults. Resolution order: `SKILLS_{SKILLNAME}_{FIELD}` -> `metadata["env_alias"]` -> `config.skills.{skill_name}.{field}` -> default.

Hold resolved configuration cleanly using `SkillState`:

```python
from decafclaw.skill_state import skill_state
_skill_config = skill_state(SkillConfig())

def init(config, skill_config: SkillConfig):
    _skill_config.init(skill_config)
```

## Discovery, permissions, and validation

- **`extra_skill_paths`**: accepts directories of skills (`~/.claude/skills`, `~/.agents/skills`) or direct skill directories (`$DECAFCLAW_REPO/contrib/skills/kindle`), supporting `~`, `$VAR` expansion, and `config.agent_path`-relative resolution.
- **Permissions**: "Always" approvals persist in `data/{agent_id}/skill_permissions.json` (outside the workspace).
- **Tools**: `activate_skill(name)` (also hot-reloads `tools.py` from source without `__pycache__`, keeping old tools on import failure), `refresh_skills` (re-scans catalog and flags misplaced directories like `workspace/skills/<name>/`), `skill_validate('skills/<name>')` (checks discoverability, frontmatter, `tools.py` contract, core/bundled tool-name collisions, and static phantom-tool-call detection), and `skill_explain` (read-only resolution report — see below).
- **In-context guide**: activate `skill-creator` (`/skill-creator`) before authoring a new workspace skill.

### Resolution diagnostics (#1145)

`discover_skills` accepts an optional `candidates` accumulator that records one `CandidateRecord` per considered SKILL.md — `selected`, `shadowed` (a higher-precedence same-name definition won), `rejected` (failed validation), or `skipped-env` (unmet `requires.env`) — with the source path, trust tier, and an actionable reason. Recording is observational: it never changes what discovery selects or grants.

`explain_skill_resolution(config, name=None)` renders those records as a read-only view, and is what the `skill_explain` tool returns. It re-runs the same discovery scan (no parallel directory/precedence list, so it cannot drift from what the runtime resolves and reflects file changes without `refresh_skills` first). It shows prompt-body origin separately from inherited native-tool origin (a prompt-only override names the tier and location whose `tools.py` it inherits), reports capability verdicts through the existing `grants_capability`/`tools_grant_capability` checks, and lists capability requests trust policy ignored (workspace-tier `auto-approve`/`always-loaded` strips). Inspection imports no tool module for shadowed or untrusted candidates, mutates no state, redacts external host paths (`display_skill_path`), and never echoes env var values.

### Draft staging lifecycle (#1280)

Agent-authored skills (workflow harvesting #1278/#1279, `skill-creator` output) can be staged before they go live:

- **`status` frontmatter**: `SKILL.md` may carry `status: draft | active | archived`. Absent means `active`, so every pre-#1280 skill is unaffected. A `draft` skill is skipped by `discover_skills` before name resolution — it never enters the `<skill_catalog>` prompt section, the deferred tool list, or `!`/`/` command lookup, and it cannot shadow an active same-name skill. `archived` retires a skill; it stays out even when management code passes `include_drafts=True`. Management/inspection code opts drafts back in with `discover_skills(config, include_drafts=True)`; routine conversation turns use the default.
- **Promotion**: `promote_skill(config, name)` rewrites the skill's frontmatter `status` to `active` in place (inserting the key when absent) and reloads the runtime catalog, so subsequent turns see the skill. It changes staging status only — never the trust tier: a promoted workspace skill is still agent-writable and still requires activation confirmation (#649).
- **Collision gate**: `validate_skill_md` rejects a skill whose `name` or `tools.py` tool declarations shadow core (`TOOL_DEFINITIONS`) or bundled-skill tool names, with an explicit collision error (surfaced by `skill_validate` and `refresh_skills` rejections). Tool names are extracted statically via `ast` — the gate never imports an untrusted skill's `tools.py` (#744) — and a skill declaring a name its own `tools.py` owns is not a self-collision.
- **Quarantine**: if a workspace-tier skill's `tools.py` fails to load (activation or post-restart restore), the failure fails soft as before and the skill is marked quarantined (`SkillInfo.quarantined`, set via `mark_quarantined`); `refresh_skills` reports quarantined names, and the next successful load clears the marker. Agent startup never crashes on a broken workspace skill.
- Tests: [`tests/test_skill_staging.py`](../../tests/test_skill_staging.py) covers draft isolation, collision rejection, promotion, and quarantine.

## Shell-based skill environment

- `$SKILL_DIR` is text-substituted into the `SKILL.md` body (it is not an env var; scripts derive their own path from `$0`).
- Subprocess env vars: `DECAFCLAW_WORKSPACE` (place skill state under `$DECAFCLAW_WORKSPACE/skill-state/<name>/`, never in the skill directory), `DECAFCLAW_REPO`, and `CONTRIB`.

## Bundled skills

- **Always-loaded**: `vault` ([Vault](../memory/vault.md)), `background` ([Background Wake](../behavior/background-wake.md)), `mcp` ([MCP Servers](../tools/mcp-servers.md))
- **On-demand / user-invocable**: `agent-audit` ([Agent Profiles](../agents/profiles.md)), `agent-creator` ([Agent Profiles](../agents/profiles.md)), `claude_code`, `deploy_watch` ([Post-Deploy Health Watch](../behavior/deploy-watch.md)), `dream` ([Dream](../memory/dream-consolidation.md)), `garden` ([Dream & Garden](../memory/dream-consolidation.md)), `health`, `ingest` ([Ingest](ingest.md)), `marimo` ([Marimo](marimo.md)), `meditate` ([Meditate](meditate.md)), `newsletter` ([Newsletter](../behavior/newsletter.md)), `postmortem` ([Postmortem](postmortem.md)), `project` ([Project](project.md)), `skill-creator`, `ssh` ([SSH](../tools/ssh.md)), `tabstack`, `toolsmith` ([Toolsmith](toolsmith.md)), `web_research` ([Web Research](web-research.md)) — pluggable search (SearXNG/Brave/Exa), local-first page/PDF extraction, LLM-backed JSON tools, and the iterative cited deep-research pipeline

## Community and contrib skills

Install third-party Agent Skills via `npx skills add <repo> -a claude-code -g` (or `-a universal -g`) and add `~/.claude/skills` or `~/.agents/skills` to `extra_skill_paths`. External `SCHEDULE.md` sidecars default to `enabled: false` until opted in via an admin overlay ([Schedules](../behavior/schedules.md)). See [Contrib Skills README](../../contrib/skills/README.md) for included opt-in skills.

## Configuration

Skill settings resolve per skill through `SkillConfig` (`SKILLS_{NAME}_{FIELD}` env vars, `config.skills` overrides); discovery adds `extra_skill_paths`. See [Configuration — skills, extensions, env](../setup/config.md#skills-extensions-env).

## See also

- [Commands](commands.md)
- [Schedules](../behavior/schedules.md)
- [Tool Search](../tools/tool-search.md)
- Tests: [`tests/test_skills_discovery.py`](../../tests/test_skills_discovery.py), [`tests/test_skills_activation.py`](../../tests/test_skills_activation.py), [`tests/test_skills_validation.py`](../../tests/test_skills_validation.py)
