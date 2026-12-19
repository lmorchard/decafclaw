# Ambient Connection Embers (#2153)

While the user reads in the browser, DecafClaw quietly watches for pages
that resonate with their personal knowledge: a person card that matches the
article, a quoted phrase that echoes a vault meme, a project that rhymes
with a Linkding bookmark. When something resonates, a quiet **ember pill**
appears in the sidecar tray header — no modal, no sound, no overlay on the
browsing tab. Clicking a pill opens a two-sentence resonance card with
one-turn actions.

Embers are the browser-driven sibling of [asides](asides.md): they reuse
the same out-of-band store (`workspace/asides.jsonl`), the same wire
events (`aside_created` / `aside_resolved`), and the same anti-annoyance
governors, but they are triggered by browsing instead of settled turns.

## How it works

### Ingest

The browser companion extension (#2151) sends a debounced tab navigation
fingerprint — `{url, title, description}` — to `POST /api/browser/tab`
(`web/browser_routes.py`). The route is authenticated like every other
resource; without an `extensions.ember_observer` config entry (or with
`enabled: false`) it is a no-op that reports `disabled`.

A fingerprint whose normalized URL matches the previous one is a
duplicate: no re-evaluation, no evaporation. A *changed* URL first
evaporates pending embers (they were never clicked), then evaluates the
new page.

### Evaluation

`embers.evaluate_fingerprint()` matches the fingerprint against three
personal sources, all fail-open:

- **People cards** — `*.md` files under a `people/` folder in the agent's
  vault pages directory (`agent/pages/people/`, case-insensitive). A
  person's name appearing as whole words in the tab metadata is a strong
  match (`👤 Person`).
- **Vault embeddings** — local semantic search
  (`embeddings.search_similar`). The whole fingerprint text can produce a
  rhyme (`⚡ Rhyme`); a quoted phrase in the title/description ("a meme
  shape") is searched separately (`💡 Meme`). Matches must clear
  `min_similarity` (default 0.72).
- **Linkding bookmarks** — the self-hosted bookmark service's search API
  (`GET /api/bookmarks/?q=`), configured with `linkding_url` /
  `linkding_token` options or the `LINKDING_URL` / `LINKDING_TOKEN`
  environment variables. Unconfigured or unreachable means the source is
  skipped, never an error.

The best candidate becomes an ember record: an aside record with
`kind="ember"` plus `ember_kind` (rhyme/person/meme), `entity`, `source`,
`tab_url`, and `tab_title`. It is appended to the asides store and
published on the bus as `aside_created` — the existing wire types, so no
new WebSocket message kinds were needed.

### The ember card

The tray (`web/static/components/aside-tray.js`) renders embers as quiet
pills with per-kind icons (⚡ 👤 💡). Clicking a pill opens the
resonance card:

- **Stash** — `POST /api/asides/{id}/stash` appends the connection to
  today's vault journal entry and closes the record
  (`status="stashed"`).
- **Discuss** — the [aside fork](asides.md) endpoint seeds a dedicated
  session with the connection as its kickoff turn, leaving the primary
  conversation untouched.
- **Dismiss** — the record evaporates (`status="dismissed"`).

Unclicked embers evaporate when navigation moves on: the next distinct
fingerprint resolves them as `status="evaporated"` and publishes
`aside_resolved`, so the pills disappear from every open tab without a
refetch.

### Governors

Quiet-by-default is structural, not polite:

- No `extensions.ember_observer` config entry → embers stay dark.
- The manual snooze file is shared with the aside tray's Snooze button, so
  one click silences both channels.
- Each ember passes its own `RateGate` (default: one per 15 minutes, six
  per rolling day; emission timestamps persist in
  `workspace/ember_emissions.json`).

## Configuration

Opt in per agent through `config.extensions`:

```json
{
  "extensions": {
    "ember_observer": {
      "enabled": true,
      "type": "ember_observer",
      "options": {
        "min_similarity": 0.72,
        "min_interval_seconds": 900,
        "max_per_day": 6,
        "linkding_url": "https://ld.example.org",
        "linkding_token": "prefer-env-LINKDING_TOKEN"
      }
    }
  }
}
```

`extensions/ember_observer.py` is a config-gate stub: embers are driven by
HTTP fingerprints, not turn lifecycle events, so the extension subscribes
to nothing — the config entry itself is the switch (and keeps the entry
from warning as an unknown extension type at startup).

## Files

- `src/decafclaw/embers.py` — matching, thresholds, Linkding client,
  record building, stash journaling, evaporation.
- `src/decafclaw/extensions/ember_observer.py` — config-gate stub.
- `src/decafclaw/web/browser_routes.py` — `POST /api/browser/tab` ingest.
- `src/decafclaw/web/aside_routes.py` — `POST /api/asides/{id}/stash`.
- `src/decafclaw/web/static/components/aside-tray.js` — pill + card UI.
- Tests: `tests/test_embers.py`, `tests/test_web_embers.py`,
  `src/decafclaw/web/static/components/aside-tray.test.js`.

## See also

- [Asides](asides.md) — the turn-settled channel embers reuse.
- [Web UI](../interfaces/web-ui.md) — where the tray lives.
- [Vault](../memory/vault.md) — people cards, embeddings, journal.