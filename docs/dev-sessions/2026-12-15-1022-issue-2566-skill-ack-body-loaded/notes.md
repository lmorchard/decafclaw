# issue-2566-skill-ack-body-loaded

## Decision

The activation ack now says the body is loaded:

> Activated skill 'x'. Its body is already loaded in your context; do not
> search the filesystem for SKILL.md.

The body still does not travel in the tool result (#1823), so the compaction
argument is unchanged.

## Changes

- `tools/skill_tools.py`: extend the ack text and its comment.
- `tests/test_skill_activation_result.py`: assert the new lines.
- `evals/agent-authoring.yaml`: add `expect_no_tool: shell`.

## Evidence

- `evals/agent-authoring.yaml`, `vertex-gemini-flash`: 3/3 pass, no shell calls.
- Targeted: 3 passed.
- `make check`: pass.
- Full suite: 10125 passed, 10 skipped; one unrelated local failure
  (`test_history_jsonl_is_not_gitignored`, this clone's `.git/info/exclude`).
  One initial xdist run crashed with exit 129; the rerun completed.
