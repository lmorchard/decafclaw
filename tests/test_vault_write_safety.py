"""Vault write safety: anchored edits, link validation, size limits, frontmatter (#2079).

The vault write tools used to report success on edits that damaged content:

1. ``vault_replace_lines`` took 1-based line numbers that shift under the
   caller, so a stale boundary clipped a neighbouring line silently.
2. An oversized payload failed without a clear size limit and echoed page
   content into the conversation.
3. ``[[wiki-links]]`` were written unvalidated, so a guessed path landed and
   was only repaired on a later pass.
4. ``vault_write`` could not create a page with frontmatter in one call.

These tests pin the anchored (``before``/``after``) form of
``vault_replace_lines``, the resolved-span echo, pre-write link validation,
the explicit payload cap, and the ``frontmatter`` argument.
"""

from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.skills.vault.tools import (
    MAX_VAULT_WRITE_CHARS,
    TOOL_DEFINITIONS,
    tool_vault_append,
    tool_vault_replace_lines,
    tool_vault_write,
)

PAGE_TEXT = "# Note\n\n## Background\n\nOriginal background.\n\n## TODO\n\n- item\n"


@pytest.fixture
def vault_dir(config):
    d = config.vault_root
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def agent_pages(config):
    d = config.vault_agent_pages_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def note(agent_pages):
    path = agent_pages / "note.md"
    path.write_text(PAGE_TEXT)
    return path


def _defn(name: str) -> dict:
    return next(td["function"] for td in TOOL_DEFINITIONS if td["function"]["name"] == name)


async def _replace(ctx, *args, **kwargs):
    with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
        return await tool_vault_replace_lines(ctx, *args, **kwargs)


async def _write(ctx, *args, **kwargs):
    with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
        return await tool_vault_write(ctx, *args, **kwargs)


class TestAnchoredReplace:
    @pytest.mark.asyncio
    async def test_before_after_inserts_without_touching_neighbours(self, ctx, note):
        # Anchor the span between the Background heading and the TODO heading.
        # The blank separator after "Original background." is part of the
        # replaced span by construction, so it cannot be clipped.
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="## Background",
            after="## TODO",
            content="\nRewritten background.\n\n",
        )
        assert note.read_text() == "# Note\n\n## Background\n\nRewritten background.\n\n## TODO\n\n- item\n"
        assert "Replaced span" in result.text

    @pytest.mark.asyncio
    async def test_anchor_echo_shows_replaced_span_with_context(self, ctx, note):
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="## Background",
            after="## TODO",
            content="\nNew.\n\n",
        )
        assert "Replaced span" in result.text
        assert "Original background." in result.text
        # Context above the before anchor is echoed too.
        assert "# Note" in result.text
        assert result.data["replaced_lines"] == 3

    @pytest.mark.asyncio
    async def test_trailing_newline_after_after_anchor_is_preserved(self, ctx, note):
        # The append that clipped the blank separator: replace only the last
        # item line, anchored, and keep the trailing newline intact.
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="- item",
            after=None,
            content="- second",
        )
        assert note.read_text() == PAGE_TEXT + "- second\n"
        assert not result.text.startswith("[error:")

    @pytest.mark.asyncio
    async def test_before_and_after_only_do_not_overlap(self, ctx, note):
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="- item",
            after="## Background",
            content="x",
        )
        assert result.text.startswith("[error:")
        assert "after anchor '## Background' not found" in result.text
        assert note.read_text() == PAGE_TEXT

    @pytest.mark.asyncio
    async def test_anchor_append_keeps_last_line_and_separator(self, ctx, note):
        # The reported failure (#2079): an append anchored one line off clipped
        # the last line and the blank separator. The anchor form makes the
        # boundary structural, and the echo shows the context it kept.
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="- item",
            content="- second\n",
        )
        assert note.read_text() == PAGE_TEXT + "- second\n"
        assert "7| ## TODO" in result.text
        assert "9| - item" in result.text
        assert "inserted between lines 9 and 10" in result.text

    @pytest.mark.asyncio
    async def test_line_numbers_rejected_with_anchored_form(self, ctx, note):
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="## TODO",
            end_line=9,
            content="x",
        )
        assert result.text.startswith("[error:")
        assert "anchor" in result.text
        assert note.read_text() == PAGE_TEXT

    @pytest.mark.asyncio
    async def test_no_anchor_and_no_line_numbers_errors(self, ctx, note):
        result = await _replace(ctx, "agent/pages/note", content="x")
        assert result.text.startswith("[error:")
        assert "before" in result.text
        assert note.read_text() == PAGE_TEXT

    @pytest.mark.asyncio
    async def test_empty_content_with_anchors_deletes_span(self, ctx, note):
        # Anchors are boundaries, not members: the span runs between the
        # "## Background" line above and the "## TODO" line below, so the
        # headings survive and only the body between them is deleted.
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="## Background",
            after="## TODO",
        )
        assert "Deleted span" in result.text
        assert note.read_text() == "# Note\n\n## Background\n## TODO\n\n- item\n"

    @pytest.mark.asyncio
    async def test_anchor_before_heading_deletes_the_heading(self, ctx, note):
        result = await _replace(
            ctx,
            "agent/pages/note",
            before="# Note",
            after="## TODO",
        )
        assert "Deleted span" in result.text
        assert note.read_text() == "# Note\n## TODO\n\n- item\n"

    @pytest.mark.asyncio
    async def test_missing_before_anchor_reports_not_found(self, ctx, note):
        result = await _replace(ctx, "agent/pages/note", before="## Nope", content="x")
        assert result.text.startswith("[error:")
        assert "before" in result.text
        assert note.read_text() == PAGE_TEXT

    @pytest.mark.asyncio
    async def test_definition_advertises_anchors(self):
        function = _defn("vault_replace_lines")
        params = function["parameters"]["properties"]
        assert {"before", "after"} <= set(params)
        assert "start_line" not in function["parameters"]["required"]
        assert "end_line" not in function["parameters"]["required"]
        assert "anchor" in function["description"].lower() or "before" in function["description"].lower()


class TestReplaceLinesPayloadCap:
    @pytest.mark.asyncio
    async def test_oversized_replacement_rejected_with_limit(self, ctx, note):
        huge = "x" * (MAX_VAULT_WRITE_CHARS + 1)
        result = await _replace(ctx, "agent/pages/note", start_line=3, end_line=3, content=huge)
        assert result.text.startswith("[error:")
        assert f"{MAX_VAULT_WRITE_CHARS:,}" in result.text
        assert note.read_text() == PAGE_TEXT


class TestWriteLinkValidation:
    @pytest.mark.asyncio
    async def test_near_miss_link_rewritten_to_real_page(self, ctx, agent_pages):
        # The reported failure (#2079): a guessed path landed and was only
        # repaired later. A close match now resolves in the write itself, and
        # the result names the rewrite so it is visible.
        (agent_pages / "Kitchen Blinds Controller - Hardware Notes.md").write_text("# Hardware\n")
        result = await _write(
            ctx,
            "agent/pages/Linker",
            "See [[agent/pages/projects/kitchen-blinds-hardware]].",
        )
        assert "saved" in result.text.lower()
        assert "Resolved links:" in result.text
        assert "Kitchen Blinds Controller - Hardware Notes" in result.text
        assert (agent_pages / "Linker.md").read_text() == "See [[Kitchen Blinds Controller - Hardware Notes]]."

    @pytest.mark.asyncio
    async def test_unresolvable_link_fails_without_writing(self, ctx, agent_pages):
        result = await _write(ctx, "agent/pages/Linker", "See [[Ghost]] and [[Another Place]].")
        assert result.text.startswith("[error:")
        assert "unresolved links" in result.text
        assert "[[Ghost]]" in result.text and "[[Another Place]]" in result.text
        assert result.data["unresolved_links"] == ["Ghost", "Another Place"]
        assert not (agent_pages / "Linker.md").exists()

    @pytest.mark.asyncio
    async def test_resolvable_links_write_normally(self, ctx, agent_pages):
        (agent_pages / "Alpha.md").write_text("# Alpha\n")
        (agent_pages / "people").mkdir()
        (agent_pages / "people" / "Alice.md").write_text("# Alice\n")
        result = await _write(ctx, "agent/pages/Linker", "See [[Alpha]] and [[Alice|the agent]].")
        assert "saved" in result.text.lower()
        assert (agent_pages / "Linker.md").exists()

    @pytest.mark.asyncio
    async def test_break_links_opts_out(self, ctx, agent_pages):
        result = await _write(ctx, "agent/pages/Linker", "See [[Ghost]].", break_links=True)
        assert "saved" in result.text.lower()
        assert (agent_pages / "Linker.md").exists()

    @pytest.mark.asyncio
    async def test_link_check_failure_fails_open(self, ctx, agent_pages):
        with patch("decafclaw.backlinks._resolve_link_target", side_effect=RuntimeError("boom")):
            result = await _write(ctx, "agent/pages/Linker", "See [[Ghost]].")
        assert (agent_pages / "Linker.md").exists()
        assert "saved" in result.text.lower()


class TestWritePayloadCap:
    @pytest.mark.asyncio
    async def test_oversized_write_rejected_without_echoing_content(self, ctx, agent_pages):
        huge = "# Big\n\n" + ("secret page body line\n" * (MAX_VAULT_WRITE_CHARS // 10))
        result = await _write(ctx, "agent/pages/Big", huge)
        assert result.text.startswith("[error:")
        assert f"{MAX_VAULT_WRITE_CHARS:,}" in result.text
        assert "secret page body line" not in result.text
        assert len(result.text) < 2_000
        assert not (agent_pages / "Big.md").exists()

    @pytest.mark.asyncio
    async def test_append_oversized_rejected_without_echoing_content(self, ctx, note):
        huge = "secret page body line\n" * (MAX_VAULT_WRITE_CHARS // 10)
        with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
            result = await tool_vault_append(ctx, "agent/pages/note", huge)
        assert result.text.startswith("[error:")
        assert f"{MAX_VAULT_WRITE_CHARS:,}" in result.text
        assert "secret page body line" not in result.text
        assert note.read_text() == PAGE_TEXT

    @pytest.mark.asyncio
    async def test_write_at_limit_is_accepted(self, ctx, agent_pages):
        body = "x" * MAX_VAULT_WRITE_CHARS
        result = await _write(ctx, "agent/pages/AtLimit", body)
        assert "saved" in result.text.lower()
        assert (agent_pages / "AtLimit.md").exists()


class TestWriteFrontmatter:
    @pytest.mark.asyncio
    async def test_frontmatter_argument_creates_metadata_in_one_call(self, ctx, agent_pages):
        result = await _write(
            ctx,
            "agent/pages/WithMeta",
            "# WithMeta\n\nBody.\n",
            frontmatter={"summary": "A summary.", "tags": ["a", "b"]},
        )
        assert "saved" in result.text.lower()
        text = (agent_pages / "WithMeta.md").read_text()
        assert text.startswith("---\n")
        assert "summary: A summary." in text
        assert text.endswith("# WithMeta\n\nBody.\n")
        assert result.data["created"] is True
        # No "new page has no frontmatter" advisory, since frontmatter was given.
        assert "no frontmatter" not in result.text

    @pytest.mark.asyncio
    async def test_frontmatter_argument_merges_into_existing_block(self, ctx, agent_pages):
        (agent_pages / "Meta.md").write_text("---\ntags: [old]\n---\n# Meta\n\nBody.\n")
        await _write(
            ctx,
            "agent/pages/Meta",
            "# Meta\n\nBody.\n",
            frontmatter={"tags": ["new"], "importance": 0.5},
        )
        text = (agent_pages / "Meta.md").read_text()
        assert "new" in text
        assert "importance: 0.5" in text
        assert text.endswith("# Meta\n\nBody.\n")

    @pytest.mark.asyncio
    async def test_frontmatter_argument_overrides_inline_block(self, ctx, agent_pages):
        result = await _write(
            ctx,
            "agent/pages/Inline",
            "---\ntags: [old]\n---\n# Inline\n\nBody.\n",
            frontmatter={"tags": ["new"]},
        )
        assert "saved" in result.text.lower()
        text = (agent_pages / "Inline.md").read_text()
        assert "old" not in text
        assert "new" in text

    @pytest.mark.asyncio
    async def test_definition_advertises_frontmatter_and_break_links(self):
        params = _defn("vault_write")["parameters"]["properties"]
        assert "frontmatter" in params
        assert "break_links" in params


class TestSelfLink:
    @pytest.mark.asyncio
    async def test_link_to_page_being_written_resolves(self, ctx, agent_pages):
        # The page does not exist yet, but a [[link]] to it resolves on its own
        # (the write creates it), so it must not be reported or refused.
        result = await _write(ctx, "agent/pages/selfref", "About [[selfref]].")
        assert "saved" in result.text.lower()
        assert "unresolved" not in result.text.lower()
        assert "unresolved_links" not in result.data
        assert (agent_pages / "selfref.md").exists()


class TestNearMissRewrite:
    @pytest.mark.asyncio
    async def test_near_miss_rewrite_reported_in_data(self, ctx, agent_pages):
        (agent_pages / "Weekly Review.md").write_text("# Weekly Review\n")
        result = await _write(ctx, "agent/pages/Linker", "See [[weeky review]].")
        assert result.data["resolved_links"] == [{"from": "weeky review", "to": "Weekly Review"}]
        # The rewrite is visible in the saved content, not just in the message.
        assert (agent_pages / "Linker.md").read_text() == "See [[Weekly Review]]."
