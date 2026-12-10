"""Tests for admin file tools (issue #955).

Verifies strict containment to config.agent_path, workspace exclusion,
mandatory confirmation with diff preview, and categorical blocking on
unattended runs and child agents.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from decafclaw.confirmations import ConfirmationResponse
from decafclaw.context import Context, TaskMode
from decafclaw.media import ToolResult
from decafclaw.tools.admin_tools import (
    MAX_DIFF_WIDGET_CHARS,
    MAX_DIFF_WIDGET_LINES,
    MAX_READ_LINES,
    _resolve_admin_path,
    tool_admin_append,
    tool_admin_delete,
    tool_admin_edit,
    tool_admin_list,
    tool_admin_read,
    tool_admin_replace_lines,
    tool_admin_write,
)
from decafclaw.tools.delegate import _ADMIN_WRITE_TOOLS, run_child_turn


def _text(result: str | ToolResult) -> str:
    return result.text if isinstance(result, ToolResult) else result


def _mock_confirm(approved: bool = True):
    return AsyncMock(return_value=ConfirmationResponse(confirmation_id="c1", approved=approved))


@pytest.fixture(autouse=True)
def ensure_agent_path_exists(config):
    config.agent_path.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Path resolution tests
# ---------------------------------------------------------------------------


def test_resolve_admin_path_normal(config):
    path, err = _resolve_admin_path(config, "skills/test/SKILL.md")
    assert err is None
    assert path is not None
    assert path == (config.agent_path / "skills" / "test" / "SKILL.md").resolve()


def test_resolve_admin_path_root(config):
    # allow_root=False
    for root_alias in (".", "skills/..", "prompts/../", "./."):
        path, err = _resolve_admin_path(config, root_alias, allow_root=False)
        assert path is None
        assert err is not None
        assert "refers to the agent directory root" in err

    # allow_root=True
    path, err = _resolve_admin_path(config, ".", allow_root=True)
    assert err is None
    assert path == config.agent_path.resolve()


def test_resolve_admin_path_rejects_escape(config):
    path, err = _resolve_admin_path(config, "../../etc/passwd")
    assert path is None
    assert err is not None
    assert "outside the agent directory" in err


def test_resolve_admin_path_rejects_absolute_outside(config):
    path, err = _resolve_admin_path(config, "/tmp/evil.txt")
    assert path is None
    assert err is not None
    assert "outside the agent directory" in err


def test_resolve_admin_path_rejects_workspace_path(config):
    path, err = _resolve_admin_path(config, "workspace/notes.txt")
    assert path is None
    assert err is not None
    assert "inside the workspace" in err
    assert "workspace_*" in err


def test_resolve_admin_path_rejects_workspace_root(config):
    path, err = _resolve_admin_path(config, "workspace", allow_root=True)
    assert path is None
    assert err is not None
    assert "inside the workspace" in err


# ---------------------------------------------------------------------------
# Read and list tests
# ---------------------------------------------------------------------------


def test_admin_read_file(ctx):
    target = ctx.config.agent_path / "skills" / "custom" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("line 1\nline 2\nline 3\n")

    result = tool_admin_read(ctx, "skills/custom/SKILL.md")
    text = _text(result)
    assert "1| line 1" in text
    assert "2| line 2" in text
    assert "3| line 3" in text


def test_admin_read_range(ctx):
    target = ctx.config.agent_path / "prompts" / "test.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(f"row {i}" for i in range(1, 11)))

    result = tool_admin_read(ctx, "prompts/test.txt", start_line=3, end_line=5)
    text = _text(result)
    assert "Lines 3-5 of 10:" in text
    assert "row 3" in text
    assert "row 5" in text
    assert "row 2" not in text


def test_admin_read_caps_large_files(ctx):
    target = ctx.config.agent_path / "large.txt"
    target.write_text("\n".join(f"line {i}" for i in range(MAX_READ_LINES + 50)))

    result = tool_admin_read(ctx, "large.txt")
    text = _text(result)
    assert f"showing first {MAX_READ_LINES}" in text


def test_admin_read_not_found(ctx):
    result = tool_admin_read(ctx, "nonexistent.txt")
    assert "file not found" in _text(result)


def test_admin_read_directory_fails(ctx):
    sub = ctx.config.agent_path / "somedir"
    sub.mkdir(parents=True, exist_ok=True)
    result = tool_admin_read(ctx, "somedir")
    assert "is a directory" in _text(result)


def test_admin_read_rejects_workspace(ctx):
    ws_file = ctx.config.workspace_path / "inside.txt"
    ws_file.parent.mkdir(parents=True, exist_ok=True)
    ws_file.write_text("hello")

    result = tool_admin_read(ctx, "workspace/inside.txt")
    assert "inside the workspace" in _text(result)


def test_admin_list(ctx):
    (ctx.config.agent_path / "skills").mkdir(parents=True, exist_ok=True)
    (ctx.config.agent_path / "prompts").mkdir(parents=True, exist_ok=True)
    (ctx.config.agent_path / "config.json").write_text('{"agent": "test"}')

    result = tool_admin_list(ctx, ".")
    text = _text(result)
    assert "skills/" in text
    assert "prompts/" in text
    assert "config.json" in text


def test_admin_list_subdir(ctx):
    sub = ctx.config.agent_path / "skills" / "demo"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "SKILL.md").write_text("name: demo")

    result = tool_admin_list(ctx, "skills")
    text = _text(result)
    assert "demo/" in text


@pytest.mark.asyncio
async def test_admin_write_existing_file_attaches_diff_view_widget(ctx):
    """admin_write attaches a diff_view widget on a successful edit (#1170)."""
    confirm_mock = _mock_confirm(approved=True)
    ctx.request_confirmation = confirm_mock

    target = ctx.config.agent_path / "prompts" / "greet.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello\n")

    result = await tool_admin_write(ctx, "prompts/greet.txt", "hello\nworld\n")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "diff_view"
    assert result.widget.data["before"] == "hello\n"
    assert result.widget.data["after"] == "hello\nworld\n"


def test_admin_list_attaches_data_table_widget(ctx):
    """admin_list attaches a data_table widget for non-empty listings (#1170)."""
    (ctx.config.agent_path / "skills").mkdir(parents=True, exist_ok=True)
    (ctx.config.agent_path / "config.json").write_text("{}")

    result = tool_admin_list(ctx, ".")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "data_table"
    assert "admin_list" in result.widget.data["caption"]
    assert result.widget.data["columns"][2] == {"key": "size", "label": "Size (bytes)", "type": "bytes"}
    assert len(result.widget.data["rows"]) >= 2


def test_admin_read_attaches_markdown_widget(ctx):
    """admin_read attaches a markdown_document widget for markdown files (#1170)."""
    target = ctx.config.agent_path / "prompts" / "NOTE.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Note\nhello")

    result = tool_admin_read(ctx, "prompts/NOTE.md")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "markdown_document"
    assert result.widget.data["content"] == "# Note\nhello"


def test_admin_read_attaches_code_block_widget_for_json(ctx):
    """admin_read attaches a code_block widget for non-markdown files (#1170)."""
    target = ctx.config.agent_path / "prompts" / "settings.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"agent": "test"}')

    result = tool_admin_read(ctx, "prompts/settings.json")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "code_block"
    assert result.widget.data["code"] == '{"agent": "test"}'


@pytest.mark.asyncio
async def test_admin_replace_lines_attaches_diff_view_widget(ctx):
    """admin_replace_lines attaches a diff_view widget on a successful edit (#1170)."""
    target = ctx.config.agent_path / "prompts" / "replace.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("A\nB\nC\nD\n")

    ctx.request_confirmation = _mock_confirm(approved=True)

    result = await tool_admin_replace_lines(ctx, "prompts/replace.md", 2, 3, "X\nY\n")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "diff_view"
    assert result.widget.data["before"] == "A\nB\nC\nD\n"
    assert result.widget.data["after"] == "A\nX\nY\nD\n"


@pytest.mark.asyncio
async def test_admin_edit_attaches_diff_view_widget(ctx):
    """admin_edit attaches a diff_view widget on a successful edit (#1170)."""
    target = ctx.config.agent_path / "prompts" / "edit.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello foo world\n")

    ctx.request_confirmation = _mock_confirm(approved=True)

    result = await tool_admin_edit(ctx, "prompts/edit.md", "foo", "bar")
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "diff_view"
    assert result.widget.data["before"] == "hello foo world\n"
    assert result.widget.data["after"] == "hello bar world\n"


# ---------------------------------------------------------------------------
# Oversized-edit suppression (#1210)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_write_oversized_edit_returns_summary_without_widget(ctx):
    """Oversized admin_write edit suppresses the diff widget + diff text (#1210).

    Over the diff thresholds the mutation returns the one-line summary only —
    no diff_view widget and no diff text — instead of the pre-#1205 shape.
    """
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "big_write.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("line\n" * (MAX_DIFF_WIDGET_LINES + 1))

    result = await tool_admin_write(ctx, "prompts/big_write.txt", "replacement\n")
    text = _text(result)
    assert "Wrote" in text
    assert "+++" not in text
    assert "@@" not in text
    # Oversized edits return the one-line summary only — no widget, no diff text.
    assert not isinstance(result, ToolResult) or result.widget is None


@pytest.mark.asyncio
async def test_admin_replace_lines_oversized_edit_returns_summary_without_widget(ctx):
    """Oversized admin_replace_lines edit suppresses the diff widget + diff text (#1210)."""
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "big_replace.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(f"line {i}" for i in range(1, MAX_DIFF_WIDGET_LINES + 2)) + "\n")

    result = await tool_admin_replace_lines(ctx, "prompts/big_replace.md", 1, 1, "X\n")
    text = _text(result)
    assert "Replaced lines" in text
    assert "+++" not in text
    assert "@@" not in text
    # Oversized edits return the one-line summary only — no widget, no diff text.
    assert not isinstance(result, ToolResult) or result.widget is None


@pytest.mark.asyncio
async def test_admin_edit_oversized_edit_returns_summary_without_widget(ctx):
    """Oversized admin_edit edit suppresses the diff widget + diff text (#1210)."""
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "big_edit.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("needle\n" + "z" * (MAX_DIFF_WIDGET_CHARS - 6))

    result = await tool_admin_edit(ctx, "prompts/big_edit.txt", "needle", "replacement")
    text = _text(result)
    assert "Edited" in text
    assert "+++" not in text
    assert "@@" not in text
    # Oversized edits return the one-line summary only — no widget, no diff text.
    assert not isinstance(result, ToolResult) or result.widget is None


@pytest.mark.asyncio
async def test_admin_write_diff_view_attaches_just_under_threshold(ctx):
    """Just-under-threshold admin_write edit still attaches the diff widget (#1210)."""
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "just_under_write.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("a\n" * MAX_DIFF_WIDGET_LINES)

    result = await tool_admin_write(ctx, "prompts/just_under_write.txt", "b\n" * MAX_DIFF_WIDGET_LINES)
    assert isinstance(result, ToolResult)
    assert result.widget is not None
    assert result.widget.widget_type == "diff_view"


@pytest.mark.asyncio
async def test_admin_write_oversized_edit_over_both_thresholds_returns_summary_without_widget(ctx):
    """A content over BOTH diff thresholds is oversized for admin_write (#1210).

    The over-threshold branch must trip on either bound — here the content
    exceeds both the char and line caps at once — and still return the
    one-line summary only, with no diff_view widget and no diff text. This is
    the shared-threshold shape called out in the issue scope: one mutator plus
    a file over both ``MAX_DIFF_WIDGET_CHARS`` and ``MAX_DIFF_WIDGET_LINES``.
    """
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "huge_write.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    huge_content = "\n".join(["z" * 600 for _ in range(MAX_DIFF_WIDGET_LINES + 2)])
    target.write_text("a\n" * MAX_DIFF_WIDGET_LINES)

    result = await tool_admin_write(ctx, "prompts/huge_write.txt", huge_content)
    text = _text(result)
    assert "Wrote" in text
    assert "+++" not in text
    assert "@@" not in text
    # Oversized edits return the one-line summary only — no widget, no diff text.
    assert not isinstance(result, ToolResult) or result.widget is None


def test_admin_list_empty_directory_attaches_no_widget(ctx):
    """admin_list attaches no widget for an empty directory listing (#1170)."""
    (ctx.config.agent_path / "emptydir").mkdir(parents=True, exist_ok=True)

    result = tool_admin_list(ctx, "emptydir")
    assert isinstance(result, ToolResult)
    assert "(empty directory)" in result.text
    assert result.widget is None


def test_admin_read_refused_secret_file_attaches_no_widget(ctx):
    """admin_read refuses protected secret files with no widget attached (#1170)."""
    result = tool_admin_read(ctx, "web_tokens.json")
    assert isinstance(result, ToolResult)
    assert result.widget is None
    assert "protected secret" in result.text


# ---------------------------------------------------------------------------
# Mutation tests (write, replace_lines, edit, delete)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_write_approved(ctx):
    confirm_mock = _mock_confirm(approved=True)
    ctx.request_confirmation = confirm_mock

    result = await tool_admin_write(ctx, "skills/new_skill/SKILL.md", "# New Skill\nContent\n")
    assert "Wrote 20 characters" in _text(result)

    target = ctx.config.agent_path / "skills" / "new_skill" / "SKILL.md"
    assert target.exists()
    assert target.read_text() == "# New Skill\nContent\n"

    # Verify confirmation was requested with preview diff
    assert confirm_mock.call_count == 1
    req = confirm_mock.call_args[0][0]
    assert "admin_write" in req.action_data["command"]
    assert "new file" in req.action_data["command"]
    assert "+# New Skill" in req.action_data["command"]
    assert req.approve_label == "Approve"
    assert req.deny_label == "Deny"


@pytest.mark.asyncio
async def test_admin_write_existing_diff(ctx):
    target = ctx.config.agent_path / "config.json"
    target.write_text('{"old_key": "old_value"}\n')

    confirm_mock = _mock_confirm(approved=True)
    ctx.request_confirmation = confirm_mock

    result = await tool_admin_write(ctx, "config.json", '{"old_key": "new_value"}\n')
    text = _text(result)
    assert "Wrote" in text
    assert '-{"old_key": "old_value"}' in text
    assert '+{"old_key": "new_value"}' in text


@pytest.mark.asyncio
async def test_admin_write_prompts_even_if_preapproved(ctx):
    """Admin mutations must force confirmation even when in ctx.tools.preapproved."""
    ctx.tools.preapproved.add("admin_write")
    confirm_mock = _mock_confirm(approved=True)
    ctx.request_confirmation = confirm_mock

    result = await tool_admin_write(ctx, "skills/test/SKILL.md", "content")
    assert confirm_mock.call_count == 1
    assert "Wrote" in _text(result)


@pytest.mark.asyncio
async def test_admin_write_aborts_if_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "skills" / "racy" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("initial content\n")

    async def fake_confirm(req):
        target.write_text("concurrent edit by user\n")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)

    result = await tool_admin_write(ctx, "skills/racy/SKILL.md", "new content\n")
    text = _text(result)
    assert "modified on disk while confirmation was pending" in text
    assert target.read_text() == "concurrent edit by user\n"


@pytest.mark.asyncio
async def test_admin_edit_aborts_if_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "prompts" / "racy.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello foo\n")

    async def fake_confirm(req):
        target.write_text("hello bar concurrent\n")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)

    result = await tool_admin_edit(ctx, "prompts/racy.txt", "foo", "baz")
    text = _text(result)
    assert "modified on disk while confirmation was pending" in text
    assert target.read_text() == "hello bar concurrent\n"


@pytest.mark.asyncio
async def test_admin_write_denied(ctx):
    confirm_mock = _mock_confirm(approved=False)
    ctx.request_confirmation = confirm_mock

    result = await tool_admin_write(ctx, "skills/denied/SKILL.md", "content")
    assert "denied by user" in _text(result)

    target = ctx.config.agent_path / "skills" / "denied" / "SKILL.md"
    assert not target.exists()


@pytest.mark.asyncio
async def test_admin_write_blocked_on_unattended_turn(ctx):
    ctx.task_mode = TaskMode.SCHEDULED
    ctx.request_confirmation = _mock_confirm(approved=True)

    result = await tool_admin_write(ctx, "skills/hack/SKILL.md", "content")
    assert "unattended turns" in _text(result)
    assert ctx.request_confirmation.call_count == 0


@pytest.mark.asyncio
async def test_admin_write_blocked_on_child_agent(ctx):
    ctx.is_child = True
    ctx.request_confirmation = _mock_confirm(approved=True)

    result = await tool_admin_write(ctx, "skills/hack/SKILL.md", "content")
    assert "child agents" in _text(result)
    assert ctx.request_confirmation.call_count == 0


@pytest.mark.asyncio
async def test_admin_write_rejects_workspace_path(ctx):
    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_write(ctx, "workspace/hack.txt", "content")
    assert "inside the workspace" in _text(result)
    assert ctx.request_confirmation.call_count == 0


@pytest.mark.asyncio
async def test_admin_replace_lines(ctx):
    target = ctx.config.agent_path / "prompts" / "p.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("A\nB\nC\nD\n")

    confirm_mock = _mock_confirm(approved=True)
    ctx.request_confirmation = confirm_mock

    result = await tool_admin_replace_lines(ctx, "prompts/p.md", 2, 3, "X\nY\n")
    assert "Replaced lines 2-3" in _text(result)
    assert target.read_text() == "A\nX\nY\nD\n"


@pytest.mark.asyncio
async def test_admin_replace_lines_delete(ctx):
    target = ctx.config.agent_path / "prompts" / "p.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("A\nB\nC\nD\n")

    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_replace_lines(ctx, "prompts/p.md", 2, 3, "")
    assert "Deleted lines 2-3" in _text(result)
    assert target.read_text() == "A\nD\n"


@pytest.mark.asyncio
async def test_admin_replace_lines_denied(ctx):
    target = ctx.config.agent_path / "prompts" / "p.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("A\nB\nC\n")

    ctx.request_confirmation = _mock_confirm(approved=False)
    result = await tool_admin_replace_lines(ctx, "prompts/p.md", 2, 2, "X\n")
    assert "denied by user" in _text(result)
    assert target.read_text() == "A\nB\nC\n"


@pytest.mark.asyncio
async def test_admin_edit(ctx):
    target = ctx.config.agent_path / "prompts" / "p.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello foo world\n")

    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_edit(ctx, "prompts/p.md", "foo", "bar")
    assert "replaced 1 occurrence(s)" in _text(result)
    assert target.read_text() == "hello bar world\n"


@pytest.mark.asyncio
async def test_admin_edit_not_found(ctx):
    target = ctx.config.agent_path / "prompts" / "p.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello foo world\n")

    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_edit(ctx, "prompts/p.md", "nonexistent", "bar")
    assert "text not found" in _text(result)
    assert ctx.request_confirmation.call_count == 0


@pytest.mark.asyncio
async def test_admin_delete_file(ctx):
    target = ctx.config.agent_path / "skills" / "old" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("to delete")

    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_delete(ctx, "skills/old/SKILL.md")
    assert "Deleted admin file" in _text(result)
    assert not target.exists()


@pytest.mark.asyncio
async def test_admin_delete_dir(ctx):
    sub = ctx.config.agent_path / "skills" / "deleteme"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "file.txt").write_text("data")

    ctx.request_confirmation = _mock_confirm(approved=True)
    # Non-empty directory without recursive=True fails before confirmation
    result_fail = await tool_admin_delete(ctx, "skills/deleteme", recursive=False)
    assert "recursive=true" in _text(result_fail)
    assert ctx.request_confirmation.call_count == 0

    # With recursive=True, succeeds after confirmation
    result = await tool_admin_delete(ctx, "skills/deleteme", recursive=True)
    assert "Deleted admin directory" in _text(result)
    assert not sub.exists()


@pytest.mark.asyncio
async def test_admin_delete_denied(ctx):
    target = ctx.config.agent_path / "important.txt"
    target.write_text("keep me")

    ctx.request_confirmation = _mock_confirm(approved=False)
    result = await tool_admin_delete(ctx, "important.txt")
    assert "denied by user" in _text(result)
    assert target.exists()


# ---------------------------------------------------------------------------
# Shared mutation executor (issue #1342)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutation_tools_route_through_shared_executor(ctx, monkeypatch):
    """Every mutating admin tool must share one executor.

    Spying on ``_run_admin_mutation`` intercepts every tool; a tool that
    re-inlines the write ritual would bypass the spy and fail the assertion.
    """
    import decafclaw.tools.admin_tools as admin_mod

    routed: list[str] = []

    async def spy_run(ctx_, tool_name, path_str, preview, *, payload=None, snapshot=None, apply):
        routed.append(tool_name)
        return f"routed:{tool_name}"

    monkeypatch.setattr(admin_mod, "_run_admin_mutation", spy_run)
    ctx.request_confirmation = _mock_confirm(approved=True)

    target = ctx.config.agent_path / "skills" / "spy" / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("old line\n")

    await tool_admin_write(ctx, "skills/spy/SKILL.md", "new line\n")
    await tool_admin_replace_lines(ctx, "skills/spy/SKILL.md", 1, 1, "new line\n")
    await tool_admin_edit(ctx, "skills/spy/SKILL.md", "old line", "new line")
    await tool_admin_delete(ctx, "skills/spy/SKILL.md")
    await tool_admin_append(ctx, "skills/spy/SKILL.md", "appended\n")

    assert routed == ["admin_write", "admin_replace_lines", "admin_edit", "admin_delete", "admin_append"]
    # The spy never applied a mutation: the file is untouched on disk.
    assert target.read_text() == "old line\n"


@pytest.mark.asyncio
async def test_admin_mutation_recovery_routes_through_shared_executor(config, monkeypatch):
    """Recovery runs the same post-confirmation executor as the interactive path (#1343).

    Spying on ``_apply_confirmed_mutation`` intercepts the recovery path; a
    recovery implementation that re-inlined lock/revalidate/write would bypass
    the spy and fail the assertion.
    """
    import decafclaw.tools.admin_tools as admin_mod
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    routed: list[str] = []

    async def spy_apply(ctx_, tool_name, path_str, *, snapshot=None, apply):
        routed.append(tool_name)
        return f"routed:{tool_name}"

    monkeypatch.setattr(admin_mod, "_apply_confirmed_mutation", spy_apply)

    handler = AdminMutationHandler()
    target = config.agent_path / "recovered_spy.txt"
    target.write_text("before")

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    mock_ctx.cancelled = None

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_write",
            "path": "recovered_spy.txt",
            "payload": {"content": "after"},
            "snapshot": {
                "resolved": str(target.resolve()),
                "exists": True,
                "is_dir": False,
                "content": "before",
            },
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=True)

    result = await handler.on_approve(mock_ctx, req, resp)
    assert routed == ["admin_write"]
    # The spy never applied a mutation: the file is untouched on disk.
    assert target.read_text() == "before"
    # The routed (non-error) result takes the success path.
    assert "routed:admin_write" in result["inject_message"]


# ---------------------------------------------------------------------------
# Delegation isolation test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delegate_excludes_admin_write_tools(ctx):
    """Child agents must never have admin write tools in their allowed set."""
    parent_ctx = ctx
    parent_ctx.tools.allowed = None  # all tools available

    captured_child_ctx = None

    async def fake_enqueue_turn(conv_id, kind, prompt, history, context_setup, user_id=None):
        nonlocal captured_child_ctx
        child = Context(config=parent_ctx.config, event_bus=parent_ctx.event_bus)
        # Mirror ConversationManager._start_turn: await coroutine setups,
        # call sync ones directly. run_child_turn's setup is async since
        # #2302 (it awaits pinned-skill activation).
        if asyncio.iscoroutinefunction(context_setup):
            await context_setup(child)
        else:
            context_setup(child)
        captured_child_ctx = child
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.set_result("done")
        return fut

    mock_mgr = MagicMock()
    mock_mgr.enqueue_turn = AsyncMock(side_effect=fake_enqueue_turn)
    parent_ctx.manager = mock_mgr

    await run_child_turn(parent_ctx, "do something")

    assert captured_child_ctx is not None
    child_allowed = captured_child_ctx.tools.allowed
    assert child_allowed is not None

    for write_tool in _ADMIN_WRITE_TOOLS:
        assert write_tool not in child_allowed, f"{write_tool} should be excluded from child agent"

    # admin_read and admin_list are allowed
    assert "admin_read" in child_allowed
    assert "admin_list" in child_allowed


# ---------------------------------------------------------------------------
# Revalidation & race prevention tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_write_aborts_if_file_created_during_confirmation(ctx):
    target = ctx.config.agent_path / "race_new.txt"
    assert not target.exists()

    async def fake_confirm(req):
        # User created the file while reviewing confirmation prompt
        target.write_text("concurrently created")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_write(ctx, "race_new.txt", "my new content")
    assert "created on disk while confirmation was pending" in _text(result)
    assert target.read_text() == "concurrently created"


@pytest.mark.asyncio
async def test_admin_write_aborts_if_file_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "race_edit.txt"
    target.write_text("original content")

    async def fake_confirm(req):
        # File modified while reviewing prompt
        target.write_text("concurrent edit by user")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_write(ctx, "race_edit.txt", "overwritten content")
    assert "modified on disk while confirmation was pending" in _text(result)
    assert target.read_text() == "concurrent edit by user"


@pytest.mark.asyncio
async def test_admin_replace_lines_aborts_if_file_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "prompts" / "replace_race.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("1\n2\n3\n4\n")

    async def fake_confirm(req):
        target.write_text("1\n2\nchanged\n4\n")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_replace_lines(ctx, "prompts/replace_race.txt", 2, 3, "X\n")
    assert "modified on disk while confirmation was pending" in _text(result)
    assert target.read_text() == "1\n2\nchanged\n4\n"


@pytest.mark.asyncio
async def test_admin_edit_aborts_if_file_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "prompts" / "edit_race.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("hello foo world\n")

    async def fake_confirm(req):
        target.write_text("hello foo changed world\n")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_edit(ctx, "prompts/edit_race.txt", "foo", "bar")
    assert "modified on disk while confirmation was pending" in _text(result)
    assert target.read_text() == "hello foo changed world\n"


@pytest.mark.asyncio
async def test_admin_delete_aborts_if_file_modified_during_confirmation(ctx):
    target = ctx.config.agent_path / "prompts" / "delete_race.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("original to delete")

    async def fake_confirm(req):
        # File modified during prompt wait
        target.write_text("modified to keep! different length and mtime")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_delete(ctx, "prompts/delete_race.txt")
    assert "modified on disk while confirmation was pending" in _text(result)
    assert target.exists()


# ---------------------------------------------------------------------------
# Recovery handler tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_mutation_handler_recovery_approve_success(config, tmp_path):
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    handler = AdminMutationHandler()
    target = config.agent_path / "recovered.txt"
    target.write_text("before")

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    # The shared executor checks turn cancellation; a real recovery context has
    # no `cancelled` attribute, so the mock must represent "not cancelled".
    mock_ctx.cancelled = None

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_write",
            "path": "recovered.txt",
            "payload": {"content": "after"},
            "snapshot": {
                "resolved": str(target.resolve()),
                "exists": True,
                "is_dir": False,
                "content": "before",
            },
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=True)

    result = await handler.on_approve(mock_ctx, req, resp)
    assert "Wrote 5 characters" in result["inject_message"]
    assert target.read_text() == "after"


@pytest.mark.asyncio
async def test_admin_mutation_handler_recovery_approve_aborts_if_stale(config):
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    handler = AdminMutationHandler()
    target = config.agent_path / "recovered_stale.txt"
    target.write_text("modified on disk while agent was offline")

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    # The shared executor checks turn cancellation; a real recovery context has
    # no `cancelled` attribute, so the mock must represent "not cancelled".
    mock_ctx.cancelled = None

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_write",
            "path": "recovered_stale.txt",
            "payload": {"content": "should not write"},
            "snapshot": {
                "resolved": str(target.resolve()),
                "exists": True,
                "is_dir": False,
                "content": "old content before offline edit",
            },
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=True)

    result = await handler.on_approve(mock_ctx, req, resp)
    assert "error" in result
    assert "modified on disk" in result["error"]
    assert target.read_text() == "modified on disk while agent was offline"


@pytest.mark.asyncio
async def test_admin_mutation_handler_recovery_deny(config):
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    handler = AdminMutationHandler()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_write",
            "path": "denied.txt",
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=False)

    result = await handler.on_deny(mock_ctx, req, resp)
    assert "denied by user" in result["inject_message"]


@pytest.mark.asyncio
async def test_admin_mutation_handler_recovery_refuses_secret_path(config):
    """Recovery honors the same secret-refusal guard as the interactive path (#1343)."""
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    handler = AdminMutationHandler()
    target = config.agent_path / "web_tokens.json"  # default-refused secret store
    target.write_text('{"token": "real-secret"}\n')

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    mock_ctx.cancelled = None

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_write",
            "path": "web_tokens.json",
            "payload": {"content": '{"token": "clobbered"}\n'},
            "snapshot": {
                "resolved": str(target.resolve()),
                "exists": True,
                "is_dir": False,
                "content": '{"token": "real-secret"}\n',
            },
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=True)

    result = await handler.on_approve(mock_ctx, req, resp)
    assert "error" in result
    assert "protected secret" in result["error"]
    # The refusal fires before the mutation: the secret store is untouched.
    assert target.read_text() == '{"token": "real-secret"}\n'


@pytest.mark.asyncio
async def test_admin_delete_rejects_normalized_root(ctx):
    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_delete(ctx, "skills/..", recursive=True)
    assert "refers to the agent directory root" in _text(result)
    assert ctx.request_confirmation.call_count == 0


@pytest.mark.asyncio
async def test_admin_delete_dir_recursive_aborts_if_tree_modified_during_confirmation(ctx):
    sub = ctx.config.agent_path / "skills" / "race_tree"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "original.txt").write_text("initial")

    async def fake_confirm(req):
        # Concurrently add a file to the directory tree
        (sub / "added_during_confirm.txt").write_text("new file")
        return ConfirmationResponse(confirmation_id="c1", approved=True)

    ctx.request_confirmation = AsyncMock(side_effect=fake_confirm)
    result = await tool_admin_delete(ctx, "skills/race_tree", recursive=True)
    assert "directory 'skills/race_tree' was modified on disk while confirmation was pending" in _text(result)
    assert sub.exists()
    assert (sub / "added_during_confirm.txt").exists()


@pytest.mark.asyncio
async def test_admin_mutation_recovery_rejects_root_delete(config):
    from decafclaw.confirmations import ConfirmationAction, ConfirmationRequest
    from decafclaw.tools.admin_tools import AdminMutationHandler

    handler = AdminMutationHandler()
    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"

    req = ConfirmationRequest(
        action_type=ConfirmationAction.ADMIN_MUTATION,
        action_data={
            "tool_name": "admin_delete",
            "path": ".",
            "payload": {"recursive": True},
        },
    )
    resp = ConfirmationResponse(confirmation_id=req.confirmation_id, approved=True)
    result = await handler.on_approve(mock_ctx, req, resp)
    assert "error" in result
    assert "agent directory root" in result["error"]


@pytest.mark.asyncio
async def test_admin_restart_confirmed(config):
    from decafclaw.confirmations import ConfirmationResponse
    from decafclaw.tools.admin_tools import tool_admin_restart

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    mock_ctx.user_id = "user-1"
    mock_ctx.channel_id = "channel-1"
    mock_ctx.thread_id = "thread-1"
    mock_ctx.transport = "web"
    mock_ctx.is_unattended = False
    mock_ctx.is_child = False
    mock_ctx.cancelled = None

    coord = MagicMock()
    coord.request_restart = AsyncMock(return_value=True)
    coord.get_busy_conversations.return_value = []
    mock_ctx.restart_coordinator = coord

    mock_ctx.request_confirmation = AsyncMock(return_value=ConfirmationResponse(confirmation_id="c1", approved=True))

    result = await tool_admin_restart(mock_ctx, reason="Config test", on_idle=True)
    assert "Restarting DecafClaw service" in str(result)
    call = coord.request_restart.call_args
    assert call.kwargs["reason"] == "Config test"
    assert call.kwargs["on_idle"] is True
    wake = call.kwargs["wake"]
    assert wake.conv_id == "test-conv"
    assert wake.reason == "Config test"
    assert wake.channel_id == "channel-1"
    assert wake.thread_id == "thread-1"
    assert wake.transport == "web"
    assert wake.user_id == "user-1"


@pytest.mark.asyncio
async def test_admin_restart_wake_disabled(config):
    from decafclaw.confirmations import ConfirmationResponse
    from decafclaw.tools.admin_tools import tool_admin_restart

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    mock_ctx.is_unattended = False
    mock_ctx.is_child = False
    mock_ctx.cancelled = None

    coord = MagicMock()
    coord.request_restart = AsyncMock(return_value=True)
    mock_ctx.restart_coordinator = coord
    mock_ctx.request_confirmation = AsyncMock(return_value=ConfirmationResponse(confirmation_id="c3", approved=True))

    await tool_admin_restart(mock_ctx, reason="No wake", on_idle=False, wake_on_restart=False)

    call = coord.request_restart.call_args
    assert call.kwargs["wake"] is None
    assert call.kwargs["on_idle"] is False


@pytest.mark.asyncio
async def test_admin_restart_reports_wake_persistence_failure(config):
    from decafclaw.confirmations import ConfirmationResponse
    from decafclaw.tools.admin_tools import tool_admin_restart

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.conv_id = "test-conv"
    mock_ctx.is_unattended = False
    mock_ctx.is_child = False
    mock_ctx.cancelled = None

    coord = MagicMock()
    coord.request_restart = AsyncMock(side_effect=OSError("disk full"))
    mock_ctx.restart_coordinator = coord
    mock_ctx.request_confirmation = AsyncMock(return_value=ConfirmationResponse(confirmation_id="c4", approved=True))

    result = await tool_admin_restart(mock_ctx, reason="Disk full", on_idle=False)

    assert isinstance(result, ToolResult)
    assert "restart not requested" in result.text
    assert "disk full" in result.text


@pytest.mark.asyncio
async def test_admin_restart_denied(config):
    from decafclaw.confirmations import ConfirmationResponse
    from decafclaw.tools.admin_tools import tool_admin_restart

    mock_ctx = MagicMock()
    mock_ctx.config = config
    mock_ctx.is_unattended = False
    mock_ctx.is_child = False
    mock_ctx.cancelled = None

    coord = MagicMock()
    coord.request_restart = AsyncMock(return_value=True)
    mock_ctx.restart_coordinator = coord

    mock_ctx.request_confirmation = AsyncMock(return_value=ConfirmationResponse(confirmation_id="c2", approved=False))

    result = await tool_admin_restart(mock_ctx, reason="Denied test", on_idle=True)
    assert "denied" in str(result).lower() or "cancelled" in str(result).lower()
    coord.request_restart.assert_not_called()


# ---------------------------------------------------------------------------
# admin_append (#1771)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_append_appends_with_newline_separator(ctx):
    ctx.request_confirmation = _mock_confirm(approved=True)
    target = ctx.config.agent_path / "prompts" / "log.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Log\n\nfirst entry")

    result = await tool_admin_append(ctx, "prompts/log.md", "second entry")
    assert "Appended" in _text(result)
    assert target.read_text() == "# Log\n\nfirst entry\nsecond entry"


@pytest.mark.asyncio
async def test_admin_append_creates_missing_file(ctx):
    ctx.request_confirmation = _mock_confirm(approved=True)
    result = await tool_admin_append(ctx, "prompts/new.md", "# New\n")
    assert "Appended" in _text(result)
    assert (ctx.config.agent_path / "prompts" / "new.md").read_text() == "# New\n"


@pytest.mark.asyncio
async def test_admin_append_requires_confirmation(ctx):
    target = ctx.config.agent_path / "prompts" / "log.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("one\n")

    ctx.request_confirmation = _mock_confirm(approved=False)
    result = await tool_admin_append(ctx, "prompts/log.md", "two")
    assert "denied" in _text(result)
    assert target.read_text() == "one\n"


@pytest.mark.asyncio
async def test_admin_append_blocked_when_unattended(ctx):
    target = ctx.config.agent_path / "prompts" / "log.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("one\n")

    ctx.task_mode = TaskMode.SCHEDULED
    result = await tool_admin_append(ctx, "prompts/log.md", "two")
    assert "not available on unattended turns" in _text(result)
    assert target.read_text() == "one\n"
