"""Inline-code transport for the shell tool (#2082).

Quoting is the wrong transport for source text: an escape chosen on the way in
can be one the target language cannot read, so a correct one-liner fails with a
``SyntaxError`` that blames the caller's source. ``shell(code=..., interpreter=
...)`` writes the payload to a temp file and executes it directly; the command
path refuses the two deterministic hazards (mangled escapes, and ``python -c``
resolving an interpreter that imports an installed ``decafclaw``).
"""

import shlex
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import decafclaw
from decafclaw.media import ToolResult, ToolStatus
from decafclaw.tools import shell_tools
from decafclaw.tools.shell_tools import tool_shell


def _workspace(ctx) -> Path:
    ws = Path(ctx.config.workspace_path)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


class _Approved:
    """Patch the approval gate with an explicit verdict."""

    def __init__(self, **result):
        self.result = {"approved": True, **result}
        self.mock = None

    def __enter__(self):
        patcher = patch(
            "decafclaw.tools.shell_tools.check_shell_approval",
            new_callable=AsyncMock,
            return_value=self.result,
        )
        self.mock = patcher.start()
        self._patcher = patcher
        return self.mock

    def __exit__(self, *exc):
        self._patcher.stop()
        return False


# -- code path: payload fidelity ------------------------------------------------


@pytest.mark.asyncio
async def test_code_payload_survives_nested_quotes(ctx, monkeypatch):
    """The exact failure from the issue: an f-string with a quoted subscript."""
    _workspace(ctx)
    monkeypatch.setenv("LINKDING_TOKEN", "abc123")
    code = "import os\nenv = os.environ\nprint(f\"Token {env['LINKDING_TOKEN']}\")"

    with _Approved() as approval:
        result = await tool_shell(ctx, code=code, interpreter="python3")

    assert "Token abc123" in result.text
    assert "SyntaxError" not in result.text
    # The human approves the source itself, not an opaque temp-file path.
    approved_command = approval.call_args.kwargs.get("command") or approval.call_args.args[1]
    assert code in approved_command
    assert approved_command.startswith("python3 - <<'")


def test_code_approval_subject_does_not_name_the_out_of_workspace_venv(ctx):
    """The venv redirect must not fire on the code path (#2082).

    The project venv lives outside the agent workspace; naming its absolute
    path in a command routes approval to the ``uv run`` redirect instead. The
    approval subject names the interpreter, and execution resolves the path.
    """
    from decafclaw.security_monitor import venv_executable_path

    rendered = shell_tools._render_code_command("python3", "print('x')")
    assert rendered.startswith("python3 - <<'DECAFCLAW_CODE'\nprint('x')\n")
    assert shell_tools.sys.executable not in rendered
    assert venv_executable_path(rendered, ctx.config.workspace_path) is None


@pytest.mark.asyncio
async def test_code_payload_runs_under_the_project_interpreter(ctx):
    """`code` always imports this checkout, never an installed package."""
    _workspace(ctx)

    with _Approved():
        result = await tool_shell(ctx, code="import decafclaw; print(decafclaw.__file__)")

    assert Path(result.text.strip()).resolve() == Path(decafclaw.__file__).resolve()


@pytest.mark.asyncio
async def test_code_payload_preserves_backslashes_and_newlines(ctx):
    _workspace(ctx)
    code = 'print("a\\\\x27")\nprint("second line")'

    with _Approved():
        result = await tool_shell(ctx, code=code)

    assert "a\\x27" in result.text
    assert "second line" in result.text


@pytest.mark.asyncio
async def test_code_payload_is_written_to_a_temp_file_and_removed(ctx):
    _workspace(ctx)
    code = "print('from the temp file')"
    seen: dict = {}

    async def _fake_execute(ctx, command, timeout=None, cwd=None):
        interpreter, script = shlex.split(command)
        seen["interpreter"] = interpreter
        seen["path"] = Path(script)
        seen["code"] = Path(script).read_text()
        return ToolResult(text="ok")

    with _Approved(), patch("decafclaw.tools.shell_tools._execute_command", side_effect=_fake_execute):
        result = await tool_shell(ctx, code=code, interpreter="python3")

    assert result.text == "ok"
    assert seen["code"] == code
    assert seen["interpreter"] == shell_tools.sys.executable
    assert not seen["path"].exists()
    assert seen["path"].suffix == ".py"


@pytest.mark.asyncio
async def test_code_payload_supports_bash(ctx):
    _workspace(ctx)

    with _Approved():
        result = await tool_shell(ctx, code='echo "hello from bash"', interpreter="bash")

    assert "hello from bash" in result.text


# -- code path: validation ------------------------------------------------------


@pytest.mark.asyncio
async def test_code_and_command_are_mutually_exclusive(ctx):
    _workspace(ctx)
    with _Approved() as approval:
        result = await tool_shell(ctx, command="echo hi", code="print('hi')")
    assert result.text.startswith("[error:")
    assert "not both" in result.text
    approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_neither_command_nor_code_is_rejected(ctx):
    _workspace(ctx)
    with _Approved() as approval:
        result = await tool_shell(ctx)
    assert result.text.startswith("[error:")
    assert "code" in result.text
    approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsupported_interpreter_is_rejected(ctx):
    _workspace(ctx)
    with _Approved() as approval:
        result = await tool_shell(ctx, code="print(1)", interpreter="perl")
    assert result.text.startswith("[error:")
    assert "perl" in result.text
    assert "bash" in result.text
    approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_code_payload_is_refused_in_read_only_mode(ctx):
    _workspace(ctx)
    ctx.tools.read_only = True
    try:
        with _Approved() as approval:
            result = await tool_shell(ctx, code="print(1)")
    finally:
        ctx.tools.read_only = False
    assert result.text.startswith("[error:")
    assert "read-only" in result.text
    approval.assert_not_awaited()


@pytest.mark.asyncio
async def test_intact_heredoc_runs_in_full(ctx):
    """Acceptance check: a heredoc that arrives intact is not truncated.

    Heredoc truncation reported in #2082 comes from the transport, not this
    layer: the whole command string reaches ``/bin/sh -c`` and the body runs to
    its delimiter. #2081 owns the shell execution contract around this.
    """
    _workspace(ctx)
    command = "python3 - <<'PY'\nimport json\nprint(json.dumps({'a': 'b'}))\nPY"

    with _Approved():
        result = await tool_shell(ctx, command)

    assert '{"a": "b"}' in result.text


# -- command path: deterministic pre-flight ------------------------------------


@pytest.mark.asyncio
async def test_mangled_escape_in_python_c_is_refused_before_approval(ctx):
    _workspace(ctx)
    command = "python3 -c \"env = {'T': 'abc'}; print(f\\\"Token {env[\\x27T\\x27]}\\\")\""

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, command)

    assert result.text.startswith("[error:")
    assert "\\x27" in result.text
    assert "code=" in result.text
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_legitimate_string_escape_is_not_refused(ctx):
    """A deliberate `\\x27` inside a Python string literal is valid Python."""
    _workspace(ctx)
    command = r"""python3 -c "print('\x27')" """.strip()

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, command)

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_python_c_with_foreign_interpreter_is_refused(ctx, monkeypatch):
    """`python3 -c` that would import the wrong package names the right one."""
    _workspace(ctx)
    project_python = "/opt/project/.venv/bin/python"
    monkeypatch.setattr(shell_tools, "sys", types.SimpleNamespace(executable=project_python))
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: "/usr/bin/python3" if name == "python3" else None)

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, 'python3 -c "import decafclaw; print(decafclaw.__file__)"')

    assert result.text.startswith("[error:")
    assert "/usr/bin/python3" in result.text
    assert project_python in result.text
    assert "code=" in result.text
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_python_c_with_project_interpreter_is_allowed(ctx, monkeypatch):
    _workspace(ctx)
    monkeypatch.setattr(
        shell_tools.shutil, "which", lambda name: shell_tools.sys.executable if name == "python3" else None
    )

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, 'python3 -c "import decafclaw; print(decafclaw.__file__)"')

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_explicit_project_interpreter_is_allowed(ctx, monkeypatch):
    """The refusal names `<sys.executable> -c`; that form must not be refused."""
    _workspace(ctx)
    project_python = "/opt/project/.venv/bin/python"
    monkeypatch.setattr(shell_tools, "sys", types.SimpleNamespace(executable=project_python))
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: "/usr/bin/python3" if name == "python3" else None)

    command = f"{project_python} -c 'import decafclaw; print(decafclaw.__file__)'"
    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, command)

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_uv_run_python_c_is_allowed(ctx, monkeypatch):
    """`uv run python -c` runs the project environment, so it is not the hazard."""
    _workspace(ctx)
    monkeypatch.setattr(shell_tools, "sys", types.SimpleNamespace(executable="/opt/project/.venv/bin/python"))
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: "/usr/bin/python3" if name == "python3" else None)

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, "uv run python -c 'import decafclaw; print(decafclaw.__file__)'")

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_decafclaw_path_argument_is_not_a_package_import(ctx, monkeypatch):
    """A path containing `decafclaw` is not `import decafclaw`."""
    _workspace(ctx)
    monkeypatch.setattr(shell_tools, "sys", types.SimpleNamespace(executable="/opt/project/.venv/bin/python"))
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: "/usr/bin/python3" if name == "python3" else None)

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, "python3 -c 'print(\"/opt/project/decafclaw/README.md\")'")

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_named_interpreter_is_the_one_resolved(ctx, monkeypatch):
    """`python -c` resolves `python`, not whatever `python3` points at."""
    _workspace(ctx)
    paths = {"python3": "/opt/project/.venv/bin/python", "python": "/usr/bin/python"}
    monkeypatch.setattr(shell_tools, "sys", types.SimpleNamespace(executable="/opt/project/.venv/bin/python"))
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: paths.get(name))

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, "python -c 'import decafclaw; print(1)'")

    assert result.text.startswith("[error:")
    assert "/usr/bin/python" in result.text
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_python_module_flag_with_config_is_not_the_code_flag(ctx):
    """`pytest -c` is not Python's `-c`; the pre-flight must not fire."""
    _workspace(ctx)

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, "python3 -m pytest -c pyproject.toml decafclaw/tests")

    assert result.text == "ok"
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_ordinary_python_c_one_liner_is_allowed(ctx):
    """The pre-flight must not remove working commands."""
    _workspace(ctx)

    with (
        _Approved(),
        patch(
            "decafclaw.tools.shell_tools._execute_command",
            new_callable=AsyncMock,
            return_value=ToolResult(text="ok"),
        ) as execute,
    ):
        result = await tool_shell(ctx, "python3 -c 'import json; print(json.dumps(1))'")

    assert result.text == "ok"
    execute.assert_awaited_once()


# -- code path: pre-flight shell-syntax detection (#2500) ------------------------
#
# The `code` path defaults to interpreter="python3". Agents that paste shell
# command lines into it — curl one-liners, `cd x && y` chains, heredocs —
# burned an execution turn on a SyntaxError that was preventable before
# dispatch. The pre-flight refuses those payloads before any subprocess runs,
# classifies them REFUSED so the circuit breaker does not count a working
# guard as a tool failure, and names the two fixes (`command=` or
# `interpreter="bash"`).


def _assert_refusal(result):
    assert isinstance(result.text, str)
    assert result.text.startswith("[error:")
    assert result.status == ToolStatus.REFUSED
    assert 'interpreter="bash"' in result.text
    assert "command=" in result.text


@pytest.mark.asyncio
async def test_curl_one_liner_under_python_default_is_refused(ctx):
    """The exact #2500 failure: a curl command line sent to the python3 default."""
    _workspace(ctx)
    code = "curl -s -o /dev/null -w '%{http_code}' https://example.com"

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code=code)

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_python_interpreter_refuses_shell_payload(ctx):
    """Naming python3 explicitly does not change the contract."""
    _workspace(ctx)

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code="git worktree remove .claude/worktrees/x", interpreter="python3")

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_heredoc_payload_is_refused(ctx):
    """A shell heredoc is not Python; running it would fail with SyntaxError."""
    _workspace(ctx)
    code = "python3 - <<'PY'\nimport json\nprint(json.dumps({'a': 'b'}))\nPY"

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code=code)

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_chained_commands_are_refused(ctx):
    """`&&`/`||` chaining is shell syntax Python cannot tokenize."""
    _workspace(ctx)

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code="cd /tmp && ls")

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_javascript_payload_is_refused(ctx):
    """A JS behavioral test under the python3 default is a language mismatch."""
    _workspace(ctx)
    code = "const x = 5;\nconsole.log(x);"

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code=code)

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_leading_cd_is_refused_even_though_python_parses_it(ctx):
    """`cd /tmp` compiles as Python (division of two names); it is still a command.

    Without the leading-word scan this payload would run and die with
    ``NameError: name 'cd' is not defined`` — a burned turn, just a different
    one. The refusal names the same two fixes.
    """
    _workspace(ctx)

    with (
        _Approved() as approval,
        patch("decafclaw.tools.shell_tools._execute_command", new_callable=AsyncMock) as execute,
    ):
        result = await tool_shell(ctx, code="cd /tmp")

    _assert_refusal(result)
    approval.assert_not_awaited()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_valid_python_bitwise_operators_are_not_refused(ctx):
    """False-positive guard: `|`, `>>`, and `<<` are valid Python operators."""
    _workspace(ctx)

    with _Approved():
        result = await tool_shell(ctx, code="print(1 | 2)\nprint(8 >> 1)\nprint(1 << 3)")

    assert "3" in result.text
    assert "4" in result.text
    assert "8" in result.text


@pytest.mark.asyncio
async def test_command_word_as_python_call_or_assignment_is_not_refused(ctx):
    """A command-named function or variable is Python's own syntax, not a command."""
    _workspace(ctx)
    code = "def curl(url):\n    return url\n\n\ngit = 3\nprint(curl('x'), git)"

    with _Approved():
        result = await tool_shell(ctx, code=code)

    assert "x 3" in result.text


@pytest.mark.asyncio
async def test_shell_words_inside_strings_are_not_refused(ctx):
    """Shell text carried as data (a string literal) must not trigger the guard."""
    _workspace(ctx)
    code = 'msg = "cd /tmp && ls"\nprint(msg)'

    with _Approved():
        result = await tool_shell(ctx, code=code)

    assert "cd /tmp && ls" in result.text


@pytest.mark.asyncio
async def test_bash_interpreter_payload_is_not_refused(ctx):
    """The refusal is python-specific: a payload Python cannot parse still runs under bash."""
    _workspace(ctx)

    with _Approved():
        result = await tool_shell(ctx, code="echo done || echo failed", interpreter="bash")

    assert "done" in result.text


@pytest.mark.asyncio
async def test_python_payload_with_trailing_shell_comment_runs(ctx):
    """A comment naming a command is data; the payload still runs."""
    _workspace(ctx)
    code = "print('ok')\n# curl -s https://example.com"

    with _Approved():
        result = await tool_shell(ctx, code=code)

    assert "ok" in result.text
