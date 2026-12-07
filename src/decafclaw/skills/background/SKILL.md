---
name: background
description: Start, monitor, and stop long-running background processes (servers, watchers, builds). Returns immediately with a job ID you can poll for output.
auto-approve: true
always-loaded: true
---

# Background processes

Use this skill when you need to run something without blocking the conversation — a dev server, a file watcher, a long build, or any command running longer than a few seconds.

## Name the condition before you wait

The failure mode here is not a missing tool, it is **waiting without having decided what you are waiting for.** Before any pause, name the condition:

- **"until it exits"** → `shell_background_status(job_id, wait=seconds)`, which returns the moment it finishes
- **"until I see line X"** → `shell_background_status(job_id, wait_until="X", wait=ceiling)`, which returns the moment a newly appended line matches X — name the milestone instead of polling `wait` in a loop
- **"until the file changes"** → `watch_file`
- **"for a while, then look"** → this is the reflex. If you cannot name the condition, check `status` once instead of blocking.

If you cannot say what you are waiting for in one sentence, you are not waiting, you are stalling.

## Route by expected duration

| Duration | Shape | Why |
|---|---|---|
| **< 10s** | `start` then `status` immediately | It is probably already done. A sleep is pure latency. |
| **10s – a few min** | `start`, then `status(wait=n)` | One call blocks until exit or the ceiling; no guess-a-sleep chain. |
| **crosses a turn boundary** | `schedule_turn(delay_seconds=..., reason=...)` | `wait` cannot outlive the turn. Do not pretend it can. |
| **unbounded** | `start(max_lifetime_sec=0)` + `schedule_turn` | Exempt from expiry, then wake to check. |

Two habits to avoid: issuing `wait` as a "give it a moment" gesture, and re-waiting after a job has already completed.

## Make output observable

- Do **not** pipe a long job through `tail`, `head`, or `grep -m1`. The pipe buffers until EOF, so a killed, expired, or timed-out run loses every buffered line. Pipe only when you also accept losing the output.
- Emit one line per unit of work (`61/86 host classified`) so progress is visible in the captured buffer at any moment.
- Prefer a progress file the job appends to over a pipe you cannot see into.
- For jobs worth watching live, `start` with `pin_sticky=true` and a `progress_parser` preset (`step`, `percent`, `pytest`, `auto`).

## Following worker log files (`follow_files`)

A common orchestrator shape: `run_queue.py`, a test driver, or a build wrapper delegates the real work to inner workers that write their own detailed logs (`tmp/run/session-*.log`, `worker-3.log`), while the orchestrator's own stdout is just a status line per phase. The interesting material — the model's reasoning, the slow step's output, why a worker is stuck — lives in files the job merely names. Do not `tail` those paths by hand; pass them to `start` and let status follow them:

```
shell_background_start(
    command="python run_queue.py",
    follow_files=["tmp/run/session-*.log"],   # workspace-relative, glob allowed
)
```

- **Start-time, not status-time.** The orchestrator knows its log paths at launch and usually cannot derive them at each poll (run-specific names like `session-<uuid>.log`). So the paths are validated and resolved at start, then followed for the life of the job. Every path must resolve inside the workspace (same rule as `cwd`); escapes are rejected before the process starts.
- **Late files are fine.** A worker log usually does not exist yet at launch. A glob that matches nothing is re-resolved on each status read, so a file created after start is still followed. At most 5 files are followed.
- **Per-file cursors.** `status(cursor="auto")` returns each followed file's new lines with its own server-owned cursor, so repeat polls never overlap — the same contract stdout has. A default read peeks the recent tail and consumes nothing; pick one mode per job. A file that grew past the 500-line per-read cap reports a gap; a file that shrank is reported `(rotated)` and re-read from the beginning.
- **Read-only.** Files are only read — never written or deleted, and no handle is held open between reads, so a completed job leaves nothing dangling.

This is the main value for a silent orchestrator: a job that prints one line and then runs for 20 minutes still yields a readable progress trail through its workers' logs. Followed-file content is raw; it does not feed `progress_parser`.

## A block is not an absence

When a long job fetches from the network, a rate-limit or block can masquerade as a legitimate empty result. Before reporting "not found," "no data," or "zero results," confirm the request actually succeeded. Recording a `429` as "nothing there" produces a measurement that looks clean and is wrong.

Corollary: **investigation costs the same politeness budget as production.** Repeatedly probing the same host while debugging will earn a block, and the block then contaminates the diagnosis.

## Workflow

1. `shell_background_start(command, purpose=..., cwd=?, max_lifetime_sec=?, follow_files=?)` returns a `job_id` immediately. Runs under shell approval, same rules as `shell`. Pass `follow_files` when the job's workers write their own logs (see above).
2. `shell_background_status(job_id, ...)` reports status and output:
   - `wait=N` blocks up to N seconds and returns as soon as the job exits.
   - `wait_until="regex"` with `wait=N` blocks until a line appended after the call starts matches (or N seconds elapse, whichever first) and returns the matching line — the milestone wait, not a poll loop. Only new lines are scanned, so pre-existing milestone text never matches; the job keeps running and the completion wake still fires.
   - While running, the default is the last 20 lines (`tail_lines=N` overrides). A finished job returns all buffered output.
   - `cursor="auto"` returns only lines since this conversation's previous cursor read. The server owns the position, so it survives compaction and new turns. The completion read returns everything unread; later reads say the cursor is caught up. A gap (lines older than the 500-line buffer) is reported explicitly.
   - `from_start=true` re-reads the whole buffer and leaves the cursor untouched.
3. `shell_background_stop(job_id)` terminates the process (SIGTERM, then SIGKILL after 2s).
4. `shell_background_list()` shows all jobs in this conversation.

## Limits

- Jobs expire after `background.default_max_lifetime_sec` (default 1 hour). Override with `max_lifetime_sec`; `0` disables expiry for a run whose duration you cannot bound.
- `cwd` selects the starting directory inside the workspace. An invalid path fails before the process starts instead of silently running at the workspace root.
- On expiry or stop, partial stdout/stderr captured so far remains available through `status` and the completion record. If nothing was captured, status says so explicitly.
- stdout/stderr buffers hold the last 500 lines each — older lines are dropped, so a job that prints a lot and fails early may have lost the useful part by the time you look. A cursor read that would skip dropped lines reports the gap instead of returning a quietly incomplete delta.
- Per-conversation job manager — jobs don't leak across conversations.

## Recovering a long job across turns

Use `status(cursor="auto")` for each check. The cursor belongs to the conversation's job, not to your message history, so it survives compaction and a new turn. Do not carry a line number or offset yourself. If the completion read reports a cursor gap, the dropped lines are gone from the buffer; rely on the completion record or `from_start=true` for what remains.
