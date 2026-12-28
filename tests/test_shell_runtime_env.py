"""The shell tool must not hand DecafClaw's own virtualenv to child processes.

A child that inherits the daemon's ``VIRTUAL_ENV`` makes ``uv`` warn about a
mismatched "current Python environment" and can resolve packages or binaries
from the daemon's venv instead of the project's (#2849).
"""

import os
import sys
from pathlib import Path

import pytest

from decafclaw.skills.background.tools import BackgroundJobManager
from decafclaw.tools.shell_env import sanitize_runtime_env, shell_child_env
from decafclaw.tools.shell_tools import _execute_command

# These tests only mean something when the interpreter is inside a virtualenv,
# which is how DecafClaw is deployed. Outside one there is no runtime venv to
# hide, so the helper is a no-op by design.
_venv_prefix = Path(sys.prefix) if Path(sys.prefix) != Path(sys.base_prefix) else None
needs_venv = pytest.mark.skipif(_venv_prefix is None, reason="interpreter is not in a virtualenv")


def _env(**overrides):
    base = {"HOME": "/home/x", "PATH": "/usr/bin:/bin"}
    base.update(overrides)
    return base


def test_other_virtualenv_is_left_alone():
    """Only the runtime's own venv is ours to hide."""
    env = _env(VIRTUAL_ENV="/home/x/projects/site/.venv", PATH="/home/x/projects/site/.venv/bin:/usr/bin")
    cleaned = sanitize_runtime_env(env)
    assert cleaned["VIRTUAL_ENV"] == "/home/x/projects/site/.venv"
    assert "/home/x/projects/site/.venv/bin" in cleaned["PATH"]


@needs_venv
def test_runtime_venv_vars_are_removed():
    env = _env(
        VIRTUAL_ENV=str(_venv_prefix),
        PYTHONHOME=str(_venv_prefix),
        PATH=f"{_venv_prefix / 'bin'}{os.pathsep}/usr/bin",
    )
    cleaned = sanitize_runtime_env(env)

    assert "VIRTUAL_ENV" not in cleaned
    assert "PYTHONHOME" not in cleaned
    assert str(_venv_prefix / "bin") not in cleaned["PATH"].split(os.pathsep)
    assert "/usr/bin" in cleaned["PATH"].split(os.pathsep)
    assert cleaned["HOME"] == "/home/x"


@needs_venv
def test_callers_explicit_override_still_wins():
    """The shell child env is built from a sanitized base; overrides land after."""
    base = sanitize_runtime_env(_env(VIRTUAL_ENV=str(_venv_prefix)))
    assert "VIRTUAL_ENV" not in base

    explicit = {**base, "VIRTUAL_ENV": "/home/x/projects/site/.venv"}
    assert explicit["VIRTUAL_ENV"] == "/home/x/projects/site/.venv"


@needs_venv
def test_shell_child_env_names_the_workspace():
    env = shell_child_env("/tmp/workspace")
    assert env["DECAFCLAW_WORKSPACE"] == "/tmp/workspace"
    assert "VIRTUAL_ENV" not in env


@pytest.mark.asyncio
@needs_venv
async def test_execute_command_child_cannot_see_runtime_venv(ctx, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", str(_venv_prefix))
    ws = Path(ctx.config.workspace_path)
    ws.mkdir(parents=True, exist_ok=True)

    result = await _execute_command(ctx, 'echo "${VIRTUAL_ENV:-unset}"')

    assert result.text.strip() == "unset"


@pytest.mark.asyncio
@needs_venv
async def test_background_job_cannot_see_runtime_venv(tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", str(_venv_prefix))
    manager = BackgroundJobManager()
    job = await manager.start('echo "${VIRTUAL_ENV:-unset}"', cwd=str(tmp_path))

    assert job.reader_task is not None
    await job.reader_task

    stdout = "".join(job.stdout_buffer)
    assert "unset" in stdout
    await manager.cleanup_all()
