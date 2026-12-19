# Starter artifact catalog

Turn-key, blank-slate mini-apps for [Television](https://television.run),
kept as plain folders in this repo. Instead of asking an agent LLM to
synthesize HTML, CSS, and JS from scratch for every surface (the "LLM tax"
of prompt bloat, fragile drag-and-drop math, and persona poisoning from
design-system manuals), an agent copies a ready-made folder, registers it
with `tv create-artifact --path`, and weaves its content through the
artifact's JSON store with `tv resource json`.

Each starter folder is self-contained:

- `index.html`, stylesheet, and script — the mini-app itself, built on
  Television's canonical v2 resources and JSON store SDK.
- `README.md` — the agent contract: what the app is, when to offer it, the
  store schema, and the copy-pasteable instantiation recipe.

These folders are ordinary files, not installed `tv templates`: to use one,
copy it into your Television home and register it, exactly as the folder's
README describes.

## Catalog

| Starter | What it is | Contract |
| --- | --- | --- |
| [story-loom](artifacts/story-loom/) | Swimlane card board with drag-and-drop, slide-out detail drawer, tag filtering, and word counts | [README](artifacts/story-loom/README.md) |

Further archetypes (`record-grid`, `timeline-braid`) will land here as
validated starters.