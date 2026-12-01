"""Focused regression tests for issue #2115.

Vault read used to (a) emit frontmatter twice (raw YAML + parsed JSON), (b)
report a ``body_lines`` count that disagreed with the slice header's
line-of-<total> line count, and (c) had no metadata-only / headings-only
inspection mode, forcing whole-body reads for scans.
"""

import pytest

from decafclaw.skills.vault.tools import (
    TOOL_DEFINITIONS,
    tool_vault_read,
)

PAGE = (
    "---\n"
    "summary: A digest page\n"
    "tags: [blog, digest, weekly]\n"
    "keywords: [alpha, beta, gamma]\n"
    "---\n"
    "# Digest\n"
    "\n"
    "> tl;dr: short\n"
    "\n"
    "## Section One\n"
    "\n"
    "First body paragraph.\n"
    "\n"
    "## Section Two\n"
    "\n"
    "Second body paragraph.\n"
)


@pytest.fixture
async def page(ctx, config):
    d = config.vault_agent_pages_dir
    d.mkdir(parents=True, exist_ok=True)
    path = d / "digest.md"
    path.write_text(PAGE)
    return path


def _tool_def(name):
    return next(d["function"] for d in TOOL_DEFINITIONS if d["function"]["name"] == name)


class TestFrontmatterDedup:
    @pytest.mark.asyncio
    async def test_full_read_does_not_repeat_frontmatter_in_data(self, ctx, page):
        result = await tool_vault_read(ctx, "agent/pages/digest")
        assert result.text == PAGE
        # Raw YAML is already in `text`; the JSON envelope must not repeat it.
        assert "frontmatter" not in result.data
        # A cheap presence flag is still available for scripts.
        assert result.data["has_frontmatter"] is True

    @pytest.mark.asyncio
    async def test_slice_read_does_not_repeat_frontmatter_in_data(self, ctx, page):
        result = await tool_vault_read(ctx, "agent/pages/digest", start_line=1, end_line=6)
        assert "frontmatter" not in result.data
        assert result.data["has_frontmatter"] is True

    @pytest.mark.asyncio
    async def test_metadata_only_returns_parsed_frontmatter(self, ctx, page):
        result = await tool_vault_read(ctx, "agent/pages/digest", metadata_only=True)
        # No body: metadata-only must be small and carry no body text.
        assert "First body paragraph." not in result.text
        assert result.data["frontmatter"]["tags"] == ["blog", "digest", "weekly"]
        assert result.data["frontmatter"]["summary"] == "A digest page"
        assert isinstance(result.data["version"], str) and result.data["version"]


class TestLineCountsAgree:
    @pytest.mark.asyncio
    async def test_body_lines_matches_slice_header_total(self, ctx, page):
        content = page.read_text()
        physical_total = len(content.splitlines())
        sliced = await tool_vault_read(ctx, "agent/pages/digest", start_line=1, end_line=3)
        assert sliced.text.startswith(f"Lines 1-3 of {physical_total}:\n")
        # Both counts describe the same file; they must agree.
        assert sliced.data["body_lines"] == physical_total
        assert sliced.data["total_lines"] == physical_total

    @pytest.mark.asyncio
    async def test_body_lines_reported_on_full_read_matches_file(self, ctx, page):
        content = page.read_text()
        full = await tool_vault_read(ctx, "agent/pages/digest")
        assert full.data["body_lines"] == len(content.splitlines())

    @pytest.mark.asyncio
    async def test_body_without_frontmatter_counts_identically(self, ctx, config):
        d = config.vault_agent_pages_dir
        d.mkdir(parents=True, exist_ok=True)
        (d / "plain.md").write_text("# Plain\n\nline one\nline two\n")
        result = await tool_vault_read(ctx, "agent/pages/plain", start_line=1, end_line=2)
        assert result.data["body_lines"] == 4
        assert "of 4:" in result.text


class TestMetadataOnlyMode:
    @pytest.mark.asyncio
    async def test_headings_only_lists_headings_with_line_numbers(self, ctx, page):
        result = await tool_vault_read(ctx, "agent/pages/digest", headings_only=True)
        assert "Digest" in result.text
        assert "Section One" in result.text
        assert "Section Two" in result.text
        assert "First body paragraph." not in result.text
        # Heading lines are positioned in the physical file so callers can
        # jump straight to a range read.
        assert "6| # Digest" in result.text
        assert result.data["headings"][0] == {"line": 6, "level": 1, "text": "Digest"}

    @pytest.mark.asyncio
    async def test_headings_only_skips_fenced_code_headings(self, ctx, config):
        d = config.vault_agent_pages_dir
        d.mkdir(parents=True, exist_ok=True)
        (d / "code.md").write_text("# Real\n\n```bash\n# not a heading\n```\n\n## Also real\n")
        result = await tool_vault_read(ctx, "agent/pages/code", headings_only=True)
        assert "not a heading" not in result.text
        assert [h["text"] for h in result.data["headings"]] == ["Real", "Also real"]

    @pytest.mark.asyncio
    async def test_metadata_only_and_headings_only_are_mutually_exclusive(self, ctx, page):
        result = await tool_vault_read(ctx, "agent/pages/digest", metadata_only=True, headings_only=True)
        assert result.text.startswith("[error:")


class TestToolSchema:
    def test_read_tool_exposes_new_params(self):
        desc = _tool_def("vault_read")["parameters"]["properties"]
        assert "metadata_only" in desc
        assert "headings_only" in desc
