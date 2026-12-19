# Story Loom — turn-key Television starter artifact

A swimlane card board for [Television](https://television.run): lanes run
across the screen, cards drag between them, and a slide-out drawer edits one
card at a time. Tags filter the board, and every card carries a live word
count. It is a blank-slate mini-app: it renders exactly what lives in its
JSON store and nothing else. Your agent weaves the board with
`tv resource json` commands; the page updates live, with no HTML edits and no
design-system prompt bloat.

## 1. What is this?

An interactive board of cards organized into labeled lanes — the shape of a
story outline, a feature plan, an episode tracker, or any collection of
discrete items that benefit from spatial grouping.

Interaction model:

- **Lanes** are columns (Drafts / Revised / Final, acts, characters,
  statuses). Users or agents add, rename (double-click a lane name), and
  delete lanes; order comes from the store.
- **Cards** live inside lanes. Click a card (or focus it and press Enter) to
  open the slide-out drawer: edit title, body, and tags; move the card to a
  different lane; delete it (two-step confirm). Drag a card onto another lane
  to move it, or onto another card to reorder.
- **Tags** appear as chips on cards; the filter bar above the board toggles
  them to spotlight matching cards.
- **Word counts** are computed per card from its body and shown on the card
  and in the drawer — useful for fiction and script work.
- Everything persists in the artifact's own JSON store, shared live with
  every viewer and with the agent's shell. Read-only share links render a
  view-only board.

## 2. When to offer it?

Offer Story Loom when any of these is true:

- The user has roughly 5 or more discrete cards, beats, ideas, scenes, or
  tasks that need **non-linear spatial sorting** — grouping, reordering, and
  moving between states — rather than a linear list.
- The user is outlining a story, script, or article and wants visible
  structure (acts, arcs, sections) they can rearrange by hand.
- The user asks for a kanban board, whiteboard, mood board, or "something I
  can drag things around in".
- Multiple parallel tracks (characters, factions, workstreams) need their own
  swimlanes.

Do **not** offer it for: a simple checklist or to-do list (use the
`tv-tasks` pattern), tabular record-keeping with many columns (a
record-table pattern), strictly chronological sequences (a timeline pattern),
or fewer than about four items — a markdown artifact or inline reply is
lighter.

## 3. Store schema

The board reads and writes **its own JSON store** — every HTML artifact has
one, and the page finds it automatically. Two locations matter:

| Store path | Value | Notes |
| --- | --- | --- |
| `config/lanes/<lane-id>` | `{"name": "...", "color"?: "...", "order"?: n}` | One entry per lane. `name` is required. `color` is one of `accent`, `blue`, `green`, `orange`, `red`, `purple`, `cyan`, `pink` (unknown values fall back to accent). Lanes render left to right by `order`, ties broken by key. |
| `cards/<card-id>` | `{"lane": "...", "title": "...", "body"?: "...", "tags"?: ["..."], "order"?: n}` | One entry per card. `lane` references a lane id; `""` or missing puts the card in an **Unassigned** column. `title` is required. `order` sorts cards within a lane, ties broken by key. |

There is no sample data: an empty store renders a welcome state. Adding a
lane or card through the store updates every open board immediately — no
HTML edits, no reload.

Working with the store from the shell (the artifact id is what
`tv create-artifact` printed; `tv list-artifacts` lists them):

```bash
# Define lanes (any JSON value works; these two set up a two-lane board)
tv resource json set --artifact <artifact-id> config/lanes/draft '{"name":"Drafts","color":"blue","order":1}'
tv resource json set --artifact <artifact-id> config/lanes/final '{"name":"Final","color":"green","order":2}'

# Add a card (push prints the new key as {"key":"<key>"})
tv resource json push --artifact <artifact-id> cards '{"lane":"draft","title":"Cold open","body":"Rain on the skylight. Mara counts to three.","tags":["act-one"],"order":1}'

# Edit a card by key
tv resource json set --artifact <artifact-id> cards/<key>/body "New body text."
tv resource json set --artifact <artifact-id> cards/<key>/tags '["act-one","revised"]'
tv resource json remove --artifact <artifact-id> cards/<key>

# Inspect or follow the board's data
tv resource json get --artifact <artifact-id>
tv resource json watch --artifact <artifact-id>
```

Notes for agents:

- Prefer `push` for new lanes and cards so concurrent additions never
  collide; use `set` on a specific path for targeted edits.
- `order` is a plain number; integers in lane/card order are clearest.
  Omit it and cards tie at `0`, ordered by key.
- `tags` must be a JSON array of strings; the filter bar is built from them.
- Never edit a store's `content.json` on disk directly; only `tv resource
  json` commands are safe against concurrent page writes.
- Keep artifact ids and tokens out of the store's data — share viewers
  receive store data along with the page source.

## 4. Instantiation recipe

Copy-pasteable. If `tv config show` prints a `home` other than
`~/.television`, use that path instead.

```bash
# 1. Copy the starter into your Television home's artifacts folder
cp -R /path/to/decafclaw/templates/artifacts/story-loom "$HOME/.television/artifacts/story-loom"

# 2. Register it as a path artifact (find a channel id with `tv list-channels`;
#    use --focus-artifact instead of --no-focus to bring it up immediately)
tv create-artifact \
  --channel <channel-id> \
  --title "Story Loom" \
  --path "$HOME/.television/artifacts/story-loom" \
  --no-focus
```

The command prints the artifact id — keep it for the `tv resource json`
commands above. Each artifact created this way gets **its own store**, so two
Story Looms are two independent boards. Editing the copied files changes
that one board's look; editing this template folder changes only boards
created afterwards.

### Authoring notes

- The page loads Television's canonical resources:
  `/canonical/v2/styles.css` and `/canonical/v2/components.js`. The
  stylesheet link carries `?authoredForAppVersion=1.6.2`, advisory context
  recording the app version this was authored against; the server ignores
  it when serving. Update the parameter when re-authoring against a newer
  app surface.
- All colors and metrics in `loom.css` come from canonical tokens with
  literal fallbacks, so the board follows the person's theme. Do not invent
  token names; when a value has no token, use an intentional literal.
- The artifact runs under Television's CSP sandbox: no `localStorage`,
  cookies, or IndexedDB (they throw `SecurityError`). All state belongs in
  the JSON store.
- Sibling assets are referenced relatively (`./loom.css`, `./loom.js`) so
  they resolve through the artifact proxy and never leak the artifact id.

## Verification checklist

After instantiation, confirm:

1. The board opens with a clean welcome state against the empty store — no
   errors, no sample data.
2. `tv resource json set ... config/lanes/...` and `... push ... cards`
   make lanes and cards appear on the open page without editing HTML.
3. Dragging a card between lanes persists (`tv resource json get --artifact
   <artifact-id> cards`).
4. A `read` share link (`tv share-artifact --id <artifact-id>`) renders the
   board view-only.