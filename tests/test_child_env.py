"""The environment the runtime hands to commands it spawns on the user's behalf.

A daemon running from its own ``.venv`` must not leak that virtualenv into
workspace commands: ``uv run`` then warns on every invocation that the active
environment does not match the project's, and a command that trusts the active
environment can import the runtime's packages (#2849).
"""

import asyncio

import pytest

from decafclaw.child_env import RUNTIME_VENV_VARS, child_environ
from decafclaw.skills.background.tools import BackgroundJobManager


def test_strips_both_venv_markers():
    base = {
        "VIRTUAL_ENV": "/home/user/decafclaw/.venv",
        "VIRTUAL_ENV_PROMPT": "decafclaw",
        "PATH": "/home/user/decafclaw/.venv/bin:/usr/bin",
    }

    env = child_environ(base=base)

    assert "VIRTUAL_ENV" not in env
    assert "VIRTUAL_ENV_PROMPT" not in env
    # PATH is left alone: it is how the child finds its interpreter and tools,
    # and the mismatch this module prevents is driven by VIRTUAL_ENV alone.
    assert env["PATH"] == base["PATH"]


def test_keeps_everything_else():
    base = {"HOME": "/home/user", "DECAFCLAW_REPO": "/src/decafclaw", "LANG": "C.UTF-8"}

    assert child_environ(base=base) == base


def test_overrides_are_applied_last_so_an_explicit_venv_survives():
    """A caller that deliberately points the child at another virtualenv keeps
    it; only an inherited value is dropped."""
    base = {"VIRTUAL_ENV": "/home/user/decafclaw/.venv"}

    env = child_environ({"VIRTUAL_ENV": "/project/.venv"}, base=base)

    assert env["VIRTUAL_ENV"] == "/project/.venv"


def test_reads_the_process_environment_by_default(monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/home/user/decafclaw/.venv")
    monkeypatch.setenv("DECAFCLAW_WORKSPACE", "/home/user/workspace")

    env = child_environ()

    assert "VIRTUAL_ENV" not in env
    assert env["DECAFCLAW_WORKSPACE"] == "/home/user/workspace"


def test_the_stripped_names_are_the_documented_ones():
    # A guard on the constant itself: a future "just add PYTHONHOME" edit here
    # would silently widen what the runtime hides from every child.
    assert RUNTIME_VENV_VARS == ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")


# -- both spawn sites use it ------------------------------------------------
#
# These live here rather than beside their own suites because the code-health
# ratchet is shrink-only per file: a new file costs nothing, and two tests'
# worth of lines in ``test_background_tools.py`` would push it past its
# baseline for a change that belongs to neither.


def _capture_spawned_env(monkeypatch) -> dict:
    """Patch the spawn so the child environment is observable without a process."""
    captured: dict = {}
    real_exec = asyncio.create_subprocess_exec

    async def spy_exec(*args, **kwargs):
        captured["env"] = kwargs.get("env")
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy_exec)
    return captured


@pytest.mark.asyncio
async def test_a_background_job_started_without_an_env_is_sanitized(tmp_path, config, monkeypatch):
    """``shell_background_start`` passes no env, so this is the path a
    backgrounded command actually takes."""
    monkeypatch.setenv("VIRTUAL_ENV", "/home/user/decafclaw/.venv")
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "decafclaw")
    captured = _capture_spawned_env(monkeypatch)

    manager = BackgroundJobManager()
    try:
        await manager.start("true", cwd=str(tmp_path), config=config, conv_id="conv-env")
        assert captured["env"] is not None
        assert "VIRTUAL_ENV" not in captured["env"]
        assert "VIRTUAL_ENV_PROMPT" not in captured["env"]
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_a_background_job_keeps_an_explicit_virtualenv(tmp_path, config, monkeypatch):
    """A caller that names a virtualenv for the child keeps it: only an
    inherited value is dropped, an explicit one is a decision."""
    monkeypatch.setenv("VIRTUAL_ENV", "/home/user/decafclaw/.venv")
    captured = _capture_spawned_env(monkeypatch)

    manager = BackgroundJobManager()
    try:
        await manager.start(
            "true",
            cwd=str(tmp_path),
            config=config,
            conv_id="conv-env-explicit",
            env={"VIRTUAL_ENV": "/project/.venv", "DECAFCLAW_WORKSPACE": str(tmp_path)},
        )
        assert captured["env"]["VIRTUAL_ENV"] == "/project/.venv"
    finally:
        await manager.cleanup_all()
