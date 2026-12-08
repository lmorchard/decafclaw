# Mise en Place snapshot

`decafclaw mise` builds a deterministic, zero-LLM picture of the agent's
current state: GitHub backlog, inboxes, vault cadence, host/fleet capacity, and
the clock. It exists so autonomous wake turns can decide whether there is work
to do without spending 3–8 exploratory tool calls first (#2161).

## CLI

```bash
decafclaw mise                 # terminal summary; also refreshes workspace/mise.json
decafclaw mise --json          # complete JSON document on stdout
decafclaw mise --json --output workspace/mise.json
decafclaw mise --timeout 2.0 --repo owner/repo
decafclaw mise --json --no-write   # inspect without touching the artifact
```

The collector never invokes an LLM. Each remote source is optional and
fail-open: an unreachable GitHub API, missing inbox credentials, or absent
fleet config becomes zeros plus an error/warning in that section, while the
rest of the snapshot still renders. The default total budget is 1.5 seconds;
individual probes are capped at whatever remains.

## Snapshot shape

The Python schema is `decafclaw.mise.MiseSnapshot`; `to_dict()` serializes all
fields through `dataclasses.asdict()`. The top-level document contains:

| Section | Contents |
|---------|----------|
| `backlog` | Untriaged issues, ready-queue issues (`triage:ready` and equivalents), unreviewed non-draft PRs, and blocked issues, each with a bounded item sample. GitHub scope resolves from `--repo`, `MISE_REPO`/`GH_REPO`, or the checkout's `origin` remote. |
| `inboxes` | Pending `improvement_inbox.jsonl` items, unread IMAP mail when `email-ingest` credentials are configured, and Linkding bookmarks / Mastodon posts added since their last successful ingest. |
| `vault_cadence` | Last-run age for `dream`, `garden`, `people-scout`, `meta-ingest`, and `newsletter`, plus the count of daily journal files written since the last dream pass. |
| `resources` | CPU count and load average, RAM headroom, active background shell jobs from the process-wide job registry, and scavenger fleet worker availability from the local fleet/lease caches. |
| `temporal` | Current time/zone/offset, whether quiet hours are active, and upcoming pending calendar wake events. |
| `overnight_faults` | Degraded or failed scheduled runs in the last 24 hours, with bounded error samples. |
| `latest_newsletter` | Pointer (`[[vault path]]` or archive path), date, title, and Tier-1 items from the newest newsletter. |
| `briefing_queues` | people-scout clarification/rhyme counts, `tmp/ghflow-overnight/latest.json` state, and pending blog drafts. |
| `homelab_vitals` | Optional Alertmanager firing alerts, Prometheus down/probe-failure targets, and stale Kopia snapshots. |

`warnings` collects every degraded source so the terminal view can show exactly
what was unavailable instead of silently reporting a calm queue.

## Scoped collection

`collect_mise(config, sections=["temporal", "resources"])` runs only the named
collectors, and `collect_section(config, "backlog")` returns one section's JSON
document. The CLI exposes the same slice:

```bash
decafclaw mise --json --section temporal --section resources
```

Scoped output keeps the metadata keys (`generated_at`, `duration_ms`,
`schema_version`, `warnings`) and omits every unrequested section, so a
Heartbeat turn can skip GitHub and newsletter work entirely.

## Configuration

`mise.timeout_sec`, `mise.repo`, and `mise.quiet_hours` are optional, as are
the `mise.alertmanager_url`, `mise.prometheus_url`, `mise.kopia_status_file`,
and `mise.kopia_stale_hours` probes; see the [config reference](config.md#mise).
Quiet hours accept an overnight window such as `22:00-07:00`.

The CLI refreshes `workspace/mise.json` by default (`--no-write` opts out) and
`--output` chooses another path. A scoped `--section` run does not overwrite the
full artifact unless `--output` names a file. Library callers use
`write_mise_json()` explicitly; `collect_mise()` never writes on its own.
