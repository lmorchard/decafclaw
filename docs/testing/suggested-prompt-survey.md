# Suggested-Prompt Survey

This archive-replay measurement harness (`decafclaw.survey`) evaluates whether a ghost-text next-prompt predictor can predict the user's next message accurately enough to be worth building.

## What it measures

A settled boundary is one archived turn transition: the transcript up to the assistant's last reply, plus the real user message that followed (excluding synthetic messages via `is_synthetic_user_message`). Each boundary is identified by `turn_id` (`{conv_id}#u{N}`) and `conv_id`.

Metrics:
- Normalized exact match (casefolded, punctuation-stripped)
- Token-set Jaccard `>= 0.6`
- Vault direction: page-set overlap between the suggestion's retrieval and the real turn's retrieval (calibrated against `reuse_previous_user`, `reuse_last_assistant`, `global_connected`, `retrieval_of_actual` oracle, and random floor)
- Stage 0 offered-option recapitulation: how often the assistant offered choices and the user picked one
- Abstention rate: the predictor outputs `NONE` when no next step is clear
- Operator spot check: 40-row `spot-check.md` review sheet

## Commands and outputs

```bash
export DATA_HOME=/home/lmorchard/.decafclaw

uv run python -m decafclaw.survey stage0 --backend embeddings --page-sample 300
uv run python -m decafclaw.survey devset --limit 200 --out evals/results/suggested-prompt/prod-devset.jsonl
uv run python -m decafclaw.survey score --devset evals/results/suggested-prompt/prod-devset.jsonl --dry-run
uv run python -m decafclaw.survey score --devset evals/results/suggested-prompt/prod-devset.jsonl --arms aux,active
```

Outputs live under `evals/results/` (git-ignored because dev sets contain private conversation text): `summary.json`, `scores.jsonl`, `spot-check.md`, and `model-cache.jsonl` (deduplicates `(model, turn_id)` calls; `--max-calls` defaults to 1200). `--backend auto` falls back to an in-memory FastEmbed index when embeddings are unavailable.

## Results (2026-11-22, production corpus)

Scanned 5,748 conversations (3,172 settled boundaries; 200-case stratified dev set):
- Stage 0: assistant offered a choice in 570 / 3,172 boundaries (18.0%), and the user picked one in 21 cases (0.7% of all boundaries).
- Baseline predictor (`vertex-gemini-3.8-flash`): 1/200 (0.5%) exact match, 2–3/200 (1.0–1.5%) token Jaccard `>= 0.6`, 35.5–40.0% abstention, and vault direction (0.041–0.056) below the `reuse_previous_user` floor (0.063).
- Stronger model (`claude-haiku-4.5`): 1/200 exact, 1/200 abstained, 171/200 unrelated, and 5 hallucinated specifics.
- Operator spot check (40 rows): 7 useful, 9 plausible-but-wrong, 5 off, 19 abstained.

Recommendation: **No-go** for a general ghost-text next-prompt feature.
