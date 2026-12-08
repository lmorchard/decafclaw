# Pre-emptive Tool Search

At turn start, `PreemptHintsExtension` (`src/decafclaw/extensions/preempt_hints.py`) matches keywords in the raw user message (excluding prior replies and injected context) against deferred tools and non-activated skills, appending discovery hints in the `EPILOGUE` slot without changing native tool schemas or breaking the prompt prefix.

## Matching & hints

1. Tokenizes the lowercased user message at non-alphanumeric boundaries, dropping short tokens and stopwords.
2. Scores candidate tools/skills by shared tokens and keeps up to `max_matches` candidates.
3. Emits up to two `EPILOGUE` hints (internal `skill_hint` role, mapped to `user` for the LLM, hidden in UI):
   - `<preempt_tool_hint>` — suggests `tool_search` for matching tools still in the deferred pool.
   - `<preempt_skill_hint>` — suggests `activate_skill` for non-activated skills scoring at least `max(2, top_score - 1)`.

Hints never activate skills or grant capabilities. Runs across interactive, heartbeat, scheduled, and child-agent composer modes.

## Configuration & diagnostics

Under `agent.preemptive_search` (`enabled: true`, `max_matches: 10`; no env vars), or disable the extension via `extensions.preempt_hints.enabled: false` ([Extensions](../architecture/extensions.md)). Context sidecars record `preempt_matches` and `preempt_skill_matches` sources.

## Related

- [Context Composer — Prompt caching](../architecture/context-composer.md#prompt-caching-prefix-stability)
- [Tool Priority](tool-priority.md), [Tool Search](tool-search.md), [Skills Overview](../skills/overview.md)
