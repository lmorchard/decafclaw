# Skills System

DecafClaw supports the [Agent Skills](https://agentskills.io) open standard for modular, portable capability packages. Skills can provide shell-based tools (compatible with OpenClaw, Claude Code, and other agents) or native Python tools with structured function calling.

## How skills work

1. **Discovery**: on startup, DecafClaw scans skill directories for `SKILL.md` files. Each discovered skill is tagged with a **trust tier** (see below) based on which directory it came from.
2. **Catalog**: skill names and descriptions (only) are injected into the system prompt. The agent does NOT see the names of tools provided by unactivated skills — progressive disclosure happens at the skill level, not the tool level.
3. **Activation**: the agent calls `activate_skill("name")` when it needs a skill's tools.
4. **Confirmation**: required only for workspace-tier skills (which the agent itself could have written). Trusted-tier skills (bundled / admin / extra) activate without a prompt — placement is the trust signal.
5. **Loading**: native Python skills register structured tools; shell-based skills provide instructions for the `shell` tool. The composer renders every activated skill's body as a never-archived `<activated_skills>` block at the generation boundary, so the agent reads it before using the tools and compaction never has to preserve an activation turn (see [context composer](context-composer.md#activated-skills-block-1823)).

## Trust tiers

Each discovered skill is annotated with a `trust_tier` based on where it was found:

| Tier | Location | Trust source | Activation flow |
|---|---|---|---|
| `bundled` | `src/decafclaw/skills/` | Project author | No confirmation — trusted by project |
| `admin` | `data/{agent_id}/skills/` | User placed the file | No confirmation — trusted by placement |
| `extra` | `extra_skill_paths` entries (e.g. `contrib/skills/`) | User edited config | No confirmation — trusted by config |
| `workspace` | `data/{agent_id}/workspace/skills/` | **Agent could have authored this** | Confirmation required on first use |

The trust tier determines whether the activation confirmation flow runs. Workspace skills remain the security boundary — the agent can write into `workspace/`, so it could mint a SKILL.md and grant itself capabilities. Confirmation is the user's gate against that.

Trusted-tier skills declaring `always-loaded: true` or `auto-approve: true` in frontmatter have those flags honored. Workspace-tier skills declaring either flag get it stripped at discovery with a warning logged.

### What workspace tier cannot do

The tier is not only about the activation prompt. `bundled` / `admin` / `extra` are the **capability tiers**; `workspace` is excluded from all of the following. The single predicate is `skills.grants_capability(info)`, and every capability-granting consumer of `discovered_skills` routes through it:

| Capability | Withheld at workspace tier because |
|---|---|
| Activation without confirmation | The agent may have authored the skill (#649) |
| Activation on an unattended turn | Nobody can answer the prompt, so it is denied outright rather than left hanging (#649) |
| `always-loaded` / `auto-approve` | A skill must not elevate itself; stripped at discovery |
| Activation via a schedule's `required-skills` | Activation execs `tools.py` (#731) — unless the name is in `config.trusted_workspace_skills` (see below, #2099) |
| Body injection into a scheduled turn's `<loaded_skills>` | That block is instructions in force on a turn that installs real pre-approvals (#740) — same promotion exception as above |
| Anchoring `$SKILL_DIR` for a schedule | A trusted schedule's `shell_patterns` would pre-approve an agent-written script (#739); promotion does not lift this |
| Pre-approving tools / shell patterns as a `!command` | The agent could pre-approve its own shell commands (#737) |
| Activation as a `!command`'s `requires_skills` dependency | Typing `!name` approves that skill, not a dependency list the agent controls (#737) |
| Having `tools.py` imported before activation | Importing execs module-level code, front-running the confirmation (#744) |

A workspace skill still **restricts**: an `allowed-tools` list narrows what a command can reach at every tier. Only *granting* is tier-dependent. That split — restrict always, grant only at a capability tier — matches how schedule frontmatter behaves (see [schedules.md](schedules.md#permissions-are-tier-dependent)).

**Consequence worth knowing:** because `tools.py` is not imported until activation, an unactivated workspace skill's tool *names* are absent from the deferred tool catalog, and the "unknown tool → owning skill" hint cannot name it. That path already tells the agent to call `activate_skill`, which is the right next step.

Two tier sets exist and they are deliberately different partitions. `skills.SKILL_CAPABILITY_TIERS` (above) includes `extra`; `schedules._PREAPPROVAL_TIERS` does not, because it describes a *schedule's* source rather than a *skill's* placement, and a contrib `SCHEDULE.md` must be copied to the admin dir before it can fire anyway. `extra` is where contrib skills live, so excluding it there is free and excluding it here would break every contrib command. Don't collapse them.

`tests/test_discovered_skills_consumers.py` enumerates every read of `discovered_skills` and fails until each has a recorded tier decision, so a new consumer can't quietly skip this.

## Skill format

Each skill is a directory containing at minimum a `SKILL.md` file:

```
my-skill/
  SKILL.md            # Required: YAML frontmatter + instructions
  tools.py            # Optional: native Python tool functions
  reference.md        # Optional: detailed docs (loaded on demand)
  scripts/            # Optional: CLI scripts for shell-based execution
```

### SKILL.md

YAML frontmatter followed by markdown instructions:

```yaml
---
name: my-skill
description: What this skill does (shown in the catalog).
requires:
  env:
    - MY_API_KEY
---

## Instructions

Instructions the agent follows after activation.
These are loaded into context only when the skill is activated.
```

### Frontmatter fields

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Lowercase alphanumeric + hyphens, max 64 chars |
| `description` | Yes | What the skill does, max 1024 chars. Full description used for activation and fallback catalog summary. |
| `summary` | No | Short single-line summary (<= 15 words) for `<skill_catalog>` in the system prompt. If omitted or over 15 words, falls back to the first sentence of `description` (truncated to max 20 words). |
| `requires.env` | No | Env vars that must be set. Skill hidden if unmet. |
| `user-invocable` | No | Bool, default true. When true, the skill can also be triggered as a command (`!name` / `/name`) in addition to agent activation. Orthogonal to activation — a user-invocable skill still appears in the agent's skill catalog. |
| `context` | No | `inline` (default) or `fork`. Fork runs the skill as an isolated child turn. |
| `allowed-tools` | No | Comma-separated tool names pre-approved for this skill. |
| `model` | No | Named model config for `context: fork` skills. See [Model Selection](model-selection.md). |
| `argument-hint` | No | Hint text for command argument substitution. |
| `always-loaded` | No | Bool, default false. **Trusted-tier-only** (bundled / admin / extra). Skill is auto-activated at startup and its tools are always present in the system prompt. |
| `auto-approve` | No | Bool, default false. **Effectively shadowed** by the trust-tier check — trusted-tier skills already skip confirmation, so the flag matters only for the (currently unsupported) case of forcing confirmation on a trusted-tier skill. Workspace skills declaring it get the flag stripped. |

Skills that want to self-schedule should ship a `SCHEDULE.md` sidecar (see [Scheduled Tasks](schedules.md#skill-schedulemd-sidecar)). The `schedule:` and `enabled:` fields previously present in SKILL.md frontmatter have been removed.

**Trust boundary:** `always-loaded` and `auto-approve` are honored for skills in trusted tiers (bundled / admin / extra). Workspace-level skills declaring them get them stripped with a warning log. This prevents an agent-authored skill from elevating itself.

### `config.skills_always_loaded`

Top-level config field (also `SKILLS_ALWAYS_LOADED` env, comma-separated): a list of skill names to treat as always-loaded regardless of frontmatter. Lets a user opt a contrib skill into always-loaded without editing its source file (which `git pull` would clobber):

```json
{
  "skills_always_loaded": ["writing-clearly", "tabstack"]
}
```

A skill is always-loaded if EITHER its frontmatter declares `always-loaded: true` OR its name appears in `skills_always_loaded`, AND its trust tier is non-workspace. Workspace skills are denied via either path.

### `config.trusted_workspace_skills`

Top-level config field (also `TRUSTED_WORKSPACE_SKILLS` env, comma-separated): a list of skill **names** the user promotes from the workspace tier so they can run on scheduled (unattended) turns (#2099):

```json
{
  "trusted_workspace_skills": ["people-scout", "people-scout-briefing"]
}
```

A workspace skill whose frontmatter `name` appears in the list is marked `promoted` at discovery. The two gates that decide scheduled-turn execution — a schedule's `required-skills` pre-activation and the `<loaded_skills>` body injection — consult `skills.grants_schedule_capability(info)`, which is `grants_capability(info)` (placement trust) OR `info.promoted`. The skill file stays at `workspace/skills/<name>/`, so the frictionless `workspace_*` edit loop is preserved; revoke by deleting the name (config hot-reload re-runs discovery).

The promotion is deliberately narrow — it covers scheduled turns only, and everything else about workspace tier is unchanged:

- Interactive activation still confirms, including the model's own `activate_skill` call on an unattended turn (#649). The supported unattended path is a schedule naming the skill in `required-skills`.
- `tools.py` is still not imported before activation (#744) — promotion does not front-run the import to discovery time.
- `always-loaded` / `auto-approve` stay stripped at workspace placement; promotion does not honor either.
- `$SKILL_DIR` still cannot be anchored by a workspace-tier directory (#739), promoted or not — the workspace stays agent-writable, so pre-approved shell patterns must never point into it.

Keying on the frontmatter `name` (which validation requires) rather than the directory path means moving a directory cannot silently re-trust a different skill, and a typo'd entry promotes nothing — `discover_skills` logs a warning for entries that match no discovered workspace skill. The trust decision itself remains the user's: a promoted skill's body and tools run under a trusted schedule's permissions, so promote names you would otherwise move to `admin/skills/` — the same review step, expressed as one config line.

### Native Python tools (tools.py)

Optional. If present, the skill registers structured tools that the LLM calls directly. This is a DecafClaw extension to the Agent Skills standard — the standard itself defines shell-based skills only. Native tools provide structured function calling with typed parameters, which is more reliable and efficient than shell-based execution.

```python
from dataclasses import dataclass, field

@dataclass
class SkillConfig:
    """Optional. Declares skill-specific config fields."""
    api_key: str = field(default="", metadata={"secret": True, "env_alias": "MY_API_KEY"})
    timeout: int = 30

TOOLS = {
    "my_tool": my_tool_function,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "my_tool",
            "description": "Does something useful",
            "parameters": { ... }
        }
    }
]
```

##### No `from __future__ import annotations` in tools.py

Do not add `from __future__ import annotations` to a tools.py. The loader compiles the file and execs it in a fresh module object; with PEP 563 every annotation becomes a string, and `typing.get_type_hints` (which `load_sub_config` calls on the skill's SkillConfig) resolves those strings through `sys.modules[cls.__module__]`. When that registration is gone — a failed re-import pops it, or a same-named skill shadows it — any non-builtin annotation (a `Path`, a custom type) raises `NameError` and the skill is silently dropped from the catalog. Quote the annotation instead: `ctx: "Context"`.

A CI gate enforces this for bundled skills: `make check-skill-annotations` (part of `make check`) fails on any `src/decafclaw/skills/**/tools.py` that imports it.

##### Module-level state is per-instance; shared state belongs in `_`-prefixed modules

The loader execs tools.py in a fresh module object on every activation, so module-level variables (registries, caches, clients) restart per loaded instance — and a statically imported module (e.g. `decafclaw.skills.background.tools`, imported by `shell_tools`/`ssh_tools`) is a distinct object from the skill-loaded one. State that must be shared across instances or with such importers lives in a sibling module the loader never re-execs — `skills/background/_registry.py` (the job-manager registry, #2271), `skills/vault/_grants.py` — and is re-exported from tools.py. Mutate re-exported names in place (`dict.clear()`, item assignment); rebinding the name splits the state again.

#### Tool names must not collide with core tools

Pick a name no core tool already uses. `debug_context`, `shell`, `read_file` and friends are taken — check `docs/tools.md` or the catalog before choosing.

Shadowing is *permitted*: `execute_tool` checks `ctx.tools.extra` before the global registry, so an activated skill's version genuinely wins, and activation now says so in its result rather than overriding in silence. What you must not do is assume it's free.

Until #684 a collision was fatal. Both declarations were concatenated into the list sent to the provider, and providers reject duplicate function names outright — Vertex answers `400 Duplicate function declaration found: <name>`. That lands at the provider call, *before* any tool runs, so the agent never sees a tool result and cannot diagnose or recover; from inside the conversation the model just appears to break. `collect_all_tool_defs` now dedupes by name, keeping the first declaration (skill defs are positioned first, matching dispatch order, so the schema the model sees belongs to the implementation that will run).

The reason this bites in practice: the agent can write `workspace/skills/` itself, and the tool names it reaches for first are exactly the ones already taken.

```python
def init(config, skill_config: SkillConfig):
    """Optional. Called once on first activation. Can be async.

    If SkillConfig is exported, receives both global config and
    the resolved skill config. Without SkillConfig, receives
    just init(config) for backward compatibility.
    """
    pass

async def shutdown():
    """Optional. Called once on server shutdown to clean up resources
    (e.g., close clients, stop background processes). Must be idempotent.

    Runs only for module instances that went through activation — the
    loader's init step ran for them — not for modules merely imported
    without activation (e.g. for tool-owner mapping). Each loaded instance
    gets its own call. Reload and deactivation do not call it yet (#30).
    """
    pass
```

All tool functions receive `ctx` as first parameter.

### Dynamic tool loading (get_tools)

Skills can export a `get_tools(ctx)` function to supply different tools per turn based on runtime state. When present, the agent loop calls it at the start of each iteration, replacing the skill's tools and definitions dynamically. Skills without `get_tools` continue to use the static `TOOLS`/`TOOL_DEFINITIONS` dicts.

```python
def get_tools(ctx) -> tuple[dict, list]:
    """Return (tools_dict, tool_definitions) for this turn.

    Called once per agent loop iteration. Use ctx to read
    current state and return only the tools appropriate
    for the current workflow phase.
    """
    if some_condition(ctx):
        return {"tool_a": tool_a_fn}, [TOOL_A_DEF]
    else:
        return {"tool_b": tool_b_fn}, [TOOL_B_DEF]
```

The function must return the same shape as the static exports: a dict mapping names to callables, and a list of OpenAI-format tool definitions. The static `TOOLS` and `TOOL_DEFINITIONS` should still be present as the full set — they're used for the pre-load cache and as a fallback.

This is useful for workflow skills (like `project`) where different phases expose different tools, preventing the model from calling phase-inappropriate tools.

### Ending the agent turn (end_turn)

Tools can signal that the current turn should end by returning `ToolResult(text="...", end_turn=True)`. When any tool in a parallel execution batch sets `end_turn`, the agent loop:

1. Completes all tools in the current batch normally
2. Appends their results to history
3. Makes one final LLM call with an **empty tool list** (forcing text output)
4. Returns that text as the turn response

Use `end_turn` at workflow phase boundaries where the model should stop. Do NOT use it on every tool call — during execution phases, the model should chain freely.

### Confirmation gates (EndTurnConfirm)

For review gates where the user should approve or deny before continuing, return `EndTurnConfirm` as the `end_turn` value:

```python
from decafclaw.media import EndTurnConfirm, ToolResult

async def tool_submit_for_review(ctx) -> ToolResult:
    # ... advance to review state ...
    def on_approve():
        # Advance to next phase
        info.status = NextPhase
        save(info)

    def on_deny():
        # Revert to editing phase
        info.status = PrevPhase
        save(info)

    return ToolResult(
        text="Submitted for review.",
        end_turn=EndTurnConfirm(
            message="Click Approve to proceed or Needs Feedback to request changes.",
            approve_label="Approve",
            deny_label="Needs Feedback",
            on_approve=on_approve,
            on_deny=on_deny,
        ),
    )
```

The agent loop handles the confirmation via the event bus:
- **Approved:** calls `on_approve`, injects an approval note into history, and **continues the loop** — the model chains into the next phase
- **Denied:** calls `on_deny`, injects a denial note, makes a final no-tools LLM call, and **ends the turn**

`EndTurnConfirm` takes priority over `end_turn=True` if both appear in a parallel tool batch.

### Skill-owned config (SkillConfig)

Skills can declare their own configuration by exporting a `SkillConfig` dataclass from `tools.py`. The loader resolves it at activation time from `config.skills[skill_name]` in config.json, with env var overrides from field metadata.

```python
@dataclass
class SkillConfig:
    api_key: str = field(default="", metadata={"secret": True, "env_alias": "MY_API_KEY"})
    api_url: str = field(default="", metadata={"env_alias": "MY_API_URL"})
```

Config resolution order per field:
1. Env var: `SKILLS_{SKILLNAME}_{FIELD}` (systematic name)
2. Env var alias from field metadata
3. JSON value from `config.skills.{skill_name}.{field}`
4. Dataclass default

All `SkillConfig` fields must have defaults. Validate required values in `init()` and return a clear error if missing.

#### State holder for config and module globals (`SkillState`)

Skills that retain resolved state across tool calls use the shared `SkillState` holder (`decafclaw/skill_state.py`) instead of hand-rolling a mutable module global, a `global` statement in `init`, and None-guard fallbacks at every read site. Declare one holder per piece of state, seeded with the dataclass default:

```python
from decafclaw.skill_state import skill_state

_skill_config = skill_state(SkillConfig())


def init(config, skill_config: SkillConfig):
    _skill_config.init(skill_config)  # no `global` statement


def my_tool(ctx, days: int | None = None):
    default_days = _skill_config.window_days  # dataclass default until init() runs
```

`get()` returns the stored value after `init()`, otherwise the default; attribute access on the holder (`_skill_config.window_days`) delegates to `get()`, so read sites need no None guards. The loader imports a fresh module object per activation, so each activation gets independent state. `dream`, `newsletter`, and `garden` hold their `SkillConfig`; `tabstack` holds the client it builds in `init()` (default `None`, fail-fast on use before activation).

**Important:** Skills are loaded dynamically via `importlib.spec_from_file_location`, which does not set Python package context. This means `tools.py` **must use absolute imports**, not relative imports:

```python
# CORRECT — absolute imports
from decafclaw.skills.my_skill.helpers import some_function
from decafclaw.tools.confirmation import request_confirmation

# WRONG — relative imports will fail at runtime
from .helpers import some_function
from ...tools.confirmation import request_confirmation
```

### Multi-module skills

Skills can have multiple Python modules. The skill loader only imports `tools.py`, but that file can import from sibling modules using absolute imports. For example, the `claude_code` skill has:

```
claude_code/
  SKILL.md
  tools.py          # Entry point — imports from siblings
  sessions.py       # Session lifecycle management
  permissions.py    # Permission handling
  output.py         # Output logging and summaries
```

### Shell-based skills

Skills without `tools.py` are shell-based. The agent reads the SKILL.md instructions and uses the existing `shell` tool to run commands. This is how community skills from ClawHub and OpenClaw work.

## Skill directories

Skills are discovered from three locations, in priority order (highest first):

| Priority | Location | Description |
|----------|----------|-------------|
| 1 | `data/{agent_id}/workspace/skills/` | Agent-writable. ClawHub installs land here. |
| 2 | `data/{agent_id}/skills/` | Admin-managed. |
| 3 | `src/decafclaw/skills/` | Bundled with the package. |
| 4 | Paths listed in `extra_skill_paths` config | Externally-managed. Each entry can be a directory of skills (e.g., `~/.claude/skills`) or a direct skill directory (e.g., `$DECAFCLAW_REPO/contrib/skills/linkding-ingest`). Lowest priority — cannot shadow bundled skills. |

Higher-priority skills override lower-priority ones with the same name. External skills (tier 4) cannot shadow bundled skills, but workspace and admin skills can shadow them.

### Direct skill paths vs. directories of skills

Each entry in `extra_skill_paths` is interpreted polymorphically:

- **Directory of skills** — the entry points at a directory whose immediate subdirectories each contain a `SKILL.md`. Each subdir is a discovered skill. Common targets: `~/.claude/skills`, `~/.agents/skills` (see the `npx skills` section below).
- **Direct skill directory** — the entry path itself contains a `SKILL.md` at its root and IS the skill. Use this to opt into a specific shared skill (e.g. one in `contrib/skills/`) without copying it into `data/{agent_id}/skills/`.

The two forms can be mixed within the same `extra_skill_paths` list. Detection is per-entry — the loader checks for `SKILL.md` at the entry path first; if absent, it falls back to scanning subdirectories.

**Path resolution.** Each entry is run through `os.path.expandvars` + `~` expansion, then anchored to `config.agent_path` (i.e. `data/{agent_id}/`) if still relative. The agent-path anchor only reaches the repo's `contrib/skills/` when `data_home` happens to live inside the repo (the default `./data` dev layout). Production deployments typically keep `data_home` somewhere stable like `~/.decafclaw/`, where relative paths can't see the repo — prefer absolute paths or a `$VAR` for those.

Example pointing at shared skills via a repo-locating env var (recommended for any deployment where `data_home` is outside the repo):

```bash
# .env
DECAFCLAW_REPO=/absolute/path/to/decafclaw-repo
```

```json
{
  "extra_skill_paths": [
    "$DECAFCLAW_REPO/contrib/skills/linkding-ingest",
    "$DECAFCLAW_REPO/contrib/skills/mastodon-ingest",
    "~/.claude/skills"
  ]
}
```

For an in-repo `data_home` (default dev layout), a relative `../../contrib/skills/<name>` also works.

Per-deployment customization still works via the priority order: a same-named skill under `data/{agent_id}/skills/<name>/` shadows any entry in `extra_skill_paths`. So you can start by referencing a shared skill and switch to a local copy later if you need to fork it.

## Activation and permissions

Skills require user confirmation before activation. The confirmation prompt offers three options:

- **Yes** (👍) — activate this time only
- **No** (👎) — deny activation
- **Always** (✅) — activate and remember the choice

"Always" permissions are stored in `data/{agent_id}/skill_permissions.json`, outside the agent's workspace sandbox. The agent cannot grant itself permission.

### Per-conversation activation

Activated skills and their tools are scoped to the current conversation. Other conversations are unaffected. When a conversation ends, its activated skills are cleaned up.

## Management tools

- **`activate_skill(name)`** — activate a skill in the current conversation; on an
  already-active skill with native tools, re-imports `tools.py` (see
  [Reloading an edited skill](#reloading-an-edited-skill))
- **`refresh_skills`** — re-scan skill directories without restarting
- **`skill_validate(path)`** — pre-flight lint a single workspace skill directory

### Reloading an edited skill

The two tools divide cleanly, and mixing them up is the most common way an
authoring loop stalls:

| Tool | What it updates |
|---|---|
| `refresh_skills` | The **catalog** on `config` — `discovered_skills`, the system-prompt skill list, `skill_tool_owners`. Picks up new, removed, or renamed skills. |
| `activate_skill` | The **live tools** on `ctx.tools.extra` for one skill. |

So after editing an active skill's `tools.py`, `refresh_skills` alone changes
nothing the agent can call — the previously imported functions are still the
ones bound in `ctx.tools.extra`. Call `activate_skill` again. It re-imports the
module, retracts the tool names the previous generation registered (so a
renamed or deleted tool doesn't linger, advertised but backed by dead code),
registers the new ones, and says `Reloaded tools.py` so a real reload is
distinguishable from a no-op.

If the edited `tools.py` fails to import, the reload reports the error, names
the exception type, and **leaves the previously working tools in place** rather
than half-unloading the skill.

Skill modules are compiled from source on every import rather than going
through `exec_module`. CPython validates a cached `.pyc` against the source's
size and its mtime *truncated to whole seconds*, so an edit that keeps the file
the same size and lands within the same second as the previous import would
replay the stale bytecode — making a correct edit look like it had no effect,
in both the loader and `skill_validate`. Compiling from source removes that
failure mode and stops writing `__pycache__` directories into the
agent-writable workspace (which the agent cannot remove via `workspace_delete`).

### Authoring a skill (in-context guide)

The bundled **`skill-creator`** skill is the in-context authoring guide. Activate
it (or run `/skill-creator`) before creating or editing a workspace skill — its
body carries where the files go, the SKILL.md frontmatter rules, the
decaf-specific `tools.py` contract (filename, absolute imports, `get_tools(ctx)`
signature), what a tool may and may not reach, a minimal correct template, a
symptom→cause table, and the
`skill_validate` → `refresh_skills` → `activate_skill` workflow. It deliberately
flags where decaf diverges from the generic Agent Skills standard.

Two things it leads with, because both were repeatedly gotten wrong:

- **Delegate `tools.py` to `claude_code`.** Authoring Python by line-number
  surgery (`workspace_replace_lines` / `workspace_insert`) on source the agent
  can't execute corrupts the file. `claude_code` writes, imports, and iterates
  in one delegation.
- **Most skills need no `tools.py` at all.** The SKILL.md body is loaded into
  context on activation, so prose describing how to do the job with existing
  tools *is* the skill. A tool that only wraps an existing tool (e.g. shelling
  out when `shell_background_start` already exists) adds nothing, and a skill
  tool cannot call another decaf tool anyway — there is no `default_api`, and
  `ctx` is not a tool namespace.

### Validating a skill before it loads

When a skill you authored doesn't appear, it was almost certainly **rejected
during discovery** — the loader requires a `SKILL.md` that starts with a `---`
YAML frontmatter block containing both `name` and `description`. Two tools
surface the reason instead of failing silently:

- **`refresh_skills`** re-scans every skill directory and reports three things
  beyond the skill list:
  - **What changed** — `New: <names>` / `No longer found: <names>`, or
    `No change since the last refresh.` The full list runs to dozens of names,
    and "did the skill I just wrote appear?" is usually the only question, so
    it's answered directly instead of by diffing. Suppressed when the catalog
    was empty beforehand (initial population, not a change).
  - **Rejections** — found-but-rejected skills under
    `Rejected (found but not loaded):`, each with the reason (e.g. *no valid
    YAML frontmatter*).
  - **Possibly misplaced skills** — a `SKILL.md` sitting in a directory nothing
    scans. Such a skill produces no rejection, because discovery never walks
    there; without this the author sees only an unexplained absence.
    `find_misplaced_skills` probes the two shapes that actually occur —
    `workspace/skills/<name>/` (the redundant-prefix trap) and
    `skills/<group>/<name>/` (one level too deep) — and names the corrected
    path. Deliberately not a recursive walk: workspaces contain checked-out
    repos with `node_modules`, and this runs on every refresh.
- **`skill_validate('skills/<name>')`** is the pre-flight, single-skill check.
  It reports a pass/fail checklist:
  - the location is one discovery actually **scans** (see below)
  - `SKILL.md` present
  - valid `---` frontmatter with `name` + `description`
  - native tools live in **`tools.py`** (not `main.py` or another name)
  - `tools.py` imports cleanly (catches `SyntaxError`, undefined names, bad imports)
  - `tools.py` exports `get_tools(ctx)` (must accept `ctx`) **or**
    `TOOLS` / `TOOL_DEFINITIONS`
  - those exports have the right **shape**, not merely the right names:
    `TOOLS` must be a `dict` mapping tool name → callable, and
    `TOOL_DEFINITIONS` must be a `list` of function schemas each carrying a
    non-empty `function.name`

  The shape check matters because wrong-typed exports import perfectly
  cleanly. `TOOLS = [my_tool]` (a list) only fails later, inside
  `ctx.tools.extra.update()`, as `cannot convert dictionary update sequence
  element #0 to a sequence`. Before #675 `skill_validate` checked names but
  not types and reported PASS on skills that could never load — leaving the
  author with a validator and a loader that flatly contradicted each other.
  The same contract check (`check_tools_contract`) now backs both, so they
  cannot diverge: `_load_native_tools` raises `SkillContractError` naming the
  offending export instead of failing opaquely downstream.

#### The `discoverable` check

The most common reason an authored skill never appears is that it isn't where
discovery looks. Agent-facing tool paths (`workspace_write`, `workspace_read`,
`skill_validate`) are **already workspace-relative**, so writing to
`workspace/skills/<name>/SKILL.md` puts the skill at
`…/workspace/workspace/skills/<name>/` — a valid SKILL.md in a directory nothing
scans. Nesting any deeper (`skills/group/<name>/`) fails the same way:
`discover_skills` only considers the immediate children of a scan root.

`skill_validate` reports this as a `discoverable` check naming the corrected
path. It shares its scan roots with `discover_skills` through
`skill_scan_entries()` rather than a copied list, so the two cannot drift.

This is the same class of bug as the shape contract above: before it existed,
`skill_validate` checked only "inside the workspace and has a SKILL.md" and so
reported a fully-green **PASS** on a location `refresh_skills` would never list.
An author facing a validator and a loader that flatly contradict each other has
nothing to reconcile them with, and no amount of retrying either one helps.

`workspace_write` also flags a leading `workspace/` on the path it just wrote,
naming the path without the prefix. The prefix is **not** stripped —
`workspace` is a legal directory name inside a workspace, so stripping it would
make a legitimate path unreachable and hide the mistake — but the write result
is the earliest point the author can notice. Between that, the `discoverable`
check, and the misplaced-skill hint in `refresh_skills`, the mistake now
surfaces at three independent points instead of none.

#### Phantom tool calls

A skill tool cannot call another decaf tool — it is a plain Python function with
no channel into the tool layer. The model's prior that it *can* is strong and
recurring; a single session produced `default_api.shell_background_start`, then
`ctx.shell_background_start`, then `ctx.tools.shell_background_start`, and an
eval later produced `context['shell_background_start'](…)` while working around
successive validation failures. One run invented a `skill.py` defining a `Skill`
class purely to expose `ctx.tools`.

These import perfectly cleanly — the call sits in a function body — so the skill
activates and fails only when the tool is invoked. `_phantom_tool_calls` detects
them statically, in two places:

- **`skill_validate`** reports a `no_phantom_tool_calls` check.
- **`activate_skill`** enforces it, because validation is optional and evals
  measured that choice as a coin flip. A skill's tools do not exist until it is
  activated, so this path cannot be skipped.

Enforcement is keyed to trust tier:

| Tier | Behavior |
|---|---|
| `workspace` | **Activation refused.** Agent-authored, so refusing is the forcing function; the tool provably cannot run. On a reload the previously loaded tools stay active. |
| `bundled` / `admin` / `extra` | **Warning in the activation result**, skill still loads. User-authored code may hold many working tools beside one broken one, and breaking the user's agent is worse. `activate_always_loaded` skips workspace tier, so startup is never gated on this. |

Detection keys on **the tool name being called**, not on the receiver — a tool's
first parameter is `ctx` by convention only, and keying on it missed both the
subscript form and a receiver renamed to `context`. It covers attribute chains,
subscripts, and any receiver.

Two of ~107 tool names (`shell`, `wait`) are bare words that collide with
everyday Python (`process.wait()`, `event.wait()`, and `ctx.cancelled.wait()`
right here in this codebase). Those require a `ctx` / `ctx.tools` receiver;
underscored names are distinctive enough to flag anywhere. A scan of every
bundled and contrib `tools.py` reports zero false positives, and tests pin both
halves.

#### Advisories

`skill_validate` also reports **advisories**: things that load correctly but may
surprise you later. They appear under `Advisories (will load, but worth a look):`
and never change the PASS/FAIL verdict. `ok` means *"this skill will load and
its tools can actually run"* — so a defect that guarantees a runtime failure is
a check, while a stylistic difference is an advisory. Reporting FAIL on a skill
that works fine is the validator-contradicts-loader trap in reverse, and it
teaches the author to ignore the validator.

Currently advisory:

- **`name` disagrees with the directory.** A skill activates under its
  frontmatter `name` whatever its directory is called, so
  `skills/blog-tools/` containing `name: blogtools` works — you just activate
  `blogtools` while the files live under `blog-tools`.
- **`name` isn't the conventional format** (lowercase letters, numbers, single
  hyphens). The bundled catalog itself contains names with spaces, capitals, and
  underscores, which is exactly why this cannot be a hard failure.

Minimal correct workspace skill:

```
skills/<name>/
  SKILL.md      # --- frontmatter (name + description) --- then markdown body
  tools.py      # def get_tools(ctx) -> (dict, list): ...   (optional)
```

## Bundled skills

### dream

Periodic memory consolidation: reviews recent journal entries and conversations, distills insights into curated vault pages, and updates page summaries and frontmatter. See [Dream Consolidation](dream-consolidation.md).

Tools: `dream_recent_runs`

### tabstack

Web browsing, content extraction, research, and browser automation via the Tabstack API (SDK >= 2.6.1). Requires `TABSTACK_API_KEY`.

Tools: `tabstack_extract_markdown`, `tabstack_extract_json`, `tabstack_generate`, `tabstack_automate`, `tabstack_research`

`tabstack_automate` supports **interactive form-fill**: pass `interactive: true` plus a `data` dict (keyed by form field label) and the browser agent's form-data requests are answered from `data`, gated by a per-submission user confirmation. Missing required fields cancel the request and are reported back for a retry. See the skill's `SKILL.md` for details.

### marimo

Pairs with a running marimo notebook over its HTTP API: lists browser sessions, inspects cells and the dataflow graph, adds/edits/deletes and runs cells through `marimo._code_mode`, evaluates scratchpad Python, and opens the notebook in a canvas tab. No marimo package is required in DecafClaw.

Tools: `marimo_list_sessions`, `marimo_inspect`, `marimo_add_cell`, `marimo_edit_cell`, `marimo_delete_cell`, `marimo_eval`, `marimo_open_in_canvas`

See [Marimo Pairing](marimo.md) for discovery, configuration, and the arbitrary-code security boundary.

### claude_code

Delegates coding tasks to [Claude Code](https://claude.com/claude-code) as a subagent. The agent can start sessions, send coding tasks, and get results back — all within Mattermost conversations. Requires `ANTHROPIC_API_KEY`.

Tools: `claude_code_start`, `claude_code_send`, `claude_code_exec`, `claude_code_push_file`, `claude_code_pull_file`, `claude_code_stop`, `claude_code_sessions`

Features:
- Persistent sessions via SDK `resume` (one per working directory, 30min idle expiration)
- Working directory sandboxed to the agent workspace
- Full output logged to JSONL, concise summaries returned to save tokens
- Configurable model, budget (default + max), and session timeout
- Upfront user confirmation per task via Mattermost reactions

**Note:** Per-tool permission control (`can_use_tool` callback) is blocked by an upstream SDK bug. Currently uses `bypassPermissions` with upfront confirmation as a workaround. See [issue #53](https://github.com/lmorchard/decafclaw/issues/53) for details and upstream tracking.

### project

Structured workflow for complex multi-step tasks. Guides the agent through a brainstorm → spec → plan → execute lifecycle with persistent markdown artifacts. See [Project Skill](project-skill.md) for full details.

Tools: `project_create`, `project_status`, `project_list`, `project_switch`, `project_next_task`, `project_task_done`, `project_update_spec`, `project_update_plan`, `project_update_step`, `project_add_steps`, `project_advance`, `project_note`

Features:
- State machine with 6 phases and enforced transitions (including backward transitions)
- Dynamic tool loading — only phase-appropriate tools are visible (`get_tools`)
- Phase-boundary tools use `end_turn` to force user interaction before continuing
- Execution-phase tools chain freely for sustained work
- Persistent plan checklist with sub-steps, parsed and updated by tools
- Mid-execution replanning via `project_add_steps`
- User-invocable as `!project` / `/project`

## Using community skills

Shell-based skills from [ClawHub](https://clawhub.com) or OpenClaw's bundled skills can be placed in `data/{agent_id}/workspace/skills/`. As long as the skill has a `SKILL.md` with valid frontmatter and any required env vars are set, it will be discovered and available for activation.

Example: the `weather` skill from ClawHub uses `curl` via the `shell` tool — no external binary needed.

### Installing skills via `npx skills`

The [`vercel-labs/skills`](https://www.npmjs.com/package/skills) CLI installs skills from GitHub/GitLab/git URLs into per-agent paths. `decafclaw` isn't in its built-in agent list, so install under one of the agent targets it knows about and point `extra_skill_paths` at the resulting directory.

The CLI's path is `<scope>/<agent-dir>/skills/<skill>/`, where:

- `<scope>` is `~/` with `-g` (global) or the current directory without it (project-local)
- `<agent-dir>` is `.claude` for `-a claude-code`, otherwise `.agents` (used by `universal` and most other targets)

So the four canonical install locations are `~/.claude/skills/`, `~/.agents/skills/`, `./.claude/skills/`, `./.agents/skills/`. Any of them can be added to `extra_skill_paths`.

1. Install with a compatible agent target. `claude-code` and `universal` are both reasonable:

   ```bash
   npx skills add vercel-labs/agent-skills -a claude-code -g
   # skills land in ~/.claude/skills/<name>/

   npx skills add vercel-labs/agent-skills -a universal -g
   # skills land in ~/.agents/skills/<name>/
   ```

2. Add the install location to the agent's `data/{agent_id}/config.json`:

   ```json
   { "extra_skill_paths": ["~/.claude/skills", "~/.agents/skills"] }
   ```

   Or set `EXTRA_SKILL_PATHS=~/.claude/skills,~/.agents/skills` in the environment. Multiple paths are supported (JSON array or comma-separated).

3. Restart decafclaw or run `refresh_skills`.

Path entries support `~` and `$VAR` expansion. Relative paths resolve against `data/{agent_id}/` — useful for project-local installs (`.claude/skills`, `.agents/skills`) when you run decafclaw from a fixed working directory.

**Trust posture for external skills.** External (`extra`) skills are a trusted tier for activation but have a schedule safety gate:

- `auto-approve: true` is honored (trusted by user config)
- `always-loaded: true` is honored
- `SCHEDULE.md` sidecars are discovered but forced `enabled: false` — a contrib skill cannot silently activate a cron job on install. Users opt in via the admin overlay (see [schedules.md](schedules.md#copy-on-write-overlay)).
- `user-invocable: true` and Python `tools.py` work normally

Skills authored against the standard Agent Skills format (`SKILL.md` only) work as-is. Skills authored for decafclaw with a `tools.py` extension are decafclaw-specific and won't run in other agents.

## Environment for shell-based skills

A skill body can instruct the agent to run a bundled helper script via the
`shell` tool (e.g. `allowed-tools: shell($SKILL_DIR/fetch.sh)`). Two kinds of
path interpolation are available — don't confuse them:

- **`$SKILL_DIR`** is **text-substituted into the SKILL.md body** before the
  agent sees it (it resolves to the skill's own directory). It is *not* an
  environment variable, so a script cannot read `$SKILL_DIR` from its own env
  — derive the script's location from `$0` instead.
- **Real environment variables** set on the `shell` subprocess:
  - `DECAFCLAW_WORKSPACE` — absolute path to the runtime workspace. Use this
    (not a `$0`/`../..` probe) to place skill state under
    `$DECAFCLAW_WORKSPACE/skill-state/<name>/`. The subprocess cwd is also the
    workspace, so `${DECAFCLAW_WORKSPACE:-$PWD}` is a safe idiom.
  - `DECAFCLAW_REPO` / `CONTRIB` — source-checkout root and its `contrib/`
    dir (set by the skill loader).

Put durable per-skill state in the workspace, never in the skill directory —
contrib skills load from the git checkout, so writing state there pollutes the
working tree.

## Creating a skill

1. Create a directory with a `SKILL.md`
2. Add frontmatter with `name` and `description`
3. Add `requires.env` if the skill needs API keys
4. Write instructions in the markdown body
5. Optionally add `tools.py` for native Python tools
6. Place in any of the three skill directories

The agent will discover it on next startup or when `refresh_skills` is called.
