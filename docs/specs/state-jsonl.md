# Spec: `state.jsonl` — decafclaw announces state, the watchdog verifies it

**Status:** proposal, ready for implementation
**Owners:** decafclaw (producer) · decafclaw watchdog (consumer)
**Supersedes:** `--startup-grace`, and restart detection by probe outcome
**Refs:** #2216, #2234, #2239, #2240

---

## 1. The problem

The watchdog infers decafclaw's state from side effects. Every bug to date came from that inference:

| Inference | Failure |
|---|---|
| A miss means a freeze | A restart also refuses connections — 10 false captures |
| 404 means unhealthy | The endpoint simply wasn't there yet |
| `MainPID` is the Python | `uv` wraps it; the dump failed |
| Restart means uptime < 20s | A guessed duration the daemon knows exactly |
| Tests write wherever `EVIDENCE_DIR` points | Suite wrote into production evidence |

The daemon knows its own state. The watchdog reconstructs that knowledge and reconstructs it badly.

## 2. The principle

**decafclaw publishes claims about its own state. The watchdog holds expectations for each claim and verifies them.**

Loosely coupled. The daemon does not know the watchdog exists. The watchdog does not parse decafclaw's internals. The file is the entire interface — readable by the watchdog, a dashboard, or `tail`.

The daemon asserts; the watchdog checks. Neither addresses the other.

## 3. Channel

`~/.local/state/decafclaw/state.jsonl` — append-only, one JSON object per line.

**JSONL over a rewritten single-state file:**
- A truncate-and-rewrite interrupted mid-write leaves malformed JSON *indistinguishable from absent*. An append either lands whole or leaves a detectably torn last line.
- History is free — and history is what the first ten captures lacked, each a snapshot with no context. It lets us answer "startup took 45s" vs "startup never announced ready."
- It matches the project's idiom: `audit.jsonl`, `improvement_inbox.jsonl`, per-conversation `inbox.jsonl`.

**Not `sd_notify`:** couples decafclaw to systemd. The daemon should not know who listens. Also does not survive a crash.

**Not log-tailing:** makes journal prose a wire protocol. Any future log-line edit would silently change watchdog behaviour.

**Rotation:** cap at **1 MB**. On exceed, rename to `state.jsonl.1` (replacing any prior), start fresh. Arbitrary by admission — we cannot predict what proves useful, so we choose "probably everything, but bounded."

**Path override:** `DECAFCLAW_STATE_FILE`, mirroring `DECAFCLAW_WATCHDOG_EVIDENCE_DIR` from #2240. Tests must never write production state — that mistake already occurred twice.

## 4. Claims

Four states. Each carries a wall-clock timestamp for journal correlation and a PID for stale-claim detection.

```jsonc
{"state":"starting","t":1796505183.201,"pid":814271}
{"state":"ready","t":1796505185.317,"pid":814271,"startup_s":2.116}
{"state":"stopping","t":1796510000.004,"pid":814271,"reason":"SIGTERM"}
{"state":"exited","t":1796510001.882,"pid":814271}
```

| Field | Meaning |
|---|---|
| `state` | `starting` \| `ready` \| `stopping` \| `exited` |
| `t` | `time.time()` at emission — wall clock, for correlating with the journal |
| `pid` | The daemon's own PID; lets a reader spot a claim from a previous process |
| `startup_s` | `ready` only: seconds from process start to ready. **Source of the startup deadline.** |
| `reason` | `stopping` only: e.g. `SIGTERM` |

### Boundaries

All four already exist in `runner.py:run_all()`. No new lifecycle machinery.

| Claim | Site | Line |
|---|---|---|
| `starting` | First statement of `run_all`, before subsystem deps are imported | ~186 |
| `ready` | Immediately after `transports ready` | 403 |
| `stopping` | Inside `_signal_handler`, before `shutdown_event.set()` | 203–205 |
| `exited` | After teardown; via the existing `on_shutdown_complete` hook | ~478 |

`t` is captured at emission. `starting` is emitted as early as possible so the deadline covers interpreter and import time, not just post-`run_all` work.

## 5. Expectations

A claim becomes a *check*, not a description.

| Claim | Watchdog expects | On violation |
|---|---|---|
| `starting` | reach `ready` within `startup_deadline` | **squawk**: startup exceeded Ns |
| `ready` | `/ping` answers ~immediately | miss → **freeze**, capture |
| `stopping` | process becomes **absent** within `stop_deadline` | **squawk**: shutdown hung |
| `exited` | process gone | terminal; nothing to check |
| no file / unreadable / torn / stale | unknown | **capture** (fail safe) |

**`stopping` is the subtle one.** The claim is "I am going away," so the correct end state is *the process gone* — not a further claim. A daemon that announces `stopping` and keeps serving past the deadline is the stuck-handler case that silently blocks an upgrade. Check for **absence**, not for a `stopped` claim.

**Fail-safe rule, load-bearing:** absent file, unreadable file, unparseable last line, or unknown state → **capture**. A missed capture is worse than an extra alert; the capture is the scarce artifact.

**Staleness:** a `ready` claim older than `stale_after` with no newer line means the daemon stopped appending — itself a finding. A live daemon has no reason to go quiet.

## 6. Deadlines

**Configurable, defaults derived from observed restarts.**

`ready` records `startup_s`, so the distribution accumulates in the state log itself and the default improves over time rather than staying a guess.

| Knob | Default | Basis |
|---|---|---|
| `startup_deadline` | `max(30s, p99(startup_s) × 3)` | observed; floor for cold-start import cost |
| `stop_deadline` | `20s` | the unit's `TimeoutStopSec=15` plus margin |
| `stale_after` | `60s` | heartbeat-scale; a live daemon appends more often |

Deliberately generous: the deadline exists to catch a *hung* startup, not to enforce a tight SLO. A missed hang is worse than a loose bound.

**Open:** the `startup_s` population does not exist yet — it starts accumulating when this ships. Until there is enough data, use the floor (30 s). A 14-day `journalctl` scan OOM-killed this VM; any measurement pass must use a narrow window or the fleet.

## 7. What the watchdog stops doing

- **`--startup-grace` deleted.** It guessed a duration; `starting` states the condition.
- **Restart detection by probe outcome deleted.** A restart is `starting` or `stopping`, stated.
- **`--misses` stays.** It answers "how many consecutive misses before declaring a wedge" — a question the daemon genuinely cannot answer about itself.

## 8. Producer mechanism

**A small module, `src/decafclaw/state.py`, called directly at the four boundaries.** Not an extension.

Rationale: fewer moving parts, no dependency on the extension system being loaded, and the `starting` claim must be emitted alongside subsystem init — an extension subscribing to lifecycle events would fire too late for the claim that most needs to be early.

Interface:

```python
def announce(state: str, **fields) -> None:
    """Append one claim. Never raises: a state file must not break the daemon."""
```

Fail-open, like the telemetry subscribers: a full disk or unwritable path logs and continues. The daemon outranks its own instrumentation.

Rotation lives in the same module, checked on write.

## 9. Watchdog consumption

Read on the existing 2 s tick. **Poll, don't watch:**

- `inotifywait` is not installed and systemd path units are unused here — a new dependency with a silent-failure mode in a tool whose problem has been silent failure.
- The watchdog already ticks every 2 s; reading a small file costs nothing extra.
- Watching for *changes* is the wrong trigger anyway: the watchdog cares whether the current claim is being honoured, which is a question asked on a timer.

Reading the last valid line is the current state. A torn final line means no fresh claim → fail safe.

## 10. Testing

Every prior bug lived in a path a healthy daemon never exercises. This design is tested by **forcing each state**, not waiting for one:

1. Each claim sequence → expected verdict (startup on time; startup late → squawk; ready+responsive → quiet; ready+silent → capture; stopping+gone → quiet; stopping+present → squawk).
2. Torn last line → capture, not crash.
3. Stale `ready` → treated as a finding.
4. Absent file → capture.
5. `--startup-grace` is gone; no code path infers a restart from timing.
6. Producer honours `DECAFCLAW_STATE_FILE`; tests assert they write to scratch, not production.
7. Capture proofs from #2239 retained: a forced capture names the blocking frame.

## 11. Migration

The channel and the current probe logic coexist during the change:

1. Watchdog reads `state.jsonl` when present; falls back to probe-inference when absent (fail safe).
2. `--startup-grace` is deleted only after the channel is confirmed live in production.

Keeps the watchdog useful throughout, rather than trading one unverified path for another.

## 12. Open questions

1. **`starting` claim and import order.** `announce("starting")` cannot run before the module importing it is loaded. If imports are slow, the claim lands after them. Acceptable? The alternative is a minimal bootstrap write in `__init__.py` before heavy imports.
2. **`exited` vs process death.** If teardown hangs, `exited` is never written — the watchdog sees staleness after `stopping`. Is a distinct `exiting` claim worth it, or is staleness sufficient?
3. **Multiple daemons.** `pid` distinguishes claims, but the file is shared. If a second instance ever runs, last-writer-wins. Out of scope unless it becomes real.
