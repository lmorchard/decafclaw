# Agent Behavior & Automation

- [Workflow Replay Engine](workflows.md) — durable, human-in-the-loop Python orchestrators with deterministic replay (`wf.*` primitives)
- [Self-Reflection](reflection.md) — binary judge + critique retries, `verifier_model`, visibility modes, reflection metrics
- [Loop Breaker](loop-breaker.md) — watermarked 3-rung thrash detector (`NUDGE` → `REDIRECT` → `STOP`) and `AGENT.md` guardrails
- [Scoped Reminders](reminders.md) — admin-authored `reminders.json` argument rules (`reject` / `remind`)
- [Sub-Agent Delegation](delegation.md) — `delegate_task`, parallel dispatch, `read_only` mode, vault isolation, session messaging (`session_send`)
- [Heartbeat](heartbeat.md) — periodic `HEARTBEAT.md` sections, `HEARTBEAT_OK` sentinel, Mattermost reporting
- [Scheduled Tasks](schedules.md) — cron tasks (`schedules/*.md`, skill `SCHEDULE.md` sidecars), overlays, `pre_script`, `[SILENT]`, API & UI
- [Calendar Events](calendar.md) — one-shot and RRULE recurring reminders targeting conversations or dedicated sessions
- [Notifications](notifications.md) — append-only inbox, deferred escalation, channel adapters (`mattermost_dm`, `email`, `ntfy`, `vault_page`), WebSocket push
- [Asides](asides.md) — out-of-band `ON_TURN_SETTLE` observer and rate-gated margin tray
- [Newsletter](newsletter.md) — scheduled narrative recap of autonomous agent activity
- [Email](email.md) — outbound SMTP (`send_email` tool + notification channel)
- [Background Job Agent Wake](background-wake.md) — `TurnKind.WAKE` orchestration for background jobs, `schedule_turn`, `admin_restart`, `watch_file`, and calendar events
