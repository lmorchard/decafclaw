"""Tests for scripts/run_dev.py — the `make run-dev` worktree launcher (#1096).

The script is exercised end-to-end as a subprocess against throwaway git
checkouts in tmp_path (the same pattern as test_npm_policy.py). The app
launch is intercepted with a fake `uv` on PATH that prints the arguments
and environment it received and exits, so no real app process is started.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_DEV = REPO_ROOT / "scripts" / "run_dev.py"

# Fake `uv`: prints its args and the env run-dev must have set, then exits.
FAKE_UV = """#!/bin/bash
echo "STUB_UV_CALLED $*"
env | grep -E '^(DATA_HOME|MATTERMOST_ENABLED|EMAIL_ENABLED|NOTIFICATIONS_CHANNELS_MATTERMOST_DM_ENABLED|HEARTBEAT_INTERVAL|HTTP_ENABLED|HTTP_PORT)=' | sort
"""


def git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def run_script(cwd: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(RUN_DEV)],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


STOP_DEV = REPO_ROOT / "scripts" / "stop_dev.py"


def run_stop_script(
    cwd: Path,
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    cmd = [sys.executable, str(STOP_DEV)]
    if args:
        cmd.extend(args)
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env, timeout=60)


@pytest.fixture
def main_clone(tmp_path: Path) -> Path:
    """A throwaway primary git checkout (no worktrees)."""
    root = tmp_path / "main"
    root.mkdir()
    git(["-c", "init.defaultBranch=main", "init"], root)
    (root / "README.md").write_text("probe", encoding="utf-8")
    git(["add", "."], root)
    git(["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "init"], root)
    return root


def add_worktree(main_root: Path, tmp_path: Path) -> Path:
    """Add a detached linked worktree of the throwaway checkout."""
    worktree = tmp_path / "worktree"
    git(["worktree", "add", "--detach", str(worktree)], main_root)
    return worktree


def add_fake_uv(tmp_path: Path) -> dict[str, str]:
    """Put a fake `uv` executable first on PATH; return the env override."""
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    stub = stub_dir / "uv"
    stub.write_text(FAKE_UV, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return {"PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}"}


def seed_main_clone_config(main_root: Path) -> Path:
    """Create the main clone's data/decafclaw/config.json seed source."""
    agent_dir = main_root / "data" / "decafclaw"
    agent_dir.mkdir(parents=True)
    config = agent_dir / "config.json"
    config.write_text('{"default_model": "probe-model"}', encoding="utf-8")
    return config


def test_refuses_to_run_from_main_clone(main_clone: Path):
    result = run_script(main_clone)
    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "refusing" in combined
    assert "main clone" in combined
    assert not (main_clone / "data-dev").exists()


def test_not_a_git_checkout(tmp_path: Path):
    bare = tmp_path / "notgit"
    bare.mkdir()
    result = run_script(bare)
    assert result.returncode == 1
    assert "not a git checkout" in result.stdout + result.stderr


def test_seeds_config_and_launches_with_disabled_transports(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    source = seed_main_clone_config(main_clone)
    (source.parent / "web_tokens.json").write_text('{"t": "x"}', encoding="utf-8")
    # A stale DATA_HOME in the worktree .env must not win over the seeded one.
    (worktree / ".env").write_text("DATA_HOME=/stale/should/not/win\nHTTP_PORT=18881\n", encoding="utf-8")

    result = run_script(worktree, add_fake_uv(tmp_path))

    assert result.returncode == 0, result.stdout + result.stderr
    seeded = worktree / "data-dev" / "decafclaw" / "config.json"
    assert seeded.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    seeded_tokens = worktree / "data-dev" / "decafclaw" / "web_tokens.json"
    assert seeded_tokens.read_text(encoding="utf-8") == '{"t": "x"}'

    out = result.stdout
    assert "STUB_UV_CALLED run decafclaw" in out
    assert f"DATA_HOME={worktree / 'data-dev'}" in out
    assert "MATTERMOST_ENABLED=false" in out
    assert "EMAIL_ENABLED=false" in out
    assert "NOTIFICATIONS_CHANNELS_MATTERMOST_DM_ENABLED=false" in out
    # Heartbeat is excised (#2350): run-dev must not seed HEARTBEAT_INTERVAL.
    assert "HEARTBEAT_INTERVAL" not in out
    assert "HTTP_ENABLED=true" in out
    assert "HTTP_PORT=18881" in out


def test_seed_runs_once_and_does_not_overwrite(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    (worktree / ".env").write_text("HTTP_PORT=18882\n", encoding="utf-8")
    extra = add_fake_uv(tmp_path)

    first = run_script(worktree, extra)
    assert first.returncode == 0, first.stdout + first.stderr

    seeded = worktree / "data-dev" / "decafclaw" / "config.json"
    seeded.write_text("user-modified", encoding="utf-8")

    second = run_script(worktree, extra)
    assert second.returncode == 0, second.stdout + second.stderr
    assert seeded.read_text(encoding="utf-8") == "user-modified"
    assert "already seeded" in second.stdout


def test_missing_seed_source_fails_cleanly(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    (worktree / ".env").write_text("HTTP_PORT=18883\n", encoding="utf-8")
    result = run_script(worktree, add_fake_uv(tmp_path))
    assert result.returncode == 1
    combined = result.stdout + result.stderr
    assert "seed source not found" in combined
    assert not (worktree / "data-dev").exists()


def test_port_falls_back_to_default_without_env_file(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    result = run_script(worktree, add_fake_uv(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HTTP_PORT=18880" in result.stdout
    assert "no .env in the worktree root" in result.stderr


def test_port_from_quoted_env_value(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    (worktree / ".env").write_text('HTTP_PORT="18900"\n', encoding="utf-8")
    result = run_script(worktree, add_fake_uv(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HTTP_PORT=18900" in result.stdout


def test_invalid_port_falls_back_to_default(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    (worktree / ".env").write_text("HTTP_PORT=not-a-port\n", encoding="utf-8")
    result = run_script(worktree, add_fake_uv(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HTTP_PORT=18880" in result.stdout


def test_agent_id_follows_bootstrap_env(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    agent_dir = main_clone / "data" / "custom-agent"
    agent_dir.mkdir(parents=True)
    config = agent_dir / "config.json"
    config.write_text('{"agent": {"id": "custom-agent"}}', encoding="utf-8")
    (worktree / ".env").write_text("HTTP_PORT=18884\n", encoding="utf-8")

    result = run_script(worktree, {**add_fake_uv(tmp_path), "AGENT_ID": "custom-agent"})

    assert result.returncode == 0, result.stdout + result.stderr
    seeded = worktree / "data-dev" / "custom-agent" / "config.json"
    assert seeded.read_text(encoding="utf-8") == config.read_text(encoding="utf-8")
    assert f"DATA_HOME={worktree / 'data-dev'}" in result.stdout


def test_agent_id_from_worktree_env_file(main_clone: Path, tmp_path: Path):
    # The app reads AGENT_ID after load_dotenv(), so a .env value must steer the seed too.
    worktree = add_worktree(main_clone, tmp_path)
    agent_dir = main_clone / "data" / "dotenv-agent"
    agent_dir.mkdir(parents=True)
    config = agent_dir / "config.json"
    config.write_text('{"agent": {"id": "dotenv-agent"}}', encoding="utf-8")
    (worktree / ".env").write_text("AGENT_ID=dotenv-agent\nHTTP_PORT=18885\n", encoding="utf-8")

    env = add_fake_uv(tmp_path)
    result = run_script(worktree, env)

    assert result.returncode == 0, result.stdout + result.stderr
    seeded = worktree / "data-dev" / "dotenv-agent" / "config.json"
    assert seeded.read_text(encoding="utf-8") == config.read_text(encoding="utf-8")


def test_web_tokens_seed_created_once_and_not_overwritten(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    source = seed_main_clone_config(main_clone)
    (source.parent / "web_tokens.json").write_text('{"t": "x"}', encoding="utf-8")
    (worktree / ".env").write_text("HTTP_PORT=18886\n", encoding="utf-8")
    extra = add_fake_uv(tmp_path)

    first = run_script(worktree, extra)
    assert first.returncode == 0, first.stdout + first.stderr
    seeded_tokens = worktree / "data-dev" / "decafclaw" / "web_tokens.json"
    assert seeded_tokens.read_text(encoding="utf-8") == '{"t": "x"}'

    seeded_tokens.write_text('{"u": "lmorchard"}', encoding="utf-8")
    second = run_script(worktree, extra)
    assert second.returncode == 0, second.stdout + second.stderr
    assert seeded_tokens.read_text(encoding="utf-8") == '{"u": "lmorchard"}'
    assert "already seeded" in second.stdout


def test_missing_web_tokens_seed_source_warns_and_skips(main_clone: Path, tmp_path: Path):
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    (worktree / ".env").write_text("HTTP_PORT=18887\n", encoding="utf-8")
    result = run_script(worktree, add_fake_uv(tmp_path))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no web tokens seed source" in result.stderr
    assert (worktree / "data-dev" / "decafclaw" / "config.json").is_file()


def _spawn_sleepy() -> subprocess.Popen:
    """Spawn a short-lived python child for stop-dev liveness tests."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_run_dev_writes_pidfile(main_clone: Path, tmp_path: Path):
    """`make run-dev` writes the launched pid to the worktree-local data-dev/.pid (#1208)."""
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    result = run_script(worktree, add_fake_uv(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    pidfile = worktree / "data-dev" / ".pid"
    assert pidfile.is_file()
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    assert pid > 0


def test_stop_dev_missing_pidfile_noop(main_clone: Path, tmp_path: Path):
    """`make stop-dev` with no pidfile -> clear no-op, exit 0 (never a port scan)."""
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    result = run_stop_script(worktree, add_fake_uv(tmp_path), ["--pidfile", str(worktree / "data-dev" / ".pid")])
    assert result.returncode == 0
    combined = result.stdout + result.stderr
    assert "nothing to stop" in combined


def test_stop_dev_dead_pid_noop(main_clone: Path, tmp_path: Path):
    """`make stop-dev` with a dead pid -> clear no-op, exit 0."""
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    child = _spawn_sleepy()
    child.kill()
    child.wait(timeout=30)
    pidfile = worktree / "data-dev" / ".pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(f"{child.pid}\n", encoding="utf-8")
    result = run_stop_script(worktree, add_fake_uv(tmp_path), ["--pidfile", str(pidfile)])
    assert result.returncode == 0
    combined = result.stdout + result.stderr
    assert "not running" in combined


def test_stop_dev_stops_live_pid(main_clone: Path, tmp_path: Path):
    """`make stop-dev` SIGTERMs the live pid from the pidfile and waits for exit."""
    worktree = add_worktree(main_clone, tmp_path)
    seed_main_clone_config(main_clone)
    child = _spawn_sleepy()
    pidfile = worktree / "data-dev" / ".pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(f"{child.pid}\n", encoding="utf-8")
    result = run_stop_script(worktree, add_fake_uv(tmp_path), ["--pidfile", str(pidfile), "--stop-timeout", "5"])
    assert result.returncode == 0, result.stdout + result.stderr
    child.wait(timeout=30)
