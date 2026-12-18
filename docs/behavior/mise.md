# Mise en Place

Deterministic state collection for autonomous turns. `decafclaw.mise` compiles
the current state of the house into one status board — no LLM calls, no raw
payloads — so a scheduled turn can see whether there is work to do before
spending model requests on exploratory tool calls.

## How it works

`decafclaw.mise` compiles deterministic state probes into `mise.json`: each section is a pure collector (calendar, backlog, files, …) with a status (`ripe`/`idle`/`fault`), and the compiled state feeds scheduled prompts and the Web UI inspector without the agent having to run anything.

## Web UI inspector

The sidebar footer carries a Mise en Place button next to the Notifications
bell (`<mise-inspector>` in `web/static/components/mise-inspector.js`). Its
badge shows the snapshot's `attention_count`; clicking it opens a
body-portaled status board — per-section status chips (`ok` / `ripe` /
`idle` / `waiting` / `fault`), one-line summaries, attention counts, and
clickable pointers: `[[vault/page]]` and `vault://…` pointers open the
in-session wiki viewer, workspace paths (`workspace://…` or relative) open
the file viewer, `conv://…` pointers jump to the conversation transcript
(#2448), and URL pointers open in a new tab (#2402). Labels stay compact —
a wiki page shows its last segment (`2026-12-12`), a scheduled run shows
`schedule-kindle (05:00)` — with the full target kept in `title`/`href`.
Handing off closes the panel. A Refresh button
triggers a live collection; the header shows the last-collected age.

Each section also carries compact **detail rows** (#2449): one short
human-readable line per actionable item, derived in the browser from the
section's known `data` fields — newsletter Tier-1 items and post-newsletter
faults, faulted schedule names with their first error reason, due schedule
names, background jobs (command + status), upcoming wake titles and times,
and scavenger host leases. Rows are bounded at four per section with a
"+N more" note, and never carry transcripts or payloads. `ripe`/`fault`
sections show their rows open; `ok`/`waiting`/`idle` sections keep them
collapsed behind a "Show details" toggle. A row that names a conversation
renders as a link: clicking it dispatches `navigate-conversation` (the
sidebar selects that conversation, as the notification bell does) and
closes the panel; modified clicks fall through to the `?conv=` deep link.
Known sections render readable titles (e.g. `vault_cadence` → *Vault
Cadence*, raw name kept as a tooltip) and status chips explain their states
on hover (*RIPE — work is ready or overdue*, *FAULT — something failed and
needs attention*, …). Unknown skill-contributed sections keep their raw
name and render no detail rows; `data` remains the programmatic channel, so
the `MiseSection` schema and trigger consumers are unchanged.

Each section header — and each individual fault row — carries an **Ask
agent** dispatch button (#2515), turning the panel from a status report into
a dispatch surface. A click hands the agent the raw material, not a bare
question: a section-level click builds the whole section payload (status,
attention count, summary, every detail row with its `conv://` pointer —
including rows hidden behind "+N more"), a row-level click sends just that
fault's row + pointer. The payload dispatches a `talk-to-moka` event;
`app.js` routes it through `ConversationStore.sendToHome()`, which resolves
the user's Home/Lobby conversation (`GET /api/conversations/home`, cached
per page load; failures are not cached), switches the client to it, and
sends the payload as a user message — switch-and-send, matching the voice
flow. The panel closes after the handoff.

The board reads `GET /api/mise` (`web/mise_routes.py`):

- default: serves the persisted `<workspace>/mise.json` when it exists,
  parses, and is fresh — its `generated_at` (falling back to the file mtime)
  is within `mise.cache_ttl_sec` of now — so opening the panel or loading
  the badge stays cheap;
- a persisted snapshot older than `cache_ttl_sec` expires the cache: the
  endpoint collects live and persists the fresh snapshot (#2399);
- `?refresh=1`: always collects live and persists the fresh snapshot,
  regardless of TTL;
- with no usable persisted snapshot it collects live once and persists.

## CLI

```bash
decafclaw mise                 # readable terminal board, writes workspace/mise.json
decafclaw mise --json          # machine-readable snapshot on stdout
decafclaw mise --section resources --section schedules
decafclaw mise --json --no-write
decafclaw mise review          # morning triage pass (#2652), writes the digest
decafclaw mise review --no-act          # dry run: classify ACT items, execute nothing
decafclaw mise review --unsuppress schedules:kindle   # clear one ledger entry
```

`mise.json` lives at `<workspace>/mise.json` by default; `--output PATH`
overrides it. The snapshot schema is stable:

```json
{
  "schema_version": 1,
  "generated_at": "2026-01-01T00:00:00+00:00",
  "attention_count": 0,
  "sections": [
    {
      "name": "resources",
      "status": "ok",
      "attention_count": 0,
      "summary": "mem 24% · load 0.3/4 · disk 5% · 0 running bg jobs",
      "pointers": [],
      "data": {},
      "error": null,
      "duration_ms": 12,
      "collected_at": "2026-01-01T00:00:00+00:00"
    }
  ]
}
```

## Morning review (#2652)

`decafclaw mise review` is the deterministic triage pass that runs as the
newsletter schedule's `pre_script` (a thin wrapper at
`data/decafclaw/mise_review.py`; see [schedules](schedules.md)). It takes a
fresh snapshot, bins every attention item, acts only where unattended-safe,
and writes a digest the newsletter reads instead of re-deriving faults from
raw probes. Pure Python: no LLM calls, no confirmation gate routed around —
container/service restarts and flag clears are STAGE, executed only after an
operator nod through the [dispatch-button surface](#web-ui-inspector).

### Bins

- **ACT** — exactly the allowlist: safe reads, workspace writes, issue
  filing (`ACT_ISSUE_MARKER`-carrying GitHub issues via `gh`, deduped by
  `acted.json`), and notification emission. A test proves no ACT path
  reaches `shell()`. An ACT action that fails is re-binned **STAGE** with
  its failure attached, never dropped. Item kinds in scope: faulted probes
  and fresh error background jobs. `--no-act` classifies without executing.
- **STAGE** — anything state-changing. The digest carries the exact check
  to run; the operator executes it after a nod.
- **ESCALATE** — needs human judgement.
- **SUPPRESS** — stale noise, recorded in the ledger (below) so it is not
  re-reported. A genuinely clean run emits empty bins and the newsletter
  omits its Tier-1 section.

### Digest schema

`workspace/mise-review/latest.json` plus one dated copy per run
(`YYYY-MM-DD.json`):

```json
{
  "generated_at": "2026-12-18T07:00:00+00:00",
  "snapshot_generated_at": "2026-12-18T06:59:58+00:00",
  "ledger_version": 1,
  "bins": {
    "act": [], "stage": [], "escalate": [],
    "suppress": [
      {"section": "newsletter", "item_key": "youtube-oauth-…", "summary": "…",
       "evidence": {"kind": "tier1", "text": "…"}, "reason": "revalidation: …"}
    ]
  }
}
```

Each entry is `{section, item_key, summary, evidence, reason}`. The
newsletter's `newsletter_mise_digest` tool reads it with a 2-hour freshness
bound (`DIGEST_FRESHNESS_SEC`): Tier 1 renders `stage` + `escalate` from the
digest only. A missing, stale, or corrupt digest makes the tool report
`mise review unavailable (<reason>); Tier 1 shown untriaged` — the edition
then uses the probe-driven Tier-1 path (`newsletter_mise_probe` /
`_extract_tier1_items`, which stay). It never falls back to a count, and a
failed review raises one `action_needed`-priority notification (deduped per
failure episode by `review-state.json`, not one per day).

### Ledger: key and expiry

`workspace/mise-review/ledger.json`, keyed by `(section, item_key)`; each
entry `{evidence_hash, reason, suppressed_at, suppressed_until,
suppressed_by}`. The default window is 30 days after `suppressed_at`. A
suppression lifts when the recomputed `evidence_hash` for that item changes
or when the window expires, whichever comes first — the item is then
re-validated, not silently skipped. An unreadable ledger starts empty with
a logged warning. Every decision appends one line to
`workspace/mise-review/audit.jsonl`. Operators clear an entry with
`decafclaw mise review --unsuppress <section>:<item_key>`; the file is never
hand-edited.

### Re-validation evidence

An item is re-validated only against the review run's fresh snapshot plus
the item's own evidence fields — never by executing the failing task. A
newsletter Tier-1 bullet whose condition no other section still reports
(two shared distinctive tokens, edition echoes excluded) becomes SUPPRESS
with the reason and snapshot timestamp: the newsletter-lag case (the
2026-12-17 YouTube item). If a live check would need a side effect, the
item is binned STAGE with the exact check to run.

## Section contract

Every probe returns a `MiseSection` with a stable `name`, a `status` of
`ok` / `ripe` / `idle` / `waiting` / `fault`, a non-negative
`attention_count`, a one-line `summary`, optional `pointers` (vault
wiki-links, `conv://<conv_id>` conversation links, workspace paths, or
issue/PR URLs — never transcript contents or email bodies), and a compact
`data` dict. `error`, `duration_ms`, and `collected_at` are filled by
the collector.

## Core probes

| Section | What it reports |
| --- | --- |
| `resources` | RAM, load vs. CPU count, root disk, running background jobs (#2450: the summary counts only jobs still running; finished jobs are reported separately in `data.finished_jobs`, and an `error` job only counts toward attention within `FAILED_JOB_ATTENTION_WINDOW_SEC` of finishing) |
| `temporal` | local time, timezone, quiet-hours setting, upcoming calendar wakes |
| `vault_cadence` | last dream/garden timestamps, unprocessed journal depth, pages modified since the last dream |
| `schedules` | enabled cron inventory, due tasks, degraded/failed runs in the last 24h (#2451: only genuine run failures fault the section — terminal assistant errors, high-priority alerts, unattended denials, and tool errors with no successful recovery; recovered intermediate tool errors are reported as `data.recovered_retries` telemetry instead. #2623: policy/confirmation denials a run routes around are healthy, not faults — they surface as `data.policy_denials` telemetry) |
| `events` | recent unhandled events from the rolling event buffer (#2166) — see [Rolling event buffer](#rolling-event-buffer) |
| `backlog` | unified work items from the registered work-item adapters (#2168); idle and command-free when none are configured |

Core owns only these. External integrations (`people-scout`, `email-ingest`,
`homelab-triage`, etc.) are not imported or named in core. The `backlog`
section is the exception that stays in core because its contract is
deliberately source-agnostic: adapters are executable commands registered
in `config.work_items.adapters`, never code core imports. See
[Work Item Adapters](work-items.md).

## Rolling event buffer

External telemetry (CI builds, Grafana alerts, Kopia backup outcomes, pushes
to main) arrives through an append-only rolling buffer at
`workspace/events.ndjson` (#2166) instead of triggering reactive LLM turns.
`decafclaw.event_buffer` owns the store; the `events` probe rolls its most
recent entries into the board so scheduled passes weigh them calmly alongside
regular backlog work.

```bash
decafclaw event emit ci.failed --payload '{"run": 123, "branch": "main"}'
decafclaw event emit alert.resolved
decafclaw event recent              # newest events, text
decafclaw event recent --json       # machine-readable array
```

- **Emitting costs one file append and zero LLM calls.** Daemon hooks use the
  Python API: `emit_event(config, event_type, *, payload=None, source="")`
  from `decafclaw.event_buffer`. `--payload` must be a JSON object.
- **Retention is a trailing window.** The buffer keeps at most 200 events
  (`BUFFER_LIMIT`); appends past the limit rewrite the file atomically, so
  disk growth is bounded. The probe surfaces the newest 20
  (`RECENT_EVENTS_LIMIT`) in the section's `data.recent_events`.
- **Standard event types** are conventions, not an allowlist: `ci.failed`,
  `ci.passed`, `backup.failed`, `backup.completed`, `alert.firing`,
  `alert.resolved`, `stage.completed`, `stage.failed`, `merge.conflict`.
  The five failure-type events (`ci.failed`, `backup.failed`, `alert.firing`,
  `stage.failed`, `merge.conflict`) count toward `attention_count` and flip
  the section to `ripe`; informational-only events keep it `ok`; an empty
  buffer is `idle`.
- **Malformed lines are tolerated** on read (logged and skipped, never
  deleted), matching the improvement-inbox and asides stores. Appends are a
  single locked `os.write` on an `O_APPEND` descriptor; the in-process lock
  serializes local appends and rewrites, with the same documented
  cross-process limitation as `improvement_inbox.py`.

## Skill-contributed probes

A trusted skill's `tools.py` may export either a `MISE_PROBES` mapping or a
`get_mise_probes(config)` factory:

```python
from decafclaw.mise import MiseSection


async def unread_depth(ctx):
    return MiseSection(
        name="email",
        status="ripe",
        attention_count=3,
        summary="3 unread messages",
        pointers=["https://mail.example/inbox"],
    )


MISE_PROBES = {"email": unread_depth}
```

Discovery routes through `skills.tools_grant_capability`: only bundled,
admin, and extra placements contribute. A workspace-tier skill's `tools.py`
is never imported before activation, so an agent-authored skill cannot inject
a probe. A skill module is only imported when its source advertises one of the
two exports.

Probes read their settings from `config` directly rather than from `init()`
state, so they behave identically before and after activation. The bundled
`newsletter` skill is the first contributor (#2322): its probe folds the
latest edition's Tier-1 items and post-newsletter scheduled faults into the
board — see [newsletter](newsletter.md).

The `scavenger` contrib skill contributes a second kind of section: a
**capacity** probe (`scavenger_capacity_probe`) that reports lease state
from local files only — hosts in `fleet.json`, active leases from the
`leases.json` cache, and the hosts none of them occupy. It never SSHes, so
collection stays inside the probe timeout. The schedule timer's
`requires-capacity: scavenger` gate consumes it (#2164): heavy compile/test
tasks defer while every fleet host is leased instead of contending for
capacity that does not exist. See
[schedules](schedules.md#capacity-aware-dispatch).

## Execution

`MiseRegistry.collect(ctx, sections=...)`:

- discovers skill probes, then runs the selected sections **concurrently**
  with a bounded pool (`mise.max_concurrency`);
- installs one per-collection parsed-record cache
  (`scheduled_activity.collection_cache`) around the concurrent gather, so
  probes that need scheduled activity — `schedules`, `newsletter`, and any
  future contributor — parse each `sessions/*/archive.jsonl` at most once
  per pass instead of once per probe (#2401);
- applies an independent per-probe timeout (`mise.probe_timeout_sec`, or a
  per-probe override on `register`);
- isolates failures — a raising or timed-out probe becomes
  `status="fault"` with `error` attached while every other section still
  reports;
- keeps registration order in the output for deterministic diffs.

`register_mise_probe(name, probe)` registers on the process-wide default
registry; `MiseRegistry(include_core=False)` gives tests an isolated registry.

## Wake injection

`decafclaw.mise_context` hooks the snapshot into prompt assembly for
unattended wakes (#2162) and for attended Home turns (#2341). When
`mise.enabled` is true:

- Scheduled tasks and ordinary background wakes collect the
  lightweight core sections (`resources`, `vault_cadence`, `schedules`,
  `events`).
- Calendar wakes, including Morning Briefing, collect every registered
  section — core plus trusted skill probes.
- Attended turns on the user's Home conversation (`web-<user>-home`, the
  `is_home_conv_id` convention) collect the lightweight sections from a
  process-wide cache with a 60-second TTL (`HOME_MISE_TTL_SEC`), so a
  rapid series of voice/PTT check-ins ("anything need me?") answers in one
  turn without each paying a full collection. Concurrent Home turns after
  expiry share one collection (an `asyncio.Lock` serializes it).
- Interactive turns elsewhere and child-agent turns do not collect.

The snapshot renders as a compact `<mise_en_place>` block inside the turn's
`<working_memory>` envelope: each section contributes its status, attention
count, one-line summary, and pointers, never the raw `data` payload. Working
memory is transient, so the block is never archived or replayed — no stale
Home snapshot can fossilize into history. A clean
Heartbeat snapshot also adds a prompt-level fast exit: reply `HEARTBEAT_OK`
without opening exploratory tool loops. Calendar wakes and scheduled tasks
still produce their own output; Home turns answer the user directly (the
block is informational, not a sentinel).

Collection fails open. A collector error logs and the wake turn continues
without the block. Disabling `mise.enabled` skips both collection and
injection.

## Trigger matching

The schedule timer consumes the same board as a deterministic gate (#2163):
a schedule's `trigger:` frontmatter declares predicates plus a `cooldown`,
and the timer collects a snapshot (at most once per 60s tick, only when a
predicate-bearing task can use it) and runs a task only when every
predicate holds and the cooldown has elapsed. Unmet preconditions skip the
task without an LLM turn; a `fault` section or a missing snapshot never
satisfies a predicate. `schedules.find_ripe_tasks(config, tasks, snapshot)`
is the reusable matcher; `decafclaw/schedule_triggers.py` holds the pure
parsing/evaluation layer. See [Schedules → Declarative triggers](schedules.md#declarative-triggers).

## Configuration

```json
{
  "mise": {
    "enabled": true,
    "probe_timeout_sec": 5,
    "max_concurrency": 8,
    "cache_ttl_sec": 60
  }
}
```

`cache_ttl_sec` bounds how old the persisted `workspace/mise.json` may be
before `GET /api/mise` re-collects live (#2399). Values `<= 0` disable the
cache: every read collects live.

## See also

- [Work Item Adapters](work-items.md)
- [Background Wake](background-wake.md)
- [Web UI](../interfaces/web-ui.md)
- Tests: [`tests/test_mise.py`](../../tests/test_mise.py), [`tests/test_mise_review.py`](../../tests/test_mise_review.py), [`tests/test_mise_routes.py`](../../tests/test_mise_routes.py)
