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
        "pre_screen": true,
        "tuck_after_turns": 2,
        "tuck_after_seconds": 86400
      }
    }
  }
}
```

### Auto-tuck of ignored asides (#2669)

Unclicked asides stay ephemeral. Each settled **interactive** turn in an
aside's `origin_conv_id` increments the record's persisted `ignored_turns`
counter; after `tuck_after_turns` of them (default 2, `0` or less disables)
— or after `tuck_after_seconds` of wall-clock age (default 86400 = 24 h,
also `0`-disabled) — the aside resolves to the terminal `tucked` status and
`aside_resolved` is published, so the margin tray clears it quietly. The
record stays in `asides.jsonl` (reachable via `GET /api/asides?status=all`);
nothing is lost, and a user click racing the tuck wins (the resolver is
idempotent). Tucking runs before the emission governors, so high-tempo tool
runs, rate-limited turns, and evaluator declines still count.

Retention is paused while a manual snooze is active — a snooze is an
explicit "not now", and deferred cards must survive to be acted on. The
counters persist on the record (a legacy record missing `ignored_turns`
reads as 0), so a restart cannot lose progress or tuck early. `GET
/api/asides` runs an age-only sweep as the fallback that works when no
further turns occur or the observer is disabled. Both retention defaults
live in `asides.py` (`DEFAULT_TUCK_AFTER_TURNS`,
`DEFAULT_TUCK_AFTER_SECONDS`) so the observer and the route agree.

### Strict governors

`asides.RateGate` enforces the anti-annoyance contract:

- At most one aside per `min_interval_seconds` (default 30 minutes).
- At most `max_per_day` asides in any rolling 24-hour window (default 3;
  `0` means unlimited).
- Suppressed during high-tempo tool runs: a settled transcript with more
  than `max_tool_messages` tool messages is ignored.
- Manual snooze: `POST /api/asides/snooze` writes
  `workspace/asides_snooze.json`, which the gate consults before every
  emission. The clock is injectable, so tests never sleep. Unsnooze is the
  same endpoint with `seconds: 0` (#2669): the quiet period ends early and
  the tray's Snooze button toggles between the two states.

### Micro-commit execution (#2667)

`aside_actions.py` is the bounded evaluator/executor behind **Answer**:

- **Evaluate** — exactly one `llm.call_llm` call (the agent's default model,
  `effective_default_model`) receives the aside's `topic`, `prompt`,
  `origin_conv_id`, and the user's `answer`, and returns a strict JSON
  decision: `vault_page`, `journal`, or `none`. No model configured, a
  provider error, or unparseable output all degrade to `none` — the answer
  is never lost.
- **Execute** — the decided write runs through the standard vault tools
  (`tool_vault_write` / `tool_vault_journal_append`) inside an isolated
  child Context (`skip_archive=True`), so the write is indexed for semantic
  search and the primary conversation's history and `archive.jsonl` are
  never touched. Because the child has no confirmation UI, a page name that
  would require interactive confirmation is relocated under the agent's own
  vault folder (`vault.agent_folder`), where the write gate allows it.
- **Fail safe** — any execution failure falls back to the plain journal
  append (`asides.record_aside_answer`); the aside still closes and the
  answer survives in both the aside record and the journal.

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
  `POST /api/asides/{id}/answer` with a one-line `answer`. The answer runs
  through the bounded 1-turn evaluator/executor in `aside_actions.py`
  (#2667): one LLM call classifies it as a vault-page action, a tagged
  journal entry, or a plain note. An instruction like *"Yes, file a stub
  tagged #metaphor"* creates or updates the vault page through the standard
  vault helpers (so the write is indexed and immediately searchable); a
  plain factual reply — or any execution failure — journals cleanly into
  today's vault journal entry. The aside closes either way, and the primary
  conversation's history and `archive.jsonl` are never touched.
- **Fork** — `POST /api/asides/{id}/fork` creates a dedicated session
  through the shared `ConversationIndex` and queues a *framed kickoff*
  (#2668) as its first user turn: the aside topic, the agent's observation
  attributed as an aside (never verbatim as if the user typed it), and a
  bounded excerpt of the recent user/assistant exchange from
  `origin_conv_id` — read-only; the origin conversation and its
  `origin_conv_id` are untouched. Turn metadata records the origin under
  `aside_origin_conv_id` — deliberately not `source_conv_id`, which the
  agent's session-wake attribution reads off turn metadata and would stamp
  onto the forked session's replies as a delivered peer message.
  The response carries `target_conv_id`, and the UI toast offers a
  one-click conversation link (`Open it`) into the new thread, so focus
  only moves when the user clicks.

REST endpoints: `GET /api/asides` (list newest-first plus snooze state, with
an age-only auto-tuck sweep as the no-further-turns fallback; optional
`status` filter — `all` returns every record — and optional `limit` in
[1, 200], #2670) and the three actions above, all under `/api/asides` in
`web/aside_routes.py`. The tray header's Snooze button toggles: while snoozed
it reads **Unsnooze** and a click posts `seconds: 0` to end the quiet period
early — reachable even with zero pending cards; pushed `aside_snoozed` events
carry `snooze_until`, so every tab and reload converges on the same state,
and an open tab clears the label when the deadline passes (#2669).

### History view (#2670)

The margin tray is intentionally ephemeral: it shows only *pending* asides
and drops them once resolved. The `<aside-history>` panel
(`web/static/components/aside-history.js`) is the browsable counterpart: a
button beside the notification bell in the sidebar (desktop footer and the
mobile deck header) opens a portal panel on demand, seeded from
`GET /api/asides?status=all` with a status filter (All / Pending / Tucked /
Dismissed / Answered / Forked / Stashed / Evaporated).

- **Entry contents** — topic, prompt, relative `created_at` (absolute on
  hover), current `status` badge, the recorded `answer` or a
  `forked → <fork_conv_id>` link, and a clickable `origin_conv_id` link that
  jumps back to the source conversation through app.js's shared
  conversation-link interceptor.
- **Retroactive actions** — `pending`, `tucked`, and `dismissed` asides keep
  **Answer** and **Fork** buttons in the history view; the answer/fork
  endpoints accept those three statuses (`_RESOLVABLE_STATUSES` in
  `web/aside_routes.py`, via `resolve_aside(from_statuses=...)`), while
  terminal states (`answered`, `forked`, `stashed`, `evaporated`) keep the
  #2150 re-answer / re-fork 409 guard. Forking offers the same one-click
  "Open it" toast as the tray.
- **Live sync** — while open, `aside-created` prepends and `aside-resolved`
  updates the entry's status in place (history keeps resolved entries —
  that is the point of the view); `ws-connected` re-seeds after a reconnect.
  The tray's empty-by-default behavior is untouched.

## Files

- `src/decafclaw/asides.py` — store, snooze state, `RateGate`, journal side effect.
- `src/decafclaw/aside_actions.py` — bounded 1-turn micro-commit evaluator/executor for answers (#2667).
- `src/decafclaw/extensions/aside_observer.py` — the `ON_TURN_SETTLE` observer.
- `src/decafclaw/web/aside_routes.py` — REST resource.
- `src/decafclaw/web/static/components/aside-tray.js` — margin tray UI.
- `src/decafclaw/web/static/components/aside-history.js` — history panel UI (#2670).
- Tests: `tests/test_asides.py`, `tests/test_web_asides.py`,
  `src/decafclaw/web/static/components/aside-tray.test.js`,
  `src/decafclaw/web/static/components/aside-history.test.js`.

## Configuration

Enabled per agent under `config.extensions.aside_observer` (options: `model`, `min_interval_seconds`, `max_per_day`, `max_tool_messages`, `pre_screen`, `tuck_after_turns`, `tuck_after_seconds`); see [Configuration — skills, extensions, env](../setup/config.md#skills-extensions-env).

## See also

- [Extensions](../architecture/extensions.md)
- [Web UI](../interfaces/web-ui.md)
- [Vault](../memory/vault.md)
- [Ambient Connection Embers](browser-embers.md) — the browser-driven sibling channel.
- Tests: [`tests/test_asides.py`](../../tests/test_asides.py), [`tests/test_web_asides.py`](../../tests/test_web_asides.py)
