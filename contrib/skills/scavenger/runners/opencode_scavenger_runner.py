#!/usr/bin/env python3
"""OpenCode Scavenger Runner — transparent proxy to remote Scavenger containers."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

DEFAULT_ENV_ID = "ghflow-worker"

# Reported by `--version` when no environment is leased. The recipe the fleet
# builds (opencode-dev) ships OpenCode 2.x, which is what decides whether
# callers pass --standalone. Bump this when the recipe's base version moves.
ADAPTER_TARGET_VERSION = "2.4.2"

# Provider credentials collect_env_vars forwards from the environment when the
# scavenger env_vars store does not supply them. GHFLOW_NOTES_DIR and
# GHFLOW_SESSION_DIR carry the session's artifact directory from run_queue: the
# ghflow CLI refuses an agent input file outside that tree, so they must reach
# the container process.
FORWARDED_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "PORTIA_BASE_URL",
    "PORTIA_API_KEY",
    "GEMINI_API_KEY",
    "OPENCODE_MODEL",
    "GHFLOW_CLI",
    "GHFLOW_NOTES_DIR",
    "GHFLOW_SESSION_DIR",
)


def _import_scavenger():
    """Import the scavenger module from either package or direct-script execution."""
    try:
        from contrib.skills.scavenger import scavenger as scavenger_mod
    except ImportError:
        repo_root = str(Path(__file__).resolve().parents[4])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from contrib.skills.scavenger import scavenger as scavenger_mod
    return scavenger_mod


def _load_env_vars_store(env_id: str) -> Dict[str, str]:
    """Read the controller's 0600 env-vars store, the documented credential channel."""
    try:
        return _import_scavenger().load_env_vars(env_id)
    except Exception as e:
        log.warning("Could not read scavenger env_vars store for %r (%s); falling back to environment", env_id, e)
        return {}


def _gh_auth_identity() -> Optional[str]:
    """Return the login of the controller's active `gh` account, when it can be resolved."""
    try:
        res = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except Exception as e:
        log.debug("Could not resolve the `gh auth token` identity: %s", e)
        return None
    return res.stdout.strip() or None


def get_token(destination: Optional[str] = None) -> Optional[str]:
    """Retrieve GitHub token from the environment, ghflow identity, else loudly from `gh auth token`.

    Preference order (see scavenger.resolve_gh_token):
    1. GH_TOKEN / GITHUB_TOKEN environment variables.
    2. Token file referenced in ~/.config/ghflow/identity.json (machine bot identity, e.g. MokaGnome).
    3. `gh auth token` fallback (active controller user).
    """
    token, source = _import_scavenger().resolve_gh_token()
    if source == "gh-auth" and token:
        identity = _gh_auth_identity()
        log.warning(
            "GH_TOKEN resolved from the `gh auth token` fallback (active identity %r); forwarding to %s. "
            "Store the token in the scavenger env_vars store for that environment to pin the identity explicitly.",
            identity or "unknown",
            destination or "the remote container",
        )
    return token


def _config_permission_warning(cfg_file: Path) -> Optional[str]:
    """Return a warning clause when the config file is group- or world-readable."""
    try:
        mode = stat.S_IMODE(cfg_file.stat().st_mode)
    except OSError as e:
        log.warning("Could not stat %s while checking credential permissions: %s", cfg_file, e)
        return None
    if mode & (stat.S_IRGRP | stat.S_IROTH):
        return f"mode {mode:04o} is group- or world-readable"
    return None


def _openai_base_url(url: Any) -> str:
    """Normalize an OpenAI-style provider URL down to the standard v1 base."""
    return str(url).replace("/responses", "")


def collect_env_vars(
    config_path: Optional[Path] = None,
    env_id: Optional[str] = None,
    destination: Optional[str] = None,
) -> Dict[str, str]:
    """Collect runtime credentials to forward in-memory into the remote container.

    Resolution order is the scavenger ``env_vars`` store first, then the process
    environment, then provider keys from decafclaw's config file. Values taken
    from the implicit config-file path are logged with their destination; the
    documented ``env_vars`` and environment paths are quiet.
    """
    stored = _load_env_vars_store(env_id) if env_id else {}
    env_vars: Dict[str, str] = dict(stored)

    for key in FORWARDED_ENV_KEYS:
        if key in env_vars:
            continue
        val = os.environ.get(key)
        if val:
            env_vars[key] = val

    cfg_file = config_path or (Path.home() / ".decafclaw/decafclaw/config.json")
    if cfg_file.is_file():
        try:
            cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
            providers = cfg_data.get("providers", {})
            from_config: List[str] = []
            if "OPENAI_API_KEY" not in env_vars:
                openai_cfg = providers.get("openai", {})
                openai_key = openai_cfg.get("api_key")
                if openai_key:
                    env_vars["OPENAI_API_KEY"] = openai_key
                    from_config.append("OPENAI_API_KEY")
                    if openai_cfg.get("url") and "OPENAI_BASE_URL" not in env_vars:
                        env_vars["OPENAI_BASE_URL"] = _openai_base_url(openai_cfg["url"])
                    elif "OPENAI_BASE_URL" not in env_vars:
                        env_vars["OPENAI_BASE_URL"] = "https://us.api.openai.com/v1"
            if "OPENAI_API_KEY" not in env_vars:
                # otari-homelab is this deployment's OpenAI-compatible gateway
                # (#2337). It fills in only when nothing else supplied a key,
                # so explicit env_vars and providers["openai"] keep precedence.
                otari_cfg = providers.get("otari-homelab") or {}
                otari_key = otari_cfg.get("api_key") if isinstance(otari_cfg, dict) else None
                if otari_key:
                    env_vars["OPENAI_API_KEY"] = otari_key
                    from_config.append("OPENAI_API_KEY (otari-homelab)")
                    if otari_cfg.get("url") and "OPENAI_BASE_URL" not in env_vars:
                        env_vars["OPENAI_BASE_URL"] = _openai_base_url(otari_cfg["url"])
            if "ANTHROPIC_API_KEY" not in env_vars:
                anthropic_cfg = providers.get("anthropic", {})
                anthropic_key = anthropic_cfg.get("api_key")
                if anthropic_key:
                    env_vars["ANTHROPIC_API_KEY"] = anthropic_key
                    from_config.append("ANTHROPIC_API_KEY")
                    if anthropic_cfg.get("url") and "ANTHROPIC_BASE_URL" not in env_vars:
                        env_vars["ANTHROPIC_BASE_URL"] = str(anthropic_cfg["url"])
            if "PORTIA_API_KEY" not in env_vars:
                portia_cfg = providers.get("portia-llamacpp", {})
                portia_key = portia_cfg.get("api_key")
                if portia_key:
                    env_vars["PORTIA_API_KEY"] = portia_key
                    from_config.append("PORTIA_API_KEY")
                    if portia_cfg.get("url") and "PORTIA_BASE_URL" not in env_vars:
                        env_vars["PORTIA_BASE_URL"] = str(portia_cfg["url"])
            if from_config:
                permission_clause = _config_permission_warning(cfg_file)
                suffix = f"; {permission_clause}" if permission_clause else ""
                log.warning(
                    "Forwarding %s from plaintext config file %s to %s%s",
                    ", ".join(from_config),
                    cfg_file,
                    destination or "the remote container",
                    suffix,
                )
        except Exception as e:
            log.warning(f"Failed to read provider keys from {cfg_file}: {e}")

    stored_gh = stored.get("GH_TOKEN") or stored.get("GITHUB_TOKEN")
    if stored_gh:
        env_vars["GH_TOKEN"] = stored_gh
        env_vars["GITHUB_TOKEN"] = stored_gh
    else:
        gh_tok = get_token(destination)
        if gh_tok:
            env_vars["GH_TOKEN"] = gh_tok
            env_vars["GITHUB_TOKEN"] = gh_tok

    return env_vars


#: Name of the log file the in-container guard appends the termination reason
#: to, under ``TMPDIR``: the session artifact tree when ``GHFLOW_SESSION_DIR``
#: is set (TMPDIR points there), otherwise the container's ``/tmp``.
WORKER_GUARD_LOG_NAME = "scavenger-worker-termination.log"

# POSIX sh script template (the container's /bin/sh is dash). __WORKER_CMD__
# is the already-quoted worker command line; __GUARD_LOG__ the quoted log
# path. See build_worker_guard_script().
_WORKER_GUARD_TEMPLATE = r"""
# decafclaw #2411: the container engine does not signal an exec'd process when
# the exec stream closes, so a worker whose controller died would be orphaned
# and keep writing to GitHub. This guard runs the worker as a child and
# terminates it when the stream's stdin hits EOF -- only a live controller
# holds that end open. The headless worker never reads stdin, so the guard
# consuming it is safe. The termination reason is recorded on stderr and in
# $TMPDIR/__GUARD_LOG_NAME__ (the session artifact tree when
# GHFLOW_SESSION_DIR is set).
#
# POSIX sends /dev/null as the stdin of background commands when job control
# is not active, so the stream stdin is dup'd to fd 3 here (in the foreground)
# and the watcher group is started with its stdin redirected from fd 3. Plain
# POSIX `read` then blocks on the real stream; bash's option for reading a
# chosen descriptor is rejected by the container's dash, where an errored
# watcher would kill the worker at once, so the script sticks to POSIX syntax.
exec 3<&0
if [ -n "${GHFLOW_SESSION_DIR:-}" ]; then
    mkdir -p "$GHFLOW_SESSION_DIR" || exit 1
fi
__WORKER_CMD__ </dev/null &
child=$!
{
    while IFS= read -r _scavenger_guard_line; do :; done
    if kill -0 "$child" 2>/dev/null; then
        reason="exec stream stdin reached EOF; the controller's stream closed"
        stamp="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        line="$stamp worker pid $child terminated: $reason"
        printf '%s\n' "$line" >> __GUARD_LOG__ 2>/dev/null || true
        printf '%s\n' "$line" >&2 || true
        kill "$child" 2>/dev/null || true
        # Escalate if the worker ignores SIGTERM so the orphan cannot linger.
        ( sleep 5; kill -0 "$child" 2>/dev/null && kill -9 "$child" ) &
    fi
} <&3 &
watcher=$!
wait "$child"
code=$?
kill "$watcher" 2>/dev/null || true
wait "$watcher" 2>/dev/null || true
exit $code
"""


def build_worker_guard_script(worker_cmd: str) -> str:
    """Build the ``sh -c`` script that runs a worker under the stdin-EOF guard (#2411).

    The container engine does not signal an exec'd process when the exec
    stream closes: a worker whose controller died was orphaned and kept
    writing to GitHub for about 40 minutes. The guard runs ``worker_cmd`` as a
    child and terminates it when the stream's stdin hits EOF -- only a live
    controller holds that end open -- recording the reason on stderr and in
    ``$TMPDIR/WORKER_GUARD_LOG_NAME``. The headless worker never reads stdin,
    so the guard consuming it is safe.
    """
    guard_log = f'"${{TMPDIR:-/tmp}}/{WORKER_GUARD_LOG_NAME}"'
    return (
        _WORKER_GUARD_TEMPLATE.replace("__WORKER_CMD__", worker_cmd)
        .replace("__GUARD_LOG_NAME__", WORKER_GUARD_LOG_NAME)
        .replace("__GUARD_LOG__", guard_log)
    )


def build_exec_command(
    engine: str,
    container_name: str,
    args: List[str],
    env_vars: Dict[str, str],
) -> List[str]:
    """Build container exec command line with direct environment arguments.

    The worker runs under the stdin-EOF guard (:func:`build_worker_guard_script`,
    #2411). When the session supplies ``GHFLOW_SESSION_DIR``, the guard creates
    that directory inside the container and it is used as ``TMPDIR``, so every
    temp file the worker writes lands in the session's own tree instead of the
    shared ``/tmp``. The directory is created there because the controller
    cannot touch the container's filesystem directly.
    """
    cmd: List[str] = [engine, "exec", "-i"]
    session_dir = env_vars.get("GHFLOW_SESSION_DIR")
    if session_dir:
        env_vars = dict(env_vars, TMPDIR=session_dir)
    for k, v in env_vars.items():
        cmd.extend(["-e", f"{k}={v}"])
    opencode = " ".join(shlex.quote(a) for a in ["opencode", *args])
    cmd.extend([container_name, "sh", "-c", build_worker_guard_script(opencode)])
    return cmd


def _active_lease(target_env: str, leases_file: Optional[Path]) -> Optional[Dict[str, Any]]:
    """Return the cached lease record for target_env, or None (missing/corrupt file tolerated)."""
    l_file = leases_file or (Path.home() / ".config/scavenger/leases.json")
    if not l_file.is_file():
        l_file = Path.home() / ".local/state/scavenger/leases.json"
    if not l_file.is_file():
        return None
    try:
        leases = json.loads(l_file.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"Could not load leases from {l_file}: {e}")
        return None
    return leases.get(target_env)


def _host_connection(host_name: str, fleet_file: Optional[Path]) -> Tuple[str, str]:
    """Resolve (ssh_alias, engine) for a fleet host, falling back to the name and podman."""
    ssh_alias = host_name
    engine = "podman"
    f_file = fleet_file or (Path.home() / ".config/scavenger/fleet.json")
    if f_file.is_file():
        try:
            fleet_data = json.loads(f_file.read_text(encoding="utf-8"))
            for h in fleet_data.get("hosts", []):
                if h.get("name") == host_name:
                    ssh_alias = h.get("ssh_alias") or host_name
                    engine = h.get("container", {}).get("engine", "podman")
                    break
        except Exception as e:
            log.warning(f"Could not load fleet from {f_file}: {e}")
    return ssh_alias, engine


def run_remote_opencode(
    args: List[str],
    env_id: Optional[str] = None,
    leases_file: Optional[Path] = None,
    fleet_file: Optional[Path] = None,
    config_path: Optional[Path] = None,
    stdin: Any = None,
) -> int:
    """Execute opencode command inside remote scavenger container over SSH.

    ``stdin`` defaults to a pipe this process holds open for the ssh session's
    lifetime (#2411): any death of this process closes it, the exec stream's
    stdin hits EOF inside the container, and the worker guard terminates the
    worker instead of leaving it orphaned to write to GitHub. An explicit
    ``stdin`` (an fd, ``subprocess.DEVNULL``, ...) is passed through unchanged.
    """
    target_env = env_id or os.environ.get("SCAVENGER_ENV_ID") or DEFAULT_ENV_ID

    # `--version` answers a question about the ADAPTER's worker, and callers such
    # as ghflow's worker_major() probe it before any environment exists. OpenCode
    # 2.x needs --standalone while 1.x rejects it, so answering "environment is
    # not active" here makes the caller fall back to 1.x and omit --standalone for
    # a 2.x worker. Report the real container version when one is leased, and the
    # adapter's declared target otherwise.
    version_probe = bool(args and args[0] in ("--version", "-V"))

    active_res = _active_lease(target_env, leases_file)
    if not active_res:
        if version_probe:
            sys.stdout.write(f"{ADAPTER_TARGET_VERSION}\n")
            return 0
        sys.stderr.write(
            f"Error: Scavenger environment '{target_env}' is not active.\n"
            f"Create it first with: scavenger_env_create or ./scripts/scavenger.py env-create\n"
        )
        return 2

    host_name = active_res.get("host")
    container_name = active_res.get("container_name")
    if not host_name or not container_name:
        sys.stderr.write(f"Error: Incomplete lease reservation for '{target_env}' (missing host/container).\n")
        return 2

    ssh_alias, engine = _host_connection(host_name, fleet_file)

    env_vars = collect_env_vars(config_path, env_id=target_env, destination=host_name)

    # Fast-path for session cleanup: opencode session delete <id>
    if len(args) >= 3 and args[0] == "session" and args[1] == "delete":
        sess_id = args[2]
        remote_cmd = f"{engine} exec {container_name} opencode session delete {sess_id}"
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", ssh_alias, remote_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return 0

    container_cmd = build_exec_command(engine, container_name, args, env_vars)
    remote_script = " ".join(shlex.quote(c) for c in container_cmd)
    ssh_cmd = ["ssh", "-o", "BatchMode=yes", ssh_alias, remote_script]

    # Liveness pipe (#2411): hold the write end for this process's lifetime.
    # Any death of this process closes it, the exec stream's stdin hits EOF
    # inside the container, and the worker guard terminates the worker instead
    # of leaving it orphaned to write to GitHub. An explicit ``stdin`` from the
    # caller is passed through unchanged.
    stdin_r: Optional[int] = None
    stdin_w: Optional[int] = None
    if stdin is None:
        stdin_r, stdin_w = os.pipe()
        stdin = stdin_r
    try:
        proc = subprocess.Popen(
            ssh_cmd,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    finally:
        if stdin_r is not None:
            # The child holds its own dup; the parent's copy is not needed.
            os.close(stdin_r)
            stdin_r = None

    try:
        if proc.stdout:
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
        proc.wait()
        return proc.returncode
    except BrokenPipeError:
        # The controller's stdout is gone: it died or stopped reading. Close
        # the stdin pipe now so the guard inside the container terminates the
        # worker at once (#2411), then stop relaying.
        log.debug("Controller stdout broke; closing the worker stdin pipe to trigger the guard")
        if stdin_w is not None:
            os.close(stdin_w)
            stdin_w = None
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return 130
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130
    finally:
        if stdin_w is not None:
            os.close(stdin_w)


# =============================================================================
# --smoke-test: deterministic preflight inside the leased container (#2337)
# =============================================================================

#: The token a generation round-trip must produce for the smoke test to pass.
SMOKE_MARKER = "SMOKE_OK"
SMOKE_PROMPT = "Reply with exactly one token and nothing else: SMOKE_OK"

#: At least one of these must be non-empty in the collected env, or the smoke
#: test fails closed before any container command runs.
PROVIDER_KEY_ENVS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "PORTIA_API_KEY")


def _remote_exec(
    engine: str,
    ssh_alias: str,
    container_name: str,
    env_vars: Dict[str, str],
    remote_cmd: str,
    timeout: int = 300,
) -> subprocess.CompletedProcess:
    """Run one command inside the leased container with the collected env, capturing output."""
    cmd: List[str] = [engine, "exec", "-i"]
    for k, v in sorted(env_vars.items()):
        cmd.extend(["-e", f"{k}={v}"])
    cmd.extend([container_name, "sh", "-c", remote_cmd])
    script = " ".join(shlex.quote(c) for c in cmd)
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", ssh_alias, script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _identity_ready(stdout: str) -> bool:
    """Parse `ghflow identity` output: ready only when its JSON says so."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return '"ready": true' in stdout or '"ready":true' in stdout
    return isinstance(data, dict) and data.get("ready") is True


def run_smoke_test(
    env_id: Optional[str] = None,
    leases_file: Optional[Path] = None,
    fleet_file: Optional[Path] = None,
    config_path: Optional[Path] = None,
    models: Optional[List[str]] = None,
) -> int:
    """Deterministic preflight inside the leased container (#2337).

    Verifies, failing closed (non-zero exit) on any gap:
    1. Required credentials are non-empty (GH_TOKEN plus one provider key).
    2. ``ghflow identity`` inside the container reports ``"ready": true``.
    3. Every requested model appears in ``opencode models``.
    4. A prompt round-trips ``SMOKE_OK`` from the target model.

    Returns 0 when every check passed, 2 when the environment is not leased,
    and 1 on any functional failure.
    """
    target_env = env_id or os.environ.get("SCAVENGER_ENV_ID") or DEFAULT_ENV_ID

    lease = _active_lease(target_env, leases_file)
    if not lease:
        sys.stderr.write(
            f"SMOKE FAIL: Scavenger environment '{target_env}' is not active (create it with scavenger_env_create).\n"
        )
        return 2
    host_name = lease.get("host")
    container_name = lease.get("container_name")
    if not host_name or not container_name:
        sys.stderr.write(f"SMOKE FAIL: Incomplete lease reservation for '{target_env}' (missing host/container).\n")
        return 2

    ssh_alias, engine = _host_connection(host_name, fleet_file)
    env_vars = collect_env_vars(config_path, env_id=target_env, destination=host_name)

    # 1. Credentials, resolved controller-side; never echoed.
    missing: List[str] = []
    if not env_vars.get("GH_TOKEN"):
        missing.append("GH_TOKEN")
    if not any(env_vars.get(k) for k in PROVIDER_KEY_ENVS):
        missing.append("a provider API key (" + " / ".join(PROVIDER_KEY_ENVS) + ")")
    if missing:
        sys.stderr.write(f"SMOKE FAIL credentials: missing {', '.join(missing)}.\n")
        return 1

    def check(label: str, remote_cmd: str, validate, timeout: int = 300) -> bool:
        try:
            proc = _remote_exec(engine, ssh_alias, container_name, env_vars, remote_cmd, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as e:
            sys.stderr.write(f"SMOKE FAIL {label}: {e}\n")
            return False
        ok, detail = validate(proc)
        if ok:
            sys.stdout.write(f"PASS {label}: {detail}\n")
        else:
            sys.stderr.write(f"SMOKE FAIL {label}: {detail}\n")
        return ok

    # 2. ghflow identity inside the container.
    if not env_vars.get("GHFLOW_CLI"):
        sys.stderr.write("SMOKE FAIL identity: GHFLOW_CLI is not forwarded to the container.\n")
        return 1

    def validate_identity(proc: subprocess.CompletedProcess) -> Tuple[bool, str]:
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return False, f"`ghflow identity` exited {proc.returncode}: {out.strip()[:200]}"
        if _identity_ready(proc.stdout or ""):
            return True, "identity ready"
        return False, f"`ghflow identity` did not report ready: {out.strip()[:200]}"

    if not check("identity", 'python3 "$GHFLOW_CLI" identity', validate_identity, timeout=60):
        return 1

    # 3. Requested models must be declared in the image.
    requested = [m.strip() for m in (models or []) if m.strip()]
    if requested:

        def validate_models(proc: subprocess.CompletedProcess) -> Tuple[bool, str]:
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0:
                return False, f"`opencode models` exited {proc.returncode}: {out.strip()[:200]}"
            missing_models = [m for m in requested if m not in (proc.stdout or "")]
            if missing_models:
                return False, f"declared models missing: {', '.join(missing_models)}"
            return True, f"models declared: {', '.join(requested)}"

        if not check("models", "opencode models", validate_models, timeout=120):
            return 1

    # 4. Generation round-trip on the target model (first requested, else
    #    OPENCODE_MODEL, else the image default).
    target_model = requested[0] if requested else (env_vars.get("OPENCODE_MODEL") or "").strip()
    gen_parts = ["opencode", "run"]
    if target_model:
        gen_parts += ["--model", target_model]
    gen_parts.append(SMOKE_PROMPT)

    def validate_generation(proc: subprocess.CompletedProcess) -> Tuple[bool, str]:
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return False, f"`opencode run` exited {proc.returncode}: {out.strip()[:200]}"
        if SMOKE_MARKER not in (proc.stdout or ""):
            return False, f"generation did not return {SMOKE_MARKER}: {out.strip()[:200]}"
        return True, f"returned {SMOKE_MARKER}"

    if not check("generation", " ".join(shlex.quote(p) for p in gen_parts), validate_generation, timeout=600):
        return 1

    sys.stdout.write("SMOKE OK: environment is ready for worker sessions.\n")
    return 0


def _smoke_main(args: List[str]) -> int:
    """Parse --smoke-test CLI arguments and run the preflight."""
    parser = argparse.ArgumentParser(
        prog="opencode-scavenger-runner --smoke-test",
        description="Verify credentials, ghflow identity, declared models, and a SMOKE_OK generation inside the leased container.",
    )
    parser.add_argument(
        "--env-id",
        default=None,
        help="Environment id to smoke test (default: SCAVENGER_ENV_ID or " + DEFAULT_ENV_ID + ")",
    )
    parser.add_argument("--models", default="", help="Comma-separated model ids that must be declared in the image")
    ns = parser.parse_args(args)
    models = [m.strip() for m in ns.models.split(",") if m.strip()]
    return run_smoke_test(env_id=ns.env_id, models=models or None)


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for standalone opencode runner adapter."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--smoke-test":
        sys.exit(_smoke_main(args[1:]))
    if not args:
        sys.stderr.write("Usage: opencode-scavenger-runner [opencode args...]\n")
        sys.exit(1)

    code = run_remote_opencode(args)
    sys.exit(code)


if __name__ == "__main__":
    main()
