"""Bash-only syntax fails loudly and names its cause (#2081).

The default interpreter is ``/bin/sh`` (POSIX; dash here). Bash-only syntax
reaching it fails opaquely: ``[[ ... ]]`` in an ``if`` condition becomes a
"command not found" that evaluates false and exits 0, so the command silently
does nothing. These tests pin the three remedies the issue settled on:

- the ``shell`` tool description states the interpreter and the ``bash -c``
  escape hatch;
- a bash-only construct is refused *before* approval, with the construct named;
- a parse failure echoes the command and names the interpreter.
"""

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.media import ToolResult
from decafclaw.skills.background import tools as bg_tools
from decafclaw.tools.shell_tools import (
    SHELL_TOOL_DEFINITIONS,
    _bash_only_construct,
    _execute_command,
    tool_shell,
)


def _sh_accepts_bash_c_for() -> bool:
    """True when ``/bin/sh`` parses bash's C-style ``for`` loops, i.e. it is
    bash (macOS) rather than a POSIX-strict shell like dash (Linux)."""
    proc = subprocess.run(
        ["/bin/sh", "-c", "for ((i = 0; i < 1; i++)); do echo $i; done"],
        capture_output=True,
    )
    return proc.returncode == 0


def _shell_definition() -> dict:
    return next(d for d in SHELL_TOOL_DEFINITIONS if d["function"]["name"] == "shell")


# -- construct detection --------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "construct"),
    [
        ("[[ -f marker ]]", "[[ ]]"),
        ("if [[ -f marker ]]; then echo yes; fi", "[[ ]]"),
        ("cat <<< hello", "<<<"),
        ("diff <(sort a) <(sort b)", "<(...)"),
        ("tee >(cat > out)", "<(...)"),
        ("set -o pipefail", "set -o pipefail"),
        ("set -euo pipefail && make test", "set -o pipefail"),
        ("files=(one two)", "array assignment"),
    ],
)
def test_bash_only_constructs_are_named(command, construct):
    assert construct in (_bash_only_construct(command) or "")


@pytest.mark.parametrize(
    "command",
    [
        # A bash invocation is the documented escape hatch, so its payload is data.
        "bash -c 'if [[ -f marker ]]; then echo yes; fi'",
        'bash -c "set -euo pipefail; make test"',
        # Quoted arguments are data for some other program.
        "grep -n 'set -o pipefail' notes.md",
        "python3 -c \"print('[[ ]]')\"",
        'echo "a >(b"',
        # Command substitution and arithmetic are POSIX, not arrays.
        "out=$(ls -la)",
        "x=$((1 + 2)) && echo $x",
        # Parentheses, '<' and '>' inside arithmetic are operators, not anchors.
        "echo $((x=(1+2)*3))",
        "echo $((a<(b+c)))",
        "echo $((a>(b)))",
        "x=$(( (1 + 2) * 3 )) && echo $x",
        "echo $(( $(echo 1) + 2 ))",
        # Heredoc bodies and comments never reach the interpreter.
        "cat <<'EOF'\n[[ -f marker ]]\nEOF",
        "echo hi  # [[ not syntax",
        # Plain POSIX commands.
        "if [ -f marker ]; then echo yes; fi",
        "ls -la | grep foo",
    ],
)
def test_constructs_in_data_or_posix_contexts_are_not_flagged(command):
    assert _bash_only_construct(command) is None


# -- the tool description -------------------------------------------------------


def test_shell_description_states_the_interpreter():
    description = _shell_definition()["function"]["description"]

    assert "/bin/sh" in description
    assert "bash -c" in description


# -- refusal happens before approval -------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "construct"),
    [
        # Newlines, not ';' — the shell tool rejects semicolon chaining first.
        ("if [[ -f marker ]]\nthen echo yes\nfi", "[[ ]]"),
        ("set -euo pipefail && make test", "set -o pipefail"),
        ("files=(one two)", "array assignment"),
    ],
)
async def test_bash_only_construct_is_refused_before_approval(ctx, command, construct):
    with (
        patch("decafclaw.tools.shell_tools.check_shell_approval", new_callable=AsyncMock) as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, command)

    assert result.text.startswith("[error: bash-only syntax:")
    assert construct in result.text
    assert "/bin/sh" in result.text
    assert "bash -c" in result.text
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_bash_wrapper_is_not_refused(ctx):
    with (
        patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value={"approved": True},
        ) as approval,
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="yes"),
        ) as execute,
    ):
        result = await tool_shell(ctx, "bash -c 'if [[ -f marker ]]; then echo yes; fi'")

    assert result.text == "yes"
    approval.assert_awaited_once()
    execute.assert_awaited_once()


# -- parse failures name the interpreter and echo the command -------------------


@pytest.mark.asyncio
async def test_parse_failure_names_interpreter_and_command(ctx):
    if _sh_accepts_bash_c_for():
        pytest.skip("/bin/sh is bash (macOS): C-style for is no parse failure under it")
    command = "for ((i = 0; i < 2; i++)); do echo $i; done"

    result = await _execute_command(ctx, command)

    assert "/bin/sh" in result.text
    assert "bash -c" in result.text
    assert command in result.text


@pytest.mark.asyncio
async def test_parse_failure_names_interpreter_on_handoff_path(ctx):
    """The auto-background path builds its own result and needs the same note."""
    ctx.config.shell.foreground_wait_budget_sec = 5.0
    command = "echo ${value^^}"
    Path(ctx.config.workspace_path).mkdir(parents=True, exist_ok=True)

    with patch(
        "decafclaw.tools.shell_tools.check_shell_approval",
        new_callable=AsyncMock,
        return_value={"approved": True},
    ):
        result = await tool_shell(ctx, command)

    assert "/bin/sh" in result.text
    assert "bash -c" in result.text
    assert command in result.text
    await bg_tools.shutdown()


@pytest.mark.asyncio
async def test_bad_substitution_names_interpreter(ctx):
    result = await _execute_command(ctx, "echo ${value^^}")

    assert "/bin/sh" in result.text
    assert "echo ${value^^}" in result.text


@pytest.mark.asyncio
async def test_ordinary_failure_does_not_claim_a_parse_error(ctx):
    result = await _execute_command(ctx, "exit 3")

    assert "[exit code: 3]" in result.text
    assert "/bin/sh" not in result.text
    assert "bash -c" not in result.text


@pytest.mark.asyncio
async def test_program_syntax_error_is_not_blamed_on_the_shell(ctx):
    """A program's own "syntax error" output is not a /bin/sh parse failure."""
    result = await _execute_command(ctx, "echo 'syntax error at or near \"selec 1\"' >&2 && false")

    assert "could not parse" not in result.text
    assert "bash -c" not in result.text


@pytest.mark.asyncio
async def test_success_has_no_parse_note(ctx):
    result = await _execute_command(ctx, "echo hello")

    assert result.text.strip() == "hello"
    assert "bash -c" not in result.text
