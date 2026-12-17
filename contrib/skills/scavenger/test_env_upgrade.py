"""Unit tests for in-place container upgrades (#2627).

``env_upgrade`` swaps the image of a live ``kind="container"`` environment:
it removes only ``scavenger-env-<env_id>`` and relaunches it against the
existing ``scavenger-vol-<env_id>`` volume, so /workspace (clones, worktrees,
caches) survives and the controller-side env_vars store keeps working without
re-seeding.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import EnvReservation, HostConfig, env_upgrade, load_leases


@pytest.fixture
def mock_fleet() -> Dict[str, HostConfig]:
    return {
        "box": HostConfig(name="box", ssh_alias="scavenger-box", engine="podman", arch="x86_64"),
    }


class FakeSSH:
    """Stands in for run_ssh: records every command, answers by substring.

    ``responses`` maps a command substring to ``(returncode, stdout)``; the
    first match wins and unmatched commands succeed with empty output.
    """

    def __init__(self, responses: Optional[Dict[str, Tuple[int, str]]] = None):
        self.commands: List[str] = []
        self.responses = responses or {}

    def __call__(self, alias, command, timeout=15, capture=True):
        self.commands.append(command)
        for needle, (rc, out) in self.responses.items():
            if needle in command:
                return subprocess.CompletedProcess(["ssh"], rc, out, "")
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    def issued(self, needle: str) -> List[str]:
        return [c for c in self.commands if needle in c]


def seed_lease(
    env_id: str = "e1",
    kind: str = "container",
    host: str = "box",
    image: Optional[str] = "node:22",
    expires_at: Optional[float] = None,
    created_at: float = 1000.0,
) -> EnvReservation:
    res = EnvReservation(
        env_id=env_id,
        host=host,
        kind=kind,
        created_at=created_at,
        expires_at=expires_at if expires_at is not None else time.time() + 3600,
        ttl_seconds=3600,
        container_name=f"scavenger-env-{env_id}" if kind == "container" else None,
        volume_name=f"scavenger-vol-{env_id}" if kind == "container" else None,
        image=image,
    )

    def record(leases: Dict[str, EnvReservation]) -> None:
        leases[env_id] = res

    sc.update_leases(record)
    return res


def run_command(ssh: FakeSSH) -> str:
    """The single `run` command issued by an upgrade, for argv assertions."""
    runs = ssh.issued(" run ")
    assert len(runs) == 1, f"expected exactly one run command, got {runs}"
    return runs[0]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_bg_job_names_flags_only_non_idle_processes():
    out = "  1 sleep\n 42 node\n  7 sh\n  9 ps\nPID CMD\n\n"
    assert sc._bg_job_names(out) == ["node"]


def test_bg_job_names_empty_output_is_not_busy():
    assert sc._bg_job_names("") == []
    assert sc._bg_job_names("  1 sleep\n  2 sleep\n") == []


def test_container_image_args_argv():
    host = HostConfig(name="box", ssh_alias="scavenger-box", engine="docker")
    assert sc.container_image_args(host, "scavenger-env-e1") == [
        "docker",
        "inspect",
        "-f",
        "{{.Config.Image}}",
        "scavenger-env-e1",
    ]


# ---------------------------------------------------------------------------
# env_upgrade: image swap and volume preservation
# ---------------------------------------------------------------------------


def test_env_upgrade_swaps_image_in_place(mock_fleet):
    seed_lease(image="node:22")
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1", image="opencode-dev:new1")

    # Only the container is removed; the volume is never touched.
    assert ssh.issued("rm -f scavenger-env-e1"), ssh.commands
    assert not ssh.issued("volume rm"), ssh.commands
    # The new container runs the new image, attached to the existing volume.
    cmd = run_command(ssh)
    assert "opencode-dev:new1" in cmd
    assert "scavenger-vol-e1:/workspace" in cmd
    assert "sleep infinity" in cmd
    # The lease cache records the new image and keeps identity/creation time.
    cached = load_leases()["e1"]
    assert cached.image == "opencode-dev:new1"
    assert cached.created_at == 1000.0
    assert cached.container_name == "scavenger-env-e1"
    assert cached.volume_name == "scavenger-vol-e1"
    assert res.image == "opencode-dev:new1"


def test_env_upgrade_preserves_expiry_without_ttl(mock_fleet):
    seeded = seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1", image="img:x")
    assert res.expires_at == seeded.expires_at
    assert f"scavenger.expires_at={int(seeded.expires_at)}" in run_command(ssh)


def test_env_upgrade_ttl_resets_expiry_and_labels(mock_fleet):
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1", image="img:x", ttl="1h")
    assert res.ttl_seconds == 3600
    assert abs(res.expires_at - (time.time() + 3600)) < 5
    cmd = run_command(ssh)
    assert f"scavenger.expires_at={int(res.expires_at)}" in cmd
    assert f"scavenger.ttl_seconds=3600" in cmd
    # Creation time and env-id label are preserved across the upgrade.
    assert f"scavenger.created_at=1000" in cmd
    assert "scavenger.env_id=e1" in cmd


def test_env_upgrade_recipe_builds_then_swaps(mock_fleet, tmp_path):
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    (recipes / "myrecipe.Dockerfile").write_text("FROM alpine:latest\n")
    seed_lease(image="node:22")
    ssh = FakeSSH()
    ensure_calls: List[Tuple[str, str]] = []

    def fake_ensure(host, tag, dockerfile_path):
        ensure_calls.append((tag, dockerfile_path))
        # Record the build in the shared command log so ordering is observable.
        ssh.commands.append(f"ensure-image {tag}")

    with patch.object(sc, "run_ssh", ssh), patch.object(sc, "ensure_remote_image", fake_ensure):
        res = env_upgrade(mock_fleet, "e1", recipe="myrecipe", recipes_dir=str(recipes))

    assert len(ensure_calls) == 1
    tag = ensure_calls[0][0]
    assert tag.startswith("scavenger-recipe-myrecipe:")
    # The image is built before the old container is torn down.
    assert ssh.commands.index(f"ensure-image {tag}") < next(
        i for i, c in enumerate(ssh.commands) if "rm -f scavenger-env-e1" in c
    )
    assert tag in run_command(ssh)
    assert res.image == tag


def test_env_upgrade_script_recipe_is_rejected(mock_fleet, tmp_path):
    setup_dir = tmp_path / "setup-scripts"
    setup_dir.mkdir()
    (setup_dir / "mysetup.sh").write_text("#!/bin/sh\n")
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="script"):
            env_upgrade(mock_fleet, "e1", recipe="mysetup", recipes_dir=str(tmp_path))
    assert not ssh.issued("rm -f"), ssh.commands


def test_env_upgrade_image_falls_back_to_running_container(mock_fleet):
    seed_lease(image=None)
    ssh = FakeSSH({"Config.Image": (0, "opencode-dev:old\n")})
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1")
    assert res.image == "opencode-dev:old"
    assert "opencode-dev:old" in run_command(ssh)


def test_env_upgrade_without_any_image_source_errors(mock_fleet):
    seed_lease(image=None)
    ssh = FakeSSH({"Config.Image": (1, "")})
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="image="):
            env_upgrade(mock_fleet, "e1")
    assert not ssh.issued("rm -f"), ssh.commands


def test_env_upgrade_selinux_volume_suffix(mock_fleet):
    fleet = {"box": HostConfig(name="box", ssh_alias="scavenger-box", engine="podman", needs_selinux_z=True)}
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        env_upgrade(fleet, "e1", image="img:x")
    assert "scavenger-vol-e1:/workspace:Z" in run_command(ssh)


def test_env_upgrade_mem_and_cpus_override_host_defaults(mock_fleet):
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        env_upgrade(mock_fleet, "e1", image="img:x", mem_limit="32g", cpus=4)
    cmd = run_command(ssh)
    assert "--memory=32g" in cmd
    assert "--cpus=4" in cmd


def test_env_upgrade_mem_and_cpus_fall_back_to_host_defaults(mock_fleet):
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        env_upgrade(mock_fleet, "e1", image="img:x")
    cmd = run_command(ssh)
    assert "--memory=16g" in cmd
    assert "--cpus=8" in cmd


# ---------------------------------------------------------------------------
# env_upgrade: refusals
# ---------------------------------------------------------------------------


def test_env_upgrade_rejects_native_kind(mock_fleet):
    seed_lease(kind="native")
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="native"):
            env_upgrade(mock_fleet, "e1", image="img:x")
    assert ssh.commands == []


def test_env_upgrade_missing_env_errors(mock_fleet):
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="No active lease"):
            env_upgrade(mock_fleet, "e1", image="img:x")
    # A cache miss may list the hosts to rebuild the cache, but nothing is torn down.
    assert not ssh.issued("rm -f"), ssh.commands


def test_env_upgrade_expired_lease_errors(mock_fleet):
    seed_lease(expires_at=time.time() - 10)
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="No active lease"):
            env_upgrade(mock_fleet, "e1", image="img:x")
    assert not ssh.issued("rm -f"), ssh.commands


def test_env_upgrade_unknown_host_errors(mock_fleet):
    seed_lease(host="elsewhere")
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="Unknown host"):
            env_upgrade(mock_fleet, "e1", image="img:x")
    assert ssh.commands == []


def test_env_upgrade_rejects_unsafe_env_id(mock_fleet):
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError):
            env_upgrade(mock_fleet, "../escape", image="img:x")
    assert ssh.commands == []


def test_env_upgrade_refuses_active_background_job(mock_fleet):
    seed_lease()
    ssh = FakeSSH({"ps -e": (0, "  1 sleep\n 42 node\n  7 sh\n")})
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(RuntimeError, match="force=True"):
            env_upgrade(mock_fleet, "e1", image="img:x")
    # The refusal happens before any teardown.
    assert not ssh.issued("rm -f"), ssh.commands
    assert not ssh.issued(" run "), ssh.commands


def test_env_upgrade_force_upgrades_over_active_job(mock_fleet):
    seed_lease()
    ssh = FakeSSH({"ps -e": (0, "  1 sleep\n 42 node\n")})
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1", image="img:x", force=True)
    assert res.image == "img:x"
    assert not ssh.issued("ps -e"), "force=True must skip the job check entirely"
    assert "img:x" in run_command(ssh)


def test_env_upgrade_ps_failure_is_fail_open(mock_fleet):
    seed_lease()
    # An image without `ps` makes the exec fail; the upgrade must proceed.
    ssh = FakeSSH({"ps -e": (1, "")})
    with patch.object(sc, "run_ssh", ssh):
        res = env_upgrade(mock_fleet, "e1", image="img:x")
    assert res.image == "img:x"
    assert "img:x" in run_command(ssh)


# ---------------------------------------------------------------------------
# env_vars preservation (acceptance criterion: no re-seeding after upgrade)
# ---------------------------------------------------------------------------


def test_env_upgrade_preserves_controller_env_vars(mock_fleet):
    seed_lease()
    sc.save_env_vars("e1", {"API_KEY": "secret", "ENDPOINT": "http://box:8080"})
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        env_upgrade(mock_fleet, "e1", image="img:x")
    # The 0600 store is keyed by env_id and untouched by the upgrade, so the
    # next env_exec still receives the same variables.
    assert sc.load_env_vars("e1") == {"API_KEY": "secret", "ENDPOINT": "http://box:8080"}


# ---------------------------------------------------------------------------
# Tool layer
# ---------------------------------------------------------------------------


def test_tool_scavenger_env_upgrade_success(mock_fleet):
    from contrib.skills.scavenger import tools

    seed_lease()
    ssh = FakeSSH()
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        result = tools.scavenger_env_upgrade(MagicMock(), env_id="e1", image="opencode-dev:new1")
    assert "opencode-dev:new1" in result
    assert "preserved" in result
    assert "img:x" not in result


def test_tool_scavenger_env_upgrade_reports_errors(mock_fleet):
    from contrib.skills.scavenger import tools

    ssh = FakeSSH()
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        result = tools.scavenger_env_upgrade(MagicMock(), env_id="e1", image="img:x")
    assert result.startswith("Failed to upgrade environment:")
    assert "No active lease" in result


def test_tool_scavenger_env_upgrade_rejects_unsafe_id(mock_fleet):
    from contrib.skills.scavenger import tools

    ssh = FakeSSH()
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        result = tools.scavenger_env_upgrade(MagicMock(), env_id="bad id!")
    assert ssh.commands == []
    assert result  # an error string, never a bare success


def test_tool_scavenger_env_upgrade_rejects_bad_network(mock_fleet):
    from contrib.skills.scavenger import tools

    ssh = FakeSSH()
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        result = tools.scavenger_env_upgrade(MagicMock(), env_id="e1", network="host")
    assert "Invalid network" in result
    assert ssh.commands == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_fleet(tmp_path) -> str:
    path = tmp_path / "fleet.json"
    path.write_text(json.dumps({"hosts": [{"name": "box", "ssh_alias": "scavenger-box"}]}))
    return str(path)


def test_cli_env_upgrade_prints_json(tmp_path, capsys):
    cfg = _write_fleet(tmp_path)
    seed_lease()
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        code = sc.main(["--config", cfg, "env-upgrade", "e1", "--image", "opencode-dev:new1"])
    out = capsys.readouterr().out
    assert code == 0
    data = json.loads(out)
    assert data["image"] == "opencode-dev:new1"
    assert data["env_id"] == "e1"


def test_cli_env_upgrade_missing_env_fails_nonzero(tmp_path, capsys):
    cfg = _write_fleet(tmp_path)
    ssh = FakeSSH()
    with patch.object(sc, "run_ssh", ssh):
        code = sc.main(["--config", cfg, "env-upgrade", "e1", "--image", "img:x"])
    err = capsys.readouterr().err
    assert code == 1
    assert "No active lease" in err


def test_cli_env_upgrade_force_flag_accepted(tmp_path, capsys):
    cfg = _write_fleet(tmp_path)
    seed_lease()
    ssh = FakeSSH({"ps -e": (0, " 42 node\n")})
    with patch.object(sc, "run_ssh", ssh):
        code = sc.main(["--config", cfg, "env-upgrade", "e1", "--image", "img:x", "--force"])
    assert code == 0
    assert not ssh.issued("ps -e")
