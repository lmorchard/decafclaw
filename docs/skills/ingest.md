# Ingest Skill

User-invokable bundled skill (`src/decafclaw/skills/ingest/SKILL.md`) for one-shot ingestion of a URL, workspace file, or conversation attachment into the [vault](../memory/vault.md) — interactive counterpart to scheduled contrib skills like [`linkding-ingest`](../../contrib/skills/linkding-ingest/SKILL.md) and [`mastodon-ingest`](../../contrib/skills/mastodon-ingest/SKILL.md).

## How it works

The skill fetches the given URL(s), extracts the main content, and writes normalized pages into the vault (frontmatter for retrieval, links preserved). Ingestion treats fetched content as untrusted reference data: the sanitizing path neutralizes prompt-injection markers before anything reaches context.

## Triggers & Inputs

- Mattermost: `!ingest <source> [— focus]`
- Web UI / TUI: `/ingest <source> [— focus]`

| Source | Fetch tool |
|---|---|
| URL | `tabstack_extract_markdown` (fallback `web_fetch`) |
| Workspace file | `workspace_read` |
| Attachment | `get_attachment` (or multimodal inline PDF/text; see [File Attachments](../tools/file-attachments.md)) |

## Output

Writes under `agent/pages/` (capped at ~5 pages per run): one primary topical page (or update to an existing match) with YAML frontmatter (`tags: [ingested, ...]`, `summary`), `[[wiki-links]]`, and `## Sources`, plus brief cross-linked updates to related pages. Extra pages are deferred to [`garden`](../../src/decafclaw/skills/garden/SKILL.md) / [Dream Consolidation](../memory/dream-consolidation.md). One source per invocation (no raw pasted text).

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md) and the skill's [SKILL.md](../../src/decafclaw/skills/ingest/SKILL.md).

## See also

- [Skills Overview](overview.md)
- [Vault](../memory/vault.md)
- [Semantic Search](../memory/semantic-search.md)
