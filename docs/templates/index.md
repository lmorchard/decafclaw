# Starter artifact catalog (Television mini-apps)

The [templates/](../../templates/) folder holds a catalog of turn-key,
blank-slate mini-web apps for [Television](https://television.run), the
persistent artifact channel. The catalog exists to cut the "LLM tax":
instead of feeding an agent hundreds of lines of design-system spec and
hoping it synthesizes working HTML/CSS/JS from scratch, the agent copies a
ready-made folder, registers it with `tv create-artifact --path`, and drives
its content through the artifact's JSON store with `tv resource json`.

Why it matters:

- **Prompt and context bloat** — no design manual in the agent's context;
  the app arrives pre-built.
- **Fragility** — drag-and-drop, live store listeners, and read-only share
  handling are written once, correctly, instead of improvised per request.
- **Persona poisoning** — loading a workflow skill warps conversational
  behavior; a template folder carries no prompt.

## Using a starter

1. Read the starter's `README.md` — it is the agent contract: what the app
   is, when to offer it, the store schema, and the instantiation recipe.
2. Copy the folder into the Television home's `artifacts/` directory.
3. Register it: `tv create-artifact --channel <id> --title "..." --path <abs path> --no-focus`.
4. Weave data in with `tv resource json set/push`; every open board updates
   live. Never edit a store's `content.json` on disk.

The folders are ordinary files, not installed `tv templates`; nothing in
DecafClaw's runtime depends on them. The Television CLI is external — this
repo adds no `tv` commands.

## Current starters

- [story-loom](../../templates/artifacts/story-loom/README.md) — a swimlane
  card board: lanes as columns, cards with drag-and-drop reordering, a
  slide-out detail drawer, tag filtering, and per-card word counts. Boots to
  a welcome state against an empty store; lanes live under
  `config/lanes/<lane-id>` and cards under `cards/<card-id>`, so users and
  agents reshape the board through the store without editing HTML.