"""Tests for the optional `shell` cwd parameter (#1455).

The shell tool resolves an optional working directory inside the workspace and
runs the command there, so worktree/subproject operations stay atomic
(`pytest tests/...`) instead of `cd <path> && ...` chaining. Validation happens
before approval, and the workspace boundary is unchanged: escapes are refused.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from decafclaw.media import ToolResult
from decafclaw.tools.shell_tools import (
    _execute_command,
    _resolve_shell_cwd,
    build_aux_approval_prompt,
    tool_shell,
)


def _workspace(ctx) -> Path:
    ws = Path(ctx.config.workspace_path)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# -- resolution -----------------------------------------------------------------


def test_default_cwd_is_workspace(ctx):
    ws = _workspace(ctx)
    assert _resolve_shell_cwd(ctx, None) == ws.resolve()
    assert _resolve_shell_cwd(ctx, "") == ws.resolve()


def test_relative_cwd_resolves_inside_workspace(ctx):
    ws = _workspace(ctx)
    sub = ws / "worktrees" / "issue-1"
    sub.mkdir(parents=True)
    assert _resolve_shell_cwd(ctx, "worktrees/issue-1") == sub.resolve()
    assert _resolve_shell_cwd(ctx, str(sub)) == sub.resolve()


def test_cwd_escape_is_rejected(ctx):
    _workspace(ctx)
    with pytest.raises(ValueError, match="outside the workspace"):
        _resolve_shell_cwd(ctx, "../elsewhere")


def test_cwd_symlink_escape_is_rejected(ctx, tmp_path):
    ws = _workspace(ctx)
    outside = ws.parent / "outside-target"
    outside.mkdir()
    (ws / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="outside the workspace"):
        _resolve_shell_cwd(ctx, "link")


def test_missing_and_non_directory_cwd_are_rejected(ctx):
    ws = _workspace(ctx)
    (ws / "file.txt").write_text("x")
    with pytest.raises(ValueError, match="does not exist"):
        _resolve_shell_cwd(ctx, "missing")
    with pytest.raises(ValueError, match="not a directory"):
        _resolve_shell_cwd(ctx, "file.txt")


# -- execution ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_command_runs_in_cwd(ctx):
    ws = _workspace(ctx)
    sub = ws / "sub"
    sub.mkdir()
    (sub / "marker.txt").write_text("x")

    result = await _execute_command(ctx, "ls", cwd=str(sub))

    assert result.text.strip() == "marker.txt"


@pytest.mark.asyncio
async def test_execute_command_defaults_to_workspace(ctx):
    ws = _workspace(ctx)
    (ws / "marker.txt").write_text("x")

    result = await _execute_command(ctx, "ls")

    assert "marker.txt" in result.text.splitlines()


@pytest.mark.asyncio
async def test_tool_shell_forwards_resolved_cwd(ctx):
    ws = _workspace(ctx)
    sub = ws / "sub"
    sub.mkdir()

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ) as mock_approval,
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as mock_exec,
    ):
        result = await tool_shell(ctx, "pytest tests", cwd="sub")

    assert result.text == "ok"
    assert mock_approval.await_args.kwargs["cwd"] == str(sub.resolve())
    assert mock_exec.await_args.kwargs["cwd"] == str(sub.resolve())


@pytest.mark.asyncio
async def test_invalid_cwd_never_asks_or_executes(ctx):
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "ls", cwd="../escape")

    assert result.text == "[error: cwd is outside the workspace: ../escape]"
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_handoff_path_uses_cwd(ctx):
    ws = _workspace(ctx)
    sub = ws / "sub"
    sub.mkdir()
    ctx.config.shell.foreground_wait_budget_sec = 5.0

    job = MagicMock()
    job.process.wait = AsyncMock(return_value=0)
    job.process.returncode = 0
    job.reader_task = None
    job.exit_code = 0
    job.stdout_buffer = ["hi"]
    job.stderr_buffer = []
    manager = MagicMock()
    manager.start = AsyncMock(return_value=job)
    manager.abort = AsyncMock()

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch("decafclaw.skills.background._registry._get_job_manager", return_value=manager),
    ):
        result = await tool_shell(ctx, "echo hi", cwd="sub")

    assert result.text == "hi"
    assert manager.start.await_args.args[1] == str(sub.resolve())


# -- approval context -----------------------------------------------------------


@pytest.mark.asyncio
async def test_subdirectory_cwd_reaches_confirmation_card(ctx):
    ws = _workspace(ctx)
    sub = ws / "sub"
    sub.mkdir()
    ctx.config.shell.aux_approval_enabled = False

    with patch(
        "decafclaw.tools.shell_tools.request_confirmation",
        new_callable=AsyncMock,
        return_value={"approved": False},
    ) as mock_confirm:
        await tool_shell(ctx, "pytest tests", cwd="sub")

    kwargs = mock_confirm.await_args.kwargs
    assert kwargs["action_data"]["cwd"] == str(sub.resolve())
    assert kwargs["action_data"]["activity"] == "unknown"
    assert kwargs["action_data"]["activity_established"] is False
    assert "Working directory" in kwargs["message"]


@pytest.mark.asyncio
async def test_workspace_cwd_adds_no_confirmation_noise(ctx):
    _workspace(ctx)
    ctx.config.shell.aux_approval_enabled = False

    with patch(
        "decafclaw.tools.shell_tools.request_confirmation",
        new_callable=AsyncMock,
        return_value={"approved": False},
    ) as mock_confirm:
        await tool_shell(ctx, "pytest tests")

    kwargs = mock_confirm.await_args.kwargs
    assert "cwd" not in kwargs.get("action_data", {})
    assert "Working directory" not in kwargs["message"]


def test_aux_prompt_shows_effective_cwd(ctx):
    ws = _workspace(ctx)
    sub = ws / "sub"
    sub.mkdir()

    prompt = build_aux_approval_prompt(ctx, "pytest tests", cwd=str(sub))

    assert f"Working Directory: {sub}" in prompt


def test_aux_prompt_defaults_to_workspace(ctx):
    ws = _workspace(ctx)

    prompt = build_aux_approval_prompt(ctx, "ls")

    assert f"Working Directory: {ws}" in prompt


# -- schema ---------------------------------------------------------------------


def test_shell_definition_exposes_optional_cwd():
    from decafclaw.tools.shell_tools import SHELL_TOOL_DEFINITIONS

    shell_def = next(d for d in SHELL_TOOL_DEFINITIONS if d["function"]["name"] == "shell")
    params = shell_def["function"]["parameters"]

    assert params["properties"]["cwd"]["type"] == "string"
    assert params["properties"]["purpose"]["type"] == "string"
    # `command` and `code` are alternatives, so neither is unconditionally
    # required; the tool rejects calls that pass neither or both (#2082).
    assert params["required"] == []
    assert params["properties"]["code"]["type"] == "string"
    assert params["properties"]["interpreter"]["enum"] == ["python3", "python", "bash", "sh"]
    # cwd is ordered first in properties to bias models to set working dir before command (#1467)
    assert list(params["properties"].keys()) == ["cwd", "command", "code", "interpreter", "purpose"]


def test_shell_definition_documents_chaining_policy():
    """The model reads the chaining policy before calling, not after failing (#2080)."""
    from decafclaw.tools.shell_tools import SHELL_TOOL_DEFINITIONS

    shell_def = next(d for d in SHELL_TOOL_DEFINITIONS if d["function"]["name"] == "shell")
    description = shell_def["function"]["description"]

    assert "';'" in description
    assert "&&" in description
    assert "separate shell calls" in description


# -- rejection of cd chaining (#1467) -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cmd", "expected_err"),
    [
        (
            "cd 'sub dir' ; pytest tests",
            "[error: Shell commands must not use 'cd ... &&'. Set cwd='sub dir' and command='pytest tests' instead.]",
        ),
        (
            "cd sub\npytest tests",
            "[error: Shell commands must not use 'cd ... &&'. Set cwd='sub' and command='pytest tests' instead.]",
        ),
        (
            "cd && ls",
            "[error: Shell commands must not use 'cd ... &&'. Use the 'cwd' parameter instead.]",
        ),
        (
            "cd sub",
            "[error: Shell commands cannot change directory with 'cd' because each invocation runs in a new subshell. Set cwd='sub' on the command you want to run instead.]",
        ),
        (
            "cd",
            "[error: Shell commands cannot change directory with 'cd' because each invocation runs in a new subshell. Use the 'cwd' parameter to set a working directory.]",
        ),
    ],
)
async def test_tool_shell_rejects_cd_chaining(ctx, cmd, expected_err):
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, cmd)

    assert result.text == expected_err
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cmd", "expected_cmd", "expected_dir"),
    [
        ("cd sub && pytest tests", "pytest tests", "sub"),
        ('cd "sub dir" && pytest tests', "pytest tests", "sub dir"),
        ("   cd sub && ls", "ls", "sub"),
        ("cd -P sub && ls", "ls", "sub"),
        ("cd sub && uv run pytest", "uv run pytest", "sub"),
    ],
)
async def test_tool_shell_rewrites_cd_and_chain(ctx, cmd, expected_cmd, expected_dir):
    """A leading cd && chain runs with cwd instead of costing a turn (#1751)."""
    ws = _workspace(ctx)
    (ws / "sub").mkdir(exist_ok=True)
    (ws / "sub dir").mkdir(exist_ok=True)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as mock_exec,
    ):
        result = await tool_shell(ctx, cmd)

    assert result.text == "ok"
    mock_exec.assert_awaited_once_with(
        ctx,
        expected_cmd,
        timeout=ctx.config.shell.max_runtime_sec,
        cwd=str((ws / expected_dir).resolve()),
    )


@pytest.mark.asyncio
async def test_tool_shell_rejects_rewritten_chain_that_still_has_cd(ctx):
    """A half-converted chain falls back to the rejection, not a silent run."""
    ws = _workspace(ctx)
    (ws / "sub").mkdir(exist_ok=True)
    (ws / "other").mkdir(exist_ok=True)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "cd sub && cd other && ls")

    assert "must not use 'cd ... &&'" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_rejects_cd_chain_with_existing_cwd(ctx):
    """An explicit cwd makes the chain ambiguous; keep the rejection."""
    ws = _workspace(ctx)
    (ws / "sub").mkdir(exist_ok=True)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "cd sub && ls", cwd="sub")

    assert "must not use 'cd ... &&'" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_rewrites_relative_escape_then_rejects_cwd(ctx):
    """`cd ..` is rewritten, then cwd validation refuses the escape."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "cd .. && git status")

    assert "cwd is outside the workspace" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_rejects_semicolon_chaining(ctx):
    """A naked semicolon runs the next command even when the first fails (#1751)."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "rm -rf build; echo done")

    assert "';' chaining" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_semicolon_rejection_names_segment_and_split(ctx):
    """The rejection names the chained segment and shows the &&-split form (#2080)."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "rm -rf build; echo done")

    assert "';' chaining" in result.text
    # The offending segment is named, not just the whole rejected batch.
    assert "`echo done`" in result.text
    assert "separate shell calls" in result.text
    # The split form is shown so the retry needs no guessing.
    assert "`rm -rf build && echo done`" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_semicolon_rejection_suggests_separate_calls_for_pipes(ctx):
    """A chain whose segments are piped cannot be flattened to && (#2080)."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "cat log.txt | tail -5; wc -l log.txt")

    assert "';' chaining" in result.text
    assert "`wc -l log.txt`" in result.text
    assert "cat log.txt | tail -5" in result.text
    assert "wc -l log.txt" in result.text
    # No bogus `&&` rewrite of a pipeline.
    assert "cat log.txt | tail -5 && wc -l log.txt" not in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_allows_quoted_semicolon(ctx):
    _workspace(ctx)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ),
    ):
        result = await tool_shell(ctx, "echo 'a;b'")

    assert result.text == "ok"


@pytest.mark.asyncio
async def test_tool_shell_semicolon_rejection_sees_through_ansi_c_quoting(ctx):
    """A ``$'...'`` string must not hide a following ``;`` from the scan (#2108)."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, "echo $'\\'' ; touch x")

    assert "';' chaining" in result.text
    # The retry keeps the ANSI-C string; only the chain is split.
    assert "`echo $'\\'' && touch x`" in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


@pytest.mark.asyncio
async def test_tool_shell_allows_semicolon_inside_ansi_c_quoting(ctx):
    """A ``;`` inside ``$'...'`` is data, not a chain (#2108)."""
    _workspace(ctx)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ),
    ):
        result = await tool_shell(ctx, "bash -c $'echo hi; touch x'")

    assert result.text == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "echo a\\;b",
        "cat <<'EOF'\na;b\nEOF",
    ],
)
async def test_tool_shell_allows_literal_semicolons(ctx, command):
    """Escaped and heredoc-body semicolons are data, not chains (#2080)."""
    _workspace(ctx)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ),
    ):
        result = await tool_shell(ctx, command)

    assert result.text == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        'for f in a b; do echo "$f"; done',
        'while read -r line; do echo "$line"; done < file.txt',
        'case "$1" in a) echo a;; esac',
        "if true; then echo yes; fi",
        "{ echo group; }",
    ],
)
async def test_tool_shell_allows_semicolons_inside_compound_commands(ctx, command):
    """A ``;`` inside a POSIX compound command separates its statements, it is
    not a top-level chain (#2472): the guard must not reject valid shell."""
    _workspace(ctx)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ),
    ):
        result = await tool_shell(ctx, command)

    assert result.text == "ok"


def test_check_semicolon_rejection_is_depth_aware():
    """Unit contract for #2472: only a top-level ``;`` chain is refused;
    ``;`` inside a compound command is statement separation, not chaining."""
    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    assert _check_semicolon_rejection('for f in a b; do echo "$f"; done') is None
    assert _check_semicolon_rejection('while read -r line; do echo "$line"; done < file.txt') is None
    assert _check_semicolon_rejection('case "$1" in a) echo a;; esac') is None
    assert _check_semicolon_rejection("if true; then echo yes; fi") is None
    assert _check_semicolon_rejection("{ echo group; }") is None
    # Top-level chaining is still refused.
    assert _check_semicolon_rejection("rm -rf build; echo done") is not None
    assert _check_semicolon_rejection("cat log.txt | tail -5; wc -l log.txt") is not None


def test_semicolon_suggested_rewrite_is_valid_shell():
    """The suggested ``&&`` rewrite must parse under a real shell (#2472):
    the old rewrite spliced ``&&`` inside a compound command, which is not
    valid shell."""
    import re
    import subprocess

    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    message = _check_semicolon_rejection('for f in a b; do echo "$f"; done; rm -rf build')
    assert message is not None
    suggestion = re.findall(r"`([^`]+)`", message)[-1]
    assert "&&" in suggestion
    proc = subprocess.run(["sh", "-n"], input=suggestion, capture_output=True, text=True)
    assert proc.returncode == 0, f"suggested rewrite is not valid shell: {suggestion!r}\n{proc.stderr}"


@pytest.mark.parametrize(
    ("command", "corrupt", "named"),
    [
        # Mixed chain: the && rewrite must come out clean and complete (#2776).
        ("echo a && echo b; echo c", "&& &", "`echo c`"),
        # The same chain with no spaces around the operators.
        ("echo a&&echo b; echo c", "&& &", "`echo c`"),
        # Observed friction: a ||-chain rewritten into a stray ``|| |`` pipe.
        ('ls -d /nope 2>/dev/null || echo "no build dir"; echo done', "|| |", "`echo done`"),
        (
            "ls blog.lmorchard.com/.gitattributes 2>/dev/null && cat blog.lmorchard.com/.gitattributes 2>/dev/null | head -; echo end",
            "&& &",
            "`echo end`",
        ),
    ],
)
def test_semicolon_suggestion_after_two_char_separator_is_clean(command, corrupt, named):
    """A chain mixing ``;`` with two-character operators must not corrupt them
    in the rewrite (#2776): the segment cursor assumed one-character
    separators, so after ``&&``/``||`` it landed on the operator's last
    character. The next segment then absorbed a stray ``&``/``|`` and the
    suggestion emitted unparseable ``&& &`` / ``|| |`` with a truncated tail."""
    import re
    import subprocess

    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    message = _check_semicolon_rejection(command)
    assert message is not None
    assert corrupt not in message
    assert "| |" not in message
    # The segment after the top-level ';' is named in full, not truncated.
    assert named in message
    # Every suggested fragment parses under a real shell.
    for fragment in re.findall(r"`([^`]+)`", message):
        if fragment == "';'":
            continue
        proc = subprocess.run(["sh", "-n"], input=fragment, capture_output=True, text=True)
        assert proc.returncode == 0, f"suggested rewrite is not valid shell: {fragment!r}\n{proc.stderr}"


@pytest.mark.asyncio
async def test_tool_shell_semicolon_suggestion_keeps_compound_intact(ctx):
    """A chain that follows a compound command names the chained segment and
    keeps the compound whole in the rewrite (#2472)."""
    _workspace(ctx)

    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as mock_approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as mock_exec,
    ):
        result = await tool_shell(ctx, 'for f in a b; do echo "$f"; done; rm -rf build')

    assert "';' chaining" in result.text
    # The segment after the top-level ';' is named.
    assert "`rm -rf build`" in result.text
    # The rewrite must not splice '&&' inside the loop.
    assert "&& do" not in result.text
    assert "&& done" not in result.text
    mock_approval.assert_not_awaited()
    mock_exec.assert_not_called()


def test_semicolon_suggestion_keeps_command_substitution_intact():
    """A ``$(...)`` argument must survive into the suggested rewrite (#2850):
    the chunk was rebuilt by joining tokens with spaces, which turned
    ``$(hostname -f)`` into the invalid ``$ ( hostname -f )``."""
    import re
    import subprocess

    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    message = _check_semicolon_rejection("echo x; curl $(hostname -f)/x")
    assert message is not None
    assert "$ ( " not in message
    assert "curl $(hostname -f)/x" in message
    for fragment in re.findall(r"`([^`]+)`", message):
        if fragment == "';'":
            continue
        proc = subprocess.run(["sh", "-n"], input=fragment, capture_output=True, text=True)
        assert proc.returncode == 0, f"not valid shell: {fragment!r}\n{proc.stderr}"


def test_semicolon_suggestion_never_emits_a_cut_command():
    """A segment longer than the display bound must not be sliced mid-token
    into a runnable-looking command (#2850): the old ``[:limit]`` cut left an
    unclosed quote, and running the suggestion failed with a syntax error."""
    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    long_call = (
        'gh api /repos/o/r/runs --jq \'.workflow_runs[] | select(.conclusion=="success") | '
        '"\\(.run_number) \\(.head_sha) \\(.workflow_id)"\' --paginate '
        '--header "Accept: application/vnd.github+json" --header "X-GitHub-Api-Version: 2022-11-28"'
    )
    assert len(long_call) > 200
    message = _check_semicolon_rejection(f"echo start; {long_call}")
    assert message is not None
    assert "&&" not in message
    assert "(shortened)" in message
    # The cut marker makes the elision visible instead of silently closing a quote.
    assert "…" in message


def test_semicolon_suggestion_folds_echo_headers_into_the_next_call():
    """A cosmetic ``echo`` header must not be listed as its own shell call
    (#2850): agents burned a turn per header on output styling."""
    from decafclaw.tools.shell_tools import _check_semicolon_rejection

    message = _check_semicolon_rejection('echo "=== a ==="; ls scripts || true; echo "=== b ==="; ls more')
    assert message is not None
    assert '`echo "=== a ==="`' not in message
    assert '`echo "=== a ===" && ls scripts || true`' in message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cmd",
    [
        "cd-hit -i input",
        "echo 'cd sub && ls'",
        "pytest tests",
        "git status",
    ],
)
async def test_tool_shell_allows_valid_commands(ctx, cmd):
    _workspace(ctx)

    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ),
    ):
        result = await tool_shell(ctx, cmd)

    assert result.text == "ok"
