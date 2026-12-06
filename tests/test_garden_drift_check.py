"""Tests for garden's source drift-check pass (#377).

The tool samples agent pages that declare ``sources:`` frontmatter, resolves
each ref to a local document, and stamps ``last_validated``. It never judges
content — that comparison stays with the garden agent, guided by SKILL.md.
"""

import re

import pytest

from decafclaw.frontmatter import parse_frontmatter
from decafclaw.skills.garden.tools import tool_vault_drift_check


@pytest.fixture
def pages(config):
    d = config.vault_agent_pages_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def journal(config):
    d = config.vault_agent_journal_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


def _stamp(page_path, value):
    """Set ``last_validated`` on a page's frontmatter, preserving the body."""
    from decafclaw.frontmatter import merge_frontmatter, serialize_frontmatter

    text = page_path.read_text(encoding="utf-8")
    metadata, body = parse_frontmatter(text)
    merged = merge_frontmatter(metadata, {"last_validated": value}, overwrite=True)
    page_path.write_text(serialize_frontmatter(merged, body), encoding="utf-8")


def _entry_for(result, page):
    matches = [entry for entry in result.data["sampled"] if entry["page"] == page]
    assert len(matches) == 1, f"expected exactly one sampled entry for {page}"
    return matches[0]


class TestSampling:
    @pytest.mark.asyncio
    async def test_skips_pages_without_sources(self, ctx, pages):
        (pages / "NoSources.md").write_text("Body.\n", encoding="utf-8")
        result = await tool_vault_drift_check(ctx)
        assert result.data["counts"]["pages_with_sources"] == 0
        assert result.data["sampled"] == []

    @pytest.mark.asyncio
    async def test_samples_stale_first(self, ctx, pages, journal):
        (journal / "2026").mkdir(parents=True, exist_ok=True)
        (journal / "2026" / "2026-04-12.md").write_text("## 2026-04-12 09:00\n\nTried X.\n", encoding="utf-8")
        (pages / "Fresh.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        _stamp(pages / "Fresh.md", "2026-06-01T00:00:00Z")
        (pages / "Older.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        _stamp(pages / "Older.md", "2026-01-01T00:00:00Z")
        (pages / "Never.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx, sample_size=1)

        assert result.data["counts"] == {"pages_with_sources": 3, "sampled": 1, "unresolved_refs": 0}
        assert result.data["sampled"][0]["page"] == "agent/pages/Never.md"

    @pytest.mark.asyncio
    async def test_sample_size_bounds_the_run(self, ctx, pages):
        for name in ("A", "B", "C"):
            (pages / f"{name}.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        result = await tool_vault_drift_check(ctx, sample_size=2)
        assert result.data["counts"]["sampled"] == 2
        assert len(result.data["sampled"]) == 2

    @pytest.mark.asyncio
    async def test_ignores_excluded_folders(self, ctx, config, pages):
        excluded = config.vault_agent_dir / "notifications"
        excluded.mkdir(parents=True, exist_ok=True)
        (excluded / "Noisy.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        result = await tool_vault_drift_check(ctx)
        assert result.data["counts"]["pages_with_sources"] == 0


class TestRefResolution:
    @pytest.mark.asyncio
    async def test_journal_ref_resolves_to_existing_entry(self, ctx, pages, journal):
        (journal / "2026").mkdir(parents=True, exist_ok=True)
        (journal / "2026" / "2026-04-12.md").write_text("## 2026-04-12 09:00\n\nTried X.\n", encoding="utf-8")
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"] == [
            {
                "ref": "journal:2026-04-12",
                "kind": "journal",
                "status": "resolved",
                "path": "agent/journal/2026/2026-04-12.md",
            }
        ]
        assert entry["ref_counts"] == {"resolved": 1, "missing": 0, "remote": 0, "unresolved": 0}

    @pytest.mark.asyncio
    async def test_missing_journal_ref_is_reported(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"][0]["status"] == "missing"
        assert result.data["unresolved_refs"] == [
            {
                "page": "agent/pages/P.md",
                "ref": "journal:2026-04-12",
                "kind": "journal",
                "status": "missing",
                "path": None,
            }
        ]

    @pytest.mark.asyncio
    async def test_vault_ref_resolves_via_page_lookup(self, ctx, pages):
        (pages / "Other.md").write_text("Other page.\n", encoding="utf-8")
        (pages / "P.md").write_text(
            "---\nsources:\n  - vault:[[Other]]\n  - vault:[[Gone Page]]\n---\nBody.\n",
            encoding="utf-8",
        )

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        by_ref = {source["ref"]: source for source in entry["sources"]}
        assert by_ref["vault:[[Other]]"]["status"] == "resolved"
        assert by_ref["vault:[[Other]]"]["path"] == "agent/pages/Other.md"
        assert by_ref["vault:[[Gone Page]]"]["status"] == "missing"
        assert len(result.data["unresolved_refs"]) == 1

    @pytest.mark.asyncio
    async def test_url_ref_is_remote_not_verifiable(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [https://example.com/article]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"][0] == {
            "ref": "https://example.com/article",
            "kind": "url",
            "status": "remote",
            "path": None,
        }
        assert result.data["unresolved_refs"] == []

    @pytest.mark.asyncio
    async def test_conv_ref_resolves_to_archive(self, ctx, config, pages):
        conv_dir = config.workspace_path / "conversations" / "conv123"
        conv_dir.mkdir(parents=True)
        (conv_dir / "archive.jsonl").write_text('{"role": "user"}\n', encoding="utf-8")
        (pages / "P.md").write_text("---\nsources: [conv:conv123]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"][0]["status"] == "resolved"
        assert entry["sources"][0]["path"] == "conversations/conv123/archive.jsonl"

    @pytest.mark.asyncio
    async def test_mapping_ref_resolves_through_url_field(self, ctx, pages, journal):
        (journal / "2026").mkdir(parents=True, exist_ok=True)
        (journal / "2026" / "2026-04-12.md").write_text("entry\n", encoding="utf-8")
        (pages / "P.md").write_text(
            "---\nsources:\n  - {url: 'journal:2026-04-12', date: '2026-04-12', added_by: 'x'}\n---\nBody.\n",
            encoding="utf-8",
        )

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"][0]["status"] == "resolved"
        assert entry["sources"][0]["ref"] == "journal:2026-04-12"

    @pytest.mark.asyncio
    async def test_bare_string_ref_without_scheme_is_unresolved(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [some-note]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx)

        entry = _entry_for(result, "agent/pages/P.md")
        assert entry["sources"][0]["kind"] == "unknown"
        assert entry["sources"][0]["status"] == "unresolved"


class TestLastValidated:
    @pytest.mark.asyncio
    async def test_stamps_last_validated_on_sampled_page(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        await tool_vault_drift_check(ctx)

        metadata, body = parse_frontmatter((pages / "P.md").read_text(encoding="utf-8"))
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", str(metadata.get("last_validated")))
        assert body.strip() == "Body."

    @pytest.mark.asyncio
    async def test_stamp_moves_page_to_the_back_of_the_queue(self, ctx, pages):
        """After stamping, the next run with sample_size=1 must pick a
        different page — the sampled one is no longer stale-first."""
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        (pages / "Q.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        await tool_vault_drift_check(ctx, sample_size=1)
        result = await tool_vault_drift_check(ctx, sample_size=1)

        assert result.data["sampled"][0]["page"] == "agent/pages/Q.md"

    @pytest.mark.asyncio
    async def test_dry_run_does_not_stamp(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")

        result = await tool_vault_drift_check(ctx, dry_run=True)

        metadata, _ = parse_frontmatter((pages / "P.md").read_text(encoding="utf-8"))
        assert "last_validated" not in metadata
        assert result.data["dry_run"] is True
        assert "dry run" in result.text

    @pytest.mark.asyncio
    async def test_unsampled_pages_keep_their_stamp(self, ctx, pages):
        (pages / "P.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        (pages / "Q.md").write_text("---\nsources: [journal:2026-04-12]\n---\nBody.\n", encoding="utf-8")
        _stamp(pages / "Q.md", "2026-06-01T00:00:00Z")

        await tool_vault_drift_check(ctx, sample_size=1)

        metadata, _ = parse_frontmatter((pages / "Q.md").read_text(encoding="utf-8"))
        assert metadata["last_validated"] == "2026-06-01T00:00:00Z"
