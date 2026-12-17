"""Unit tests for scavenger checkpoint + fast-fork primitives (#2612).

Covers checkpoint creation (rootfs commit + workspace archive), listing,
deletion with two-layer cleanup, fork materialization, rollback of orphaned
images/archives on partial failure, and the rule that controller-side
``env_vars`` are never persisted into a checkpoint.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
from typing import Dict, List
from unittest.mock import patch

import pytest

from contrib.skills.scavenger import checkpoints as ckpt
from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.checkpoints import (
    CheckpointRecord,
    checkpoint_archive_path,
    checkpoint_delete,
    checkpoint_image_tag,
    checkpoint_list,
    env_checkpoint,
    env_fork,
    load_checkpoints,
    save_checkpoint,
    workspace_restore_args,
)
from contrib.skills.scavenger.scavenger import (
    EnvReservation,
    HostConfig,
    HostStatus,
)
from contrib.skills.scavenger.tools import (
    scavenger_checkpoint_delete,
    scavenger_checkpoint_list,
    scavenger_env_checkpoint,
    scavenger_env_fork,
)


@pytest.fixture
def mock_fleet() -> Dict[str, HostConfig]:
    return {
        "box": HostConfig(name="box", ssh_alias="scavenger-box", engine="podman", arch="x86_64"),
    }


@pytest.fixture
def checkpoints_dir(tmp_path, monkeypatch) -> str:
    d = str(tmp_path / "checkpoints")
    monkeypatch.setattr(ckpt, "CHECKPOINTS_DIR", d)
    return d


class FakeSSH:
    """Stands in for run_ssh: records every command, answers by substring."""

    def __init__(self, responses: Dict[str, int] | None = None):
        self.commands: List[str] = []
        self.responses = responses or {}

    def __call__(self, alias, command, timeout=15, capture=True):
        self.commands.append(command)
        for needle, rc in self.responses.items():
            if needle in command:
                return subprocess.CompletedProcess(["ssh"], rc, "", "")
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    def issued(self, needle: str) -> List[str]:
        return [c for c in self.commands if needle in c]


def seed_lease(env_id: str = "src1", kind: str = "container", host: str = "box") -> EnvReservation:
    res = EnvReservation(
        env_id=env_id,
        host=host,
        kind=kind,
        created_at=1000.0,
        expires_at=time.time() + 3600,
        ttl_seconds=3600,
        container_name=f"scavenger-env-{env_id}" if kind == "container" else None,
        volume_name=f"scavenger-vol-{env_id}" if kind == "container" else None,
        image="node:22",
    )

    def record(leases: Dict[str, EnvReservation]) -> None:
        leases[env_id] = res

    sc.update_leases(record)
    return res


def make_checkpoint(checkpoint_id: str = "warm1", host: str = "box", source_env: str = "src1") -> CheckpointRecord:
    snapshot_dir = os.path.join(ckpt.CHECKPOINTS_DIR, checkpoint_id)
    os.makedirs(snapshot_dir, exist_ok=True)
    archive = checkpoint_archive_path(snapshot_dir)
    with open(archive, "wb") as f:
        f.write(b"fake-workspace-archive")
    rec = CheckpointRecord(
        checkpoint_id=checkpoint_id,
        host=host,
        source_env=source_env,
        image=checkpoint_image_tag(checkpoint_id),
        snapshot_path=snapshot_dir,
        created_at=time.time(),
    )
    save_checkpoint(rec)
    return rec


def fake_snapshot(writer) -> object:
    """Build a stand-in for sc._snapshot_workspace that invokes ``writer(dest)``."""

    def _snapshot(host, container, dest_path):
        writer(dest_path)
        return os.path.getsize(dest_path)

    return _snapshot


def write_archive(dest_path: str) -> None:
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    with open(dest_path, "wb") as f:
        f.write(b"fake-workspace-archive")


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_checkpoint_image_tag():
    assert ckpt.checkpoint_image_tag("warm1") == "scavenger-ckpt-warm1"


def test_workspace_restore_args_pure():
    host = HostConfig(name="box", ssh_alias="scavenger-box", engine="podman")
    argv = workspace_restore_args(host, "scavenger-ckpt-warm1", "scavenger-vol-fork1", selinux_flag=":Z")
    assert argv[:2] == ["podman", "run"]
    assert "--rm" in argv
    assert "-i" in argv
    # The entrypoint is replaced so the checkpoint image's own entrypoint
    # cannot swallow the tar flags, and /workspace is recreated before extract
    # because a committed image may lack the mount-point directory.
    idx = argv.index("--entrypoint")
    assert argv[idx + 1] == "sh"
    assert "scavenger-vol-fork1:/workspace:Z" in argv
    assert "scavenger-ckpt-warm1" in argv
    cmd = argv[argv.index("-c") + 1]
    assert "mkdir -p /workspace" in cmd
    assert "tar -xzf - -C /workspace" in cmd


def test_container_commit_and_image_rm_argv():
    host = HostConfig(name="box", ssh_alias="scavenger-box", engine="docker")
    assert ckpt.container_commit_args(host, "scavenger-env-src1", "scavenger-ckpt-warm1") == [
        "docker",
        "commit",
        "scavenger-env-src1",
        "scavenger-ckpt-warm1",
    ]
    assert ckpt.image_rm_args(host, "scavenger-ckpt-warm1") == ["docker", "rmi", "scavenger-ckpt-warm1"]


# ---------------------------------------------------------------------------
# env_checkpoint
# ---------------------------------------------------------------------------


def test_env_checkpoint_commits_image_and_saves_record(mock_fleet, checkpoints_dir):
    seed_lease("src1")
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh), patch.object(ckpt, "_snapshot_workspace", fake_snapshot(write_archive)):
        rec = env_checkpoint(mock_fleet, "src1", "warm1")

    assert rec.checkpoint_id == "warm1"
    assert rec.host == "box"
    assert rec.source_env == "src1"
    assert rec.image == "scavenger-ckpt-warm1"
    assert ssh.issued("commit scavenger-env-src1 scavenger-ckpt-warm1"), ssh.commands
    assert os.path.isfile(checkpoint_archive_path(rec.snapshot_path))
    assert "warm1" in load_checkpoints()


def test_env_checkpoint_rejects_native_kind(mock_fleet, checkpoints_dir):
    seed_lease("src1", kind="native")
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh):
        with pytest.raises(ValueError, match="native"):
            env_checkpoint(mock_fleet, "src1", "warm1")
    assert not ssh.issued("commit"), ssh.commands


def test_env_checkpoint_requires_active_lease(mock_fleet, checkpoints_dir):
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh):
        with pytest.raises(ValueError, match="No active lease"):
            env_checkpoint(mock_fleet, "ghost", "warm1")
    assert not ssh.issued("commit")


def test_env_checkpoint_rejects_unsafe_ids(mock_fleet, checkpoints_dir):
    seed_lease("src1")
    with pytest.raises(ValueError):
        env_checkpoint(mock_fleet, "src1", "../evil")
    with pytest.raises(ValueError):
        env_checkpoint(mock_fleet, "bad id!", "warm1")


def test_env_checkpoint_unknown_host_errors(mock_fleet, checkpoints_dir):
    seed_lease("src1", host="nowhere")
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh):
        with pytest.raises(ValueError, match="Unknown host"):
            env_checkpoint(mock_fleet, "src1", "warm1")


def test_env_checkpoint_rolls_back_image_when_archive_fails(mock_fleet, checkpoints_dir):
    seed_lease("src1")
    ssh = FakeSSH()

    def broken_snapshot(host, container, dest_path):
        raise RuntimeError("ssh stream died")

    with patch.object(ckpt, "run_ssh", ssh), patch.object(ckpt, "_snapshot_workspace", broken_snapshot):
        with pytest.raises(RuntimeError, match="ssh stream died"):
            env_checkpoint(mock_fleet, "src1", "warm1")

    # The committed image is an orphan unless rollback removes it.
    assert ssh.issued("rmi scavenger-ckpt-warm1"), ssh.commands
    assert "warm1" not in load_checkpoints()


def test_env_checkpoint_does_not_persist_controller_env_vars(mock_fleet, checkpoints_dir):
    sc.save_env_vars("src1", {"API_KEY": "super-secret-value"})
    seed_lease("src1")
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh), patch.object(ckpt, "_snapshot_workspace", fake_snapshot(write_archive)):
        env_checkpoint(mock_fleet, "src1", "warm1")

    # No secret value travels in any remote command...
    assert not ssh.issued("super-secret-value"), ssh.commands
    # ...and the checkpoint store never records it.
    store = {k: dataclasses.asdict(v) for k, v in load_checkpoints().items()}
    assert "super-secret-value" not in json.dumps(store)
    # The controller-side store is untouched by checkpointing.
    assert sc.load_env_vars("src1") == {"API_KEY": "super-secret-value"}


def test_env_checkpoint_commit_failure_raises(mock_fleet, checkpoints_dir):
    seed_lease("src1")
    ssh = FakeSSH({"commit": 1})
    with patch.object(ckpt, "run_ssh", ssh):
        with pytest.raises(RuntimeError, match="commit failed"):
            env_checkpoint(mock_fleet, "src1", "warm1")
    assert "warm1" not in load_checkpoints()


# ---------------------------------------------------------------------------
# checkpoint store: list + delete
# ---------------------------------------------------------------------------


def test_checkpoint_list_sorted_by_created():
    older = make_checkpoint("older")
    newer = make_checkpoint("newer")
    older.created_at = 100.0
    newer.created_at = 200.0
    save_checkpoint(older)
    save_checkpoint(newer)
    records = checkpoint_list()
    assert [r.checkpoint_id for r in records] == ["older", "newer"]


def test_checkpoint_delete_removes_both_layers(mock_fleet, checkpoints_dir):
    rec = make_checkpoint("warm1")
    archive = checkpoint_archive_path(rec.snapshot_path)
    ssh = FakeSSH()
    with patch.object(ckpt, "run_ssh", ssh):
        warning = checkpoint_delete(mock_fleet, "warm1")
    assert warning is None
    assert ssh.issued("rmi scavenger-ckpt-warm1"), ssh.commands
    assert not os.path.exists(archive)
    assert "warm1" not in load_checkpoints()


def test_checkpoint_delete_unknown_raises(mock_fleet, checkpoints_dir):
    with pytest.raises(ValueError, match="Unknown checkpoint"):
        checkpoint_delete(mock_fleet, "nope")


def test_checkpoint_delete_warns_when_image_survives(mock_fleet, checkpoints_dir):
    rec = make_checkpoint("warm1")
    # rmi fails and the image still exists: the archive and record go, but the
    # image is an orphan the operator must be told about.
    ssh = FakeSSH({"rmi": 1, "image exists": 0})
    with patch.object(ckpt, "run_ssh", ssh):
        warning = checkpoint_delete(mock_fleet, "warm1")
    assert warning is not None
    assert "warm1" not in load_checkpoints()
    assert not os.path.exists(checkpoint_archive_path(rec.snapshot_path))


def test_checkpoint_delete_clean_when_image_already_absent(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    # rmi fails because the image is already gone; that is a clean delete.
    ssh = FakeSSH({"rmi": 1, "image exists": 1})
    with patch.object(ckpt, "run_ssh", ssh):
        warning = checkpoint_delete(mock_fleet, "warm1")
    assert warning is None
    assert "warm1" not in load_checkpoints()


def test_checkpoint_delete_warns_when_host_unknown(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1", host="nowhere")
    warning = checkpoint_delete(mock_fleet, "warm1")
    assert warning is not None
    assert "nowhere" in warning
    assert "warm1" not in load_checkpoints()


# ---------------------------------------------------------------------------
# env_fork
# ---------------------------------------------------------------------------


def _fork_ok_ssh() -> FakeSSH:
    return FakeSSH()


def test_env_fork_materializes_environment(mock_fleet, checkpoints_dir):
    rec = make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    restore_calls: List[tuple] = []

    def fake_restore(host, image, volume, archive_path):
        restore_calls.append((host.name, image, volume, archive_path))

    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", fake_restore),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        res = env_fork(mock_fleet, "warm1", "fork1", ttl="1h", network="none", env_vars={"K": "V"})

    assert res.env_id == "fork1"
    assert res.image == "scavenger-ckpt-warm1"
    assert restore_calls == [
        ("box", "scavenger-ckpt-warm1", "scavenger-vol-fork1", checkpoint_archive_path(rec.snapshot_path))
    ]
    create_cmds = ssh.issued("--name scavenger-env-fork1")
    assert create_cmds, ssh.commands
    assert "scavenger-ckpt-warm1" in create_cmds[0]
    assert "scavenger.env_id=fork1" in create_cmds[0]
    leases = sc.load_leases()
    assert "fork1" in leases
    assert leases["fork1"].kind == "container"
    assert leases["fork1"].image == "scavenger-ckpt-warm1"
    assert sc.load_env_vars("fork1") == {"K": "V"}


def test_env_fork_creates_fresh_volume_separate_from_source(mock_fleet, checkpoints_dir):
    """Two forks from one checkpoint get independent volumes (and containers)."""
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    volumes: List[str] = []

    def fake_restore(host, image, volume, archive_path):
        volumes.append(volume)

    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", fake_restore),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        env_fork(mock_fleet, "warm1", "forkA")
        env_fork(mock_fleet, "warm1", "forkB")

    assert volumes == ["scavenger-vol-forkA", "scavenger-vol-forkB"]
    leases = sc.load_leases()
    assert {"forkA", "forkB"} <= set(leases)


def test_env_fork_unknown_checkpoint(mock_fleet, checkpoints_dir):
    with pytest.raises(ValueError, match="Unknown checkpoint"):
        env_fork(mock_fleet, "nope", "fork1")


def test_env_fork_missing_archive(mock_fleet, checkpoints_dir):
    rec = make_checkpoint("warm1")
    os.remove(checkpoint_archive_path(rec.snapshot_path))
    with pytest.raises(ValueError, match="workspace archive"):
        env_fork(mock_fleet, "warm1", "fork1")


def test_env_fork_refuses_existing_active_lease(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    seed_lease("fork1")
    with pytest.raises(ValueError, match="active lease"):
        env_fork(mock_fleet, "warm1", "fork1")


def test_env_fork_image_missing_on_host(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = FakeSSH({"image exists": 1})
    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        with pytest.raises(RuntimeError, match="not present on"):
            env_fork(mock_fleet, "warm1", "fork1")
    assert not ssh.issued("scavenger-env-fork1"), ssh.commands
    assert "fork1" not in sc.load_leases()


def test_env_fork_unknown_host(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1", host="nowhere")
    with pytest.raises(ValueError, match="not in the fleet"):
        env_fork(mock_fleet, "warm1", "fork1")


def test_env_fork_host_not_eligible(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=False, reason="on battery"),
        ),
    ):
        with pytest.raises(RuntimeError, match="not eligible"):
            env_fork(mock_fleet, "warm1", "fork1")


def test_env_fork_restore_failure_rolls_back_volume(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()

    def broken_restore(host, image, volume, archive_path):
        raise RuntimeError("restore stream died")

    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", broken_restore),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        with pytest.raises(RuntimeError, match="restore stream died"):
            env_fork(mock_fleet, "warm1", "fork1")

    assert ssh.issued("volume rm -f scavenger-vol-fork1"), ssh.commands
    assert "fork1" not in sc.load_leases()


def test_env_fork_container_launch_failure_rolls_back(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = FakeSSH({"--name scavenger-env-fork1": 1})
    with (
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", lambda host, image, volume, archive_path: None),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        with pytest.raises(RuntimeError):
            env_fork(mock_fleet, "warm1", "fork1")
    # Rollback tore down whatever the failed launch left behind.
    assert ssh.issued("rm -f scavenger-env-fork1"), ssh.commands
    assert "fork1" not in sc.load_leases()


def test_env_fork_rejects_unsafe_ids(mock_fleet, checkpoints_dir):
    with pytest.raises(ValueError):
        env_fork(mock_fleet, "warm1", "bad id!")
    with pytest.raises(ValueError):
        env_fork(mock_fleet, "../evil", "fork1")


# ---------------------------------------------------------------------------
# Tool layer
# ---------------------------------------------------------------------------


def test_scavenger_env_checkpoint_tool_success(mock_fleet, checkpoints_dir):
    seed_lease("src1")
    ssh = FakeSSH()
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_snapshot_workspace", fake_snapshot(write_archive)),
    ):
        result = scavenger_env_checkpoint(None, env_id="src1", checkpoint_id="warm1")
    assert "warm1" in result
    assert "scavenger-ckpt-warm1" in result
    assert not result.startswith("[error:")


def test_scavenger_env_checkpoint_tool_reports_failure(mock_fleet, checkpoints_dir):
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        result = scavenger_env_checkpoint(None, env_id="ghost", checkpoint_id="warm1")
    assert "No active lease" in result


def test_scavenger_env_checkpoint_tool_rejects_bad_env_id(mock_fleet, checkpoints_dir):
    result = scavenger_env_checkpoint(None, env_id="bad id!", checkpoint_id="warm1")
    assert result.startswith("Error:")


def test_scavenger_checkpoint_list_tool(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    result = scavenger_checkpoint_list(None)
    assert "warm1" in result
    assert "scavenger-ckpt-warm1" in result


def test_scavenger_checkpoint_list_tool_empty(mock_fleet, checkpoints_dir):
    assert "No checkpoints" in scavenger_checkpoint_list(None)


def test_scavenger_checkpoint_delete_tool(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = FakeSSH()
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
    ):
        result = scavenger_checkpoint_delete(None, checkpoint_id="warm1")
    assert "deleted" in result.lower()
    assert "warm1" not in load_checkpoints()


def test_scavenger_checkpoint_delete_tool_unknown(mock_fleet, checkpoints_dir):
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        result = scavenger_checkpoint_delete(None, checkpoint_id="nope")
    assert "Unknown checkpoint" in result


def test_scavenger_env_fork_tool_success(mock_fleet, checkpoints_dir):
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", lambda host, image, volume, archive_path: None),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        result = scavenger_env_fork(None, checkpoint_id="warm1", new_env_id="fork1")
    assert "fork1" in result
    assert "fork1" in sc.load_leases()


def test_scavenger_env_fork_tool_reports_unknown_checkpoint(mock_fleet, checkpoints_dir):
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        result = scavenger_env_fork(None, checkpoint_id="nope", new_env_id="fork1")
    assert "Unknown checkpoint" in result


def test_scavenger_env_fork_tool_rejects_bad_network(mock_fleet, checkpoints_dir):
    result = scavenger_env_fork(None, checkpoint_id="warm1", new_env_id="fork1", network="host")
    assert result.startswith("Error:")


def test_scavenger_env_fork_tool_seeds_providers(mock_fleet, checkpoints_dir):
    """Forked environments can seed controller credentials like env-create does."""
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    ctx_env = {"config": None}
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", lambda host, image, volume, archive_path: None),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
        patch(
            "contrib.skills.scavenger.tools.resolve_provider_credentials", return_value={"OPENAI_API_KEY": "sk-test"}
        ),
    ):
        result = scavenger_env_fork(None, checkpoint_id="warm1", new_env_id="fork1", providers=["otari-homelab"])
    assert "fork1" in result
    assert sc.load_env_vars("fork1") == {"OPENAI_API_KEY": "sk-test"}
    assert ctx_env == {"config": None}


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_cli_parser_has_checkpoint_commands():
    parser = sc.build_parser()
    args = parser.parse_args(["env-checkpoint", "src1", "warm1"])
    assert args.cmd is not None
    assert args.env_id == "src1"
    assert args.checkpoint_id == "warm1"

    args = parser.parse_args(["checkpoint-list"])
    assert args.cmd_func is ckpt.cmd_checkpoint_list

    args = parser.parse_args(["checkpoint-delete", "warm1"])
    assert args.checkpoint_id == "warm1"

    args = parser.parse_args(["env-fork", "warm1", "fork1", "--ttl", "30m", "--network", "none", "--env", "K=V"])
    assert args.checkpoint_id == "warm1"
    assert args.new_env_id == "fork1"
    assert args.ttl == "30m"
    assert args.network == "none"
    assert args.env == ["K=V"]


def test_cmd_checkpoint_list_json(capsys):
    make_checkpoint("warm1")
    args = sc.build_parser().parse_args(["checkpoint-list", "--json"])
    rc = ckpt.cmd_checkpoint_list(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list)
    assert payload[0]["checkpoint_id"] == "warm1"
    assert payload[0]["image"] == "scavenger-ckpt-warm1"


def test_cmd_env_checkpoint_json(mock_fleet, checkpoints_dir, capsys):
    seed_lease("src1")
    ssh = FakeSSH()
    with (
        patch.object(sc, "load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_snapshot_workspace", fake_snapshot(write_archive)),
    ):
        args = sc.build_parser().parse_args(["env-checkpoint", "src1", "warm1", "--json"])
        rc = ckpt.cmd_env_checkpoint(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["checkpoint_id"] == "warm1"
    assert payload["archive_bytes"] > 0


def test_cmd_env_fork_json(mock_fleet, checkpoints_dir, capsys):
    make_checkpoint("warm1")
    ssh = _fork_ok_ssh()
    with (
        patch.object(sc, "load_fleet_config", return_value=mock_fleet),
        patch.object(ckpt, "run_ssh", ssh),
        patch.object(ckpt, "_restore_workspace", lambda host, image, volume, archive_path: None),
        patch.object(
            ckpt,
            "probe_host",
            lambda host, try_wake=True: HostStatus(name=host.name, online=True, eligible=True, reason="Ready"),
        ),
    ):
        args = sc.build_parser().parse_args(["env-fork", "warm1", "fork1", "--json"])
        rc = ckpt.cmd_env_fork(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["env_id"] == "fork1"
    assert payload["kind"] == "container"
