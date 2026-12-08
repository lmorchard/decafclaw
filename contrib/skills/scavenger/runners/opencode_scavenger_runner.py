#!/usr/bin/env python3
"""OpenCode Scavenger Runner — transparent proxy to remote Scavenger containers."""

from __future__ import annotations

import json
import logging
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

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

    Preference order:
    1. GH_TOKEN / GITHUB_TOKEN environment variables.
    2. Token file referenced in ~/.config/ghflow/identity.json (machine bot identity, e.g. MokaGnome).
    3. `gh auth token` fallback (active controller user).
    """
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token

    # Check for a configured ghflow machine identity token file
    ghflow_id_file = Path.home() / ".config/ghflow/identity.json"
    if ghflow_id_file.is_file():
        try:
            id_data = json.loads(ghflow_id_file.read_text(encoding="utf-8"))
            tok_file_ref = id_data.get("token_file")
            if tok_file_ref:
                tok_path = Path(tok_file_ref).expanduser()
                if tok_path.is_file():
                    tok_val = tok_path.read_text(encoding="utf-8").strip()
                    if tok_val:
                        return tok_val
        except Exception as e:
            log.debug("Could not read ghflow identity token: %s", e)

    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
        token = res.stdout.strip()
    except Exception:
        token = None
    if not token:
        return None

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
                        # Normalize OpenAI responses URL down to standard v1 base
                        url = str(openai_cfg["url"]).replace("/responses", "")
                        env_vars["OPENAI_BASE_URL"] = url
                    elif "OPENAI_BASE_URL" not in env_vars:
                        env_vars["OPENAI_BASE_URL"] = "https://us.api.openai.com/v1"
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


def build_exec_command(
    engine: str,
    container_name: str,
    args: List[str],
    env_vars: Dict[str, str],
) -> List[str]:
    """Build container exec command line with direct environment arguments.

    When the session supplies ``GHFLOW_SESSION_DIR``, that directory is created
    inside the container and used as ``TMPDIR``, so every temp file the worker
    writes lands in the session's own tree instead of the shared ``/tmp``. The
    directory is created here because the controller cannot touch the
    container's filesystem directly.
    """
    cmd: List[str] = [engine, "exec", "-i"]
    session_dir = env_vars.get("GHFLOW_SESSION_DIR")
    if session_dir:
        env_vars = dict(env_vars, TMPDIR=session_dir)
    for k, v in env_vars.items():
        cmd.extend(["-e", f"{k}={v}"])
    opencode = " ".join(shlex.quote(a) for a in ["opencode", *args])
    if session_dir:
        script = f"mkdir -p {shlex.quote(session_dir)} && exec {opencode}"
        cmd.extend([container_name, "sh", "-c", script])
    else:
        cmd.extend([container_name, "opencode", *args])
    return cmd


def run_remote_opencode(
    args: List[str],
    env_id: Optional[str] = None,
    leases_file: Optional[Path] = None,
    fleet_file: Optional[Path] = None,
    config_path: Optional[Path] = None,
    stdin: Any = subprocess.DEVNULL,
) -> int:
    """Execute opencode command inside remote scavenger container over SSH."""
    target_env = env_id or os.environ.get("SCAVENGER_ENV_ID") or DEFAULT_ENV_ID

    # `--version` answers a question about the ADAPTER's worker, and callers such
    # as ghflow's worker_major() probe it before any environment exists. OpenCode
    # 2.x needs --standalone while 1.x rejects it, so answering "environment is
    # not active" here makes the caller fall back to 1.x and omit --standalone for
    # a 2.x worker. Report the real container version when one is leased, and the
    # adapter's declared target otherwise.
    version_probe = bool(args and args[0] in ("--version", "-V"))

    l_file = leases_file or (Path.home() / ".config/scavenger/leases.json")
    if not l_file.is_file():
        l_file = Path.home() / ".local/state/scavenger/leases.json"

    active_res = None
    if l_file.is_file():
        try:
            leases = json.loads(l_file.read_text(encoding="utf-8"))
            active_res = leases.get(target_env)
        except Exception as e:
            log.warning(f"Could not load leases from {l_file}: {e}")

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

    f_file = fleet_file or (Path.home() / ".config/scavenger/fleet.json")
    ssh_alias = host_name
    engine = "podman"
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

    proc = subprocess.Popen(
        ssh_cmd,
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    try:
        if proc.stdout:
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
        proc.wait()
        return proc.returncode
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 130


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for standalone opencode runner adapter."""
    args = sys.argv[1:] if argv is None else argv
    if not args:
        sys.stderr.write("Usage: opencode-scavenger-runner [opencode args...]\n")
        sys.exit(1)

    code = run_remote_opencode(args)
    sys.exit(code)


if __name__ == "__main__":
    main()
