"""
skills/scavenger/tools.py — Native DecafClaw tools for the LAN Scavenger Compute Fleet.
"""

import asyncio
import dataclasses
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from decafclaw import canvas, schedule_stages
from decafclaw.metrics import record_fleet_job
from decafclaw.mise import STATUS_FAULT, STATUS_OK, STATUS_WAITING, MiseSection

log = logging.getLogger(__name__)

_skill_dir = os.path.dirname(os.path.abspath(__file__))
_repo_root = os.path.abspath(os.path.join(_skill_dir, "..", "..", ".."))
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)
if _skill_dir not in sys.path:
    sys.path.insert(0, _skill_dir)

try:
    from contrib.skills.scavenger.checkpoints import (
        CheckpointRecord,
        checkpoint_archive_path,
        checkpoint_delete,
        checkpoint_list,
        env_checkpoint,
        env_fork,
    )
    from contrib.skills.scavenger.scavenger import (
        DEFAULT_FLEET,
        EnvReservation,
        HostConfig,
        HostStatus,
        container_limit_flags,
        env_arm_watch,
        env_create,
        env_destroy,
        env_exec,
        env_exec_bg,
        env_reap,
        env_renew,
        env_sync,
        execute_job,
        find_lease,
        hold_host,
        home_shell_path,
        job_remote_script,
        load_env_vars,
        load_fleet_config,
        load_leases,
        merge_env_vars,
        new_job_dir,
        parse_env_assignments,
        parse_mem_limit,
        probe_host,
        reconcile_leases,
        refresh_fleet_lease_metrics,
        release_host,
        remote_argv,
        resolve_gh_token,
        resolve_provider_credentials,
        resolve_recipes_dir,
        run_ssh,
        save_env_vars,
        select_best_host,
        validate_env_id,
        wake_host,
    )
    from contrib.skills.scavenger.upgrades import env_upgrade
except ImportError:
    from checkpoints import (  # type: ignore[no-redef]
        CheckpointRecord,
        checkpoint_archive_path,
        checkpoint_delete,
        checkpoint_list,
        env_checkpoint,
        env_fork,
    )
    from scavenger import (  # type: ignore[no-redef]
        DEFAULT_FLEET,
        EnvReservation,
        HostConfig,
        HostStatus,
        container_limit_flags,
        env_arm_watch,
        env_create,
        env_destroy,
        env_exec,
        env_exec_bg,
        env_reap,
        env_renew,
        env_sync,
        execute_job,
        find_lease,
        hold_host,
        home_shell_path,
        job_remote_script,
        load_env_vars,
        load_fleet_config,
        load_leases,
        merge_env_vars,
        new_job_dir,
        parse_env_assignments,
        parse_mem_limit,
        probe_host,
        reconcile_leases,
        refresh_fleet_lease_metrics,
        release_host,
        remote_argv,
        resolve_gh_token,
        resolve_provider_credentials,
        resolve_recipes_dir,
        run_ssh,
        save_env_vars,
        select_best_host,
        validate_env_id,
        wake_host,
    )
    from upgrades import env_upgrade  # type: ignore[no-redef]

#: Network modes accepted by scavenger container tools.
NETWORK_MODES = ("none", "default")


def _env_id_error(env_id: str) -> Optional[str]:
    """Return a tool error string when env_id is not a safe name component."""
    try:
        validate_env_id(env_id)
    except ValueError as e:
        return f"Error: {e}"
    return None


def _idle_timeout_error(idle_timeout: str) -> Optional[str]:
    """Return a tool error string when idle_timeout is not a duration like '30m'."""
    if idle_timeout and not re.match(r"^\d+[smhd]?$", idle_timeout.strip().lower()):
        return f"Error: Invalid idle_timeout '{idle_timeout}'. Use a duration like '30m' or '2h'."
    return None


def _resolve_local_path(ctx: Any, path: str) -> Optional[str]:
    """Resolve a workspace-relative path safely against the active workspace root."""
    if not path:
        return None
    if os.path.isabs(path) and os.path.exists(path):
        return path
    cfg = getattr(ctx, "config", None)
    ws = getattr(cfg, "workspace_path", None) if cfg is not None else None
    if ws:
        # Resolve against the workspace root even when the target does not exist
        # yet (#2646): callers like env_sync create the directory themselves, and
        # an existence check here made them fall through to the daemon cwd.
        root = os.path.realpath(str(ws))
        candidate = os.path.realpath(os.path.join(root, path))
        # Containment: the joined path must stay inside the workspace root;
        # refuse ".." escapes instead of resolving them elsewhere.
        if candidate == root or candidate.startswith(root + os.sep):
            return candidate
        return None
    return os.path.abspath(path)


async def _arm_watch_if_possible(ctx: Any, sentinel_rel: str, reason: str, timeout: int = 3600) -> bool:
    """Attempt to wire the local sentinel file into DecafClaw's core watch_file manager."""
    try:
        mgr = getattr(ctx, "manager", None)
        if mgr and hasattr(mgr, "file_watches") and getattr(ctx, "conv_id", None):
            cfg = getattr(ctx, "config", None)
            ws_path = getattr(cfg, "workspace_path", None) or os.getcwd()
            abs_target = os.path.abspath(os.path.join(str(ws_path), sentinel_rel))
            await mgr.file_watches.watch(
                conv_id=ctx.conv_id,
                path=abs_target,
                event="create",
                timeout_seconds=timeout,
                reason=reason or f"Scavenger watch fired on {sentinel_rel}",
            )
            return True
    except Exception:
        pass
    return False


def scavenger_probe(ctx: Any, host: str = "") -> str:
    """Probe scavenger fleet reachability, power state, and eligibility."""
    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found. Check ~/.config/scavenger/fleet.json."

    reaped = env_reap(fleet)

    targets = [host] if host else list(fleet.keys())
    lines = [
        f"{'HOST':<14} {'ONLINE':<8} {'ARCH':<8} {'ENGINE':<8} {'AC':<6} {'STATUS':<10} {'NOTES'}",
        "-" * 75,
    ]
    for name in targets:
        cfg = fleet.get(name)
        if not cfg:
            lines.append(f"{name:<14} ERROR: Unknown host")
            continue
        st = probe_host(cfg, try_wake=False)
        ac_str = "Yes" if st.on_ac_power is True else ("No" if st.on_ac_power is False else "N/A")
        status_str = "ON HOLD" if st.held else ("ELIGIBLE" if st.eligible else "BUSY/OFF")
        lines.append(
            f"{st.name:<14} {str(st.online):<8} {st.arch:<8} {st.engine:<8} {ac_str:<6} {status_str:<10} {st.reason}"
        )

    if reaped:
        lines.append(f"Reaped {len(reaped)} expired environment(s): {', '.join(reaped)}")

    return "\n".join(lines)


def scavenger_hold(ctx: Any, host: str, minutes: int = 0, reason: str = "") -> str:
    """Place a temporary or indefinite hold flag on a scavenger host."""
    fleet = load_fleet_config()
    cfg = fleet.get(host)
    if not cfg:
        return f"Error: Unknown host '{host}'"

    ttl_min: Optional[int] = minutes if minutes and minutes > 0 else None
    try:
        result = hold_host(cfg, minutes=ttl_min, reason=reason)
    except Exception as e:
        return f"Error: {e}"

    try:
        probe_host(cfg, try_wake=False)
    except Exception as exc:
        log.debug("scavenger hold probe failed for %s: %s", host, exc)
    return result["message"]


def scavenger_release(ctx: Any, host: str) -> str:
    """Remove a hold flag from a scavenger host."""
    fleet = load_fleet_config()
    cfg = fleet.get(host)
    if not cfg:
        return f"Error: Unknown host '{host}'"

    try:
        result = release_host(cfg)
    except Exception as e:
        return f"Error: {e}"

    try:
        probe_host(cfg, try_wake=False)
    except Exception as exc:
        log.debug("scavenger release probe failed for %s: %s", host, exc)
    return result["message"]


def scavenger_wake(ctx: Any, host: str) -> str:
    """Send a Wake-on-LAN packet to a host and wait for it to become reachable."""
    fleet = load_fleet_config()
    cfg = fleet.get(host)
    if not cfg:
        return f"Error: Unknown host '{host}'"
    if not cfg.wol_mac:
        return f"Error: Host '{host}' has no wol_mac configured"

    result = wake_host(cfg)
    if result.get("awake"):
        # A wake is a state change worth exporting: probe the host so the
        # fleet gauges reflect it just like any other probe (#1752). Fail-open.
        try:
            probe_host(cfg, try_wake=False)
        except Exception as exc:
            log.debug("scavenger wake probe failed for %s: %s", host, exc)
    return result["message"]


def scavenger_run(
    ctx: Any,
    command: str,
    repo_path: str = "",
    host: str = "",
    arch: str = "",
    image: str = "alpine:latest",
    mem: str = "16g",
    cpus: int = 8,
    network: str = "default",
) -> str:
    """Run a one-shot ephemeral container job on the best eligible scavenger host."""
    if network not in NETWORK_MODES:
        return f"Error: Invalid network '{network}'. Use 'none' (no network) or 'default'."

    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found at ~/.config/scavenger/fleet.json."

    try:
        if host:
            target_host = fleet.get(host)
            if not target_host:
                return f"Error: Unknown host '{host}'"
            status = probe_host(target_host, try_wake=True)
            if not status.eligible:
                return f"Error: Host '{host}' is not eligible: {status.reason}"
        else:
            target_host, status = select_best_host(fleet, preferred_arch=arch or None, allow_wake=True)
    except Exception as e:
        return f"Host selection failed: {e}"

    real_repo: Optional[str] = _resolve_local_path(ctx, repo_path)
    if real_repo and not os.path.isdir(os.path.join(real_repo, ".git")):
        real_repo = None

    job_dir = new_job_dir()
    started = time.monotonic()
    bundle_proc: Optional[subprocess.Popen[bytes]] = None
    try:
        if real_repo:
            bundle_proc = subprocess.Popen(
                ["git", "-C", real_repo, "bundle", "create", "-", "HEAD"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            ssh_wrapper = job_remote_script(
                target_host,
                command,
                job_dir,
                image=image,
                mem_limit=mem,
                cpus=cpus,
                network=network,
                repo_bundle=True,
            )
            ssh_proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", target_host.ssh_alias, ssh_wrapper],
                stdin=bundle_proc.stdout,
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
            if bundle_proc.stdout:
                bundle_proc.stdout.close()
            res = ssh_proc
        else:
            remote_script = job_remote_script(
                target_host,
                command,
                job_dir,
                image=image,
                mem_limit=mem,
                cpus=cpus,
                network=network,
                repo_bundle=False,
            )
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", target_host.ssh_alias, remote_script],
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
    except subprocess.TimeoutExpired:
        record_fleet_job(target_host.name, "timeout", time.monotonic() - started, parse_mem_limit(mem))
        return f"Error: Job timed out after 1800s on {target_host.name}"
    finally:
        if bundle_proc is not None and bundle_proc.stdout:
            bundle_proc.stdout.close()

    record_fleet_job(
        target_host.name,
        "success" if res.returncode == 0 else "failure",
        time.monotonic() - started,
        parse_mem_limit(mem),
    )

    output = [
        f"Host: {target_host.name} ({target_host.arch}) | Engine: {target_host.engine} | Image: {image}",
        f"Exit Code: {res.returncode}",
    ]
    if res.stdout:
        output.append("\n--- STDOUT ---\n" + res.stdout.strip())
    if res.stderr:
        output.append("\n--- STDERR ---\n" + res.stderr.strip())

    return "\n".join(output)


def scavenger_exec_native(ctx: Any, host: str, command: str) -> str:
    """Execute a command natively on the target host OS under the scavenger user."""
    fleet = load_fleet_config()
    cfg = fleet.get(host)
    if not cfg:
        return f"Error: Unknown host '{host}'"

    res = run_ssh(cfg.ssh_alias, command, timeout=1800)
    host_os = getattr(cfg, "os", "linux")
    output = [
        f"Host: {cfg.name} (native {host_os} {cfg.arch}) | User: scavenger",
        f"Exit Code: {res.returncode}",
    ]
    if res.stdout:
        output.append("\n--- STDOUT ---\n" + res.stdout.strip())
    if res.stderr:
        output.append("\n--- STDERR ---\n" + res.stderr.strip())

    return "\n".join(output)


# =============================================================================
# Stateful Environment Tools
# =============================================================================


def _resolve_seed_credentials(
    ctx: Any, providers: Optional[List[str]], include_gh_token: bool
) -> Tuple[Dict[str, str], Optional[str]]:
    """Resolve controller-side credentials for env seeding (#2337).

    Returns ``(creds, None)`` on success or ``({}, error)`` when a requested
    provider is unknown/unconfigured or no GitHub token can be resolved. The
    resolved values never leave the controller except through the 0600 store
    or in-memory exec forwarding, and callers must not echo them.
    """
    creds: Dict[str, str] = {}
    if providers:
        if not isinstance(providers, (list, tuple)) or not all(isinstance(n, str) for n in providers):
            return {}, "Error: providers must be a list of provider names."
        cfg = getattr(ctx, "config", None) if ctx is not None else None
        try:
            creds.update(resolve_provider_credentials(list(providers), config=cfg))
        except ValueError as e:
            return {}, f"Error: {e}"
    if include_gh_token:
        token, _source = resolve_gh_token()
        if not token:
            return (
                {},
                "Error: include_gh_token requested, but no GitHub token could be resolved (GH_TOKEN env, ghflow identity token file, or `gh auth token`).",
            )
        creds["GH_TOKEN"] = token
        creds["GITHUB_TOKEN"] = token
    return creds, None


def _env_create_success(res: EnvReservation, merged: Optional[Dict[str, str]]) -> str:
    """Build the success report for a fresh reservation."""
    env_note = f"\nEnv vars: {', '.join(sorted(merged))}" if merged else ""
    idle_note = f"\nIdle timeout: {res.idle_timeout}s (renews reset it)" if res.idle_timeout else ""
    return (
        f"Environment '{res.env_id}' reserved on {res.host} ({res.kind}).\n"
        f"TTL: {res.ttl_seconds}s (expires in {int(res.expires_at - time.time())}s)\n"
        f"Target: {res.container_name if res.kind == 'container' else res.workspace_path}\n"
        f"Image/Recipe: {res.image or 'N/A'}{env_note}{idle_note}"
    )


def scavenger_env_create(
    ctx: Any,
    env_id: str,
    host: str = "",
    kind: str = "container",
    image: str = "alpine:latest",
    recipe: str = "",
    setup_script: str = "",
    sync_dir: str = "",
    mem: str = "16g",
    cpus: int = 8,
    network: str = "default",
    ttl: str = "2h",
    idle_timeout: str = "",
    arch: str = "",
    env_vars: Optional[Dict[str, str]] = None,
    providers: Optional[List[str]] = None,
    include_gh_token: bool = False,
) -> str:
    """Reserve a stateful environment (container or native workspace) on the fleet."""
    invalid = _env_id_error(env_id) or _idle_timeout_error(idle_timeout)
    if invalid:
        return invalid
    if network not in NETWORK_MODES:
        return f"Error: Invalid network '{network}'. Use 'none' (no network) or 'default'."

    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found."

    real_sync: Optional[str] = _resolve_local_path(ctx, sync_dir)
    if real_sync and not os.path.isdir(real_sync):
        real_sync = None

    real_setup: Optional[str] = _resolve_local_path(ctx, setup_script)
    cfg = getattr(ctx, "config", None)
    ws_root = getattr(cfg, "workspace_path", None)
    recipes_dir = resolve_recipes_dir(default=os.path.join(str(ws_root), "dockerfiles") if ws_root else None)

    clean_env: Optional[Dict[str, str]] = None
    if env_vars:
        if not isinstance(env_vars, dict):
            return "Error: env_vars must be an object mapping names to values."
        try:
            clean_env = parse_env_assignments([f"{k}={v}" for k, v in env_vars.items()])
        except ValueError as e:
            return f"Error: {e}"

    seeded, seed_error = _resolve_seed_credentials(ctx, providers, include_gh_token)
    if seed_error:
        return seed_error
    merged: Optional[Dict[str, str]] = None
    if seeded or clean_env:
        # Explicit env_vars win over controller-side seeding for the same key.
        merged = {**seeded, **(clean_env or {})}

    try:
        res = env_create(
            fleet=fleet,
            env_id=env_id,
            host_name=host or None,
            kind=kind,
            image=image,
            recipe=recipe or None,
            setup_script=real_setup or None,
            sync_dir=real_sync,
            mem_limit=mem,
            cpus=cpus,
            network=network,
            ttl=ttl,
            idle_timeout=idle_timeout,
            arch=arch or None,
            recipes_dir=recipes_dir,
            env_vars=merged,
        )
        return _env_create_success(res, merged)
    except Exception as e:
        return f"Failed to create environment: {e}"


def scavenger_env_upgrade(
    ctx: Any,
    env_id: str,
    image: str = "",
    recipe: str = "",
    mem: str = "",
    cpus: int = 0,
    network: str = "default",
    ttl: str = "",
    force: bool = False,
) -> str:
    """Upgrade a container environment in place to a new image or recipe, preserving /workspace."""
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    if network not in NETWORK_MODES:
        return f"Error: Invalid network '{network}'. Use 'none' (no network) or 'default'."

    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found."

    cfg = getattr(ctx, "config", None)
    ws_root = getattr(cfg, "workspace_path", None)
    recipes_dir = resolve_recipes_dir(default=os.path.join(str(ws_root), "dockerfiles") if ws_root else None)

    try:
        res = env_upgrade(
            fleet=fleet,
            env_id=env_id,
            image=image or None,
            recipe=recipe or None,
            recipes_dir=recipes_dir,
            mem_limit=mem or None,
            cpus=cpus or None,
            network=network,
            ttl=ttl or None,
            force=force,
        )
    except Exception as e:
        return f"Failed to upgrade environment: {e}"
    return (
        f"Environment '{res.env_id}' upgraded on {res.host} (image {res.image}).\n"
        f"Volume {res.volume_name} preserved: /workspace files, git checkouts, and caches survived.\n"
        f"Controller-side env_vars carried over; no re-seeding needed.\n"
        f"TTL: {res.ttl_seconds}s (expires in {int(res.expires_at - time.time())}s)"
    )


def scavenger_env_renew(ctx: Any, env_id: str, ttl: str = "2h") -> str:
    """Extend an active environment lease in place (keep-awake) without destroying it."""
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    try:
        new_expires = env_renew(fleet, env_id, ttl=ttl)
    except ValueError as e:
        return f"Error: {e}"
    except Exception as e:
        return f"Failed to renew environment '{env_id}': {e}"
    remaining = int(new_expires - time.time())
    return (
        f"Lease for environment '{env_id}' renewed; expires in {remaining}s "
        f"(new expiration {int(new_expires)}). The environment was not restarted."
    )


async def scavenger_env_exec(
    ctx: Any,
    env_id: str,
    command: str,
    timeout: int = 1800,
    bg: bool = False,
    wake_on: str = "",
    env_vars: Optional[Dict[str, str]] = None,
) -> str:
    """
    Execute a command inside a reserved stateful environment.
    If bg=True, runs asynchronously in the background.
    Optional wake_on (e.g. 'exit', 'pattern:BUILD SUCCESSFUL', 'file:app.apk') arms an
    automated wake event so DecafClaw is woken when the condition triggers.
    Optional env_vars payload supplies execution-time environment variables.
    """
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    # find_lease() rebuilds the lease cache from the fleet on a miss, which sshs
    # to every host with a 20s timeout each (scavenger.py list_host_envs). Keep
    # it off the loop like any other blocking call (issue #2216).
    res = await asyncio.to_thread(find_lease, fleet, env_id)
    if not res:
        return f"Error: No active lease found for environment '{env_id}'"

    clean_extra: Optional[Dict[str, str]] = None
    if env_vars:
        if not isinstance(env_vars, dict):
            return "Error: env_vars must be an object mapping names to values."
        try:
            clean_extra = parse_env_assignments([f"{k}={v}" for k, v in env_vars.items()])
        except ValueError as e:
            return f"Error: {e}"

    if bg:
        log_file = f".scavenger_exec_{int(time.time())}.log"
        exit_file = f".scavenger_exec_{int(time.time())}.exit"
        bg_info = await asyncio.to_thread(
            env_exec_bg, fleet, res, command, log_file=log_file, exit_file=exit_file, extra_env=clean_extra
        )

        output = [
            f"Env: {res.env_id} | Host: {res.host} ({res.kind}) [BACKGROUND JOB]",
            f"PID: {bg_info['pid']} | Log: {bg_info['log_file']}",
        ]

        if wake_on:
            ts = int(time.time())
            sentinel_rel = f"tmp/scavenger/sentinels/{env_id}_{ts}.sentinel"
            cfg = getattr(ctx, "config", None)
            ws_path = getattr(cfg, "workspace_path", None) or os.getcwd()
            sentinel_abs = os.path.abspath(os.path.join(str(ws_path), sentinel_rel))

            if wake_on.startswith("pattern:"):
                w_type = "pattern"
                pattern = wake_on.split(":", 1)[1]
                target = log_file
            elif wake_on.startswith("file:"):
                w_type = "file"
                target = wake_on.split(":", 1)[1]
                pattern = ""
            else:
                w_type = "exit"
                target = exit_file
                pattern = ""

            await asyncio.to_thread(
                env_arm_watch,
                fleet=fleet,
                res=res,
                watch_type=w_type,
                sentinel_path=sentinel_abs,
                target=target,
                pattern=pattern,
                timeout_seconds=timeout,
            )

            armed_core = await _arm_watch_if_possible(
                ctx=ctx,
                sentinel_rel=sentinel_rel,
                reason=f"Scavenger env '{env_id}' background job completed ({wake_on})",
                timeout=timeout,
            )

            output.append(f"Sentinel: {sentinel_rel}")
            if armed_core:
                output.append("Wake Watcher: Armed! DecafClaw will autonomously wake when this condition triggers.")
            else:
                output.append(f"Wake Watcher: Ready. Call watch_file(path='{sentinel_rel}') to arm wake turn.")

        return "\n".join(output)

    # env_exec() ends in a blocking subprocess.run() over ssh. Calling it
    # directly from this coroutine stalls the whole event loop for the entire
    # remote command — HTTP and the scheduler all go dark at once,
    # and SIGTERM cannot be handled (issue #2216). Push it to a worker thread.
    proc = await asyncio.to_thread(env_exec, fleet, res, command, timeout_seconds=timeout, extra_env=clean_extra)
    output = [
        f"Env: {res.env_id} | Host: {res.host} ({res.kind})",
        f"Exit Code: {proc.returncode}",
    ]
    if proc.stdout:
        output.append("\n--- STDOUT ---\n" + proc.stdout.strip())
    if proc.stderr:
        output.append("\n--- STDERR ---\n" + proc.stderr.strip())

    return "\n".join(output)


def scavenger_env_set(
    ctx: Any,
    env_id: str,
    env_vars: Optional[Dict[str, str]] = None,
    clear: bool = False,
    providers: Optional[List[str]] = None,
    include_gh_token: bool = False,
) -> str:
    """Set or update environment variables stored for a reserved environment.

    ``providers`` / ``include_gh_token`` seed controller-side credentials
    (#2337) resolved from the controller's own config, so secret values never
    travel through tool arguments. Explicit ``env_vars`` win over seeded
    values for the same key.
    """
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    if env_vars is not None and not isinstance(env_vars, dict):
        return "Error: env_vars must be an object mapping names to values."
    clean_env: Optional[Dict[str, str]] = None
    if env_vars:
        try:
            clean_env = parse_env_assignments([f"{k}={v}" for k, v in env_vars.items()])
        except ValueError as e:
            return f"Error: {e}"

    seeded, seed_error = _resolve_seed_credentials(ctx, providers, include_gh_token)
    if seed_error:
        return seed_error
    final: Dict[str, str] = {**seeded, **(clean_env or {})}

    if clear:
        save_env_vars(env_id, final if final else None)
    elif final:
        merge_env_vars(env_id, final)

    current = load_env_vars(env_id)
    return f"Updated environment variables for '{env_id}' ({len(current)} keys: {', '.join(sorted(current.keys()))})"


async def scavenger_env_watch(
    ctx: Any,
    env_id: str,
    watch_type: str = "exit",
    target: str = ".scavenger_exec.log",
    pattern: str = "",
    timeout: int = 3600,
    reason: str = "",
) -> str:
    """
    Arm a custom event trigger on a reserved environment.
    Wakes DecafClaw when:
    - watch_type='exit': target exit sentinel file appears
    - watch_type='file': target file appears or is touched
    - watch_type='pattern': pattern matches in target log file
    """
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    # find_lease() rebuilds the lease cache from the fleet on a miss, which sshs
    # to every host with a 20s timeout each (scavenger.py list_host_envs). Keep
    # it off the loop like any other blocking call (issue #2216).
    res = await asyncio.to_thread(find_lease, fleet, env_id)
    if not res:
        return f"Error: No active lease found for environment '{env_id}'"

    ts = int(time.time())
    sentinel_rel = f"tmp/scavenger/sentinels/watch_{env_id}_{ts}.sentinel"
    cfg = getattr(ctx, "config", None)
    ws_path = getattr(cfg, "workspace_path", None) or os.getcwd()
    sentinel_abs = os.path.abspath(os.path.join(str(ws_path), sentinel_rel))

    # Arming runs ssh/python bookkeeping inline; keep it off the event loop for
    # the same reason as env_exec in scavenger_env_exec (issue #2216).
    await asyncio.to_thread(
        env_arm_watch,
        fleet=fleet,
        res=res,
        watch_type=watch_type,
        sentinel_path=sentinel_abs,
        target=target,
        pattern=pattern,
        timeout_seconds=timeout,
    )

    armed_core = await _arm_watch_if_possible(
        ctx=ctx,
        sentinel_rel=sentinel_rel,
        reason=reason or f"Scavenger watch fired on env '{env_id}' ({watch_type}: {pattern or target})",
        timeout=timeout,
    )

    lines = [
        f"Event watch armed on env '{env_id}' ({res.host}).",
        f"Condition: {watch_type} (target='{target}', pattern='{pattern}')",
        f"Sentinel: {sentinel_rel}",
    ]
    if armed_core:
        lines.append("Wake Watcher: Armed! DecafClaw will autonomously wake when this condition triggers.")
    else:
        lines.append(f"Wake Watcher: Ready. Call watch_file(path='{sentinel_rel}') to arm wake turn.")

    return "\n".join(lines)


def scavenger_env_info(ctx: Any, env_id: str) -> str:
    """Inspect targeted details and remaining TTL for a specific environment reservation."""
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    res = find_lease(fleet, env_id)
    if not res:
        return f"Error: No active lease found for environment '{env_id}'"

    now = time.time()
    rem = int(res.expires_at - now)
    rem_str = f"{rem}s" if rem > 0 else "EXPIRED"
    target = res.container_name if res.kind == "container" else (res.workspace_path or "")
    idle_note = f"\nIdle Timeout: {res.idle_timeout}s (renew resets it)" if res.idle_timeout else ""
    return (
        f"Environment: {res.env_id}\n"
        f"Host:        {res.host} ({res.kind})\n"
        f"Target:      {target}\n"
        f"Image:       {res.image or 'N/A'}\n"
        f"Expires In:  {rem_str} (TTL: {res.ttl_seconds}s){idle_note}"
    )


async def scavenger_env_terminal(ctx: Any, env_id: str, shell: str = "sh") -> str:
    """
    Open an interactive Canvas terminal tab connected directly into a scavenger environment.
    Embeds DecafClaw's native xterm.js PTY terminal widget in a new tab.
    """
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    # find_lease() rebuilds the lease cache from the fleet on a miss, which sshs
    # to every host with a 20s timeout each (scavenger.py list_host_envs). Keep
    # it off the loop like any other blocking call (issue #2216).
    res = await asyncio.to_thread(find_lease, fleet, env_id)
    if not res:
        return f"Error: No active lease found for environment '{env_id}'"

    host = fleet.get(res.host)
    if not host:
        return f"Error: Unknown host '{res.host}'"

    cfg = getattr(ctx, "config", None)
    ws_path = getattr(cfg, "workspace_path", None) or os.getcwd()
    term_dir = os.path.join(str(ws_path), "tmp", "scavenger", "terminals")
    os.makedirs(term_dir, exist_ok=True)
    wrapper_path = os.path.join(term_dir, f"{env_id}.sh")

    if res.kind == "native":
        ws = res.workspace_path or f"workspaces/{res.env_id}"
        remote_cmd = f"cd {home_shell_path(ws)} && exec ${{SHELL:-bash}} -l"
        ssh_args = ["ssh", "-t", "-o", "BatchMode=no", host.ssh_alias, remote_cmd]
    else:
        c_name = res.container_name or f"scavenger-env-{res.env_id}"
        remote_cmd = remote_argv([host.engine, "exec", "-it", c_name, shell])
        ssh_args = ["ssh", "-t", "-o", "BatchMode=no", host.ssh_alias, remote_cmd]

    script = f"""#!/bin/sh
exec {remote_argv(ssh_args)}
"""

    with open(wrapper_path, "w", encoding="utf-8") as f:
        f.write(script)
    os.chmod(wrapper_path, 0o755)

    session_id = uuid.uuid4().hex
    mgr = getattr(ctx, "manager", None)
    emit = mgr.emit if mgr else None

    result = await canvas.new_tab(
        cfg,
        ctx.conv_id,
        "terminal",
        {"session_id": session_id, "cwd": str(ws_path), "shell": wrapper_path},
        label=f"Terminal: {env_id}",
        emit=emit,
        enforce_agent_createable=False,
    )

    if not result.ok:
        return f"Error opening canvas terminal tab: {result.error}"

    tab_id = result.tab_id
    if not tab_id:
        return f"Error opening canvas terminal tab: {result.error}"

    registry = getattr(mgr, "terminal_registry", None)
    if not registry:
        return f"Canvas tab '{tab_id}' created, but terminal registry is not active on this server."

    try:
        await registry.spawn(ctx.conv_id, tab_id, session_id, str(ws_path), wrapper_path)
    except Exception as exc:
        await canvas.close_tab(cfg, ctx.conv_id, tab_id, emit=emit)
        return f"Failed to spawn terminal process: {exc}"

    return f"Opened interactive terminal in Canvas tab '{tab_id}' connected to scavenger environment '{env_id}' on {res.host}."


def scavenger_env_sync(ctx: Any, env_id: str, direction: str, local_path: str) -> str:
    """Sync files up to or down from a reserved environment."""
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    res = find_lease(fleet, env_id)
    if not res:
        return f"Error: No active lease found for environment '{env_id}'"

    # None means the path was empty or escaped the workspace (#2646); fall back
    # to the daemon cwd would bypass containment, so surface an error instead.
    real_path = _resolve_local_path(ctx, local_path)
    if real_path is None:
        return (
            f"Error: local_path '{local_path}' must resolve inside the workspace (empty or escaping paths are refused)."
        )
    try:
        count = env_sync(fleet, res, direction=direction, local_path=real_path)
        if count is not None:
            # Report what landed: "complete" alone hid zero-file syncs (#2403).
            return f"Sync {direction} complete between '{env_id}' and '{local_path}' ({count} entries synced)."
        return f"Sync {direction} complete between '{env_id}' and '{local_path}'."
    except Exception as e:
        return f"Sync failed: {e}"


def scavenger_env_destroy(ctx: Any, env_id: str) -> str:
    """Tear down a reserved environment and release its lease."""
    invalid = _env_id_error(env_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    ok = env_destroy(fleet, env_id)
    if ok:
        return f"Environment '{env_id}' destroyed and lease released."
    still = load_leases().get(env_id)
    if still:
        return (
            f"Failed to destroy environment '{env_id}' on {still.host} (host unreachable?); lease retained for retry."
        )
    return f"Environment '{env_id}' not found or already destroyed."


def scavenger_env_list(ctx: Any) -> str:
    """List all active environment reservations across the fleet, as reported by each host."""
    fleet = load_fleet_config()
    leases, unlisted, dropped = reconcile_leases(fleet)
    # Listing rebuilds the lease cache from the hosts; keep the fleet lease
    # gauges in step with leases.json state (#1752).
    refresh_fleet_lease_metrics()
    now = time.time()
    if not leases:
        parts = ["No active environment reservations."]
        if dropped:
            parts.append(_dropped_note(dropped))
        return "\n".join(parts)

    lines = [
        f"{'ENV_ID':<24} {'HOST':<12} {'KIND':<10} {'EXPIRES_IN':<12} {'TARGET'}",
        "-" * 75,
    ]
    for k, v in leases.items():
        rem = int(v.expires_at - now)
        rem_str = f"{rem}s" if rem > 0 else "EXPIRED"
        target = v.container_name if v.kind == "container" else (v.workspace_path or "")
        lines.append(f"{k:<24} {v.host:<12} {v.kind:<10} {rem_str:<12} {target}")
    if unlisted:
        lines.append(f"(could not list, showing cached records: {', '.join(unlisted)})")
    if dropped:
        lines.append(_dropped_note(dropped))

    return "\n".join(lines)


def _dropped_note(dropped: List[Tuple[str, str]]) -> str:
    """Name the hosts whose cached records were evicted, so a roster typo is visible."""
    hosts = ", ".join(sorted({host for _, host in dropped}))
    return f"(dropped cached records for hosts absent from fleet.json: {hosts})"


def scavenger_reap(ctx: Any) -> str:
    """Sweep and reap all expired environment reservations."""
    fleet = load_fleet_config()
    reaped = env_reap(fleet)
    if reaped:
        return f"Reaped {len(reaped)} expired environment(s): {', '.join(reaped)}"
    still_expired = [k for k, v in load_leases().items() if v.expires_at < time.time()]
    if still_expired:
        return (
            f"Could not reap {len(still_expired)} expired environment(s) ({', '.join(still_expired)}); "
            "their hosts are unreachable. They will be retried on the next sweep."
        )
    return "No expired environments to reap."


def scavenger_runner_path(ctx: Any) -> str:
    """Return the absolute path to the opencode scavenger runner executable."""
    runner_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "runners", "opencode_scavenger_runner.py"))
    return runner_script


def scavenger_env_checkpoint(ctx: Any, env_id: str, checkpoint_id: str) -> str:
    """Snapshot a container environment (rootfs image + /workspace archive) for fast forking."""
    invalid = _env_id_error(env_id) or _env_id_error(checkpoint_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found."
    try:
        record = env_checkpoint(fleet, env_id, checkpoint_id)
    except Exception as e:
        return f"Failed to create checkpoint: {e}"
    archive = checkpoint_archive_path(record.snapshot_path)
    size = os.path.getsize(archive) if os.path.isfile(archive) else 0
    return (
        f"Checkpoint '{record.checkpoint_id}' captured from environment '{record.source_env}' on {record.host}.\n"
        f"Image: {record.image}\n"
        f"Workspace archive: {archive} ({size} bytes)\n"
        f"Fork with scavenger_env_fork(checkpoint_id='{record.checkpoint_id}', new_env_id=...). "
        "Controller-side env_vars are never baked into the image or snapshot."
    )


def scavenger_checkpoint_list(ctx: Any) -> str:
    """List saved environment checkpoints."""
    records = checkpoint_list()
    if not records:
        return "No checkpoints saved."
    lines = []
    for r in records:
        archive = checkpoint_archive_path(r.snapshot_path)
        size = os.path.getsize(archive) if os.path.isfile(archive) else 0
        lines.append(
            f"- {r.checkpoint_id}: host={r.host}, source_env={r.source_env}, "
            f"image={r.image}, archive={archive} ({size} bytes), created={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r.created_at))}"
        )
    return "Saved checkpoints:\n" + "\n".join(lines)


def scavenger_checkpoint_delete(ctx: Any, checkpoint_id: str) -> str:
    """Delete a checkpoint's image, workspace archive, and record."""
    invalid = _env_id_error(checkpoint_id)
    if invalid:
        return invalid
    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found."
    try:
        warning = checkpoint_delete(fleet, checkpoint_id)
    except Exception as e:
        return f"Failed to delete checkpoint: {e}"
    note = f"\nWarning: {warning}" if warning else ""
    return f"Checkpoint '{checkpoint_id}' deleted (image, workspace archive, and record).{note}"


def scavenger_env_fork(
    ctx: Any,
    checkpoint_id: str,
    new_env_id: str,
    ttl: str = "2h",
    network: str = "default",
    env_vars: Optional[Dict[str, str]] = None,
    providers: Optional[List[str]] = None,
    include_gh_token: bool = False,
) -> str:
    """Materialize a fresh environment from a checkpoint on the checkpoint's host."""
    invalid = _env_id_error(checkpoint_id) or _env_id_error(new_env_id)
    if invalid:
        return invalid
    if network not in NETWORK_MODES:
        return f"Error: Invalid network '{network}'. Use 'none' (no network) or 'default'."
    fleet = load_fleet_config()
    if not fleet:
        return "Error: No fleet configuration found."

    clean_env: Optional[Dict[str, str]] = None
    if env_vars:
        if not isinstance(env_vars, dict):
            return "Error: env_vars must be an object mapping names to values."
        try:
            clean_env = parse_env_assignments([f"{k}={v}" for k, v in env_vars.items()])
        except ValueError as e:
            return f"Error: {e}"

    seeded, seed_error = _resolve_seed_credentials(ctx, providers, include_gh_token)
    if seed_error:
        return seed_error
    merged: Optional[Dict[str, str]] = None
    if seeded or clean_env:
        # Explicit env_vars win over controller-side seeding for the same key.
        merged = {**seeded, **(clean_env or {})}

    try:
        res = env_fork(
            fleet,
            checkpoint_id,
            new_env_id,
            ttl=ttl,
            network=network,
            env_vars=merged,
        )
    except Exception as e:
        return f"Failed to fork environment: {e}"
    env_note = f"\nEnv vars: {', '.join(sorted(merged))}" if merged else ""
    return (
        f"Environment '{res.env_id}' forked from checkpoint '{checkpoint_id}' on {res.host}.\n"
        f"TTL: {res.ttl_seconds}s (expires in {int(res.expires_at - time.time())}s)\n"
        f"Container: {res.container_name}\n"
        f"Volume: {res.volume_name}\n"
        f"Image: {res.image}{env_note}"
    )


TOOLS = {
    "scavenger_probe": scavenger_probe,
    "scavenger_wake": scavenger_wake,
    "scavenger_hold": scavenger_hold,
    "scavenger_release": scavenger_release,
    "scavenger_run": scavenger_run,
    "scavenger_exec_native": scavenger_exec_native,
    "scavenger_env_create": scavenger_env_create,
    "scavenger_env_upgrade": scavenger_env_upgrade,
    "scavenger_env_renew": scavenger_env_renew,
    "scavenger_env_exec": scavenger_env_exec,
    "scavenger_env_set": scavenger_env_set,
    "scavenger_env_watch": scavenger_env_watch,
    "scavenger_env_info": scavenger_env_info,
    "scavenger_env_terminal": scavenger_env_terminal,
    "scavenger_env_sync": scavenger_env_sync,
    "scavenger_env_destroy": scavenger_env_destroy,
    "scavenger_env_list": scavenger_env_list,
    "scavenger_reap": scavenger_reap,
    "scavenger_env_checkpoint": scavenger_env_checkpoint,
    "scavenger_env_fork": scavenger_env_fork,
    "scavenger_checkpoint_list": scavenger_checkpoint_list,
    "scavenger_checkpoint_delete": scavenger_checkpoint_delete,
    "scavenger_runner_path": scavenger_runner_path,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "scavenger_probe",
            "description": "Probe reachability, power status (AC vs battery), and eligibility of the LAN scavenger compute fleet.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Optional specific host name to probe (e.g. 'desktop-linux', 'laptop-mac'). Omit to probe all hosts.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_wake",
            "description": "Send a Wake-on-LAN magic packet to a sleep-capable scavenger host (e.g. sleep-capable desktop or AC-connected laptop).",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Target host name to wake.",
                    }
                },
                "required": ["host"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_hold",
            "description": "Place a temporary or indefinite hold flag on a scavenger host (~/.scavenger-hold) so probes skip scheduling work on it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Target host name to hold.",
                    },
                    "minutes": {
                        "type": "integer",
                        "description": "Optional hold duration in minutes (0 or omit for indefinite).",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional reason recorded in the hold file (e.g. 'gaming').",
                    },
                },
                "required": ["host"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_release",
            "description": "Remove a hold flag from a scavenger host so probes treat it as eligible again.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Target host name to release.",
                    }
                },
                "required": ["host"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_run",
            "description": "Run a one-shot ephemeral container job (tests, compilation) on the best eligible scavenger host.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to run inside the container (e.g. 'pytest tests/', 'cargo test').",
                    },
                    "repo_path": {
                        "type": "string",
                        "description": "Optional relative path to git repository to bundle and mount at /workspace (e.g. '.').",
                    },
                    "host": {
                        "type": "string",
                        "description": "Optional host name to target directly (bypasses automatic selection).",
                    },
                    "arch": {
                        "type": "string",
                        "enum": ["arm64", "x86_64"],
                        "description": "Optional architecture filter (e.g. 'arm64' or 'x86_64').",
                    },
                    "image": {
                        "type": "string",
                        "description": "Container image to use (default: 'alpine:latest').",
                    },
                    "mem": {
                        "type": "string",
                        "description": "Memory limit for container (default: '16g').",
                    },
                    "cpus": {
                        "type": "integer",
                        "description": "CPU core limit for container (default: 8).",
                    },
                    "network": {
                        "type": "string",
                        "enum": ["none", "default"],
                        "description": "Container network mode (default: 'default'). Use 'none' for test runs that need no downloads — it blocks all container network access, including the LAN.",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_exec_native",
            "description": "Execute a one-shot command natively on the target host OS under the isolated 'scavenger' user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {
                        "type": "string",
                        "description": "Host to target (e.g. 'desktop-linux', 'laptop-mac').",
                    },
                    "command": {
                        "type": "string",
                        "description": "Command to run natively on the host as user scavenger.",
                    },
                },
                "required": ["host", "command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_create",
            "description": "Reserve a persistent, warm execution environment (container with volume or native workspace) that stays alive across turns.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "Unique identifier for this environment (e.g. 'android-build', 'mlx-eval').",
                    },
                    "host": {
                        "type": "string",
                        "description": "Optional host name to target (e.g. 'desktop-linux', 'laptop-mac'). Omit for automatic selection.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["container", "native"],
                        "description": "Environment kind: 'container' (default, isolated container with volume) or 'native' (scoped OS directory for Apple Silicon MLX).",
                    },
                    "image": {
                        "type": "string",
                        "description": "Container image if kind='container' (e.g. 'node:22-bookworm', 'rust:latest').",
                    },
                    "recipe": {
                        "type": "string",
                        "description": "Optional recipe name from workspace dockerfiles/ or skills/scavenger/dockerfiles/ (e.g. 'android-builder', 'node-dev'). Automatically builds/caches remote image.",
                    },
                    "setup_script": {
                        "type": "string",
                        "description": "Optional path to an idempotent setup script (e.g. 'skills/scavenger/setup-scripts/setup-darwin-mlx.sh') to run once upon creation.",
                    },
                    "sync_dir": {
                        "type": "string",
                        "description": "Optional local directory to initial-sync into /workspace (e.g. 'decafclaw/contrib/android').",
                    },
                    "mem": {
                        "type": "string",
                        "description": "Memory limit for container (default: '16g').",
                    },
                    "cpus": {
                        "type": "integer",
                        "description": "CPU limit for container (default: 8).",
                    },
                    "network": {
                        "type": "string",
                        "enum": ["none", "default"],
                        "description": "Container network mode (default: 'default'). Use 'none' for environments that need no downloads — it blocks all container network access, including the LAN.",
                    },
                    "ttl": {
                        "type": "string",
                        "description": "Time to live before auto-reap (e.g. '2h', '1h', '30m'). Default: '2h'.",
                    },
                    "idle_timeout": {
                        "type": "string",
                        "description": "Optional idle window (e.g. '30m'): reap when no env-exec / env-renew activity lands within it, even while the TTL is active. Omit to disable idle reaping.",
                    },
                    "arch": {
                        "type": "string",
                        "enum": ["arm64", "x86_64"],
                        "description": "Optional architecture preference.",
                    },
                    "env_vars": {
                        "type": "object",
                        "description": "Environment variables passed to every later env-exec in this environment (e.g. API keys, model endpoints). Stored in a 0600 file on the controller and never written to container labels. Prefer 'providers'/'include_gh_token' for controller credentials so secret values never pass through tool arguments.",
                        "additionalProperties": {"type": "string"},
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["otari-homelab", "openai", "portia-llamacpp", "anthropic"],
                        },
                        "description": "Controller-side provider names whose credentials (from the controller's config) should be seeded into the environment's 0600 env_vars store, without passing secret values through tool arguments. 'otari-homelab' and 'openai' seed OPENAI_API_KEY/OPENAI_BASE_URL, 'portia-llamacpp' seeds PORTIA_API_KEY/PORTIA_BASE_URL, 'anthropic' seeds ANTHROPIC_API_KEY/ANTHROPIC_BASE_URL. Explicit env_vars win over seeded values.",
                    },
                    "include_gh_token": {
                        "type": "boolean",
                        "description": "When true, seed GH_TOKEN/GITHUB_TOKEN from the controller (GH_TOKEN env, ghflow identity token file, or `gh auth token`) into the environment's 0600 env_vars store.",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_upgrade",
            "description": "Upgrade a live container environment in place to a new image or rebuilt recipe: removes only the container and relaunches it attached to the same /workspace volume, so all files, git checkouts, and caches inside /workspace survive. Controller-side env_vars carry over without re-seeding. Refuses kind='native' environments and active background jobs (pass force=True to upgrade anyway). Use scavenger_env_destroy + scavenger_env_create only when you need a fresh volume.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "Environment to upgrade (must have an active lease, kind='container').",
                    },
                    "image": {
                        "type": "string",
                        "description": "New container image (e.g. 'opencode-dev:abc123'). Omit with recipe= to rebuild from a recipe, or omit both to relaunch the current image (e.g. after a manual container removal).",
                    },
                    "recipe": {
                        "type": "string",
                        "description": "Recipe name (Dockerfile) to resolve and build/cache on the host; its content-addressed tag becomes the new image.",
                    },
                    "mem": {
                        "type": "string",
                        "description": "Memory limit for the new container (default: the host's fleet default_memory).",
                    },
                    "cpus": {
                        "type": "integer",
                        "description": "CPU limit for the new container (default: the host's fleet default_cpus).",
                    },
                    "network": {
                        "type": "string",
                        "enum": ["none", "default"],
                        "description": "Network mode for the new container (default: 'default'). Pass 'none' to keep an offline environment offline.",
                    },
                    "ttl": {
                        "type": "string",
                        "description": "Reset the time to live (e.g. '2h'); omitted keeps the current expiry.",
                    },
                    "force": {
                        "type": "boolean",
                        "description": "Upgrade even if background jobs are running inside the container (running jobs die with the old container).",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_renew",
            "description": "Extend an active environment lease in place (keep-awake) without destroying or restarting it. Use for long or interactive jobs so containers, volumes, and native slots are not reaped mid-work; renewing also resets an idle_timeout window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier whose lease should be extended.",
                    },
                    "ttl": {
                        "type": "string",
                        "description": "New time to live measured from now (e.g. '2h', '1h', '30m'). Default: '2h'.",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "loop_reads": "remote",
        "loop_mutates": "remote",
        "function": {
            "name": "scavenger_env_exec",
            "description": "Run a command inside an active reserved environment. Supports synchronous and asynchronous background execution with optional wake triggers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier.",
                    },
                    "command": {
                        "type": "string",
                        "description": "Command to run inside the reserved workspace.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Timeout in seconds (default: 1800).",
                    },
                    "bg": {
                        "type": "boolean",
                        "description": "When true, run asynchronously in the background and return immediately without blocking the turn.",
                    },
                    "wake_on": {
                        "type": "string",
                        "description": "Optional automated wake condition when bg=true: 'exit' (when process exits), 'pattern:<regex>' (when log matches), or 'file:<rel_path>' (when file is created).",
                    },
                    "env_vars": {
                        "type": "object",
                        "description": "Optional execution-time environment variables for this run.",
                        "additionalProperties": {"type": "string"},
                    },
                },
                "required": ["env_id", "command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_set",
            "description": "Set or merge environment variables stored for a reserved environment. Supports controller-side credential seeding by provider name so secret values never pass through tool arguments.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier.",
                    },
                    "env_vars": {
                        "type": "object",
                        "description": "Dictionary of environment variables to set or merge. Optional when seeding via providers/include_gh_token.",
                        "additionalProperties": {"type": "string"},
                    },
                    "clear": {
                        "type": "boolean",
                        "description": "If true, clears existing stored variables before setting new ones. Default false merges.",
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["otari-homelab", "openai", "portia-llamacpp", "anthropic"],
                        },
                        "description": "Controller-side provider names whose credentials (from the controller's config) should be seeded into the environment's 0600 env_vars store, without passing secret values through tool arguments. Explicit env_vars win over seeded values.",
                    },
                    "include_gh_token": {
                        "type": "boolean",
                        "description": "When true, seed GH_TOKEN/GITHUB_TOKEN from the controller (GH_TOKEN env, ghflow identity token file, or `gh auth token`) into the environment's 0600 env_vars store.",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_watch",
            "description": "Arm an event watch on a reserved environment to wake DecafClaw when an exit, file creation, or stdio log pattern triggers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier.",
                    },
                    "watch_type": {
                        "type": "string",
                        "enum": ["exit", "file", "pattern"],
                        "description": "Event type to watch for: 'exit' (wait for .scavenger_exec.exit), 'file' (wait for target file), 'pattern' (regex match in target log).",
                    },
                    "target": {
                        "type": "string",
                        "description": "Target file to watch or tail (default: '.scavenger_exec.log').",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Regex pattern to match when watch_type='pattern'.",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Maximum seconds to wait before watch expires (default: 3600).",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason included in wake prompt (e.g. 'Build finished').",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_info",
            "description": "Inspect targeted status, target location, and remaining TTL for a single environment reservation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier to inspect.",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_terminal",
            "description": "Open an interactive live xterm.js terminal tab in the Canvas connected directly into a scavenger environment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier to connect to.",
                    },
                    "shell": {
                        "type": "string",
                        "description": "Shell to invoke inside container (default: 'sh' or 'bash').",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "loop_reads": "local",
        "loop_mutates": "remote",
        "function": {
            "name": "scavenger_env_sync",
            "description": "Sync files up to or down from an active reserved environment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The reserved environment identifier.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["up", "down"],
                        "description": "'up' to push local files into remote workspace, 'down' to pull remote files to local path.",
                    },
                    "local_path": {
                        "type": "string",
                        "description": "Local workspace relative directory path.",
                    },
                },
                "required": ["env_id", "direction", "local_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_destroy",
            "description": "Destroy a reserved environment, free its container/volume or workspace, and release its lease.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "The environment identifier to destroy.",
                    },
                },
                "required": ["env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_list",
            "description": "List all active reserved environments across the fleet with remaining TTL.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_reap",
            "description": "Sweep and reap any expired environment reservations across the fleet.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_checkpoint",
            "description": "Snapshot a warmed container environment so it can be forked into new environments in seconds: commits the container's rootfs layer to a local checkpoint image and archives its /workspace volume. Controller-side env_vars are never baked into the image or snapshot. Container environments only.",
            "parameters": {
                "type": "object",
                "properties": {
                    "env_id": {
                        "type": "string",
                        "description": "Environment to checkpoint (must have an active lease).",
                    },
                    "checkpoint_id": {
                        "type": "string",
                        "description": "Name for this checkpoint; it becomes the image tag suffix (scavenger-ckpt-<id>) and the snapshot directory name.",
                    },
                },
                "required": ["env_id", "checkpoint_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_env_fork",
            "description": "Materialize a fresh environment from a checkpoint on the checkpoint's host, without re-cloning or re-installing dependencies. Each fork gets its own container and volume, so /workspace edits stay isolated between forks and from the source environment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "checkpoint_id": {
                        "type": "string",
                        "description": "Checkpoint to fork from (see scavenger_checkpoint_list).",
                    },
                    "new_env_id": {
                        "type": "string",
                        "description": "Identifier for the new environment.",
                    },
                    "ttl": {
                        "type": "string",
                        "description": "Time to live before auto-reap (e.g. '2h', '30m'). Default: '2h'.",
                    },
                    "network": {
                        "type": "string",
                        "enum": ["none", "default"],
                        "description": "Container network mode (default: 'default'). Use 'none' for environments that need no downloads.",
                    },
                    "env_vars": {
                        "type": "object",
                        "description": "Environment variables passed to every later env-exec in this environment. Stored in a 0600 file on the controller, never inside the checkpoint image or snapshot.",
                        "additionalProperties": {"type": "string"},
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["otari-homelab", "openai", "portia-llamacpp", "anthropic"],
                        },
                        "description": "Controller-side provider names whose credentials should be seeded into the forked environment's 0600 env_vars store, without passing secret values through tool arguments.",
                    },
                    "include_gh_token": {
                        "type": "boolean",
                        "description": "When true, seed GH_TOKEN/GITHUB_TOKEN from the controller into the forked environment's 0600 env_vars store.",
                    },
                },
                "required": ["checkpoint_id", "new_env_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_checkpoint_list",
            "description": "List saved environment checkpoints (id, host, source environment, image tag, workspace archive).",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_checkpoint_delete",
            "description": "Delete a checkpoint: removes its committed image on the host, its workspace archive, and its record. Use when a checkpoint is no longer needed so no orphaned image or archive remains.",
            "parameters": {
                "type": "object",
                "properties": {
                    "checkpoint_id": {
                        "type": "string",
                        "description": "Checkpoint to delete.",
                    },
                },
                "required": ["checkpoint_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scavenger_runner_path",
            "description": "Return the absolute path to the opencode scavenger runner executable.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]


def get_tools(ctx: Any) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    return TOOLS, TOOL_DEFINITIONS


# ---------------------------------------------------------------------------
# Mise en Place probe: fleet lease capacity (#2164)
# ---------------------------------------------------------------------------


def scavenger_capacity_probe() -> MiseSection:
    """Report whether the scavenger fleet has hosts without an active lease.

    Consumed by the schedule timer's ``requires-capacity: scavenger`` gate:
    heavy compile/test work defers while every fleet host is leased, instead
    of contending for capacity that does not exist. Reads only local state
    (fleet.json plus the leases.json cache) — never SSHes, so collection
    stays inside the probe timeout. A zero-argument probe: the collector
    runs it in a worker thread with no context.
    """
    try:
        fleet = load_fleet_config()
    except (OSError, ValueError, KeyError) as exc:
        return MiseSection(
            name="scavenger",
            status=STATUS_FAULT,
            summary="fleet configuration unreadable",
            error=f"{type(exc).__name__}: {exc}",
        )
    if not fleet:
        return MiseSection(
            name="scavenger",
            status=STATUS_WAITING,
            summary="no scavenger fleet configured",
            data={"hosts": 0, "active_leases": 0, "available_hosts": 0},
        )

    now = time.time()
    leases = load_leases()
    active = [reservation for reservation in leases.values() if reservation.expires_at > now]
    leased_hosts = {reservation.host for reservation in active}
    available_hosts = sorted(name for name in fleet if name not in leased_hosts)

    if available_hosts:
        status = STATUS_OK
        summary = f"{len(available_hosts)}/{len(fleet)} hosts free, {len(active)} active lease(s)"
    else:
        status = STATUS_WAITING
        summary = f"fleet fully leased ({len(fleet)} hosts, {len(active)} active lease(s))"

    return MiseSection(
        name="scavenger",
        status=status,
        summary=summary,
        data={
            "hosts": len(fleet),
            "active_leases": len(active),
            "available_hosts": len(available_hosts),
            "leased_hosts": sorted(leased_hosts),
            "active_env_ids": sorted(reservation.env_id for reservation in active),
        },
    )


MISE_PROBES = {"scavenger": scavenger_capacity_probe}


# ---------------------------------------------------------------------------
# Stage runtime executor: runtime: scavenger stages (#2169)
# ---------------------------------------------------------------------------

#: Timeout for one scavenger stage job (seconds) — same ceiling the
#: ``scavenger_run`` tool applies to its SSH dispatch.
STAGE_JOB_TIMEOUT_SEC = 1800


def _dispatch_stage_job(command: str) -> str:
    """Blocking fleet dispatch for one stage: select a host, run the job, capture output.

    Runs under ``asyncio.to_thread`` from :func:`scavenger_stage_executor`.
    Raises :class:`~decafclaw.schedule_stages.StageFailure` on any dispatch
    failure (no fleet, no eligible host, timeout, non-zero exit) so the
    stage pipeline halts with the stage's failure context — a scavenger
    stage never falls back to local execution.
    """
    fleet = load_fleet_config()
    if not fleet:
        raise schedule_stages.StageFailure("no scavenger fleet configured (check ~/.config/scavenger/fleet.json)")
    try:
        target_host, _status = select_best_host(fleet, allow_wake=True)
    except Exception as e:
        log.warning("Scavenger stage host selection failed: %s", e)
        raise schedule_stages.StageFailure(f"fleet host selection failed: {e}") from e
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as out_f:
        try:
            code = execute_job(target_host, command, timeout_seconds=STAGE_JOB_TIMEOUT_SEC, stdout=out_f, stderr=out_f)
        except subprocess.TimeoutExpired as e:
            raise schedule_stages.StageFailure(
                f"scavenger job timed out after {STAGE_JOB_TIMEOUT_SEC}s on {target_host.name}"
            ) from e
        except OSError as e:
            raise schedule_stages.StageFailure(f"failed to dispatch scavenger job to {target_host.name}: {e}") from e
        out_f.seek(0)
        output = out_f.read().strip()
    if code != 0:
        detail = output or "(no output)"
        raise schedule_stages.StageFailure(f"scavenger job exited {code} on {target_host.name}: {detail[-2000:]}")
    lines = [f"Host: {target_host.name} ({target_host.arch})", f"Exit Code: {code}"]
    if output:
        lines.append("\n--- OUTPUT ---\n" + output)
    return "\n".join(lines)


async def scavenger_stage_executor(stage: Any) -> str:
    """Run one ``runtime: scavenger`` stage as a one-shot fleet job (#2169).

    Registered with :func:`decafclaw.schedule_stages.register_stage_runtime`
    at module load — the same cross-module pattern as the ``scavenger``
    capacity probe above. The stage's ``prompt`` is the job command; an
    empty prompt has nothing to run on the fleet and fails the stage. All
    fleet dispatch mechanics stay in this skill; core never imports them.
    """
    command = schedule_stages.stage_prompt(stage).strip()
    if not command:
        raise schedule_stages.StageFailure(
            f"scavenger stage {schedule_stages.stage_do(stage)!r} has no command to run on the fleet"
        )
    return await asyncio.to_thread(_dispatch_stage_job, command)


schedule_stages.register_stage_runtime(schedule_stages.RUNTIME_SCAVENGER, scavenger_stage_executor)
