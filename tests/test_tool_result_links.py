"""ToolResult.links: in-session file/page links for tool rows (#1829)."""

import pytest

from decafclaw.media import ToolResult, ToolStatus
from decafclaw.tools import _attach_links


def test_workspace_tool_links_the_path_argument():
    result = ToolResult(text="Wrote 3 characters to notes.md")
    _attach_links(result, "workspace_write", {"path": "notes.md", "content": "abc"})
    assert result.links == [{"kind": "workspace", "path": "notes.md", "label": "notes.md"}]


@pytest.mark.parametrize(
    "tool",
    ["workspace_append", "workspace_insert", "workspace_replace_lines"],
)
def test_other_workspace_write_tools_also_link_the_path(tool):
    # The files-modified panel (#2112) reads these links to list every
    # file-writing tool, not just write/edit.
    result = ToolResult(text="Changed notes.md")
    _attach_links(result, tool, {"path": "notes.md"})
    assert result.links == [{"kind": "workspace", "path": "notes.md", "label": "notes.md"}]


def test_vault_tool_links_the_page_argument():
    result = ToolResult(text="Wrote page")
    _attach_links(result, "vault_write", {"page": "agent/pages/Notes", "content": "x"})
    assert result.links == [{"kind": "vault", "page": "agent/pages/Notes", "label": "agent/pages/Notes"}]


def test_error_and_unrelated_tools_have_no_links():
    result = ToolResult(text="[error: nope]")
    _attach_links(result, "workspace_write", {"path": "x", "content": "y"})
    assert result.links == []

    result = ToolResult(text="a.txt")
    _attach_links(result, "workspace_list", {"path": "a.txt"})
    assert result.links == []


def test_error_status_suppresses_links_without_an_error_prefix():
    # The structured outcome decides, not the text prefix (#1331): a tool that
    # set status explicitly must get the same treatment as one using [error.
    result = ToolResult(text="partial failure", status=ToolStatus.ERROR)
    _attach_links(result, "workspace_write", {"path": "x", "content": "y"})
    assert result.links == []


async def test_execute_tool_attaches_the_link(ctx):
    from decafclaw.tools import execute_tool

    result = await execute_tool(ctx, "workspace_write", {"path": "linked.txt", "content": "hello"})
    assert result.links == [{"kind": "workspace", "path": "linked.txt", "label": "linked.txt"}]


def test_denied_result_suppresses_links():
    # A denial keeps the ``[error:`` prefix but is classified DENIED, not ERROR;
    # links must still be withheld — the tool did not produce the artefact
    # (#2395). This is what the positive SUCCESS check in _attach_links buys.
    result = ToolResult(text="[error: vault_write to 'agent/pages/X' was denied by user]")
    assert result.status is ToolStatus.DENIED
    _attach_links(result, "workspace_write", {"path": "x", "content": "y"})
    assert result.links == []


def test_cancelled_result_suppresses_links():
    # Same reasoning for a cancelled call: nothing was written.
    result = ToolResult(text="[cancelled: workspace_write]")
    assert result.status is ToolStatus.CANCELLED
    _attach_links(result, "workspace_write", {"path": "x", "content": "y"})
    assert result.links == []
