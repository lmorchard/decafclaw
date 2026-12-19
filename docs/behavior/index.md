# Agent Behavior and Automation

- [Workflow Replay Engine](workflows.md): durable, human-in-the-loop Python orchestrators with deterministic replay (`wf.*` primitives).
- [Self-Reflection](reflection.md): binary judge and critique retries, `verifier_model`, visibility modes, and reflection metrics.
- [Loop Breaker](loop-breaker.md): watermarked 3-rung thrash detector (`NUDGE` -> `REDIRECT` -> `STOP`) and `AGENT.md` guardrails.
- [Repetition Guard](repetition-guard.md): verbatim text-repetition detection inside one response, stream abort, and notice replacement for local MoE models (#2436).
- [Scoped Reminders](reminders.md): admin-authored `reminders.json` argument rules (`reject` and `remind`).
- [Sub-Agent Delegation](delegation.md): `delegate_task`, parallel dispatch, `read_only` mode, vault isolation, and session messaging (`session_send`).
- [Mise en Place](mise.md): deterministic `decafclaw mise` state collector (`mise.json`), expandable probe registry, rolling out-of-band event buffer (`decafclaw event emit`), and transient `<mise_en_place>` injection into wake turns.
- [Work Item Adapters](work-items.md): normalized `sync`/`done <id>` command contract for GitHub issues, the improvement inbox, and daily-note checkboxes; feeds the `backlog` mise section.
- [Scheduled Tasks](schedules.md): cron tasks (`schedules/*.md`, skill `SCHEDULE.md` sidecars), overlays, `pre_script`, `[SILENT]`, API, and UI.
- [Calendar Events](calendar.md): one-shot and RRULE recurring reminders targeting conversations or dedicated sessions.
- [Notifications](notifications.md): append-only inbox, deferred escalation, channel adapters (`mattermost_dm`, `email`, `ntfy`, `vault_page`), and WebSocket push.
- [Asides](asides.md): out-of-band `ON_TURN_SETTLE` observer and rate-gated margin tray.
- [Ambient Connection Embers](browser-embers.md): browser tab fingerprints meeting the vault — quiet pills in the sidecar tray (`POST /api/browser/tab`).
- [Newsletter](newsletter.md): scheduled narrative recap of autonomous agent activity.
- [Email](email.md): outbound SMTP (`send_email` tool and notification channel).
- [Background Job Agent Wake](background-wake.md): `TurnKind.WAKE` orchestration for background jobs, `schedule_turn`, `admin_restart`, `watch_file`, and calendar events.
- [Post-Deploy Health Watch](deploy-watch.md): delayed wake turn after a forward deploy — trigger helper, `deploy_watch` skill, alert-only judgment.
- [Linkding Save](linkding-save.md): `linkding_save` tool + sidecar `POST /api/browser/linkding/save` route — bookmark create on the user's Linkding service with immediate warm-vault ingestion and vault-taxonomy tag suggestions.
