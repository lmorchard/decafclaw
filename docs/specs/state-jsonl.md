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

Five lifecycle states, plus an `alive` heartbeat. Each carries a wall-clock timestamp for journal correlation and a PID for stale-claim detection.

```jsonc
{"state":"starting","t":1796505183.201,"pid":814271}
{"state":"ready","t":1796505185.317,"pid":814271,"startup_s":2.116}
{"state":"alive","t":1796505215.400,"pid":814271}
{"state":"alive","t":1796505245.402,"pid":814271}
{"state":"stopping","t":1796510000.004,"pid":814271,"reason":"SIGTERM"}
{"state":"exiting","t":1796510001.882,"pid":814271,"stop_s":1.878}
{"state":"exited","t":1796510002.013,"pid":814271}
```

| Field | Meaning |
|---|---|
| `state` | `starting` \| `ready` \| `stopping` \| `exiting` \| `exited` \| `alive` |
| `t` | `time.time()` at emission — wall clock, for correlating with the journal |
| `pid` | The daemon's own PID; lets a reader spot a claim from a previous process |
| `startup_s` | `ready` only: seconds from process start to ready. **Source of the startup deadline.** |
| `reason` | `stopping` only: e.g. `SIGTERM` |
| `stop_s` | `exiting` only: seconds from `stopping` to teardown complete. **Answers "how long did draining take?"** |

**`alive` is not a lifecycle state.** It answers a different question — *is the daemon still there* — and the reader must not confuse the two (§14). A reader asking what the daemon is doing skips `alive` lines; a reader asking whether it is alive reads only them.

### Boundaries

The five lifecycle sites already exist in `runner.py:run_all()`. The heartbeat is the only addition.

| Claim | Site | Line |
|---|---|---|
| `starting` | First statement of `run_all`, before subsystem deps are imported | ~186 |
| `ready` | Immediately after `transports ready` | 403 |
| `alive` | `state.run_heartbeat`, cancelled during teardown | — |
| `stopping` | Inside `_signal_handler`, before `shutdown_event.set()` | 203–205 |
| `exiting` | After `log_lingering_work()`, before `Shutdown complete` | ~475 |
| `exited` | After asyncio teardown; via the existing `on_shutdown_complete` hook | ~478 |

`t` is captured at emission. `starting` is emitted as early as possible so the deadline covers as much pre-ready work as it can; see §12.1 for what it does not cover.

## 5. Expectations

A claim becomes a *check*, not a description.

| Claim | Watchdog expects | On violation |
|---|---|---|
| `starting` | reach `ready` within `startup_deadline` | **squawk**: startup exceeded Ns |
| `ready` | `/ping` answers ~immediately | miss → **freeze**, capture |
| `alive` | keeps arriving within `stale_after` | **squawk**: no heartbeat |
| `stopping` | reach `exiting` within `stop_deadline` | **squawk**: drain hung |
| `exiting` | process becomes **absent** within `exit_deadline` | **squawk**: process will not die |
| `exited` | process gone | terminal; nothing to check |
| no file / unreadable / torn / unknown | unknown | **capture** (fail safe) |

**`stopping` is the subtle one.** The claim is "I am going away," so the correct end state is *the process gone* — not a further claim. Splitting the stop into two checked transitions (§13) separates two faults that previously looked identical: a drain that hangs, and a process that drains but never dies.

**Fail-safe rule, load-bearing:** absent file, unreadable file, unparseable last line, or unknown state → **capture**. A missed capture is worse than an extra alert; the capture is the scarce artifact.

**Staleness — corrected.** An earlier revision of this spec said *"a live daemon has no reason to go quiet."* That was **wrong**, and it shipped: a daemon between lifecycle boundaries is silent *by design*, because `ready` is announced once and never again. The first live deploy exposed it immediately — a healthy process accumulated a 427-second-old `ready` claim and a 60-second `stale_after` squawked on it. Any daemon older than the threshold was a false positive.

The fix is the `alive` heartbeat (§14), which makes "quiet" mean what it should have meant all along: **stopped**. Two questions that were conflated are now separate:

| Question | Answered by | Expected behaviour |
|---|---|---|
| What is the daemon doing? | the lifecycle claim | sits unchanged for the phase's duration |
| Is the daemon still alive? | `alive` | keeps arriving |

Staleness is judged on **heartbeat age alone**. The lifecycle claim's own age says only how long the current phase has lasted, and a long phase is normal.

**Absent heartbeat ≠ stale.** A daemon too old to emit `alive` yields no heartbeat reading; that is treated as *cannot say*, not as a fault, so version skew does not read as a wedge.

## 6. Deadlines

**Configurable, defaults derived from observed restarts.**

`ready` records `startup_s` and `exiting` records `stop_s`, so both distributions accumulate in the state log itself. The defaults improve with data rather than staying guesses.

| Knob | Default | Basis |
|---|---|---|
| `startup_deadline` | `max(30s, p99(startup_s) × 3)` | observed; floor for cold-start import cost |
| `stop_deadline` | `max(15s, p99(stop_s) × 2)` | observed; the unit's `TimeoutStopSec` is the hard ceiling |
| `exit_deadline` | `5s` | post-drain teardown is a fixed, short path |
| `stale_after` | `60s` | heartbeat-scale; a live daemon appends more often |

Deliberately generous: a deadline exists to catch a *hung* transition, not to enforce a tight SLO. A missed hang is worse than a loose bound.

**Open:** neither the `startup_s` nor the `stop_s` population exists yet — both start accumulating when this ships. Until there is data, use the floors above. A 14-day `journalctl` scan OOM-killed this VM; any measurement pass must use a narrow window or the fleet.

## 7. What the watchdog stops doing

- **`--startup-grace` deleted.** It guessed a duration; `starting` states the condition.
- **Restart detection by probe outcome deleted.** A restart is `starting` or `stopping`, stated.
- **`--misses` stays.** It answers "how many consecutive misses before declaring a wedge" — a question the daemon genuinely cannot answer about itself.

## 8. Producer mechanism

**A small module, `src/decafclaw/state.py`, called directly at the five boundaries.** Not an extension.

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

1. Each claim sequence → expected verdict (startup on time; startup late → squawk; ready+responsive+heartbeat → quiet; ready+silent → capture; stopping→exiting → quiet; stopping with no exiting → squawk; exiting with no process death → squawk).
2. Torn last line → capture, not crash.
3. **Long `ready` claim with a fresh heartbeat → quiet.** The live false positive, replayed as a test (§14). A separate case asserts a stale heartbeat → squawk, and no heartbeat → quiet ("cannot say").
4. **A mixed file (lifecycle + `alive`) → `read_claim` returns the lifecycle claim**, not the heartbeat. The bug that replaying the live file caught.
5. Absent file → capture.
6. `--startup-grace` is gone; no code path infers a restart from timing.
7. Producer honours `DECAFCLAW_STATE_FILE`; tests assert they write to scratch, not production.
8. `stop_s` is reported on `exiting`, and a stop with no `exiting` is distinguishable from one that reached `exiting` but never died.
9. The heartbeat loop emits repeatedly and stops promptly on the shutdown event, so teardown does not inherit the interval as latency.
10. Capture proofs from #2239 retained: a forced capture names the blocking frame.

## 11. Migration

The channel and the current probe logic coexist during the change:

1. Watchdog reads `state.jsonl` when present; falls back to probe-inference when absent (fail safe).
2. `--startup-grace` is deleted only after the channel is confirmed live in production.

Keeps the watchdog useful throughout, rather than trading one unverified path for another.

## 12. Resolved questions

1. **`starting` claim and import order — accepted as-is.** The claim lands after the importing module resolves, so it does not bound import time. Not worth a bootstrap write in `__init__.py`: imports are a fixed cost and the deadline's job is catching a *hung* startup, not measuring a cold one. The 30 s floor covers the import phase.
2. **`exited` vs process death — a distinct `exiting` claim is adopted.** See §13.
3. **Multiple daemons — deferred.** In practice there is only ever one instance. `pid` stays in every claim so a future reader can still detect a claim from a previous process after a restart, which is the case that actually occurs.

## 13. `exiting`: reporting stop duration

Staleness alone can detect a hung stop but cannot *report* how long a stop took. A fourth claim closes that gap, and it costs one line at a boundary that already exists.

The two stop-side claims bracket different things:

| Claim | Site | Brackets |
|---|---|---|
| `stopping` | `_signal_handler`, before `shutdown_event.set()` (`runner.py:204`) | signal received |
| `exiting` | after `log_lingering_work()`, before `Shutdown complete` (~475) | teardown finished |

`exited` is then written from `on_shutdown_complete` — after asyncio teardown, immediately before the process leaves.

So a reader gets `stop_s = t(exiting) − t(stopping)`: **how long the daemon took to drain.** That is the number the stuck-handler incident lacked — the upgrade that never restarted told us nothing about where the time went or whether it was close to the budget.

This keeps §5's absence rule intact. `stopping` still ends with the process *gone*; `exiting` is a waypoint, not the terminal condition. A daemon that announces `stopping` and never reaches `exiting` is the hang, and it is now distinguishable from one that reached `exiting` and then failed to die — two different faults that previously looked identical.


## 14. `alive`: the heartbeat, and what staleness actually needs

Added after the first live deploy falsified §5's original premise. Recorded here rather than quietly patched, because the error is instructive: a rule that sounded obviously true — *"a live daemon has no reason to go quiet"* — was false, and nothing in the design would have caught it. Only running it did.

**The shape of the mistake.** Staleness was judged on the age of the current lifecycle claim. But lifecycle claims are *transitions*: `ready` fires once when transports come up and never again. So every daemon older than `stale_after` looked stale. Observed live: `ready claim stale for 427.7s` on a process that was answering `/ping` in 1.3 ms.

This is the same class as the restart false positives it replaced — **a threshold that fires on normal operation** — which is why the fix is structural rather than a larger number.

**The correction.** Separate the two questions the design had conflated:

| Question | Signal | Expected |
|---|---|---|
| What is the daemon doing? | lifecycle claim | unchanged for the phase's duration |
| Is it still there? | `alive` | keeps arriving |

The daemon appends `alive` every `DEFAULT_HEARTBEAT_SECONDS` (30 s) from `state.run_heartbeat`, started with the other background tasks and cancelled during teardown. Staleness is now judged on **heartbeat age alone**.

**Three consequences worth stating:**

1. **The reader must not treat `alive` as a state.** The first implementation did, and `judge` returned `CAPTURE` — unknown state — on every healthy daemon. Found by replaying the live file, not by the unit tests, which had not yet mixed the two claim kinds in one file. `read_claim` skips `alive`; `read_heartbeat_age` reads only it.
2. **Absent heartbeat is "cannot say", not "stale".** A daemon predating this change emits no `alive`; that must not read as a wedge.
3. **Ownership stays local.** The heartbeat lives in `state.py` rather than borrowing the task heartbeat's schedule, so the watchdog's signal does not depend on whether an agent heartbeat cycle is configured.

**Cost.** ~64 bytes per claim; at 30 s that is ~67 KB/day, rotating the 1 MB cap roughly fortnightly. The interval is a knob, not a constant — shorter trades rotation churn for faster staleness detection.
