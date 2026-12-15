# issue-2535-miner-evidence

## Decision

Every candidate now carries the evidence the synthesis pass needs to draft a
profile and recommend a tier:

- top tools by call count, with calls, errors, and per-tool error rate;
- total calls, errors, and session-level error rate;
- session count and the share from scheduled turns (`schedule-` prefix).

Skill-pair candidates get the same evidence; the prior "pairs carry no
tool-error signal" tier rationale is gone.

## Changes

- `_ConvUsage`/`SessionSlice` track per-tool errors and a scheduled flag.
- `CooccurrencePair` keeps every session id so a pair can aggregate tools.
- `_pair_candidate` aggregates the pair's sessions and uses `_tier_hint`.
- Footprint and pair evidence share `_tool_evidence` (top 8 tools).
- Summary and JSON carry the evidence; drafts include the observed `tools`.
- Miner profile and docs use `tool_evidence`, `error_rate`, and
  `schedule_share`.
- Tests cover per-tool errors, pair evidence, schedule share, draft tools, and
  both output paths.

## Gates

- `make check`: pass.
- `make test`: 10015 passed, 10 skipped.
- Targeted: 71 passed.
