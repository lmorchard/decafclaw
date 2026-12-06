# Spec: `state.jsonl` — decafclaw announces state, the watchdog verifies it

**Status:** proposal, for review before implementation
**Owners:** decafclaw (producer) · decafclaw watchdog (consumer)
**Supersedes:** the `--startup-grace` heuristic and, eventually, restart detection by probe outcome
**Refs:** #2216, #2234, #2239

---

## 1. The problem this solves

The watchdog currently *infers* decafclaw's state from side effects. Every bug so far came from that inference:

| Inference | What went wrong |
|---|---|
| A miss means a freeze | A restart also refuses connections — 10 false captures |
| 404 means unhealthy | The endpoint simply wasn't there yet |
| MainPID is the Python | `uv` wraps it; the dump failed |
| Restart means uptime < 20s | A guess at a duration the daemon knows exactly |

The daemon knows all of it. The watchdog is reconstructing knowledge that already exists on the other side of the fence, and reconstructing it badly.

## 2. The principle

**decafclaw publishes claims about its own state. The watchdog holds expectations for each claim and verifies them.**

They are loosely coupled: the daemon does not know the watchdog exists, the watchdog does not parse the daemon's internals. The file is the entire interface. Anything can read it — the watchdog today, a dashboard later, a human with `tail`.

The daemon asserts; the watchdog checks. Neither addresses the other.

## 3. The channel

`~/.local/state/decafclaw/state.jsonl` — append-only, one JSON object per line.

**Why JSONL over a rewritten single-state file:**
- A truncate-and-rewrite can be interrupted, leaving malformed JSON indistinguishable from absent. An append either lands whole or leaves a *detectably* torn last line.
- History is free, and history is what the first ten captures lacked — each was a snapshot with no context.
- It matches the project's existing idiom (`audit.jsonl`, `improvement_inbox.jsonl`, per-conversation `inbox.jsonl`).

**Why not `sd_notify`:** it couples decafclaw to systemd, and the daemon should not know who is listening. It also does not survive a crash and is invisible to non-systemd watchers.

**Why not log-tailing:** it makes journal prose into a wire protocol. Any future log-line edit would silently change watchdog behaviour.

**Rotation:** 1 MB cap. When exceeded, rename to `state.jsonl.1` (replacing any prior) and start fresh. Not infinite; large enough that the cap will not be the reason a diagnosis fails. The value is arbitrary by admission — we cannot predict what will prove useful, so we choose "probably everything."

## 4. Claims

Four states. Each carries a monotonic clock reading so a reader never trusts wall-clock arithmetic.

```jsonc
{"state":"starting","t":1796505183.201,"pid":814271}
{"state":"ready","t":1796505185.317,"pid":814271,"startup_s":2.116}
{"state":"stopping","t":1796510000.004,"pid":814271,"reason":"SIGTERM"}
{"state":"exited","t":1796510001.882,"pid":814271}
```

| Field | Meaning |
|---|---|
| `state` | `starting` \| `ready` \| `stopping` \| `exited` |
| `t` | `time.time()` at emission — wall clock, for correlation with journal |
| `pid` | The daemon's own PID. Lets a reader detect a stale claim from a previous process. |
| `startup_s` | On `ready` only: seconds from process start to ready. **This is the source of the startup deadline.** |
| `reason` | On `stopping` only: why (e.g. `SIGTERM`). |

Written at boundaries that already exist — no new lifecycle machinery:

| Boundary | Existing log line | Claim |
|---|---|---|
| Process begins | `runner.py:276` | `starting` |
| Transports up / fully ready | `runner.py:403` | `ready` |
| Shutdown signal received | `runner.py:204` | `stopping` |
| Teardown complete | `runner.py:478` | `exited` |

## 5. Expectations

The watchdog holds one expectation per state. A claim becomes a *check*, not a description.

| Claim | Watchdog expects | On violation |
|---|---|---|
| `starting` | reach `ready` within `startup_deadline` | **squawk**: startup exceeded Ns |
| `ready` | `/ping` answers ~immediately | miss → **freeze**, capture |
| `stopping` | process becomes **absent** within `stop_deadline` | **squawk**: shutdown hung |
| `exited` | process gone | (terminal; nothing to check) |
| no file / unreadable / stale | unknown | **capture** (fail safe) |

**`stopping` is the subtle one.** The claim is "I am going away," so the correct end state is *the process gone* — not a further claim. A daemon that announces `stopping` and keeps serving past the deadline is the stuck-handler case that silently blocks an upgrade. The watchdog checks for **absence**, not for a `stopped` claim.

**Fail-safe rule, unchanged and load-bearing:** absent file, unreadable file, unparseable last line, or unknown state → **capture**. A missed capture is worse than an extra alert because the capture is the scarce artifact.

**Staleness:** a `ready` claim older than `stale_after` (default 60s) with no newer line means the daemon stopped appending — itself a finding. A live daemon has no reason to go quiet.

## 6. Deadlines

**Configurable, with defaults derived from observed restarts rather than invented.**

The daemon records `startup_s` on every `ready`, so the distribution is available from the state log itself — no guessing, and it improves as the log accumulates.

- `startup_deadline` — default from observed `startup_s`; proposal: **p99 × 3**, floor 30s
- `stop_deadline` — bounded by the unit's `TimeoutStopSec=15`; proposal: **20s**
- `stale_after` — **60s**

The deadline is deliberately generous relative to typical values: it exists to catch a *hung* startup, not to run a tight service-level objective. A missed hang is worse than a loose bound.

*(Draft defaults need a real measurement pass — see §9.)*

## 7. What the watchdog stops doing

- **`--startup-grace` is deleted.** It guessed a duration. `starting` states the condition instead.
- **Restart detection by probe outcome is deleted.** A restart is now `starting` or `stopping`, stated, not inferred from refused connections.
- **`--misses` stays.** It still answers "how many consecutive misses before declaring a wedge" — a question the daemon genuinely cannot answer about itself.

## 8. Testing — the part that was missing

Every prior bug lived in a path a healthy daemon never exercises. This design is tested by **forcing each state**, not by waiting for one to occur:

1. Write each claim sequence to a temp log; assert the watchdog's verdict for each (startup on time, startup late → squawk, ready+responsive → quiet, ready+silent → capture, stopping+gone → quiet, stopping+present → squawk).
2. Assert the torn-last-line case degrades to capture, not crash.
3. Assert a stale `ready` claim is treated as a finding.
4. Assert `--startup-grace` is gone and no code path guesses a restart from timing.
5. Keep the capture proofs from #2239 — a forced capture must name the blocking frame.

## 9. Open questions

1. **Name and location** — `~/.local/state/decafclaw/state.jsonl` matches the existing state dir. Confirm.
2. **Producer mechanism** — a small module the runner calls at the four boundaries, or an extension that subscribes to lifecycle events? Prefer the module: fewer moving parts, no dependency on the extension system being up.
3. **Deadline defaults** — needs a measurement pass. My journal scan over 14 days OOM-killed this VM; it needs to run over a narrower window or on the fleet. **Not a blocker for the spec, a blocker for filling in numbers.**
4. **`starting` claim timing** — emit as the very first thing after interpreter start, so the deadline covers interpreter+import time too. Confirm.

## 10. Migration

The state channel and the current probe logic can coexist during the change. The watchdog should:

1. Read `state.jsonl` when present; fall back to probe-inference when absent (fail safe to capture).
2. Delete `--startup-grace` only after the channel is confirmed live in production.

That keeps the watchdog useful throughout, rather than trading one unverified path for another.
