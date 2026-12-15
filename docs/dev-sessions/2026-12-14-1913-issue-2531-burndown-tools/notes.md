# issue-2531-burndown-tools

## Decision

Rework the specialist so queue work requires typed tools. `ghflow-burndown`
keeps its scavenger/schedule/notification surface, drops `shell`, and declares:

- `ghflow_queue_preflight`
- `ghflow_queue_launch`
- `ghflow_queue_status`

Those tools belong in the ghflow skill repository. Until it provides them, the
profile fails closed: it reports the missing capability and does not launch.
Ad-hoc burndowns stay in the general conversation, where shell and the
`ghflow-coord` skill already work.

## Changes

- Removed `shell`.
- Declared the three queue tools and required them in the body.
- Replaced the shell/CLI launch instructions with the typed-tool flow.
- Updated the profile test and the bundled-profile docs.
- Recorded the decision on #2531.

## Gates

- `make check`: pass.
- Targeted: `tests/test_agents_discovery.py`, `tests/test_agent_review.py`,
  `tests/test_prompt_surface_snapshot.py`, `tests/test_check_code_health.py`
  — 63 passed.
- Full suite: 10014 passed, 10 skipped (one transient xdist abort on the first run; the rerun was green).
