# Procedural Toil Audit (Three Strikes)

`decafclaw toil audit` is a batched, on-demand scanner over conversation archives (`sessions/` and legacy `conversations/`) that detects repeated procedural toil across distinct conversations (`--min-strikes`, default 3) — complementing the per-turn [`improvement_scout`](../architecture/extensions.md#improvement_scout-srcdecafclawextensionsimprovement_scoutpy) observer.

## Detection & Toil Signatures

1. Extracts ordered `tool_calls` from assistant messages within `--days` (default 7; `0` = all).
2. Normalizes paths, temp files, SHAs, URLs, issue refs, numbers, and search queries (omitting volatile payloads like `content`/`purpose`/`old_text`).
3. Mines contiguous 2–5 call sequences, counts distinct conversations, and prunes subsumed sub-sequences.

| Kind | Detection | Remedy template |
|---|---|---|
| `defensive_shell` | Shell calls with `2>&1`, `> /tmp/…`, `\| tail/head/grep/rg`, `\|\| echo/true`, `> /dev/null`, `echo $?` | Add an atomic tool or bounded CLI wrapper |
| `read_after_write` | Write tool immediately followed by read on the same workspace path or vault page | Return verification metadata from the write |
| `discovery_ceremony` | 2+ directory traversals or dependency checks in sequence | Complete setup/discovery in the existing primitive |

## CLI & Skill Tool

```sh
decafclaw toil audit                      # last 7 days, 3 strikes, text report
decafclaw toil audit --days 30 --json
decafclaw toil audit --min-strikes 5 --export   # append toil_strike_3 records to workspace/improvement_inbox.jsonl
```

The `improvement-inbox` contrib skill also exposes `toil_audit(days=7, min_strikes=3, export=false)`.
