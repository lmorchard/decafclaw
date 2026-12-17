# Scoped Reminders

Admin-authored rules checked against a tool call's **finalized arguments** before dispatch (`reminders.enabled`, default `false` — experimental). See [the dev-session spec](../dev-sessions/2026-11-13-1445-issue-1127-scoped-reminders-experiment/spec.md).

## How it works

Rules in `reminders.jsonl` are matched against a tool call's **finalized arguments** before dispatch. A matching rule either injects a `scoped_reminder` the model must account for or rejects the call with terse guidance; rules never grant or bypass permissions.

## Rules file (`data/{agent_id}/reminders.json`)

Admin-tier only (agent tools cannot edit it):

```json
{
  "rules": [
    {
      "id": "no-rm-rf-root",
      "tool": "shell",
      "match": [{"path": "command", "pattern": "rm\\s+-rf\\s+/"}],
      "action": "reject",
      "message": "Refusing: this would delete the filesystem root. Scope the path and retry."
    }
  ]
}
```

- `tool`: exact tool name or `*`.
- `match`: AND-ed predicates `{path, equals|contains|pattern|exists}` over the argument dict (unresolved paths never match `equals`/`contains`/`pattern`; malformed rules log and skip).
- `action`:
  - **`reject`**: blocks dispatch and returns `[error: <message>]` (also enforced in `wf.tool_call`).
  - **`remind`**: runs the call and appends an ephemeral non-archived `user`-role `[scoped-reminder]` message.

## Configuration

- `reminders.enabled` (`false`, `REMINDERS_ENABLED`)
- `reminders.max_matches_per_rule` (`3`, `REMINDERS_MAX_MATCHES_PER_RULE`) — `reject` switches to terse text after budget (never lapses); `remind` stops injecting
- `reminders.max_per_turn` (`2`, `REMINDERS_MAX_PER_TURN`)

Matches publish `scoped_reminder` and persist counts in `{conv_dir}/reminders.jsonl`. Rules never grant or bypass permissions. Evaluate with `uv run python -m decafclaw.eval evals/reminders.yaml`.

## See also

- [Loop Breaker](loop-breaker.md)
- [Shell](../tools/shell.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_reminders.py`](../../tests/test_reminders.py)
