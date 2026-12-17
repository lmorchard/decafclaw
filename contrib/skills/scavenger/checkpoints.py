"""Checkpoints and fast forks for scavenger container environments (#2612).

Snapshot a warmed container environment once — its rootfs layer committed to a
local image tag plus its ``/workspace`` volume archived on the controller —
then fork it into N independent environments in seconds, without re-cloning or
re-installing dependencies.

This module is a cohesive slice of the scavenger engine: it imports the
engine's helpers from ``scavenger`` (one direction only). ``scavenger``'s CLI
registers these commands through a function-level import in ``build_parser``
to break the cycle — see CLAUDE.md's rule on function-level imports.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

_skill_dir = os.path.dirname(os.path.abspath(__file__))
if _skill_dir not in sys.path:
    sys.path.insert(0, _skill_dir)

try:
    from contrib.skills.scavenger.scavenger import (
        LABEL_CREATED_AT,
        LABEL_ENV_ID,
        LABEL_EXPIRES_AT,
        LABEL_TTL_SECONDS,
        EnvReservation,
        HostConfig,
        _emit,
        _fail,
        _load_fleet,
        container_exec_raw_args,
        container_rm_args,
        container_run_args,
        find_lease,
        image_exists_args,
        load_env_file,
        merge_env_vars,
        parse_env_assignments,
        parse_ttl,
        probe_host,
        refresh_fleet_lease_metrics,
        remote_argv,
        run_ssh,
        update_leases,
        validate_env_id,
        volume_create_args,
        volume_rm_args,
    )
except ImportError:
    from scavenger import (  # type: ignore[no-redef]
        LABEL_CREATED_AT,
        LABEL_ENV_ID,
        LABEL_EXPIRES_AT,
        LABEL_TTL_SECONDS,
        EnvReservation,
        HostConfig,
        _emit,
        _fail,
        _load_fleet,
        container_exec_raw_args,
        container_rm_args,
        container_run_args,
        find_lease,
        image_exists_args,
        load_env_file,
        merge_env_vars,
        parse_env_assignments,
        parse_ttl,
        probe_host,
        refresh_fleet_lease_metrics,
        remote_argv,
        run_ssh,
        update_leases,
        validate_env_id,
        volume_create_args,
        volume_rm_args,
    )

# Checkpoint metadata: one JSON record per saved checkpoint, mode 0600 like
# the env-vars store. The record never carries env_vars values; secrets stay
# in the controller's env-vars store and are forwarded per-exec, never baked
# into an image or a workspace snapshot.
CHECKPOINTS_FILE = os.path.expanduser("~/.config/scavenger/checkpoints.json")

# Host-local directory holding each checkpoint's compressed /workspace archive
# (``workspace.tar.gz``) under ``<CHECKPOINTS_DIR>/<checkpoint_id>/``.
CHECKPOINTS_DIR = os.path.expanduser("~/.local/share/scavenger/checkpoints")


@dataclass
class CheckpointRecord:
    """Metadata for one saved checkpoint: where its layers live, nothing secret."""

    checkpoint_id: str
    host: str
    source_env: str
    image: str
    snapshot_path: str
    created_at: float


def checkpoint_image_tag(checkpoint_id: str) -> str:
    """Return the local image tag a checkpoint's rootfs layer is committed to."""
    return f"scavenger-ckpt-{checkpoint_id}"


def checkpoint_archive_path(snapshot_path: str) -> str:
    """Return the workspace archive path inside a checkpoint's snapshot directory."""
    return os.path.join(snapshot_path, "workspace.tar.gz")


def _load_checkpoints_file() -> Dict[str, CheckpointRecord]:
    """Read the checkpoint store, tolerating a missing or corrupt file."""
    try:
        with open(CHECKPOINTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    records: Dict[str, CheckpointRecord] = {}
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        try:
            records[str(key)] = CheckpointRecord(**value)
        except TypeError as e:
            log.warning("Ignoring unreadable checkpoint record %r: %s", key, e)
    return records


def _write_checkpoints_file(data: Dict[str, CheckpointRecord]) -> None:
    """Write the checkpoint store atomically with mode 0600."""
    os.makedirs(os.path.dirname(CHECKPOINTS_FILE), exist_ok=True)
    tmp_path = CHECKPOINTS_FILE + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({k: dataclasses.asdict(v) for k, v in data.items()}, f, indent=2, sort_keys=True)
    os.replace(tmp_path, CHECKPOINTS_FILE)
    os.chmod(CHECKPOINTS_FILE, 0o600)


def save_checkpoint(record: CheckpointRecord) -> None:
    """Save (or replace) one checkpoint record."""
    data = _load_checkpoints_file()
    data[record.checkpoint_id] = record
    _write_checkpoints_file(data)


def load_checkpoints() -> Dict[str, CheckpointRecord]:
    """Return all saved checkpoint records."""
    return _load_checkpoints_file()


def drop_checkpoint(checkpoint_id: str) -> None:
    """Remove one checkpoint record from the store."""
    data = _load_checkpoints_file()
    data.pop(checkpoint_id, None)
    _write_checkpoints_file(data)


def checkpoint_list() -> List[CheckpointRecord]:
    """Return saved checkpoint records, oldest first."""
    return sorted(load_checkpoints().values(), key=lambda r: r.created_at)


def container_commit_args(host: HostConfig, container: str, tag: str) -> List[str]:
    """Build argv that commits a container's writable rootfs layer to a local image tag."""
    return [host.engine, "commit", container, tag]


def image_rm_args(host: HostConfig, tag: str) -> List[str]:
    """Build argv that removes a local image tag."""
    return [host.engine, "rmi", tag]


def _snapshot_workspace(host: HostConfig, container: str, dest_path: str) -> int:
    """Stream a container's ``/workspace`` volume to a local tar.gz file. Returns its size.

    The archive holds only workspace contents: the controller-side env_vars
    store is never read here, so no secret value can land in a snapshot.
    """
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    remote_cmd = remote_argv(container_exec_raw_args(host, container, ["tar", "-czf", "-", "-C", "/workspace", "."]))
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_cmd]
    tmp_path = dest_path + ".tmp"
    # stderr goes to a temp file, not a pipe: reading a pipe stderr while
    # stdout is still streaming into the file can deadlock once the stderr
    # buffer fills (same reasoning as env_sync down).
    err_file = tempfile.TemporaryFile()
    try:
        with open(tmp_path, "wb") as out_f:
            ssh_proc = subprocess.Popen(ssh_cmd, stdout=out_f, stderr=err_file)
            try:
                ssh_proc.wait(timeout=600)
            except subprocess.TimeoutExpired:
                ssh_proc.kill()
                ssh_proc.wait()
                raise RuntimeError(f"Workspace snapshot of {container} timed out on {host.name}")
    finally:
        err_file.seek(0)
        ssh_err = err_file.read().decode("utf-8", "replace").strip()
        err_file.close()

    if ssh_proc.returncode not in (0, 1):
        # tar exits 1 when files changed while being read (a live workspace);
        # anything worse is a fatal archive error.
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise RuntimeError(f"Workspace snapshot failed on {host.name}: {ssh_err or f'ssh exit {ssh_proc.returncode}'}")
    os.replace(tmp_path, dest_path)
    return os.path.getsize(dest_path)


def env_checkpoint(fleet: Dict[str, HostConfig], env_id: str, checkpoint_id: str) -> CheckpointRecord:
    """Snapshot a container environment so it can be forked into new environments.

    Captures both layers:
    1. The container's writable rootfs layer, committed to the local image tag
       ``scavenger-ckpt-<checkpoint_id>`` on the environment's host.
    2. The ``/workspace`` volume, streamed to a compressed archive under
       ``<CHECKPOINTS_DIR>/<checkpoint_id>/`` on the controller.

    Controller-side ``env_vars`` are never read here, so no secret value is
    baked into the image or the snapshot. Containers only: ``kind="native"``
    is refused. If the archive stream fails after the commit, the orphaned
    image is removed again before the error propagates.
    """
    validate_env_id(env_id)
    validate_env_id(checkpoint_id)
    res = find_lease(fleet, env_id)
    if not res:
        raise ValueError(f"No active lease for environment '{env_id}'")
    if res.kind != "container":
        raise ValueError(
            f"Environment '{env_id}' is kind='native'; checkpoints are container-only in v1 "
            "(a native workspace has no rootfs layer to commit)"
        )
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host}")

    c_name = res.container_name or f"scavenger-env-{env_id}"
    tag = checkpoint_image_tag(checkpoint_id)
    commit_res = run_ssh(host.ssh_alias, remote_argv(container_commit_args(host, c_name, tag)))
    if commit_res.returncode != 0:
        raise RuntimeError(f"Checkpoint commit failed on {host.name}: {(commit_res.stderr or '').strip()}")

    snapshot_dir = os.path.join(CHECKPOINTS_DIR, checkpoint_id)
    archive = checkpoint_archive_path(snapshot_dir)
    try:
        _snapshot_workspace(host, c_name, archive)
    except Exception:
        # Do not leave an orphaned image behind when the archive half failed.
        with contextlib.suppress(Exception):
            run_ssh(host.ssh_alias, remote_argv(image_rm_args(host, tag)))
        raise

    record = CheckpointRecord(
        checkpoint_id=checkpoint_id,
        host=host.name,
        source_env=env_id,
        image=tag,
        snapshot_path=snapshot_dir,
        created_at=time.time(),
    )
    save_checkpoint(record)
    return record


def checkpoint_delete(fleet: Dict[str, HostConfig], checkpoint_id: str) -> Optional[str]:
    """Delete a checkpoint's image, workspace archive, and record. Returns a warning or None.

    Both layers are cleaned up: the committed image is removed on its host
    (best effort — a warning names the orphan when that fails) and the local
    snapshot directory is removed. Raises ValueError for an unknown checkpoint.
    """
    validate_env_id(checkpoint_id)
    record = load_checkpoints().get(checkpoint_id)
    if not record:
        raise ValueError(f"Unknown checkpoint '{checkpoint_id}'")

    warning: Optional[str] = None
    host = fleet.get(record.host)
    if host is None:
        warning = (
            f"host '{record.host}' is not in the fleet config; "
            f"image {record.image} was left on that host — remove it manually"
        )
    else:
        try:
            rm_res = run_ssh(host.ssh_alias, remote_argv(image_rm_args(host, record.image)))
            if rm_res.returncode != 0:
                # A non-zero rmi can also mean "already absent"; confirm before warning.
                exists_res = run_ssh(host.ssh_alias, remote_argv(image_exists_args(host, record.image)))
                if exists_res.returncode == 0:
                    warning = (
                        f"image {record.image} on {host.name} was not removed "
                        f"({(rm_res.stderr or '').strip() or 'non-zero exit'}); remove it manually"
                    )
        except Exception as e:
            warning = f"could not reach {host.name} to remove {record.image}: {e}; remove it manually"

    shutil.rmtree(record.snapshot_path, ignore_errors=True)
    drop_checkpoint(checkpoint_id)
    return warning


def workspace_restore_args(host: HostConfig, image: str, volume: str, *, selinux_flag: str = "") -> List[str]:
    """Build argv for a one-shot container that streams a workspace tar.gz into a volume.

    ``--entrypoint sh`` replaces the checkpoint image's own entrypoint so the
    tar flags are not swallowed, and the command recreates ``/workspace``
    before extracting: a committed image may lack the mount-point directory
    the source container had. Pure function: reads no environment, runs nothing.
    """
    return [
        host.engine,
        "run",
        "--rm",
        "-i",
        "--entrypoint",
        "sh",
        "-v",
        f"{volume}:/workspace{selinux_flag}",
        image,
        "-c",
        "mkdir -p /workspace && tar -xzf - -C /workspace",
    ]


def _restore_workspace(host: HostConfig, image: str, volume: str, archive_path: str) -> None:
    """Stream a checkpoint's workspace archive into a fresh volume on the host."""
    argv = workspace_restore_args(host, image, volume, selinux_flag=":Z" if host.needs_selinux_z else "")
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_argv(argv)]
    with open(archive_path, "rb") as f:
        proc = subprocess.run(ssh_cmd, stdin=f, capture_output=True, timeout=600)
    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"Workspace restore failed on {host.name}: {stderr or f'exit {proc.returncode}'}")


def env_fork(
    fleet: Dict[str, HostConfig],
    checkpoint_id: str,
    new_env_id: str,
    ttl: str = "2h",
    network: str = "default",
    env_vars: Optional[Dict[str, str]] = None,
) -> EnvReservation:
    """Materialize a fresh environment from a checkpoint on the checkpoint's host.

    Creates ``scavenger-env-<new_env_id>`` + ``scavenger-vol-<new_env_id>``
    from the checkpoint image and workspace archive without re-cloning or
    re-installing dependencies. Each fork gets its own volume, so ``/workspace``
    edits stay isolated between forks and from the source environment.
    ``env_vars`` are stored controller-side exactly like ``env_create`` — never
    inside the image or the snapshot. Partial failures roll back the container
    and volume they created, so no orphans are left behind.
    """
    validate_env_id(checkpoint_id)
    validate_env_id(new_env_id)
    record = load_checkpoints().get(checkpoint_id)
    if not record:
        known = ", ".join(sorted(load_checkpoints())) or "none"
        raise ValueError(f"Unknown checkpoint '{checkpoint_id}' (known checkpoints: {known})")

    archive = checkpoint_archive_path(record.snapshot_path)
    if not os.path.isfile(archive):
        raise ValueError(
            f"Checkpoint '{checkpoint_id}' has no workspace archive at {archive}; re-create it from a live environment"
        )

    existing = find_lease(fleet, new_env_id)
    if existing and existing.expires_at > time.time():
        raise ValueError(
            f"Environment '{new_env_id}' already has an active lease on {existing.host}; "
            "destroy or reap it before forking"
        )

    host = fleet.get(record.host)
    if not host:
        raise ValueError(
            f"Checkpoint '{checkpoint_id}' was taken on host {record.host}, which is not in the fleet config"
        )
    st = probe_host(host, try_wake=True)
    if not st.eligible:
        raise RuntimeError(f"Host {host.name} not eligible: {st.reason}")

    img_res = run_ssh(host.ssh_alias, remote_argv(image_exists_args(host, record.image)))
    if img_res.returncode != 0:
        raise RuntimeError(
            f"Checkpoint image {record.image} is not present on {host.name}; "
            "re-create the checkpoint from a live environment"
        )

    now = time.time()
    ttl_sec = parse_ttl(ttl)
    expires_at = now + ttl_sec
    c_name = f"scavenger-env-{new_env_id}"
    v_name = f"scavenger-vol-{new_env_id}"
    selinux_flag = ":Z" if host.needs_selinux_z else ""
    labels = {
        LABEL_ENV_ID: new_env_id,
        LABEL_EXPIRES_AT: str(int(expires_at)),
        LABEL_CREATED_AT: str(int(now)),
        LABEL_TTL_SECONDS: str(ttl_sec),
    }

    # 1. Fresh volume for this fork, so workspace edits stay isolated.
    run_ssh(
        host.ssh_alias,
        f"{remote_argv(volume_create_args(host, v_name, labels))} >/dev/null 2>&1 || true",
        timeout=60,
    )

    # 2. Stream the checkpoint's workspace archive into the new volume.
    try:
        _restore_workspace(host, record.image, v_name, archive)
    except Exception:
        with contextlib.suppress(Exception):
            run_ssh(host.ssh_alias, remote_argv(volume_rm_args(host, v_name)))
        raise

    # 3. Launch the environment container from the checkpoint image.
    create_script = "\n".join(
        [
            "set -e",
            f"{remote_argv(container_rm_args(host, c_name))} 2>/dev/null || true",
            remote_argv(
                container_run_args(
                    host,
                    record.image,
                    ["sleep", "infinity"],
                    name=c_name,
                    detached=True,
                    remove=False,
                    volume=f"{v_name}:/workspace{selinux_flag}",
                    workdir="/workspace",
                    mem_limit=host.default_memory,
                    cpus=host.default_cpus,
                    network=network,
                    labels=labels,
                )
            ),
        ]
    )
    try:
        c_res = run_ssh(host.ssh_alias, create_script, timeout=60)
        if c_res.returncode != 0:
            raise RuntimeError(f"Failed to launch forked container on {host.name}: {(c_res.stderr or '').strip()}")
    except Exception:
        with contextlib.suppress(Exception):
            run_ssh(
                host.ssh_alias,
                f"{remote_argv(container_rm_args(host, c_name))} 2>/dev/null; "
                f"{remote_argv(volume_rm_args(host, v_name))} 2>/dev/null || true",
            )
        raise

    res = EnvReservation(
        env_id=new_env_id,
        host=host.name,
        kind="container",
        created_at=now,
        expires_at=expires_at,
        ttl_seconds=ttl_sec,
        container_name=c_name,
        volume_name=v_name,
        image=record.image,
    )

    def record_lease(leases: Dict[str, EnvReservation]) -> None:
        leases[new_env_id] = res

    update_leases(record_lease)
    refresh_fleet_lease_metrics()
    if env_vars is not None:
        merge_env_vars(new_env_id, env_vars)
    return res


# ---------------------------------------------------------------------------
# CLI commands (registered by scavenger.build_parser at call time)
# ---------------------------------------------------------------------------


def add_checkpoint_commands(add) -> None:
    """Register the checkpoint/fork CLI subcommands via scavenger's ``add`` factory.

    ``scavenger.build_parser`` calls this at parser-build time through a
    function-level import (the cycle breaker): the engine lives in
    ``scavenger``, so a module-level import here would be circular.
    """
    p = add("env-checkpoint", "Snapshot a container environment for fast forking", cmd_env_checkpoint)
    p.add_argument("env_id", help="Environment to checkpoint (must have an active lease)")
    p.add_argument("checkpoint_id", help="Name for this checkpoint (becomes the image tag suffix)")

    add("checkpoint-list", "List saved environment checkpoints", cmd_checkpoint_list)

    p_ckpt_del = add(
        "checkpoint-delete", "Delete a checkpoint's image, workspace archive, and record", cmd_checkpoint_delete
    )
    p_ckpt_del.add_argument("checkpoint_id", help="Checkpoint to delete")

    p_fork = add("env-fork", "Materialize a new environment from a checkpoint", cmd_env_fork)
    p_fork.add_argument("checkpoint_id", help="Checkpoint to fork from")
    p_fork.add_argument("new_env_id", help="Identifier for the new environment")
    p_fork.add_argument("--ttl", default="2h", help="Time to live (e.g. '1h', '30m')")
    p_fork.add_argument(
        "--network",
        choices=["none", "default"],
        default="default",
        help="Container network: 'none' blocks all network access (use for environments that need no downloads)",
    )
    p_fork.add_argument(
        "--env",
        action="append",
        metavar="KEY=VALUE",
        help="Environment variable passed to every env-exec in this environment; repeatable",
    )
    p_fork.add_argument("--env-file", help="Path to .env or .json file containing environment variables")


def cmd_env_checkpoint(args) -> int:
    fleet = _load_fleet(args)
    record = env_checkpoint(fleet, args.env_id, args.checkpoint_id)
    archive = checkpoint_archive_path(record.snapshot_path)
    size = os.path.getsize(archive) if os.path.isfile(archive) else 0
    payload = dataclasses.asdict(record)
    payload["archive_bytes"] = size
    text = (
        f"Checkpoint '{record.checkpoint_id}' captured from '{record.source_env}' on {record.host}.\n"
        f"Image: {record.image}\n"
        f"Workspace archive: {archive} ({size} bytes)\n"
        f"Fork with: scavenger.py env-fork {record.checkpoint_id} NEW_ENV_ID"
    )
    _emit(args, payload, text)
    return 0


def cmd_checkpoint_list(args) -> int:
    records = checkpoint_list()
    if not records:
        _emit(args, [], "No checkpoints saved.")
        return 0
    lines = [
        f"{'CHECKPOINT':<24} {'HOST':<14} {'SOURCE':<16} {'CREATED':<20} {'IMAGE'}",
        "-" * 90,
    ]
    for r in records:
        created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.created_at))
        lines.append(f"{r.checkpoint_id:<24} {r.host:<14} {r.source_env:<16} {created:<20} {r.image}")
    _emit(args, [dataclasses.asdict(r) for r in records], "\n".join(lines))
    return 0


def cmd_checkpoint_delete(args) -> int:
    fleet = _load_fleet(args)
    warning = checkpoint_delete(fleet, args.checkpoint_id)
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)
    payload = {"checkpoint_id": args.checkpoint_id, "deleted": True}
    if warning:
        payload["warning"] = warning
    _emit(args, payload, f"Checkpoint '{args.checkpoint_id}' deleted.")
    return 0


def cmd_env_fork(args) -> int:
    fleet = _load_fleet(args)
    env_vars: Optional[Dict[str, str]] = None
    if getattr(args, "env_file", None):
        env_vars = load_env_file(args.env_file)
    if getattr(args, "env", None) is not None:
        parsed = parse_env_assignments(args.env)
        if env_vars is None:
            env_vars = parsed
        else:
            env_vars.update(parsed)

    res = env_fork(
        fleet,
        args.checkpoint_id,
        args.new_env_id,
        ttl=args.ttl,
        network=args.network,
        env_vars=env_vars,
    )
    # env-fork mirrors env-create: always print JSON.
    print(json.dumps(dataclasses.asdict(res), indent=2))
    return 0
