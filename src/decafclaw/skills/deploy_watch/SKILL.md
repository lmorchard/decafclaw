---
name: deploy_watch
description: Post-deploy health watch — inspect the runtime window after a forward deploy for subtle regressions and alert only when something is off
user-invocable: true
allowed-tools: deploy_watch_scan, health_status, send_notification
---

# Post-deploy health watch

A forward deploy just completed. A delayed wake turn was scheduled so a
meaningful runtime window exists; this skill inspects that window and
reports **only** when something looks wrong. Observe and alert only —
never roll back, restart, or change code from a watch session; those
decisions belong to the human and follow-up triage.

The deploy facts live in this conversation's seeded system note (and in
the wake's metadata): the deployed commit range (`prev_sha..new_sha`)
and the deploy timestamp. This conversation's own id is `conv://<id>`
from the same note — use it as the alert link.

## Steps

1. **Scan the window.** Call `deploy_watch_scan` with
   `since` set to the deploy timestamp (the wake turn's metadata carries
   it). It reads the journal (`journalctl --user -u decafclaw`) since
   that moment and classifies it: tracebacks, ERROR/WARNING bursts,
   `PRE_COMPOSE` timeouts, malformed/empty responses, MCP retry churn,
   and restart loops come back as structured findings. Pass
   `watchdog_state` when a watchdog state file is configured
   (`~/.local/state/decafclaw/state.jsonl`) to include its latest claim.
   If it reports `journal_unavailable`, say so in the summary and lean on
   the other steps.
2. **Check health.** Call `health_status` and compare against what a
   healthy post-deploy state looks like: `status: ok`, the expected
   commit serving, MCP servers connected without retry churn.
3. **Judge the window.**
   - **Clean** (no findings, health ok): reply `BACKGROUND_WAKE_OK` to
     remain silent — a clean watch needs no notification.
   - **Subtle regression** (any finding, or health degraded): call
     `send_notification` with `priority: "high"`, a title naming the
     commit range (e.g. `Post-deploy watch: abc1234..def5678 — error burst`),
     a body with the concrete evidence (finding categories, counts, log
     samples), and `link` set to this conversation's `conv://<id>` so the
     alert links back to the full transcript.
4. **Stop.** Do not keep watching, re-arm wakes, or take remediation
   action. A second deploy schedules its own watch.
