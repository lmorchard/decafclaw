# Pre-emptive Tool Search

`PreemptHintsExtension` (`src/decafclaw/extensions/preempt_hints.py`) matches keywords in the raw user message against deferred tools and non-activated skills at turn start.

It appends `<preempt_tool_hint>` discovery hints in the `EPILOGUE` slot without changing native tool schemas or breaking the cached prompt prefix.

## How it works

At turn start the extension matches keywords in the raw user message against deferred tools and non-activated skills, then appends `<preempt_tool_hint>` discovery hints in the `EPILOGUE` slot — without changing native tool schemas or breaking the cached prompt prefix.

## Configuration

No bespoke config; extension options live under `config.extensions` — see [Configuration — skills, extensions, env](../setup/config.md#skills-extensions-env).

## See also

- [Tool Search](tool-search.md)
- [Tool Priority](tool-priority.md)
- [Extensions](../architecture/extensions.md)
- Tests: [`tests/test_preempt_hints_extension.py`](../../tests/test_preempt_hints_extension.py), [`tests/test_preempt_search.py`](../../tests/test_preempt_search.py)
