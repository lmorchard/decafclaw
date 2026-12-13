# Backlog Triage and Burndown Sequencing

A human-level pass over the project board, deeper than the automated burndown's own selection. The burndown can tell that an issue is Ready and executable; it cannot tell whether the issue is worth doing, whether its premise still holds, or what order a multi-day run should take.

Snapshot: 2026-12-13. Revisit after the PTO burndown completes.

## Method

- Board fields for all 121 items: status, priority, size, labels, parent, sub-issue progress.
- Idle time from `updatedAt`, to find stale work.
- Premise checks against `origin/main` for clusters that might be obsolete (Mattermost, `HEARTBEAT_OK`, VCR fixtures, Android).
- The runner's own selection and ranking code, to understand what sequencing actually controls.

## Board shape

| | |
|---|---|
| Backlog | 83 (0 Ready at snapshot) |
| Epics in Backlog | 8 — two complete, two mid-progress, four unstarted |
| Idle | 27 under 7 days · 35 at 7–30 days · 21 at 30–90 days · **0 over 90 days** |
| In progress | 4, all with open draft PRs |

Staleness is not the problem. Roughly half the backlog is a plausible feature queue with no gate on urgency; the other half needs hardware, a design spike, or a person.

## Epics

| Epic | Children | Verdict |
|---|---|---|
| #911 vault/search | 16/16 | **Closed** — no remaining work |
| #912 evals/telemetry | 5/10 | Umbrella; continue |
| #914 agent loop/reflection | 14/20 | Umbrella; continue |
| #2298 agent profiles | 5/6 | **Finish** — one child left, high value |
| #2252 HarnessTax | 0/3 | **Start next** — measurement, fully specified |
| #2143 browser companion | 0/5 | Icebox — greenfield plus manual extension testing |
| #1282 voice/Android | 0/6 | Icebox — needs the phone in hand |

Epics carry the `epic` label but not `triage:ready`, so the queue does not try to implement them. Keep it that way.

## Disposition

| Group | n | Issues | Worth it? |
|---|---|---|---|
| Context economy | 12 | 2252, 2283, 2284, 2285, 2382, 2436, 2437, 2438, 2441, 2442, 2443, 2446, 2447 | Yes, first: measurement and prefix stability make later work falsifiable |
| Unattended reliability | 13 | 904, 920, 958, 2167, 2169, 2298, 2338, 2339, 2352, 2406, 2407, 2411, 2451 | Yes: buys trust in multi-day runs |
| Eval truth | 12 | 350, 650, 695, 782, 1046, 1662, 1832, 1833, 2014, 2211, 2285, 1142 | Yes, after context. #695 is a red eval on main |
| Security | 4 | 137, 1011, 2444, 2445 | Yes: bounded and testable |
| Devinfra and docs | 7 | 13, 451, 1745, 2346, 2347, 2442, 2447 | Half. Ratchets yes; #1745's 842 broken links is one scripted pass, not agent sessions |
| Small UI and skills | 9 | 948, 1001, 1004, 1145, 1280, 1795, 2029, 2170, 2469 | Filler for the tail of a run |
| Icebox: voice | 10 | 1282, 1284, 1285, 1623, 1675–1677, 1708–1710 | Not without the Pixel |
| Icebox: browser | 6 | 2143, 2151–2155 | Not without a design spike |
| Icebox: architecture | 10 | 529, 530, 553, 575, 589, 1276, 1474, 1593, 2116 | Not this quarter |

Counts sum to 83 (the two mid-progress epics, #912 and #914, are umbrellas rather than work items).

## Waves

The order matters because two of these change the rules for everything after them.

| Wave | Issues | Why now | Est. |
|---|---|---|---|
| 0 — clear ghosts | 2458/#1774 merged; 2462/#2440 rebased; 2457/#36 repaired; 2460/#2305 deferred | Four draft PRs were wedging the board | 2 h |
| 1 — measure the rent | 2283, 2284, 2285, 2382, 2441 | Numbers the rest is judged against; #2441 guards prompt drift | 4 h |
| 2 — compaction falsifiability | 1832, 1833, 2446, 2014, 695 | Compaction bugs were fixed without assertions; #695 is red | 4 h |
| 3 — unattended safety | 2444, 2445, 2451, 2411, 2443 | Security bounds, scheduler error truth, worker lifecycle, pre-edit checkpoints | 5 h |
| 4 — autonomy controls | 2167, 2169, 904, 958, 2406, 2407 | Run modes, stage grouping, dead-man monitoring, ask/notify pair | 6 h |
| 5 — ratchets and polish | 2442, 2447, 2346, 2347, 2338, 2339, 2469 | File-size ratchet lands last | 6 h |

Waves 1–5 are 28 issues, roughly 27 hours of sessions plus CI waits — comfortable inside a multi-day run.

## Two ordering constraints

**Ratchets fail code that predates them.** #2441 (prompt-surface snapshot) belongs in wave 1 as designed, but #2442 (file-size and complexity) must land after the code waves, or it rejects PRs for reasons unrelated to their change.

**Selection is not priority-ranked.** Observed on 2026-12-13: the runner took #512 (P2) before #513 (P1). `board_rank` applies only to sub-issue children. Promote one wave at a time to Ready; dumping the whole plan in produces arbitrary order, and wave 3's security work can land after wave 5's ratchet.

## Deferred branches

- `issue-2305-feat-agents-periodic-conversation-miner` — PR #2460 closed, #2305 returned to Backlog. Speculative discovery tooling; conflicts in `docs/index.md` and `evals/delegate.yaml` unresolved.
