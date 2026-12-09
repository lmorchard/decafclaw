# Pre-emptive Tool Search

`PreemptHintsExtension` (`src/decafclaw/extensions/preempt_hints.py`) matches keywords in the raw user message against deferred tools and non-activated skills at turn start.

It appends `<preempt_tool_hint>` discovery hints in the `EPILOGUE` slot without changing native tool schemas or breaking the cached prompt prefix.
