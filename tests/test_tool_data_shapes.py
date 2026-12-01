"""Assert `.data` shape on read-heavy tools.

`ToolResult.data` is auto-rendered as a fenced JSON block in the tool
result the LLM sees, giving structured fields alongside the prose
`.text`. Without these per-tool assertions, future edits could silently
drop or rename fields that callers (LLM-direct or otherwise) depend on.

Tools covered (read-heavy, local-only):

  vault_read, vault_search, vault_write, vault_journal_append,
  workspace_read, workspace_list, workspace_glob, workspace_search,
  notes_read, notes_append.

tabstack_* tools also populate `.data` (see their implementations) but
are network-dependent and not exercised here.

Design rule: `.data` carries STRUCTURE; `.text` carries PROSE/PAYLOAD.
They should not duplicate large content — body/content stays in
`.text` only so the auto-rendered JSON block doesn't double the
tool-result token cost.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.media import ToolResult

# ---------------------------------------------------------------------------
# vault_*
# ---------------------------------------------------------------------------


@pytest.fixture
def vault_dir(config):
    """Create vault root + agent pages dir; return the agent pages dir."""
    pages = config.vault_agent_pages_dir
    pages.mkdir(parents=True, exist_ok=True)
    return pages


@pytest.mark.asyncio
async def test_vault_read_data_shape(ctx, vault_dir):
    from decafclaw.skills.vault.tools import tool_vault_read

    page = vault_dir / "Sample.md"
    page.write_text("---\ntags: [a, b]\nsummary: hi\n---\nbody line 1\nbody line 2\n")
    result = await tool_vault_read(ctx, "agent/pages/Sample")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["path"] == "agent/pages/Sample"
    assert result.data["has_frontmatter"] is True
    # Parsed frontmatter is opt-in so reads don't repeat the raw YAML (#2115).
    assert "frontmatter" not in result.data
    assert result.data["body_size"] > 0
    assert result.data["body_lines"] >= 2


@pytest.mark.asyncio
async def test_vault_write_data_shape(ctx, vault_dir):
    from decafclaw.skills.vault.tools import tool_vault_write

    with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
        result = await tool_vault_write(ctx, "agent/pages/New", "# Hello\n\nWorld.")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["path"] == "agent/pages/New"
    assert result.data["created"] is True
    assert result.data["bytes_written"] > 0


@pytest.mark.asyncio
async def test_vault_write_data_shape_overwrite(ctx, vault_dir):
    """Second write to same page should report created=False."""
    from decafclaw.skills.vault.tools import tool_vault_write

    (vault_dir / "Existing.md").write_text("# Old")
    with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
        result = await tool_vault_write(ctx, "agent/pages/Existing", "# New")
    assert result.data["created"] is False


@pytest.mark.asyncio
async def test_vault_journal_append_data_shape(ctx, config):
    """Drives the real append path without patching the file writer; only
    the embedding index call is mocked since it's network-adjacent."""
    from decafclaw.skills.vault.tools import tool_vault_journal_append

    config.vault_agent_journal_dir.mkdir(parents=True, exist_ok=True)
    with patch("decafclaw.embeddings.index_entry", new_callable=AsyncMock):
        result = await tool_vault_journal_append(
            ctx,
            tags=["alpha", "beta"],
            content="hello journal",
        )
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["tags"] == ["alpha", "beta"]
    assert result.data["entry_size"] > 0
    # Path is vault-relative; should end with today's date file.
    assert result.data["path"].endswith(".md")


# ---------------------------------------------------------------------------
# workspace_*
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workspace_read_data_shape(ctx):
    from decafclaw.tools.workspace_tools import (
        tool_workspace_read,
        tool_workspace_write,
    )

    tool_workspace_write(ctx, "f.txt", "line1\nline2\nline3")
    result = tool_workspace_read(ctx, "f.txt")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["path"] == "f.txt"
    assert result.data["lines"] == 3
    assert result.data["range"] == [1, 3]
    assert result.data["truncated"] is False
    assert result.data["size"] > 0


@pytest.mark.asyncio
async def test_workspace_read_partial_data_shape(ctx):
    from decafclaw.tools.workspace_tools import (
        tool_workspace_read,
        tool_workspace_write,
    )

    tool_workspace_write(ctx, "f.txt", "a\nb\nc\nd\ne")
    result = tool_workspace_read(ctx, "f.txt", start_line=2, end_line=4)
    assert result.data["range"] == [2, 4]
    assert result.data["truncated"] is False
    assert result.data["lines"] == 5  # total file lines, not selected


@pytest.mark.asyncio
async def test_workspace_glob_data_shape(ctx):
    from decafclaw.tools.workspace_tools import (
        tool_workspace_glob,
        tool_workspace_write,
    )

    tool_workspace_write(ctx, "a.md", "alpha")
    tool_workspace_write(ctx, "sub/b.md", "beta")
    tool_workspace_write(ctx, "sub/c.txt", "gamma")
    result = tool_workspace_glob(ctx, "**/*.md")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["pattern"] == "**/*.md"
    paths = {m["path"] for m in result.data["matches"]}
    assert "a.md" in paths
    assert "sub/b.md" in paths
    # Non-.md file should NOT appear in glob results
    assert "sub/c.txt" not in paths
    assert result.data["truncated"] is False
    md_entry = next(m for m in result.data["matches"] if m["path"] == "a.md")
    assert md_entry["is_dir"] is False
    assert md_entry["size"] == 5


@pytest.mark.asyncio
async def test_workspace_search_data_shape(ctx):
    from decafclaw.tools.workspace_tools import (
        tool_workspace_search,
        tool_workspace_write,
    )

    tool_workspace_write(ctx, "x.txt", "hello\nworld\nhello again\n")
    tool_workspace_write(ctx, "y.txt", "nope\n")
    result = tool_workspace_search(ctx, "hello")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["pattern"] == "hello"
    assert result.data["truncated"] is False
    assert result.data["total_matches"] == 2
    files_by_path = {f["path"]: f for f in result.data["files"]}
    assert "x.txt" in files_by_path
    assert files_by_path["x.txt"]["match_lines"] == [1, 3]
    # File with no match should NOT appear
    assert "y.txt" not in files_by_path


@pytest.mark.asyncio
async def test_workspace_list_data_shape(ctx):
    from decafclaw.tools.workspace_tools import (
        tool_workspace_list,
        tool_workspace_write,
    )

    tool_workspace_write(ctx, "a.txt", "aaa")
    tool_workspace_write(ctx, "sub/b.txt", "bbb")
    result = tool_workspace_list(ctx, ".")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["path"] == "."
    entries_by_name = {e["name"]: e for e in result.data["entries"]}
    assert "a.txt" in entries_by_name
    assert entries_by_name["a.txt"]["is_dir"] is False
    assert entries_by_name["a.txt"]["size"] == 3
    assert "sub" in entries_by_name
    assert entries_by_name["sub"]["is_dir"] is True
    assert entries_by_name["sub"]["size"] is None


# ---------------------------------------------------------------------------
# notes_*
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notes_append_data_shape(ctx):
    from decafclaw.tools.notes_tools import tool_notes_append

    result = tool_notes_append(ctx, "first note")
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["chars"] == len("first note")
    assert "timestamp" in result.data


@pytest.mark.asyncio
async def test_notes_read_data_shape(ctx):
    from decafclaw.tools.notes_tools import (
        tool_notes_append,
        tool_notes_read,
    )

    tool_notes_append(ctx, "alpha")
    tool_notes_append(ctx, "beta")
    result = tool_notes_read(ctx)
    assert isinstance(result, ToolResult)
    assert result.data is not None
    assert result.data["count"] == 2
    assert len(result.data["notes"]) == 2
    texts = [n["text"] for n in result.data["notes"]]
    assert "alpha" in texts
    assert "beta" in texts
    for n in result.data["notes"]:
        assert "timestamp" in n


@pytest.mark.asyncio
async def test_notes_read_empty_data_shape(ctx):
    from decafclaw.tools.notes_tools import tool_notes_read

    result = tool_notes_read(ctx)
    assert result.data == {"count": 0, "notes": []}
