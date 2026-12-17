"""In-place container image upgrades for scavenger environments (#2627).

Swap the image of a live ``kind="container"`` environment without touching
its ``/workspace`` volume: remove only ``scavenger-env-<env_id>``, then
launch a fresh container from the new image attached to the existing
``scavenger-vol-<env_id>``. Clones, worktrees, and caches inside
``/workspace`` survive, and the controller-side env_vars store (keyed by
``env_id``) carries over without re-seeding.

This module is a cohesive slice of the scavenger engine: it imports the
engine's helpers from ``scavenger`` (one direction only). ``scavenger``'s CLI
registers the ``env-upgrade`` command through a function-level import in
``build_parser`` to break the cycle — see CLAUDE.md's rule on function-level
imports.
"""

import dataclasses
import json
import os
import sys
import time
from typing import Dict, List, Optional

_skill_dir = os.path.dirname(os.path.abspath(__file__))
if _skill_dir not in sys.path:
    sys.path.insert(0, _skill_dir)

try:
    from contrib.skills.scavenger.scavenger import (
        DEFAULT_RECIPES_DIR,
        LABEL_CREATED_AT,
        LABEL_ENV_ID,
        LABEL_EXPIRES_AT,
        LABEL_TTL_SECONDS,
        EnvReservation,
        HostConfig,
        _load_fleet,
        container_exec_args,
        container_rm_args,
        container_run_args,
        ensure_remote_image,
        find_lease,
        parse_ttl,
        recipe_image_tag,
        refresh_fleet_lease_metrics,
        remote_argv,
        resolve_recipe,
        resolve_recipes_dir,
        run_ssh,
        update_leases,
        validate_env_id,
        volume_create_args,
    )
except ImportError:
    from scavenger import (  # type: ignore[no-redef]
        DEFAULT_RECIPES_DIR,
        LABEL_CREATED_AT,
        LABEL_ENV_ID,
        LABEL_EXPIRES_AT,
        LABEL_TTL_SECONDS,
        EnvReservation,
        HostConfig,
        _load_fleet,
        container_exec_args,
        container_rm_args,
        container_run_args,
        ensure_remote_image,
        find_lease,
        parse_ttl,
        recipe_image_tag,
        refresh_fleet_lease_metrics,
        remote_argv,
        resolve_recipe,
        resolve_recipes_dir,
        run_ssh,
        update_leases,
        validate_env_id,
        volume_create_args,
    )

#: Command probed inside a container to detect active background jobs (#2627).
#: ``ps`` is absent from some minimal images; a failing probe is treated as
#: "no jobs detected" (fail-open) rather than blocking the upgrade.
BG_JOB_PS_COMMAND = "ps -e -o pid=,comm="

#: Processes that are part of an idle scavenger container, not a background
#: job: the ``--init`` reaper, the ``sleep infinity`` keepalive, the shells
#: that carry exec sessions, and the ``ps`` probe itself.
_IDLE_PROCESS_NAMES = frozenset({"init", "sleep", "sh", "ps"})


def container_image_args(host: HostConfig, container: str) -> List[str]:
    """Build argv that prints the image a container was started from.

    Both engines speak the same Go-template flag here, so one form covers
    docker and podman. Used to recover the running image when the lease
    cache recorded none (host labels carry no image).
    """
    return [host.engine, "inspect", "-f", "{{.Config.Image}}", container]


def _bg_job_names(ps_stdout: str) -> List[str]:
    """Return process names from `ps` output that look like active background jobs.

    Pure function. Lines whose first token is not a PID (headers, blanks) are
    skipped; a process whose name is in :data:`_IDLE_PROCESS_NAMES` is part
    of the idle container, anything else (``node``, ``npm``, ``git``, ...) is
    reported so the caller can refuse to tear it down.
    """
    names: List[str] = []
    for line in (ps_stdout or "").splitlines():
        tokens = line.split()
        if not tokens or not tokens[0].isdigit():
            continue
        comm = " ".join(tokens[1:])
        if comm and comm not in _IDLE_PROCESS_NAMES:
            names.append(comm)
    return names


def _remote_container_image(host: HostConfig, container: str) -> Optional[str]:
    """Best-effort image name of a running container, or None when unknowable."""
    res = run_ssh(host.ssh_alias, remote_argv(container_image_args(host, container)), timeout=30)
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip() or None


def _resolve_upgrade_image(
    host: HostConfig,
    res: EnvReservation,
    c_name: str,
    image: Optional[str],
    recipe: Optional[str],
    recipes_dir: Optional[str],
) -> str:
    """Resolve the image the upgraded container will run.

    Order: the explicit ``image``, a ``recipe`` Dockerfile (content-addressed
    tag, built on the host when missing), the image recorded on the lease,
    and finally the running container itself. Raises ``ValueError`` when no
    source can be determined.
    """
    if recipe:
        resolved = resolve_recipe(recipe, recipes_dir)
        if not resolved:
            raise ValueError(f"Recipe '{recipe}' not found (searched {recipes_dir or DEFAULT_RECIPES_DIR})")
        rec_path, rec_kind = resolved
        if rec_kind != "dockerfile":
            raise ValueError(
                f"Recipe '{recipe}' is a setup script, not a Dockerfile; "
                "env-upgrade swaps container images, so pass image= or a Dockerfile recipe"
            )
        tag = recipe_image_tag(rec_path)
        ensure_remote_image(host, tag, rec_path)
        return tag
    if image:
        return image
    # No new image requested: recreate the container on the image it is
    # already running. Lease records rebuilt from host labels carry no
    # image, so fall back to inspecting the running container.
    current = res.image or _remote_container_image(host, c_name) or ""
    if not current:
        raise ValueError(
            f"env-upgrade needs image= or recipe=; environment '{res.env_id}' has no recorded "
            "image and the running container could not be inspected"
        )
    return current


def _launch_upgraded_container(
    host: HostConfig,
    c_name: str,
    v_name: str,
    image: str,
    mem_limit: Optional[str],
    cpus: Optional[int],
    network: str,
    labels: Dict[str, str],
) -> None:
    """Remove the old container and launch the new one on the same volume."""
    selinux_flag = ":Z" if host.needs_selinux_z else ""
    create_script = "\n".join(
        [
            "set -e",
            # Remove only the container. The volume keeps /workspace; the
            # `|| true` volume create is a no-op when it already exists and
            # mirrors env_create's tolerance for pre-owned names.
            f"{remote_argv(container_rm_args(host, c_name))} 2>/dev/null || true",
            f"{remote_argv(volume_create_args(host, v_name, labels))} >/dev/null 2>&1 || true",
            remote_argv(
                container_run_args(
                    host,
                    image,
                    ["sleep", "infinity"],
                    name=c_name,
                    detached=True,
                    remove=False,
                    volume=f"{v_name}:/workspace{selinux_flag}",
                    workdir="/workspace",
                    mem_limit=mem_limit if mem_limit is not None else host.default_memory,
                    cpus=cpus if cpus is not None else host.default_cpus,
                    network=network,
                    labels=labels,
                )
            ),
        ]
    )
    c_res = run_ssh(host.ssh_alias, create_script, timeout=60)
    if c_res.returncode != 0:
        raise RuntimeError(f"Failed to relaunch upgraded container on {host.name}: {(c_res.stderr or '').strip()}")


def env_upgrade(
    fleet: Dict[str, HostConfig],
    env_id: str,
    image: Optional[str] = None,
    recipe: Optional[str] = None,
    recipes_dir: Optional[str] = None,
    mem_limit: Optional[str] = None,
    cpus: Optional[int] = None,
    network: str = "default",
    ttl: Optional[str] = None,
    force: bool = False,
) -> EnvReservation:
    """Upgrade a live container environment in place to a new image or recipe (#2627).

    Stops and removes only ``scavenger-env-<env_id>`` — the
    ``scavenger-vol-<env_id>`` volume (``/workspace``) is left intact — and
    launches a fresh container from the resolved image on the same host,
    attached to the existing volume. Everything inside ``/workspace``
    (clones, worktrees, caches) survives; the controller-side ``env_vars``
    store is keyed by ``env_id`` and is never touched, so later ``env_exec``
    calls keep receiving the same variables without re-seeding.

    ``mem_limit``/``cpus`` default to the host's fleet defaults; ``ttl``
    resets the expiry, and omitting it keeps the current one.

    Raises ``ValueError`` when there is no active lease, the environment is
    ``kind="native"``, the host is unknown, the id is unsafe, or no image
    source can be determined; ``RuntimeError`` when an active background job
    is detected (unless ``force=True``) or the new container fails to launch.
    A launch failure leaves the lease in place, so retrying ``env_upgrade``
    (or ``env_destroy`` + ``env_create``) recovers the environment.
    """
    validate_env_id(env_id)
    now = time.time()
    res = find_lease(fleet, env_id)
    if not res or res.expires_at <= now:
        raise ValueError(f"No active lease for environment '{env_id}'")
    if res.kind != "container":
        raise ValueError(
            f"Environment '{env_id}' is kind='native'; env-upgrade is container-only "
            "(a native workspace has no container image to swap)"
        )
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host} for environment {env_id}")

    c_name = res.container_name or f"scavenger-env-{env_id}"
    v_name = res.volume_name or f"scavenger-vol-{env_id}"

    # Refuse to kill running work unless the caller accepts the loss. The
    # probe runs inside the still-alive container; any transport or engine
    # failure (including an image without `ps`) means "no jobs detected".
    if not force:
        ps_res = run_ssh(host.ssh_alias, remote_argv(container_exec_args(host, c_name, BG_JOB_PS_COMMAND)), timeout=30)
        jobs = _bg_job_names(ps_res.stdout or "") if ps_res.returncode == 0 else []
        if jobs:
            raise RuntimeError(
                f"Environment '{env_id}' has active background job(s): {', '.join(sorted(set(jobs)))}; "
                "pass force=True to upgrade anyway (running jobs die with the old container)"
            )

    new_image = _resolve_upgrade_image(host, res, c_name, image, recipe, recipes_dir)

    if ttl is not None:
        ttl_sec = parse_ttl(ttl)
        expires_at = now + ttl_sec
    else:
        ttl_sec = res.ttl_seconds
        expires_at = res.expires_at

    labels = {
        LABEL_ENV_ID: env_id,
        LABEL_EXPIRES_AT: str(int(expires_at)),
        # Creation time and lease identity survive the upgrade; only the
        # expiry (when a new ttl is given) and the image change.
        LABEL_CREATED_AT: str(int(res.created_at)),
        LABEL_TTL_SECONDS: str(ttl_sec),
    }
    _launch_upgraded_container(host, c_name, v_name, new_image, mem_limit, cpus, network, labels)

    upgraded = EnvReservation(
        env_id=env_id,
        host=host.name,
        kind="container",
        created_at=res.created_at,
        expires_at=expires_at,
        ttl_seconds=ttl_sec,
        container_name=c_name,
        volume_name=v_name,
        image=new_image,
    )

    def record(leases: Dict[str, EnvReservation]) -> None:
        leases[env_id] = upgraded

    update_leases(record)
    refresh_fleet_lease_metrics()
    return upgraded


def cmd_env_upgrade(args) -> int:
    fleet = _load_fleet(args)
    res = env_upgrade(
        fleet=fleet,
        env_id=args.env_id,
        image=args.image,
        recipe=args.recipe,
        recipes_dir=resolve_recipes_dir(args.recipes_dir, args.config),
        mem_limit=args.mem,
        cpus=args.cpus,
        network=args.network,
        ttl=args.ttl,
        force=args.force,
    )
    # Same convention as env-create: the upgraded lease is always JSON.
    print(json.dumps(dataclasses.asdict(res), indent=2))
    return 0


def add_upgrade_commands(add) -> None:
    """Register the env-upgrade CLI subcommand via scavenger's ``add`` factory.

    ``scavenger.build_parser`` calls this at parser-build time through a
    function-level import (the cycle breaker): the engine lives in
    ``scavenger``, so a module-level import here would be circular.
    """
    p = add(
        "env-upgrade",
        "Upgrade a container environment in place to a new image or recipe (always prints JSON)",
        cmd_env_upgrade,
    )
    p.add_argument("env_id", help="Environment identifier (must have an active container lease)")
    p.add_argument("--image", help="New container image (e.g. 'opencode-dev:abc123')")
    p.add_argument("--recipe", help="Recipe name (Dockerfile) to resolve and build/cache on the host")
    p.add_argument(
        "--recipes-dir",
        help="Directory of recipe Dockerfiles (default: `recipes_dir` in fleet.json, then ./dockerfiles)",
    )
    p.add_argument("--mem", help="Memory limit for the new container (default: the host's fleet default)")
    p.add_argument("--cpus", type=int, help="CPU limit for the new container (default: the host's fleet default)")
    p.add_argument(
        "--network",
        choices=["none", "default"],
        default="default",
        help="Network mode for the new container (default: 'default'; pass 'none' to keep it offline)",
    )
    p.add_argument("--ttl", help="Reset the time to live (e.g. '2h'); omit to keep the current expiry")
    p.add_argument(
        "--force",
        action="store_true",
        help="Upgrade even if background jobs are running inside the container (they die with it)",
    )
