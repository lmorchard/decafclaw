# Skills

- [Skills System Overview](overview.md): Agent Skills standard, trust tiers (`bundled`, `admin`, `extra`, `workspace`), `SKILL.md`, `tools.py`, `SkillConfig`, `SkillState`, validation, and bundled and community skills.
- [User-Invokable Commands](commands.md): `!command` and `/command` triggers, argument substitution, `context: fork`, and `allowed-tools`.
- [Project Skill](project.md): `brainstorming` -> `spec_review` -> `planning` -> `plan_review` -> `executing` -> `done` workflow.
- [Marimo Pairing](marimo.md): native tools for driving live marimo notebooks and embedding them in canvas tabs.
- [Postmortem Skill](postmortem.md): `!postmortem` and `/postmortem` blameless conversation root-cause analysis archived to the vault.
- [Meditate Skill](meditate.md): `!meditate` and `/meditate` supervised skill audit — friction records cross-referenced against SKILL.md definitions, proposed as reviewable diffs.
- [Ingest Skill](ingest.md): `!ingest` and `/ingest` one-shot URL, file, and attachment synthesis into vault pages.
- [Kindle Skill](kindle.md): contrib skill for syncing Kindle highlights into per-book vault pages.
- [Computer Use](computer-use.md): contrib skill for collaborative desktop control — opens the shared webtop in a Canvas `web_frame` tab so the user watches and can take over, with an observe-act-verify loop and handoff protocol.
- [Toolsmith](toolsmith.md): reusable CLI helper catalog (`workspace/tools/CATALOG.md`) and `toolsmith_scan`.
- [Web Research](web-research.md): `web_search` with pluggable backends (SearXNG, Brave, Exa), RRF merging, per-domain diversity caps, and the `web_research` iterative cited deep-research pipeline.

See also [Contrib Skills README](../../contrib/skills/README.md) for all opt-in skills under `contrib/skills/`.
