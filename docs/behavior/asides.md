# Asides — the "Reverse BTW" observer and margin tray (#2150)

Asides are the inverse of `/btw`: instead of the user launching a side
conversation, the **agent** taps the user on the shoulder with a brief
observation after a turn settles — a coined concept worth a vault page, a
rhyme with a past project, or a small ambiguity worth clarifying later.
Asides are strictly out-of-band: they never enter the active conversation's
message history or JSONL archive.

## How it works

### Observer hook

`extensions/aside_observer.py` (`AsideObserverExtension`) mirrors
`ImprovementScoutExtension`: it subscribes to `TurnLifecycle.ON_TURN_SETTLE`
and runs unawaited as a background task, so turn delivery is never delayed.
A settled turn is screened by cheap regex heuristics (a quoted/coined
concept, a metaphor, or a brief ambiguity); only a matching turn reaches the
evaluator model, which returns `{"skip": true}` for the vast majority of
turns or a structured `{"topic", "prompt"}` aside. Every failure path is
logged and swallowed — the observer fails open.

With `"pre_screen": false` (#2666) the regex screen is skipped entirely and
every settled turn that survives the governors reaches the evaluator — the
right mode for a fast/cheap evaluator model, where the lexical screen's
false positives cost little and its misses would silently drop coined
concepts. The `max_tool_messages` and `RateGate` governors still apply.

Either way the evaluator receives bounded vault context (#2666): a
`<vault_retrieval>` block holding the top retrieval hits for the turn's
salient text (`memory_context.search_vault_content`, retracted pages
excluded), so the model can tell whether a concept already has a vault page
and ground apparent rhymes in real notes. The lookup respects
`vault_retrieval.enabled` and fails open: errors are logged and the
evaluation proceeds without vault context.

Enable it per agent through `config.extensions`:

```json
{
  "extensions": {
    "aside_observer": {
      "enabled": true,
      "type": "aside_observer",
      "options": {
        "model": "optional-evaluator-model",
        "min_interval_seconds": 1800,
        "max_per_day": 3,
        "max_tool_messages": 8,
        "pre_screen": true
      }
    }
  }
}
```

### Strict governors

`asides.RateGate` enforces the anti-annoyance contract:

- At most one aside per `min_interval_seconds` (default 30 minutes).
- At most `max_per_day` asides in any rolling 24-hour window (default 3;
  `0` means unlimited).
- Suppressed during high-tempo tool runs: a settled transcript with more
  than `max_tool_messages` tool messages is ignored.
- Manual snooze: `POST /api/asides/snooze` writes
  `workspace/asides_snooze.json`, which the gate consults before every
  emission. The clock is injectable, so tests never sleep.

### Storage

Asides live in `workspace/asides.jsonl` — one JSON object per line, appended
with a single locked `os.write`, updated through atomic rewrite (the
`improvement_inbox` pattern). Records carry the structured contract
`id`, `topic`, `prompt`, `origin_conv_id`, `created_at`, plus resolution
fields (`status`, `resolved_at`, `answer`, `fork_conv_id`). Malformed lines
are logged and skipped on read.

### Delivery and UI

Each aside is published on the event bus as `aside_created` and forwarded to
every open WebSocket (`aside_created` / `aside_resolved` / `aside_snoozed`
wire types). The web UI's `<aside-tray>` component
(`web/static/components/aside-tray.js`) renders pending asides as a floating
margin-tray stack beside the chat, with the three resolution actions:

- **Dismiss** — `POST /api/asides/{id}/dismiss`; the card evaporates.
- **Answer** (micro-commit, the 1-turn rule) —
  `POST /api/asides/{id}/answer` with a one-line `answer`; the answer is
  journaled into today's vault journal entry and the aside closes.
- **Fork** — `POST /api/asides/{id}/fork` creates a dedicated session
  through the shared `ConversationIndex` and queues the aside topic/prompt as
  its kickoff user turn (with `source_conv_id` recorded in turn metadata),
  leaving the primary conversation untouched. The response carries
  `target_conv_id` so the UI can point at the new thread.

REST endpoints: `GET /api/asides` (list newest-first plus snooze state) and
the three actions above, all under `/api/asides` in `web/aside_routes.py`.

## Files

- `src/decafclaw/asides.py` — store, snooze state, `RateGate`, journal side effect.
- `src/decafclaw/extensions/aside_observer.py` — the `ON_TURN_SETTLE` observer.
- `src/decafclaw/web/aside_routes.py` — REST resource.
- `src/decafclaw/web/static/components/aside-tray.js` — margin tray UI.
- Tests: `tests/test_asides.py`, `tests/test_web_asides.py`,
  `src/decafclaw/web/static/components/aside-tray.test.js`.

## Configuration

Enabled per agent under `config.extensions.aside_observer` (options: `model`, `min_interval_seconds`, `max_per_day`, `max_tool_messages`, `pre_screen`); see [Configuration — skills, extensions, env](../setup/config.md#skills-extensions-env).

## See also

- [Extensions](../architecture/extensions.md)
- [Web UI](../interfaces/web-ui.md)
- [Vault](../memory/vault.md)
- [Ambient Connection Embers](browser-embers.md) — the browser-driven sibling channel.
- Tests: [`tests/test_asides.py`](../../tests/test_asides.py), [`tests/test_web_asides.py`](../../tests/test_web_asides.py)
