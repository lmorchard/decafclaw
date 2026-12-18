# Project Skill

Structured multi-step workflow (`brainstorming → spec_review → planning → plan_review → executing → done`) with persistent markdown artifacts. Backward transitions are supported (`spec_review → brainstorming`, `plan_review → planning`, `executing → planning|brainstorming`).

## How it works

The project skill drives a phase-gated workflow — brainstorm → spec review → plan → plan review → execute → PR → retro — on the durable replay engine. Each phase's state lives in a session directory (`spec.md`, `plan.md`, `notes.md`), tools are exposed only during their phase, and a sticky progress tracker shows EXECUTING state.

## Directory & Plan Format

Artifacts live in `workspace/projects/{YYYY-MM-DD-HHMM}-{slug}/`: `project.json`, `spec.md`, `plan.md`, `notes.md`.

Plan checklist markers (`StepStatus` enum in `skills/project/plan_parser.py`): `- [ ]` (`pending`), `- [>]` (`in_progress`), `- [x]` (`done`), `- [-]` (`skipped`). While `executing`, plan-mutating tools mirror steps into the sticky slot as `progress_tracker` (fail-open; clears on completion or leaving `executing`). See [Widgets](../interfaces/widgets.md#progress_tracker-widget--sticky-slot).

## Tools & Phase-Gated Exposure

`get_tools(ctx)` filters tools per phase via `_PHASE_TOOLS` in `skills/project/tools.py`:
- No project selected: `project_create`, `project_list`, `project_switch`
- Review phases withhold `project_next_task`; `executing` withholds `project_update_plan`; `done` keeps the project read-only apart from `project_note` / `project_switch`.
- All tools: `project_create`, `project_next_task`, `project_task_done`, `project_status`, `project_list`, `project_switch`, `project_advance`, `project_update_spec`, `project_update_plan`, `project_update_step`, `project_add_steps`, `project_note`.

Tool return hints are checked against `_PHASE_TOOLS` by `TestPhaseInstructionConsistency` in `tests/test_project_tools.py` (new instruction sites must be registered there).

## Commands & Execution Loop

Commands: `!project` / `/project`, `!project create <desc>`, `!project status <slug>`, `!project list`.

Loop: `project_next_task` → execute step (`project_update_step`) → `project_task_done` → repeat (use `delegate_task` for independent parallel steps).

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md).

## See also

- [Workflows](../behavior/workflows.md)
- [Skills Overview](overview.md)
- Tests: [`tests/test_project_tools.py`](../../tests/test_project_tools.py), [`tests/test_project_state.py`](../../tests/test_project_state.py)
