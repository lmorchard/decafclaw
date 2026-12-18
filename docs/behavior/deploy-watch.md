# Post-Deploy Health Watch

A pointed watch that runs shortly after a forward deploy completes, to
catch **subtle regressions** that the deploy runner's deterministic checks
and CI miss: warning/error bursts, MCP retry churn, `PRE_COMPOSE` hook
timeouts, malformed/empty-response spikes, elevated latency, or watchdog
anomalies (#2334).

The watch **observes and alerts only**. Rollback and fix decisions stay
with the human and follow-up triage — the runner's own rollback logic is
untouched by this feature.

## How it works

```
deploy_runner (post-start hook)
  └─ scripts/deploy_watch.py            stdlib-only helper, no decafclaw import
       └─ POST /api/ops/deploy-watch    authenticated local endpoint (web/deploy_watch_routes.py)
            ├─ creates a dedicated watch conversation (titled with the deployed commit)
            ├─ seeds a provenance system note (commit range, deploy timestamp, conv:// link)
            └─ schedules a delayed one-shot wake turn (ScheduledWakeManager, default 240s)
                 └─ wake turn activates the deploy_watch skill
                      ├─ deploy_watch_scan(since=<deploy ts>)   journal window classification
                      ├─ health_status                          /health + MCP health
                      └─ clean → BACKGROUND_WAKE_OK · regression → send_notification(priority=high)
```

Because the wake is durable in the conversation's `scheduled_wakes`
sidecar, it survives server restarts: `startup_scan` resumes pending
timers, and an overdue wake fires immediately after restart.

## Triggering

Declare the helper as a `post-start` hook in the deploy runner's hooks
manifest. Hook commands may reference deploy facts through placeholders
— `{{prev_sha}}` (the pre-deploy `last_good`, or `HEAD`), `{{new_sha}}`
(the candidate), and `{{deployed_at}}` (UTC ISO timestamp) — which the
runner substitutes at execution time. Unknown placeholder names are a
manifest error, rejected at load time.

```json
{
  "post_start": [
    {
      "name": "deploy-watch",
      "when": "post-start",
      "command": "~/decafclaw/scripts/deploy_watch.py --delay 240 --prev-sha {{prev_sha}} --new-sha {{new_sha}} --deployed-at {{deployed_at}}"
    }
  ]
}
```

The helper resolves its auth token in this order: `--token`, the
`DECAFCLAW_WEB_TOKEN` environment variable, or the first token in the
agent's `web_tokens.json` (`<DATA_HOME>/<agent id>/web_tokens.json`,
overridable with `--tokens-file`). The file fallback reads
`DECAFCLAW_AGENT_ID` (default `decafclaw`) and `DATA_HOME` (default
`./data`), matching the runtime defaults — a systemd post-start hook
running with neither set looks under `<cwd>/data/decafclaw/`, so
non-default deployments need `--tokens-file` or `DECAFCLAW_WEB_TOKEN`.
It POSTs to `--url` (env
`DECAFCLAW_WEB_URL`, default `http://127.0.0.1:18880`) +
`/api/ops/deploy-watch` with the token as the `decafclaw_session`
cookie. Exit code `0` means the trigger was accepted; `1` means it
failed — and a post-start hook failure is recorded by the runner without
rolling back an already-serving daemon, so a broken trigger can never
turn a healthy deploy into an outage.

Manual invocation works the same way; without `--new-sha` the helper
falls back to `git rev-parse HEAD` of `--repo` (default `.`).

## The skill

`deploy_watch` (bundled, user-invocable) runs on the delayed wake turn:

- `deploy_watch_scan(since=<deploy timestamp>, watchdog_state=<path>)`
  reads `journalctl --user -u decafclaw` since the deploy and classifies
  the window: tracebacks, ERROR/WARNING bursts (thresholds in
  `SkillConfig`), `PRE_COMPOSE` timeouts, `MALFORMED_RESPONSE` / empty
  responses, MCP retry churn, and restart loops (repeated `Started`
  lines). It fails open with a note when `journalctl` is unavailable
  (e.g. macOS dev hosts).
- `health_status` covers `/health` and MCP connection health.
- **Clean window** → reply `BACKGROUND_WAKE_OK` (silent per the
  [background wake](background-wake.md) convention).
- **Subtle regression** → `send_notification` at priority `high` with the
  commit range, concrete log/metric evidence, and a `conv://<id>` link
  back to the watch session.

## Configuration

- Wake delay: the hook's `--delay` (default 240s; the endpoint accepts
  1s–30 days and defaults to 240s).
- Scan thresholds and the journal unit: `skills.deploy_watch` config
  (`SkillConfig` in `src/decafclaw/skills/deploy_watch/tools.py`:
  `error_threshold`, `warning_threshold`, `mcp_retry_threshold`,
  `restart_threshold`, `log_unit`, `max_log_lines`).
- Watchdog state: pass `watchdog_state` (e.g.
  `~/.local/state/decafclaw/state.jsonl`) to include the watchdog's
  latest claim in the scan result.

## See also

- [Background Wake](background-wake.md)
- [Deployment](../setup/deployment.md)
- [Notifications](notifications.md)
- Tests: [`tests/test_deploy_watch_skill.py`](../../tests/test_deploy_watch_skill.py), [`tests/test_deploy_watch_trigger.py`](../../tests/test_deploy_watch_trigger.py), [`tests/test_deploy_watch_script.py`](../../tests/test_deploy_watch_script.py)
