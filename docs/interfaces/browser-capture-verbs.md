# Browser Capture Verbs & Action Chips (#2155)

Expressive capture verbs for the DecafClaw browser sidecar: pre-composed
action chips in the side panel's empty/idle state turn a tap into one
agent turn that works with the user's accumulated memory — no manual
prompt typing. Bookmarking becomes an active dialogue with what the user
already knows.

Part of the browser sidecar epic (#2143). The daemon-side halves are the
verb registry (`src/decafclaw/capture_verbs.py`) and the chip-trigger
routes (`src/decafclaw/web/browser_verb_routes.py`).

## The verbs

| Chip | Question | What the agent does |
| --- | --- | --- |
| **Rhyme** | "Does this article rhyme with anything we've already seen?" | Cross-references the active tab against the vault and Linkding bookmarks; replies with a 3-bullet thematic comparison (or plainly says memory holds nothing close). |
| **Spark** | "Pin this to today's sparks journal." | Appends the selected text — with source attribution (title + URL) — to today's journal entry under `#sparks` via `vault_journal_append`, or links it to an active seedling page under `seeds/`. |
| **Who** | "Who wrote this, and what do we know?" | Profiles the author/organization against people cards in the vault and past interaction logs (`conversation_search`), and reports what memory holds — or that it is empty. |

## How it works

| Entry point | Trigger |
| --- | --- |
| `GET /api/browser/verbs` | The sidecar renders the chip catalog (name, label, question) in its empty/idle state. |
| `POST /api/browser/verbs/{verb}` | A chip tap posts `{conversation_id, url, title, byline, selection}`; the daemon composes the prompt and enqueues one USER-kind turn on the framed conversation. |

The tap sequence:

1. **Validate** — unknown verb is 404; a missing/foreign `conversation_id`
   is 400/404 (ownership checked through `ConversationIndex`, like the
   WebSocket chat path); an empty tab context is 400 — a chip tap with
   nothing to act on never becomes a vague turn.
2. **Compose** — `capture_verbs.compose_prompt()` renders the verb's
   instruction plus the tab context (URL, title, byline, selection) into
   one prompt, with per-field character bounds so a single tap cannot
   flood context. Instructions stay server-side; the catalog endpoint
   exposes only chip text.
3. **Dispatch** — the turn goes through
   `ConversationManager.enqueue_turn(kind=TurnKind.USER)` with metadata
   `{"capture_verb", "browser_sidecar": true, "source_url"}` for
   audit/debug, then touches the conversation so it surfaces in the
   sidebar. The response reports the manager's `queued` / `rate_limited`
   dispatch flags.

The agent acts on the composed prompt with its normal tools
(`vault_journal_append`, `vault_search`, `conversation_search`, …); the
verb layer never writes to the vault itself.

Auth follows the rest of the web UI: session cookies via `_authenticated`
— the side panel frames the localhost UI, so it already holds a session.
The routes extend the `/api/browser/*` namespace used by the companion
(#2153 fingerprint ingest, #2154 Linkding save).

## Configuration

No dedicated runtime configuration: the verbs are prompt-assembly only, and
the agent acts through tools governed by the usual vault settings (see the
[Configuration Reference](../setup/config.md)). The sidecar reaches the
daemon over the standard `config.http` origin and auth.

## See also

- [Asides](../behavior/asides.md) — the out-of-band margin channel (#2150).
- Epic #2143 siblings: the MV3 side-panel extension (#2151), the
  active-tab sensory bridge (#2152), ambient connection embers (#2153),
  and Linkding save (#2154).