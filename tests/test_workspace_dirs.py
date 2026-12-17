"""Startup creates the agent-writable profile directory (#2573 follow-up)."""

import shutil

from decafclaw import ensure_workspace_dirs


def test_ensure_workspace_dirs_creates_agents(config):
    shutil.rmtree(config.workspace_path, ignore_errors=True)

    ensure_workspace_dirs(config)

    assert config.workspace_path.is_dir()
    assert (config.workspace_path / "agents").is_dir()
    assert (config.workspace_path / "agents" / "drafts").is_dir()


def test_ensure_workspace_dirs_is_idempotent(config):
    ensure_workspace_dirs(config)
    (config.workspace_path / "agents" / "existing.md").write_text("keep")

    ensure_workspace_dirs(config)

    assert (config.workspace_path / "agents" / "existing.md").read_text() == "keep"
