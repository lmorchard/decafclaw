#!/usr/bin/env python3
"""
scavenger.py — Ephemeral container and reserved environment execution across LAN scavenger fleet.

Agentless, deterministic orchestration over SSH for running heavy compilation,
test suites, subagent sessions, and ML/GPU workloads on idle workstations and laptops.
Zero daemons on targets. Hard blast-radius containment via dedicated scavenger user.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable, Dict, Iterator, List, Optional, Tuple

log = logging.getLogger(__name__)

# Inside the DecafClaw server process, fold fleet probes, lease changes, and
# job outcomes into the Prometheus /metrics endpoint (#1752). The engine must
# also run standalone (#1731), so the import is optional and the fallbacks
# are no-ops; both paths keep the same signatures.
try:
    from decafclaw.metrics import record_fleet_host_status as _record_fleet_host_status
    from decafclaw.metrics import record_fleet_job as _record_fleet_job
    from decafclaw.metrics import record_fleet_leases as _record_fleet_leases
except ImportError:

    def _record_fleet_host_status(status: Any) -> None:
        """Standalone engine use: no metrics endpoint, recording is a no-op."""

    def _record_fleet_job(
        host: str,
        status: str,
        duration_seconds: float,
        offloaded_memory_bytes: Optional[float] = None,
    ) -> None:
        """Standalone engine use: no metrics endpoint, recording is a no-op."""

    def _record_fleet_leases(leases: Any, now: Optional[float] = None) -> None:
        """Standalone engine use: no metrics endpoint, recording is a no-op."""


def refresh_fleet_lease_metrics() -> None:
    """Snapshot the current lease cache into the fleet lease gauges (#1752).

    Called after every lease mutation (create, destroy, reap) and by the
    env-list tool so /metrics reflects leases.json state; a no-op when the
    engine runs outside the DecafClaw server process.
    """
    _record_fleet_leases(load_leases())


@dataclass
class HostConfig:
    name: str
    ssh_alias: str
    os: str = "linux"  # "linux" or "darwin"
    engine: str = "docker"  # "docker" or "podman"
    arch: str = "arm64"  # "arm64" or "x86_64"
    needs_selinux_z: bool = False  # Podman on SELinux (e.g. Bazzite Fedora)
    device_flags: List[str] = field(default_factory=list)  # e.g. ["--device", "/dev/dri"]
    wol_mac: Optional[str] = None  # Generic MAC address for Wake-on-LAN
    wol_broadcast: str = "255.255.255.255"
    wol_port: int = 9
    wol_wait_seconds: int = 10
    battery_check: bool = False  # Check pmset -g batt for AC power
    sunshine_check: bool = False  # Check if gaming/streaming is active
    hold_file: Optional[str] = None  # Extra host-side hold flag path to check on probe
    priority: int = 100  # Lower number = higher priority
    default_memory: str = "16g"
    default_cpus: int = 8
    pids_limit: int = 16384  # --pids-limit for every container; -1 disables the cap
    log_max_size: str = "10m"  # --log-opt max-size (docker/podman json-file driver)
    log_max_file: int = 3  # --log-opt max-file (docker/podman json-file driver)
    tags: List[str] = field(default_factory=list)
    gpu_type: Optional[str] = None  # "metal", "vulkan", "cuda", etc.
    gpu_passthrough_mode: Optional[str] = None  # "container_device", "native_only", etc.
    notes: str = ""


DEFAULT_FLEET: Dict[str, HostConfig] = {}
LEASES_FILE = os.path.expanduser("~/.config/scavenger/leases.json")


def find_fleet_config(config_path: Optional[str] = None) -> Optional[str]:
    """Return the fleet.json path to use (explicit path or first existing fallback), or None."""
    if not config_path:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        candidates = [
            os.path.expanduser("~/.config/scavenger/fleet.json"),
            os.path.join(script_dir, "..", "config", "scavenger_fleet.json"),
            os.path.join(os.getcwd(), "config", "scavenger_fleet.json"),
        ]
        for c in candidates:
            if os.path.isfile(c):
                config_path = c
                break

    if not config_path or not os.path.isfile(config_path):
        return None
    return config_path


def load_fleet_config(config_path: Optional[str] = None) -> Dict[str, HostConfig]:
    """Load declarative fleet configuration from JSON file with fallback paths."""
    config_path = find_fleet_config(config_path)
    if not config_path:
        return {}

    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    default_bcast = data.get("default_broadcast", "255.255.255.255")
    default_port = data.get("default_wol_port", 9)
    fleet: Dict[str, HostConfig] = {}
    for h in data.get("hosts", []):
        container = h.get("container", {})
        power = h.get("power", {})
        courtesy = h.get("courtesy", {})
        limits = h.get("limits", {})
        gpu = h.get("gpu", {})

        cfg = HostConfig(
            name=h["name"],
            ssh_alias=h.get("ssh_alias", f"scavenger-{h['name']}"),
            os=h.get("os", "linux"),
            engine=container.get("engine", "docker"),
            arch=h.get("arch", "x86_64"),
            needs_selinux_z=container.get("needs_selinux_z", False),
            device_flags=container.get("device_flags", []),
            wol_mac=power.get("wol_mac"),
            wol_broadcast=power.get("wol_broadcast", default_bcast),
            wol_port=power.get("wol_port", default_port),
            wol_wait_seconds=power.get("wol_wait_seconds", 10),
            battery_check=power.get("battery_guard", False),
            sunshine_check=courtesy.get("sunshine_check", False),
            hold_file=courtesy.get("hold_file") or h.get("hold_file"),
            priority=h.get("priority", 100),
            default_memory=limits.get("default_memory", "16g"),
            default_cpus=limits.get("default_cpus", 8),
            pids_limit=limits.get("pids_limit", 16384),
            log_max_size=limits.get("log_max_size", "10m"),
            log_max_file=limits.get("log_max_file", 3),
            tags=h.get("tags", []),
            gpu_type=gpu.get("type"),
            gpu_passthrough_mode=gpu.get("passthrough_mode"),
            notes=h.get("notes", ""),
        )
        fleet[cfg.name] = cfg
    return fleet


DEFAULT_RECIPES_DIR = "dockerfiles"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Build context passed to ``<engine> build`` for recipe images. The Dockerfile
# arrives on stdin (``-f -``) and no recipe uses COPY or ADD, so the context is
# never read — but the legacy builder still walks it and aborts on an entry it
# cannot stat. This is a literal shell command substitution, expanded by the
# remote shell at run time into a fresh empty directory (see
# ``image_build_args`` and ``ensure_remote_image``). It replaced a hardcoded
# ``/tmp``, which on macOS is ``/private/tmp`` — a shared directory whose
# foreign-owned entries (root ``__KMP_REGISTERED_LIB_*``, etc.) aborted every
# build. shlex.quote leaves ``$(...)`` intact so it survives ``remote_argv``.
EMPTY_BUILD_CONTEXT = "$(mktemp -d)"

# Placeholder for the caller-supplied build context. ``image_build_args`` runs
# the context through ``shlex.join`` (via ``remote_argv``), which would
# single-quote a ``$VAR`` into a literal so it never expands on the remote
# shell. ``ensure_remote_image`` builds with this token and replaces it after
# quoting, so the shell variable expands where the directory actually exists.
BUILD_CONTEXT_TOKEN = "SCAVENGER_BUILD_CONTEXT_SENTINEL"

# Environment variables for reserved environments live here rather than in the
# lease cache: reconcile_leases() rebuilds that cache from host labels, so
# anything stored there would be wiped on the next sweep. The file is mode 0600
# because it holds credentials.
ENV_VARS_FILE = os.path.expanduser("~/.config/scavenger/env-vars.json")

# Checkpoint metadata (#2612): one JSON record per saved checkpoint, mode 0600
# like the env-vars store. The record never carries env_vars values; secrets
# stay in ENV_VARS_FILE and are forwarded per-exec, never baked into an image
# or a workspace snapshot.
CHECKPOINTS_FILE = os.path.expanduser("~/.config/scavenger/checkpoints.json")

# Host-local directory holding each checkpoint's compressed /workspace archive
# (``workspace.tar.gz``) under ``<CHECKPOINTS_DIR>/<checkpoint_id>/``.
CHECKPOINTS_DIR = os.path.expanduser("~/.local/share/scavenger/checkpoints")

# Controller-side credential seeding (#2337): the plaintext provider config
# file used when no live Config is attached (standalone engine use). Inside
# the server, callers pass the live Config's providers instead.
PROVIDERS_CONFIG_FILE = os.path.expanduser("~/.decafclaw/decafclaw/config.json")

# Controller-side credential seeding (#2337): accepted provider names mapped
# to the (api-key, base-url) environment variables they populate. Seeding by
# provider name keeps secret values out of LLM tool arguments: the values are
# resolved here, on the controller, and stored in the 0600 env_vars store.
PROVIDER_ENV_MAP: Dict[str, Tuple[str, str]] = {
    "openai": ("OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "otari-homelab": ("OPENAI_API_KEY", "OPENAI_BASE_URL"),
    "portia-llamacpp": ("PORTIA_API_KEY", "PORTIA_BASE_URL"),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
}


def _provider_key_and_url(entry: Any) -> Tuple[str, str]:
    """Return (api_key, url) from a ProviderConfig dataclass or a plain config.json dict."""
    if isinstance(entry, dict):
        return str(entry.get("api_key") or ""), str(entry.get("url") or "")
    return str(getattr(entry, "api_key", "") or ""), str(getattr(entry, "url", "") or "")


def _provider_base_url(url_env: str, url: str) -> str:
    """Normalize a seeded base URL for its target variable.

    OpenAI-style providers may publish a ``/responses`` endpoint; the standard
    v1 base is what OpenAI-compatible clients expect (same normalization the
    runner applies when forwarding).
    """
    if url_env == "OPENAI_BASE_URL":
        return url.replace("/responses", "")
    return url


def resolve_provider_credentials(
    names: List[str], config: Any = None, config_file: Optional[str] = None
) -> Dict[str, str]:
    """Resolve named controller-side provider credentials into an env mapping (#2337).

    Provider entries come from ``config.providers`` (a live Config's
    ``dict[str, ProviderConfig]``) when it holds one, else from ``config_file``
    (default ``PROVIDERS_CONFIG_FILE``; plain dicts). Raises ValueError when a
    requested provider name is unknown or its entry holds no api_key, so a
    typo or an unconfigured provider fails closed instead of seeding nothing.
    """
    providers: Any = getattr(config, "providers", None) if config is not None else None
    source = "the live config"
    if not isinstance(providers, dict) or not providers:
        source = config_file or PROVIDERS_CONFIG_FILE
        try:
            with open(source, "r", encoding="utf-8") as f:
                providers = json.load(f).get("providers", {})
        except (OSError, ValueError) as e:
            raise ValueError(f"Could not read provider config from {source}: {e}") from e
    if not isinstance(providers, dict):
        providers = {}

    creds: Dict[str, str] = {}
    for name in names or []:
        if name not in PROVIDER_ENV_MAP:
            raise ValueError(f"Unknown provider {name!r}; known providers: {', '.join(sorted(PROVIDER_ENV_MAP))}")
        api_key, url = _provider_key_and_url(providers.get(name) or {})
        key_env, url_env = PROVIDER_ENV_MAP[name]
        if not api_key:
            raise ValueError(f"Provider {name!r} has no api_key in {source}")
        creds[key_env] = api_key
        if url:
            creds[url_env] = _provider_base_url(url_env, url)
    return creds


def resolve_gh_token() -> Tuple[Optional[str], str]:
    """Resolve a GitHub token controller-side (#2337).

    Returns ``(token, source)`` with source one of ``"env"``, ``"identity"``
    (the ghflow machine-identity token file), or ``"gh-auth"`` (the active
    ``gh auth token`` user). ``token`` is None when nothing is configured.
    """
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return token, "env"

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
                        return tok_val, "identity"
        except Exception as e:
            log.debug("Could not read ghflow identity token: %s", e)

    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True)
        token = res.stdout.strip()
    except Exception:
        token = None
    return (token, "gh-auth") if token else (None, "gh-auth")


# Container labels. Readers accept the previous decafclaw.* names so existing
# environments remain visible after the engine is made standalone.
LABEL_ENV_ID = "scavenger.env_id"
LABEL_EXPIRES_AT = "scavenger.expires_at"
LABEL_CREATED_AT = "scavenger.created_at"
LABEL_TTL_SECONDS = "scavenger.ttl_seconds"
LEGACY_LABEL_ENV_ID = "decafclaw.env_id"
LEGACY_LABEL_EXPIRES_AT = "decafclaw.expires_at"
LEGACY_LABEL_CREATED_AT = "decafclaw.created_at"
LEGACY_LABEL_TTL_SECONDS = "decafclaw.ttl_seconds"

#: Environment ids become container names, volume names, and remote workspace paths.
ENV_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$")


def validate_env_id(env_id: str) -> str:
    """Return env_id when it is a safe name component, else raise ValueError.

    The id is interpolated into container/volume names and remote paths, so it
    must not carry shell metacharacters, whitespace, or path separators.
    """
    if not isinstance(env_id, str) or not ENV_ID_PATTERN.fullmatch(env_id):
        raise ValueError(
            f"Invalid env_id {env_id!r}: use 1-63 letters, digits, '.', '_' or '-', starting with a letter or digit"
        )
    return env_id


def read_env_labels(labels: Dict[str, str]) -> Tuple[Optional[str], Optional[int]]:
    """Read (env_id, expires_at) from container labels, accepting scavenger.* and legacy decafclaw.* names."""
    env_id = labels.get(LABEL_ENV_ID) or labels.get(LEGACY_LABEL_ENV_ID) or None
    raw_expires = labels.get(LABEL_EXPIRES_AT) or labels.get(LEGACY_LABEL_EXPIRES_AT)
    try:
        expires_at = int(float(raw_expires)) if raw_expires else None
    except (TypeError, ValueError):
        expires_at = None
    return env_id, expires_at


def resolve_recipes_dir(
    flag: Optional[str] = None,
    config_path: Optional[str] = None,
    default: Optional[str] = None,
) -> str:
    """Pick the recipe directory: --recipes-dir flag, then fleet.json `recipes_dir`, then `default` or ./dockerfiles.

    A relative `recipes_dir` in fleet.json is resolved against the directory holding that file.
    """
    if flag:
        return os.path.abspath(os.path.expanduser(flag))

    found = find_fleet_config(config_path)
    if found:
        with open(found, "r", encoding="utf-8") as f:
            configured = json.load(f).get("recipes_dir")
        if configured:
            configured = os.path.expanduser(configured)
            if not os.path.isabs(configured):
                configured = os.path.join(os.path.dirname(os.path.abspath(found)), configured)
            return os.path.abspath(configured)

    return os.path.abspath(default or DEFAULT_RECIPES_DIR)


HOST_HOLD_HOME_REL = ".scavenger-hold"
HOST_HOLD_SHARED_PATH = "/tmp/scavenger-hold"
DEFAULT_HOLD_REASON = "Host-declared hold"


@dataclass
class HostStatus:
    name: str
    online: bool = False
    woken: bool = False
    arch: str = ""
    engine: str = ""
    engine_ok: bool = False
    eligible: bool = False
    reason: str = ""
    load_avg: str = ""
    mem_available_gb: Optional[float] = None
    on_ac_power: Optional[bool] = None
    is_gaming: bool = False
    held: bool = False
    hold_reason: Optional[str] = None
    hold_until: Optional[float] = None


def parse_hold_file(content: str, now: Optional[float] = None) -> Optional[Tuple[Optional[float], str]]:
    """Parse a host hold flag file body into ``(expires_at, reason)`` or ``None`` if expired.

    Supports:
    - empty file (e.g. ``touch ~/.scavenger-hold``) -> indefinite hold
    - JSON object ``{"expires_at": <epoch>, "reason": "..."}``
    - ``key=value`` lines (``expires_at=``, ``until=``, ``reason=``) or plain text reason
    """
    current = time.time() if now is None else now
    text = content.strip()
    if not text:
        return None, DEFAULT_HOLD_REASON

    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                raw_exp = data.get("expires_at")
                expires_at: Optional[float] = None
                if raw_exp is not None:
                    try:
                        expires_at = float(raw_exp)
                    except (TypeError, ValueError):
                        expires_at = None
                if expires_at is not None and expires_at <= current:
                    return None
                raw_reason = str(data.get("reason") or "").strip() or DEFAULT_HOLD_REASON
                return expires_at, raw_reason
        except json.JSONDecodeError:
            pass

    expires_at_kv: Optional[float] = None
    reason_kv: Optional[str] = None
    other_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().lower()
            val = v.strip()
            if key in ("expires_at", "until"):
                try:
                    expires_at_kv = float(val)
                    continue
                except ValueError:
                    pass
            elif key == "reason" and val:
                reason_kv = val
                continue
        other_lines.append(line)

    if expires_at_kv is not None and expires_at_kv <= current:
        return None
    reason = reason_kv or (" ".join(other_lines) if other_lines else DEFAULT_HOLD_REASON)
    return expires_at_kv, reason


def _parse_hold_section(
    lines: List[str], fallback_now: Optional[float] = None
) -> Optional[Tuple[Optional[float], str]]:
    """Parse ``---HOLD---`` probe section lines into the active hold, if any."""
    if not lines:
        return None

    host_now: Optional[float] = None
    idx = 0
    if lines[0].isdigit():
        try:
            host_now = float(lines[0])
            idx = 1
        except ValueError:
            pass
    now = host_now if host_now is not None else (time.time() if fallback_now is None else fallback_now)

    active: List[Tuple[Optional[float], str]] = []
    in_file = False
    buf: List[str] = []
    for line in lines[idx:]:
        if line.startswith("HOLD_BEGIN:"):
            in_file = True
            buf = []
        elif line == "HOLD_END" and in_file:
            parsed = parse_hold_file("\n".join(buf), now=now)
            if parsed is not None:
                active.append(parsed)
            in_file = False
            buf = []
        elif in_file:
            buf.append(line)

    if not active:
        return None
    # Prefer an indefinite hold (expires_at is None), else the latest expiry.
    for exp, rsn in active:
        if exp is None:
            return None, rsn
    return max(active, key=lambda item: item[0] or 0.0)


def _format_hold_reason(reason: str, hold_until: Optional[float]) -> str:
    """Format a concise human-readable hold reason for probe output."""
    base = reason if reason == DEFAULT_HOLD_REASON else f"Host on hold: {reason}"
    if hold_until is not None:
        until_str = time.strftime("%H:%M", time.localtime(hold_until))
        return f"{base} (until {until_str})"
    return base


@dataclass
class EnvReservation:
    env_id: str
    host: str
    kind: str  # "container" or "native"
    created_at: float
    expires_at: float
    ttl_seconds: int
    container_name: Optional[str] = None
    volume_name: Optional[str] = None
    workspace_path: Optional[str] = None
    image: Optional[str] = None


# -----------------------------------------------------------------------------
# Per-environment variables (~/.config/scavenger/env-vars.json, mode 0600)
# -----------------------------------------------------------------------------


def _load_env_vars_file() -> Dict[str, Dict[str, str]]:
    """Read the env-vars store, tolerating a missing or corrupt file."""
    try:
        with open(ENV_VARS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(env_id): {str(k): str(v) for k, v in vals.items()}
        for env_id, vals in data.items()
        if isinstance(vals, dict)
    }


def _write_env_vars_file(data: Dict[str, Dict[str, str]]) -> None:
    """Write the env-vars store atomically with mode 0600."""
    os.makedirs(os.path.dirname(ENV_VARS_FILE), exist_ok=True)
    tmp_path = ENV_VARS_FILE + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp_path, ENV_VARS_FILE)
    os.chmod(ENV_VARS_FILE, 0o600)


def save_env_vars(env_id: str, env_vars: Optional[Dict[str, str]]) -> None:
    """Replace the stored variables for one environment (an empty mapping clears them)."""
    data = _load_env_vars_file()
    if env_vars:
        data[env_id] = dict(env_vars)
    else:
        data.pop(env_id, None)
    _write_env_vars_file(data)


def merge_env_vars(env_id: str, new_vars: Dict[str, str]) -> Dict[str, str]:
    """Merge new variables into the stored mapping for an environment and save them.
    Returns the resulting dictionary.
    """
    data = _load_env_vars_file()
    current = dict(data.get(env_id) or {})
    current.update(new_vars)
    data[env_id] = current
    _write_env_vars_file(data)
    return current


def load_env_vars(env_id: str) -> Dict[str, str]:
    """Return the stored variables for one environment, or an empty mapping."""
    return dict(_load_env_vars_file().get(env_id) or {})


def drop_env_vars(env_id: str) -> None:
    """Remove stored variables for one environment; never raise."""
    data = _load_env_vars_file()
    if data.pop(env_id, None) is not None:
        _write_env_vars_file(data)


def parse_env_assignments(values: Optional[List[str]]) -> Dict[str, str]:
    """Parse repeated KEY=VALUE assignments, rejecting malformed entries."""
    parsed: Dict[str, str] = {}
    for raw in values or []:
        if "=" not in raw:
            raise ValueError(f"--env expects KEY=VALUE, got {raw!r}")
        key, _, value = raw.partition("=")
        key = key.strip()
        if not key:
            raise ValueError(f"--env expects a non-empty KEY, got {raw!r}")
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            raise ValueError(f"--env KEY must be a valid environment variable name, got {key!r}")
        parsed[key] = value
    return parsed


def load_env_file(path: str) -> Dict[str, str]:
    """Parse a file containing environment variables (.env format or JSON)."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Environment payload file not found: {path}")
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
    lines: List[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return parse_env_assignments(lines)


def parse_ttl(ttl_str: str) -> int:
    """Parse time string like '1h', '30m', '120s' into seconds."""
    m = re.match(r"^(\d+)([smhd]?)$", ttl_str.strip().lower())
    if not m:
        return 3600
    val, unit = int(m.group(1)), m.group(2)
    if unit == "m":
        return val * 60
    elif unit == "h":
        return val * 3600
    elif unit == "d":
        return val * 86400
    return val


#: Docker-style memory-limit suffixes, in bytes (binary, like the engines).
_MEM_UNIT_FACTORS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4, "p": 1024**5}


def parse_mem_limit(mem: str) -> Optional[int]:
    """Parse a container memory limit like '16g', '512m', or '1073741824' into bytes.

    Pure function for the offloaded-memory metrics (#1752); returns None for
    empty or unparseable values rather than guessing.
    """
    if not mem or not isinstance(mem, str):
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kmgtp]?)i?b?\s*$", mem, re.IGNORECASE)
    if not m:
        return None
    factor = _MEM_UNIT_FACTORS[m.group(2).lower()]
    return int(float(m.group(1)) * factor)


# -----------------------------------------------------------------------------
# Lease cache (~/.config/scavenger/leases.json)
#
# The hosts are the record of their environments: containers and volumes carry
# scavenger.* labels, and native workspaces hold a small lease file. The local
# leases.json is only a cache, rebuilt from the hosts by reconcile_leases().
# -----------------------------------------------------------------------------

NATIVE_LEASE_FILE = ".scavenger-lease.json"


@contextlib.contextmanager
def _leases_lock() -> Iterator[None]:
    """Hold an exclusive advisory lock for read-modify-write cycles on the cache."""
    os.makedirs(os.path.dirname(LEASES_FILE), exist_ok=True)
    with open(LEASES_FILE + ".lock", "a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_f, fcntl.LOCK_UN)


def load_leases() -> Dict[str, EnvReservation]:
    """Load the lease cache from disk.

    A corrupt cache is logged and moved aside (never silently treated as the
    truth); callers rebuild it from the hosts with reconcile_leases().
    """
    if not os.path.isfile(LEASES_FILE):
        return {}
    try:
        with open(LEASES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {k: EnvReservation(**v) for k, v in data.items()}
    except (OSError, ValueError, TypeError, AttributeError) as e:
        quarantine = f"{LEASES_FILE}.corrupt-{int(time.time())}"
        log.error(
            "Lease cache %s is unreadable (%s); moving to %s and rebuilding from hosts", LEASES_FILE, e, quarantine
        )
        try:
            os.replace(LEASES_FILE, quarantine)
        except OSError as move_err:
            log.error("Could not move corrupt lease cache aside: %s", move_err)
        return {}


def _write_leases(leases: Dict[str, EnvReservation]) -> None:
    os.makedirs(os.path.dirname(LEASES_FILE), exist_ok=True)
    tmp_path = LEASES_FILE + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump({k: dataclasses.asdict(v) for k, v in leases.items()}, f, indent=2)
    os.replace(tmp_path, LEASES_FILE)


def save_leases(leases: Dict[str, EnvReservation]) -> None:
    """Save the lease cache to disk atomically, under the file lock."""
    with _leases_lock():
        _write_leases(leases)


def update_leases(mutate: Callable[[Dict[str, EnvReservation]], None]) -> Dict[str, EnvReservation]:
    """Read-modify-write the cache under the file lock so concurrent writers do not lose updates."""
    with _leases_lock():
        leases = load_leases()
        mutate(leases)
        _write_leases(leases)
        return leases


def parse_engine_json(text: str) -> List[Dict[str, Any]]:
    """Parse `ps`/`volume ls --format json` output: a JSON array (podman) or one object per line (docker)."""
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return [d for d in data if isinstance(d, dict)]
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def parse_labels(raw: Any) -> Dict[str, str]:
    """Normalize labels: podman gives a dict, docker a 'k=v,k2=v2' string."""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    labels = {}
    for part in str(raw).split(","):
        key, sep, value = part.partition("=")
        if sep:
            labels[key.strip()] = value
    return labels


def _reservation_from_labels(
    labels: Dict[str, str],
    host_name: str,
    container_name: Optional[str] = None,
    volume_name: Optional[str] = None,
    image: Optional[str] = None,
) -> Optional[EnvReservation]:
    env_id, expires_at = read_env_labels(labels)
    if not env_id or expires_at is None:
        return None
    try:
        created_at = float(labels.get(LABEL_CREATED_AT) or labels.get(LEGACY_LABEL_CREATED_AT, 0.0))
    except ValueError:
        created_at = 0.0
    raw_ttl = labels.get(LABEL_TTL_SECONDS) or labels.get(LEGACY_LABEL_TTL_SECONDS)
    try:
        ttl_seconds = int(raw_ttl) if raw_ttl else 0
    except (TypeError, ValueError):
        ttl_seconds = 0
    if not ttl_seconds and created_at:
        ttl_seconds = int(expires_at - created_at)
    return EnvReservation(
        env_id=env_id,
        host=host_name,
        kind="container",
        created_at=created_at,
        expires_at=expires_at,
        ttl_seconds=ttl_seconds,
        container_name=container_name,
        volume_name=volume_name,
        image=image,
    )


def native_lease_json(res: EnvReservation) -> str:
    """Single-line JSON written into a native workspace as its lease file."""
    return json.dumps(
        {
            "env_id": res.env_id,
            "created_at": res.created_at,
            "expires_at": res.expires_at,
            "ttl_seconds": res.ttl_seconds,
        }
    )


def list_host_script(host: HostConfig) -> str:
    """Remote script that lists labelled containers, labelled volumes, and native lease files."""
    containers = remote_argv(list_containers_args(host))
    volumes = remote_argv(list_volumes_args(host))
    return f"""
echo ---CONTAINERS---
{containers} || echo ---FAILED---
echo ---VOLUMES---
{volumes} || echo ---FAILED---
echo ---NATIVE---
for f in "$HOME"/workspaces/*/{NATIVE_LEASE_FILE}; do
    if [ -f "$f" ]; then cat "$f"; echo; fi
done
echo ---END---
"""


def parse_host_listing(host_name: str, output: str) -> Optional[List[EnvReservation]]:
    """Turn list_host_script output into reservations. None means the listing is not trustworthy."""
    markers = {"---CONTAINERS---": "containers", "---VOLUMES---": "volumes", "---NATIVE---": "native"}
    sections: Dict[str, List[str]] = {"containers": [], "volumes": [], "native": []}
    current: Optional[str] = None
    complete = False
    for line in output.splitlines():
        line = line.strip()
        if line == "---FAILED---":
            return None
        if line == "---END---":
            complete = True
            break
        if line in markers:
            current = markers[line]
        elif current:
            sections[current].append(line)
    if not complete:
        return None

    found: Dict[str, EnvReservation] = {}
    try:
        for row in parse_engine_json("\n".join(sections["containers"])):
            names = row.get("Names")
            name = names[0] if isinstance(names, list) and names else (names if isinstance(names, str) else None)
            res = _reservation_from_labels(
                parse_labels(row.get("Labels")),
                host_name,
                container_name=name,
                volume_name=None,
                image=row.get("Image"),
            )
            if res:
                res.volume_name = f"scavenger-vol-{res.env_id}"
                found[res.env_id] = res
        for row in parse_engine_json("\n".join(sections["volumes"])):
            res = _reservation_from_labels(parse_labels(row.get("Labels")), host_name, volume_name=row.get("Name"))
            if not res:
                continue
            if res.env_id in found:
                found[res.env_id].volume_name = res.volume_name
            else:
                found[res.env_id] = res
    except ValueError as e:
        log.warning("Could not parse container listing from %s: %s", host_name, e)
        return None

    for line in sections["native"]:
        if not line:
            continue
        try:
            data = json.loads(line)
            env_id = str(data["env_id"])
            found[env_id] = EnvReservation(
                env_id=env_id,
                host=host_name,
                kind="native",
                created_at=float(data.get("created_at", 0.0)),
                expires_at=float(data["expires_at"]),
                ttl_seconds=int(data.get("ttl_seconds", 0)),
                workspace_path=f"workspaces/{env_id}",
            )
        except (ValueError, KeyError, TypeError) as e:
            log.warning("Ignoring unreadable native lease file on %s (%s): %r", host_name, e, line)
    return list(found.values())


def list_host_envs(host: HostConfig) -> Optional[List[EnvReservation]]:
    """List the environments a host holds, from its own labels and lease files.

    Returns None when the host cannot be queried (unreachable, or no usable engine),
    so callers keep their cached records instead of treating the host as empty.
    """
    try:
        res = run_ssh(host.ssh_alias, list_host_script(host), timeout=20)
    except subprocess.TimeoutExpired:
        log.warning("Timed out listing environments on %s", host.name)
        return None
    if res.returncode != 0:
        log.warning("Could not list environments on %s: %s", host.name, (res.stderr or "").strip())
        return None
    return parse_host_listing(host.name, res.stdout)


def _merge_record(host_rec: EnvReservation, cached: Optional[EnvReservation]) -> EnvReservation:
    """Host record wins; the cache only fills fields the host record does not carry."""
    if cached is None:
        return host_rec
    merged = {}
    for f in dataclasses.fields(host_rec):
        value = getattr(host_rec, f.name)
        merged[f.name] = value if value else getattr(cached, f.name)
    return EnvReservation(**merged)


def reconcile_leases(
    fleet: Dict[str, HostConfig],
) -> Tuple[Dict[str, EnvReservation], List[str], List[Tuple[str, str]]]:
    """Rebuild the cache from what each reachable host reports.

    Entries on hosts that could not be listed are kept as cached. Entries naming a
    host absent from ``fleet`` are dropped: the operator removed that host from the
    roster, so its leases can never be verified or destroyed. Returns
    (leases, unlisted host names, (env_id, host) pairs dropped from the cache).
    """
    started = time.time()
    listings: Dict[str, Dict[str, EnvReservation]] = {}
    unlisted: List[str] = []
    for name, host in fleet.items():
        envs = list_host_envs(host)
        if envs is None:
            unlisted.append(name)
        else:
            listings[name] = {e.env_id: e for e in envs}

    dropped: List[Tuple[str, str]] = []

    def apply(cache: Dict[str, EnvReservation]) -> None:
        for env_id, res in list(cache.items()):
            if res.host not in fleet:
                log.warning("Dropping cached lease %s: host %s is not in fleet.json", env_id, res.host)
                dropped.append((env_id, res.host))
                del cache[env_id]
                continue
            listing = listings.get(res.host)
            # An entry created after the scan began may simply be newer than the listing.
            if listing is not None and env_id not in listing and res.created_at < started:
                del cache[env_id]
        for listing in listings.values():
            for env_id, rec in listing.items():
                cache[env_id] = _merge_record(rec, cache.get(env_id))

    return update_leases(apply), unlisted, dropped


def find_lease(fleet: Dict[str, HostConfig], env_id: str) -> Optional[EnvReservation]:
    """Look up one environment in the cache, rebuilding the cache from the hosts on a miss."""
    res = load_leases().get(env_id)
    if res:
        return res
    leases, _, _ = reconcile_leases(fleet)
    return leases.get(env_id)


def send_magic_packet(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> None:
    """Send a Wake-on-LAN magic packet to any MAC address using pure standard library."""
    clean = re.sub(r"[^0-9A-Fa-f]", "", mac)
    if len(clean) != 12:
        raise ValueError(f"Invalid MAC address format: {mac}")
    raw_mac = bytes.fromhex(clean)
    payload = b"\xff" * 6 + raw_mac * 16

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(payload, (broadcast, port))


def run_ssh(host_alias: str, command: str, timeout: int = 15, capture: bool = True) -> subprocess.CompletedProcess[str]:
    """Execute a command over SSH using BatchMode to fail quickly on disconnect."""
    ssh_cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=4",
        host_alias,
        command,
    ]
    return subprocess.run(
        ssh_cmd,
        capture_output=capture,
        text=True,
        timeout=timeout,
        check=False,
    )


def is_ssh_open(host_alias: str) -> bool:
    """Test rapid SSH reachability without running heavy commands."""
    res = run_ssh(host_alias, "true", timeout=5)
    return res.returncode == 0


def probe_host(host: HostConfig, try_wake: bool = True) -> HostStatus:
    """Evaluate host reachability, hardware status, and eligibility.

    Records the result into the DecafClaw fleet metrics when running inside
    the server process, so every probe path (tool call, scheduled tick, host
    selection, selfcheck) keeps /metrics current (#1752).
    """
    status = _probe_host_status(host, try_wake=try_wake)
    _record_fleet_host_status(status)
    return status


def _probe_host_status(host: HostConfig, try_wake: bool = True) -> HostStatus:
    """Evaluate host reachability, hardware status, and eligibility."""
    status = HostStatus(name=host.name, arch=host.arch, engine=host.engine)

    # 1. Reachability
    if not is_ssh_open(host.ssh_alias):
        if try_wake and host.wol_mac:
            try:
                send_magic_packet(host.wol_mac, host.wol_broadcast, host.wol_port)
                status.woken = True
                deadline = time.time() + host.wol_wait_seconds
                while time.time() < deadline:
                    time.sleep(1.5)
                    if is_ssh_open(host.ssh_alias):
                        status.online = True
                        break
            except Exception as e:
                status.reason = f"WoL dispatch failed: {e}"
                return status

        if not status.online:
            status.reason = "Unreachable (offline or sleeping)"
            return status
    else:
        status.online = True

    # 2. Host metrics
    extra_hold = f" {shlex.quote(host.hold_file)}" if host.hold_file else ""
    probe_script = f"""
    echo "---SYS---"
    uname -m
    echo "---LOAD---"
    uptime 2>/dev/null || cat /proc/loadavg 2>/dev/null
    echo "---MEM---"
    free -m 2>/dev/null || vm_stat 2>/dev/null
    echo "---BATT---"
    pmset -g batt 2>/dev/null || echo "N/A"
    echo "---SUNSHINE---"
    systemctl --user is-active sunshine 2>/dev/null || echo "inactive"
    echo "---ENGINE---"
    if command -v podman >/dev/null 2>&1; then podman --version; elif command -v docker >/dev/null 2>&1; then docker --version; else echo "NO_ENGINE"; fi
    echo "---HOLD---"
    date +%s 2>/dev/null || echo ""
    for _hf in "$HOME/{HOST_HOLD_HOME_REL}" {shlex.quote(HOST_HOLD_SHARED_PATH)}{extra_hold}; do
        if [ -f "$_hf" ]; then
            echo "HOLD_BEGIN:$_hf"
            cat "$_hf" 2>/dev/null || true
            echo ""
            echo "HOLD_END"
        fi
    done
    """

    res = run_ssh(host.ssh_alias, probe_script, timeout=10)
    if res.returncode != 0:
        status.reason = f"Probe command error: {res.stderr.strip()}"
        return status

    output = res.stdout
    sections = {}
    current_key = "HEADER"
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("---") and line.endswith("---"):
            current_key = line.strip("-")
            sections[current_key] = []
        else:
            sections.setdefault(current_key, []).append(line)

    load_lines = sections.get("LOAD", [])
    if load_lines:
        load_match = re.search(r"load averages?:\s*([0-9.]+)", load_lines[0], re.IGNORECASE)
        if load_match:
            status.load_avg = load_match.group(1)

    mem_lines = sections.get("MEM", [])
    for line in mem_lines:
        if line.startswith("Mem:") or "Mem:" in line:
            parts = line.split()
            if len(parts) >= 7:
                try:
                    avail_mb = float(parts[6])
                    status.mem_available_gb = round(avail_mb / 1024.0, 1)
                except ValueError:
                    pass

    batt_lines = sections.get("BATT", [])
    batt_text = " ".join(batt_lines)
    if "Battery Power" in batt_text:
        status.on_ac_power = False
    elif "AC Power" in batt_text:
        status.on_ac_power = True

    sun_lines = sections.get("SUNSHINE", [])
    if sun_lines and sun_lines[0] == "active":
        status.is_gaming = True

    eng_lines = sections.get("ENGINE", [])
    eng_text = " ".join(eng_lines)
    if "NO_ENGINE" not in eng_text and ("podman" in eng_text or "Docker" in eng_text or "docker" in eng_text):
        status.engine_ok = True

    hold_info = _parse_hold_section(sections.get("HOLD", []))
    if hold_info is not None:
        status.held = True
        status.hold_until, status.hold_reason = hold_info

    # 3. Courtesy invariants
    if status.held:
        status.eligible = False
        status.reason = _format_hold_reason(status.hold_reason or DEFAULT_HOLD_REASON, status.hold_until)
    elif not status.engine_ok:
        status.eligible = False
        status.reason = "Container engine not operational"
    elif host.battery_check and status.on_ac_power is False:
        status.eligible = False
        status.reason = "Laptop running on battery power"
    elif host.sunshine_check and status.is_gaming:
        status.eligible = False
        status.reason = "Gaming / game streaming currently active"
    else:
        status.eligible = True
        status.reason = "Ready"

    return status


def hold_host(host: HostConfig, minutes: Optional[int] = None, reason: str = "") -> Dict[str, Any]:
    """Place a hold flag on ``host`` (``~/.scavenger-hold``) so probes treat it as ineligible.

    When ``minutes`` is given, ``expires_at`` is computed against the target host's clock
    so controller/host clock skew cannot shorten or extend the window.
    """
    if minutes is not None and minutes <= 0:
        raise ValueError("minutes must be positive")

    clean_reason = reason.strip() or DEFAULT_HOLD_REASON
    reason_json = json.dumps(clean_reason)
    hold_target = f'"$HOME"/{shlex.quote(HOST_HOLD_HOME_REL)}'
    if minutes is not None:
        ttl_seconds = int(minutes) * 60
        script = (
            f"exp=$(( $(date +%s) + {ttl_seconds} )) && "
            f'printf \'{{"expires_at": %s, "reason": %s}}\\n\' "$exp" {shlex.quote(reason_json)} > {hold_target} && '
            f'echo "$exp"'
        )
    else:
        payload = json.dumps({"reason": clean_reason}) + "\n"
        script = f"printf %s {shlex.quote(payload)} > {hold_target}"

    res = run_ssh(host.ssh_alias, script, timeout=15)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Failed to set hold on '{host.name}': {detail}")

    expires_at: Optional[float] = None
    if minutes is not None:
        raw_exp = (res.stdout or "").strip().splitlines()[-1] if (res.stdout or "").strip() else ""
        try:
            expires_at = float(raw_exp)
        except ValueError:
            expires_at = time.time() + int(minutes) * 60

    return {
        "host": host.name,
        "held": True,
        "reason": clean_reason,
        "minutes": minutes,
        "expires_at": expires_at,
        "message": _format_hold_reason(clean_reason, expires_at),
    }


def release_host(host: HostConfig) -> Dict[str, Any]:
    """Remove hold flags from ``host`` so it becomes eligible again.

    Removes ``~/.scavenger-hold`` and attempts to remove ``/tmp/scavenger-hold``
    (plus ``host.hold_file`` if configured). If a hold file created by another
    local user (e.g. inside sticky ``/tmp``) cannot be removed over SSH, returns
    ``released: False`` and names the remaining path.
    """
    extra = f" {shlex.quote(host.hold_file)}" if host.hold_file else ""
    script = (
        f'rm -f "$HOME/{HOST_HOLD_HOME_REL}" {shlex.quote(HOST_HOLD_SHARED_PATH)}{extra} 2>/dev/null || true; '
        f'for _hf in "$HOME/{HOST_HOLD_HOME_REL}" {shlex.quote(HOST_HOLD_SHARED_PATH)}{extra}; do '
        f'[ -n "$_hf" ] && [ -f "$_hf" ] && echo "REMAINING:$_hf"; '
        f"done; true"
    )
    res = run_ssh(host.ssh_alias, script, timeout=15)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip() or f"exit {res.returncode}"
        raise RuntimeError(f"Failed to release hold on '{host.name}': {detail}")

    remaining = [line[len("REMAINING:") :] for line in (res.stdout or "").splitlines() if line.startswith("REMAINING:")]
    if remaining:
        return {
            "host": host.name,
            "released": False,
            "remaining_hold_files": remaining,
            "message": (
                f"Removed scavenger-owned hold on '{host.name}', but host-local hold file(s) "
                f"remain ({', '.join(remaining)}) — clear them locally on the host."
            ),
        }

    return {
        "host": host.name,
        "released": True,
        "remaining_hold_files": [],
        "message": f"Hold released on '{host.name}'.",
    }


def wake_host(host: HostConfig) -> Dict[str, Any]:
    """Send a Wake-on-LAN packet to a host and wait for it to answer SSH.

    Returns {"host", "awake", "message"}; `awake` is False on any failure.
    """
    result: Dict[str, Any] = {"host": host.name, "awake": False, "message": ""}
    if not host.wol_mac:
        result["message"] = f"Host '{host.name}' has no wol_mac configured"
        return result

    try:
        send_magic_packet(host.wol_mac, host.wol_broadcast, host.wol_port)
    except Exception as e:
        result["message"] = f"Failed to send WoL packet to {host.name}: {e}"
        return result

    deadline = time.time() + host.wol_wait_seconds
    while time.time() < deadline:
        time.sleep(1.5)
        if is_ssh_open(host.ssh_alias):
            result["awake"] = True
            result["message"] = f"Host '{host.name}' is awake and answering SSH."
            return result

    result["message"] = (
        f"Sent WoL magic packet to {host.wol_mac}, but host '{host.name}' "
        f"did not answer within {host.wol_wait_seconds}s."
    )
    return result


def select_best_host(
    fleet: Dict[str, HostConfig],
    preferred_arch: Optional[str] = None,
    allow_wake: bool = True,
) -> Tuple[HostConfig, HostStatus]:
    """Select the best eligible host according to priority and architecture preference."""
    candidates = sorted(fleet.values(), key=lambda h: h.priority)

    if preferred_arch:
        arch_candidates = [c for c in candidates if c.arch == preferred_arch]
        if arch_candidates:
            candidates = arch_candidates

    tested: List[Tuple[HostConfig, HostStatus]] = []
    for host in candidates:
        st = probe_host(host, try_wake=allow_wake)
        tested.append((host, st))
        if st.eligible:
            return host, st

    summary = ", ".join(f"{h.name}: {s.reason}" for h, s in tested)
    raise RuntimeError(f"No eligible scavenger host available. Probed: [{summary}]")


#: Container engines whose json-file log driver accepts --log-opt size caps.
LOG_OPT_ENGINES = ("docker", "podman")


def container_limit_flags(host: HostConfig, network: str = "default") -> List[str]:
    """Build the container security and resource limit flags for a host.

    Pure function: reads no environment, runs nothing. Returns argv tokens
    for --init, --network, --pids-limit, and (where the engine supports it)
    the json-file log size cap.

    ``--init`` puts a real init as PID 1. Without it, PID 1 is whatever the
    entrypoint is (often a plain sleep), and nothing reaps orphaned
    grandchildren. A worker spawning git subprocesses that outlive their
    parent leaves them reparented to PID 1, where they accumulate as zombies
    until the pid table fills and ``fork`` fails -- which surfaces far from
    the cause: on 2026-12-08 a burndown container reached 16,321 zombies
    (16,170 of them ``[git]``) and Bun/opencode began panicking, so four
    sessions died with no error event and were recorded as "session failed: ."
    The auth image's PID 1 does not reap; --init costs one tiny process and
    removes that whole failure class.
    """
    if network not in ("none", "default"):
        raise ValueError(f"Unsupported network mode: {network!r} (expected 'none' or 'default')")

    flags = ["--init", f"--network={network}"]
    if host.pids_limit is not None:
        flags.append(f"--pids-limit={host.pids_limit}")
    if host.engine in LOG_OPT_ENGINES and host.log_max_size:
        flags.extend(["--log-opt", f"max-size={host.log_max_size}"])
        if host.log_max_file:
            flags.extend(["--log-opt", f"max-file={host.log_max_file}"])
    return flags


def remote_argv(argv: List[str]) -> str:
    """Render an argument vector as one POSIX shell command word list for `ssh`."""
    return shlex.join(argv)


def home_shell_path(rel_path: str) -> str:
    """Shell word for a path under the remote user's home directory.

    ``$HOME`` stays outside the quoted segment so the remote shell expands it.
    """
    return '"$HOME"/' + shlex.quote(rel_path)


def new_job_dir() -> str:
    """A fresh literal remote scratch directory (no remote shell variable needed)."""
    return f"/tmp/scavenger-job-{uuid.uuid4().hex[:12]}"


def container_run_args(
    host: HostConfig,
    image: str,
    container_command: List[str],
    *,
    volume: Optional[str] = None,
    name: Optional[str] = None,
    detached: bool = False,
    remove: bool = True,
    workdir: Optional[str] = None,
    mem_limit: Optional[str] = None,
    cpus: Optional[int] = None,
    network: str = "default",
    labels: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Build container-engine argv for `run` / `run -d`.

    Pure function: reads no environment, runs nothing. Every value is a single
    argv token, so rendering with ``remote_argv`` quotes it exactly once.
    """
    argv = [host.engine, "run"]
    if remove:
        argv.append("--rm")
    if detached:
        argv.append("-d")
    if name:
        argv.extend(["--name", name])
    if mem_limit is not None:
        argv.append(f"--memory={mem_limit}")
    if cpus is not None:
        argv.append(f"--cpus={cpus}")
    argv.extend(container_limit_flags(host, network))
    argv.extend(host.device_flags)
    for key, value in (labels or {}).items():
        argv.extend(["--label", f"{key}={value}"])
    if volume:
        argv.extend(["-v", volume])
    if workdir:
        argv.extend(["-w", workdir])
    argv.append(image)
    argv.extend(container_command)
    return argv


def _container_exec_prefix(
    host: HostConfig,
    container: str,
    *,
    env_vars: Optional[Dict[str, str]] = None,
    interactive: bool = False,
    detach: bool = False,
) -> List[str]:
    argv = [host.engine, "exec"]
    if detach:
        argv.append("-d")
    if interactive:
        argv.append("-i")
    for key, value in sorted((env_vars or {}).items()):
        argv.extend(["-e", f"{key}={value}"])
    argv.append(container)
    return argv


def container_exec_args(
    host: HostConfig,
    container: str,
    command: str,
    *,
    env_vars: Optional[Dict[str, str]] = None,
    interactive: bool = False,
    detach: bool = False,
) -> List[str]:
    """Build argv for `exec ... sh -c COMMAND` inside a container."""
    return _container_exec_prefix(host, container, env_vars=env_vars, interactive=interactive, detach=detach) + [
        "sh",
        "-c",
        command,
    ]


def container_exec_raw_args(
    host: HostConfig,
    container: str,
    command_argv: List[str],
    *,
    env_vars: Optional[Dict[str, str]] = None,
    interactive: bool = False,
    detach: bool = False,
) -> List[str]:
    """Build argv for `exec` of a program without a shell wrapper (e.g. tar)."""
    return _container_exec_prefix(host, container, env_vars=env_vars, interactive=interactive, detach=detach) + list(
        command_argv
    )


def container_rm_args(host: HostConfig, container: str) -> List[str]:
    """Build argv for `rm -f CONTAINER`."""
    return [host.engine, "rm", "-f", container]


def volume_create_args(host: HostConfig, volume: str, labels: Optional[Dict[str, str]] = None) -> List[str]:
    """Build argv for `volume create` with labels."""
    argv = [host.engine, "volume", "create"]
    for key, value in (labels or {}).items():
        argv.extend(["--label", f"{key}={value}"])
    argv.append(volume)
    return argv


def volume_rm_args(host: HostConfig, volume: str) -> List[str]:
    """Build argv for `volume rm -f VOLUME`."""
    return [host.engine, "volume", "rm", "-f", volume]


def image_exists_args(host: HostConfig, tag: str) -> List[str]:
    """Build argv that exits 0 when the image is present on the host."""
    if host.engine == "podman":
        return [host.engine, "image", "exists", tag]
    return [host.engine, "image", "inspect", tag]


def container_exists_args(host: HostConfig, container: str) -> List[str]:
    """Build argv that exits 0 when the container is present on the host."""
    if host.engine == "podman":
        return [host.engine, "container", "exists", container]
    return [host.engine, "container", "inspect", container]


def volume_exists_args(host: HostConfig, volume: str) -> List[str]:
    """Build argv that exits 0 when the volume is present on the host."""
    if host.engine == "podman":
        return [host.engine, "volume", "exists", volume]
    return [host.engine, "volume", "inspect", volume]


def image_build_args(host: HostConfig, tag: str, build_context: str = EMPTY_BUILD_CONTEXT) -> List[str]:
    """Build argv that builds an image from a Dockerfile on stdin.

    The Dockerfile arrives on stdin (``-f -``), so the leading build context is
    never read: every scavenger recipe is self-contained and none uses COPY or
    ADD (see ``dockerfiles/``). It must still name *some* directory, because the
    legacy builder walks the context before building and aborts on an entry it
    cannot stat. The context defaults to the literal, escaped shell token
    ``$(mktemp -d)``: the remote shell creates a fresh, empty, user-owned
    directory at run time (see :func:`ensure_remote_image`), so the walk sees
    nothing to fail on.

    ``/tmp`` used to be that directory. On macOS the canonical temp path is
    ``/private/tmp``, a shared world-writable directory that accumulates
    foreign-owned files this user cannot stat (root ``__KMP_REGISTERED_LIB_*``,
    a co-worker's ``claude-501``). A single unreadable entry aborts the whole
    build with "no permission to read from ...", which is why Darwin hosts
    could not build while Linux/podman hosts could.

    ``build_context`` is an override for tests that pin the literal argument.
    """
    return [host.engine, "build", "-t", tag, "-f", "-", build_context]


def list_containers_args(host: HostConfig) -> List[str]:
    """Build argv that lists every container, including stopped ones, as JSON."""
    return [host.engine, "ps", "--all", "--format", "json"]


def list_volumes_args(host: HostConfig) -> List[str]:
    """Build argv that lists volumes as JSON."""
    return [host.engine, "volume", "ls", "--format", "json"]


def job_remote_script(
    host: HostConfig,
    command: str,
    job_dir: str,
    *,
    image: str = "alpine:latest",
    mem_limit: str = "16g",
    cpus: int = 8,
    network: str = "default",
    repo_bundle: bool = False,
) -> str:
    """Build the remote shell script for a one-shot container job.

    Pure function: reads no environment, runs nothing. ``job_dir`` is a literal
    path (see ``new_job_dir``) so no remote shell variable reaches an argv token.
    """
    quoted_dir = shlex.quote(job_dir)
    workspace = f"{job_dir}/workspace"
    mount = f"{workspace}:/workspace" + (":Z" if host.needs_selinux_z else "")
    run_argv = container_run_args(
        host,
        image,
        ["sh", "-c", command],
        volume=mount,
        workdir="/workspace",
        mem_limit=mem_limit,
        cpus=cpus,
        network=network,
    )

    lines = [
        "set -e",
        f"mkdir -p {quoted_dir}",
        f"trap {shlex.quote(f'rm -rf {job_dir}')} EXIT",
    ]
    if repo_bundle:
        bundle = shlex.quote(f"{job_dir}/repo.bundle")
        lines.append(f"cat > {bundle}")
        lines.append(f"git clone -q {bundle} {shlex.quote(workspace)}")
    else:
        lines.append(f"mkdir -p {shlex.quote(workspace)}")
    lines.append(remote_argv(run_argv))
    return "\n".join(lines) + "\n"


def execute_job(
    host: HostConfig,
    command: str,
    repo_path: Optional[str] = None,
    image: str = "alpine:latest",
    mem_limit: str = "16g",
    cpus: int = 8,
    network: str = "default",
    timeout_seconds: int = 1800,
    stdout: Optional[IO[str]] = None,
    stderr: Optional[IO[str]] = None,
) -> int:
    """One-shot job: stage repo bundle, run ephemeral container, stream output, clean up.

    ``stdout``/``stderr`` default to this process's streams; pass real files to capture output.
    """
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    started = time.monotonic()
    mem_bytes = parse_mem_limit(mem_limit)

    job_dir = new_job_dir()
    remote_script = job_remote_script(
        host,
        command,
        job_dir,
        image=image,
        mem_limit=mem_limit,
        cpus=cpus,
        network=network,
        repo_bundle=False,
    )

    if repo_path and os.path.isdir(os.path.join(repo_path, ".git")):
        print(f"📦 Bundling repository from {repo_path} (HEAD)...", file=sys.stderr)
        bundle_proc = subprocess.Popen(
            ["git", "-C", repo_path, "bundle", "create", "-", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        ssh_wrapper = job_remote_script(
            host,
            command,
            job_dir,
            image=image,
            mem_limit=mem_limit,
            cpus=cpus,
            network=network,
            repo_bundle=True,
        )
        print(f"🚀 Dispatching job to {host.name} ({host.arch}) inside {image}...", file=sys.stderr)
        ssh_proc = subprocess.Popen(
            ["ssh", "-o", "BatchMode=yes", host.ssh_alias, ssh_wrapper],
            stdin=bundle_proc.stdout,
            stdout=out,
            stderr=err,
        )
        if bundle_proc.stdout:
            bundle_proc.stdout.close()

        try:
            ssh_proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            ssh_proc.kill()
            print(f"❌ Job timed out after {timeout_seconds}s", file=sys.stderr)
            _record_fleet_job(host.name, "timeout", time.monotonic() - started, mem_bytes)
            return 124
        _record_fleet_job(
            host.name, "success" if ssh_proc.returncode == 0 else "failure", time.monotonic() - started, mem_bytes
        )
        return ssh_proc.returncode
    else:
        print(f"🚀 Dispatching command to {host.name} ({host.arch}) inside {image}...", file=sys.stderr)
        try:
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_script],
                stdout=out,
                stderr=err,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            _record_fleet_job(host.name, "timeout", time.monotonic() - started, mem_bytes)
            raise
        _record_fleet_job(
            host.name, "success" if res.returncode == 0 else "failure", time.monotonic() - started, mem_bytes
        )
        return res.returncode


# =============================================================================
# Unified Environment Reservation Engine (Stateful / Long-running)
# =============================================================================


def resolve_recipe(recipe_name: str, recipes_dir: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """
    Resolve a recipe name to a local file path and recipe type ("dockerfile" or "script").

    Searches `recipes_dir` (default ./dockerfiles), its sibling `setup-scripts/`, then the
    dockerfiles/ and setup-scripts/ shipped next to this file.
    """
    if not recipe_name:
        return None

    if os.path.isfile(recipe_name):
        kind = "dockerfile" if "dockerfile" in recipe_name.lower() else "script"
        return os.path.abspath(recipe_name), kind

    base = os.path.abspath(recipes_dir or DEFAULT_RECIPES_DIR)
    dockerfile_dirs = [base, os.path.join(SCRIPT_DIR, "dockerfiles")]
    script_dirs = [os.path.join(os.path.dirname(base), "setup-scripts"), os.path.join(SCRIPT_DIR, "setup-scripts")]

    candidates: List[Tuple[str, str]] = []
    for d in dockerfile_dirs:
        candidates.append((os.path.join(d, f"{recipe_name}.Dockerfile"), "dockerfile"))
        candidates.append((os.path.join(d, recipe_name), "dockerfile"))
    for d in script_dirs:
        candidates.append((os.path.join(d, f"{recipe_name}.sh"), "script"))
        candidates.append((os.path.join(d, f"setup-{recipe_name}.sh"), "script"))
        candidates.append((os.path.join(d, recipe_name), "script"))

    for path, kind in candidates:
        if os.path.isfile(path):
            return os.path.abspath(path), kind

    return None


def recipe_image_tag(recipe_path: str) -> str:
    """Return a content-addressed image tag for a recipe Dockerfile.

    The tag used to be ``scavenger-recipe-<name>:latest`` and the build was
    skipped whenever that image already existed on the host. Editing a recipe
    therefore never reached a container: a stale image could keep serving
    months-old tool versions while the source said otherwise. Including the
    Dockerfile digest in the tag makes an edit produce a new tag, which misses
    the image check and builds.
    """
    with open(recipe_path, "rb") as handle:
        digest = hashlib.sha256(handle.read()).hexdigest()[:12]
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "-", os.path.basename(recipe_path).replace(".Dockerfile", ""))
    return f"scavenger-recipe-{clean_name}:{digest}"


def ensure_remote_image(host: HostConfig, tag: str, dockerfile_path: str) -> None:
    """Ensure a container image exists on the remote host; builds it from Dockerfile if missing."""
    res = run_ssh(host.ssh_alias, remote_argv(image_exists_args(host, tag)))
    if res.returncode == 0:
        return

    print(f"🔨 Building remote recipe image '{tag}' on {host.name}...", file=sys.stderr)
    with open(dockerfile_path, "rb") as f:
        dockerfile_bytes = f.read()

    # Build in an empty directory under an explicit user-owned temp root rather
    # than the engine's default context. On macOS the default -- a shared
    # /private/tmp holding foreign-owned files the scavenger user cannot stat --
    # aborts the legacy builder before the Dockerfile is even read. The
    # directory is removed on the way out whether the build succeeds or fails.
    # ``image_build_args`` already ends with a build-context argument (default
    # is the literal shell token ``$(mktemp -d)``). Appending a second
    # ``$BUILD_CTX`` here made ``podman build`` receive two contexts and abort
    # with ``accepts at most 1 arg(s), received 2`` -- so no recipe could build
    # on any host lacking a cached image.
    #
    # Pass the freshly made directory as *the* context argument. It must reach
    # the remote shell as ``$(...)`` so it expands *there* (the path is on the
    # remote host, not here), so it is not a pre-made variable: ``shlex.join``
    # in ``remote_argv`` would single-quote ``$BUILD_CTX`` into a literal.
    tmp_root = "$HOME/.cache/scavenger/tmp"
    build_cmd = (
        f"mkdir -p {tmp_root} && "
        f"BUILD_CTX=$(mktemp -d {tmp_root}/ctx.XXXXXX) && "
        f"trap 'rm -rf $BUILD_CTX' EXIT && "
        f"{remote_argv(image_build_args(host, tag, BUILD_CONTEXT_TOKEN))}".replace(BUILD_CONTEXT_TOKEN, "$BUILD_CTX")
    )
    ssh_proc = subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", host.ssh_alias, build_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = ssh_proc.communicate(input=dockerfile_bytes, timeout=600)
    if ssh_proc.returncode != 0:
        raise RuntimeError(f"Remote container build failed on {host.name}:\n{stderr.decode('utf-8')}")
    print(f"✅ Successfully built and cached '{tag}' on {host.name}.", file=sys.stderr)


def env_create(
    fleet: Dict[str, HostConfig],
    env_id: str,
    host_name: Optional[str] = None,
    kind: str = "container",
    image: str = "alpine:latest",
    recipe: Optional[str] = None,
    setup_script: Optional[str] = None,
    sync_dir: Optional[str] = None,
    mem_limit: str = "16g",
    cpus: int = 8,
    network: str = "default",
    ttl: str = "2h",
    arch: Optional[str] = None,
    recipes_dir: Optional[str] = None,
    env_vars: Optional[Dict[str, str]] = None,
    merge_env: bool = True,
) -> EnvReservation:
    """
    Reserve a stateful environment (container or native workspace) on the fleet.
    Preserves state across turns until env_destroy or TTL expiry.

    ``env_vars`` are stored outside the lease cache (see ENV_VARS_FILE) and are
    passed to every later env_exec / env_exec_bg in this environment. They never
    reach container labels, which any local user on the target host can inspect.

    Reaps expired environments first so their containers, volumes, and native
    slots are freed before host selection. A reap failure on one host is
    logged and does not block creation.
    """
    validate_env_id(env_id)
    env_reap(fleet)

    now = time.time()
    ttl_sec = parse_ttl(ttl)
    expires_at = now + ttl_sec

    # Check for existing active lease with same env_id (cache first, then the hosts)
    existing = find_lease(fleet, env_id)
    if existing and existing.expires_at > now:
        if env_vars is not None:
            if merge_env:
                merge_env_vars(env_id, env_vars)
            else:
                save_env_vars(env_id, env_vars)
        return existing

    # Select host
    if host_name:
        host = fleet.get(host_name)
        if not host:
            raise ValueError(f"Unknown host: {host_name}")
        st = probe_host(host, try_wake=True)
        if not st.eligible:
            raise RuntimeError(f"Host {host.name} not eligible: {st.reason}")
    else:
        host, _ = select_best_host(fleet, preferred_arch=arch, allow_wake=True)

    # Resolve recipe if provided
    if recipe:
        resolved = resolve_recipe(recipe, recipes_dir)
        if not resolved:
            raise ValueError(f"Recipe '{recipe}' not found (searched {recipes_dir or DEFAULT_RECIPES_DIR})")
        rec_path, rec_kind = resolved
        if rec_kind == "dockerfile":
            tag = recipe_image_tag(rec_path)
            ensure_remote_image(host, tag, rec_path)
            image = tag
            kind = "container"
        elif rec_kind == "script":
            setup_script = rec_path

    if kind == "native":
        # Single occupancy is decided by the lease files on the host, not the local cache.
        on_host = list_host_envs(host)
        if on_host is None:
            raise RuntimeError(f"Cannot verify native execution slot on {host.name}: host listing failed")
        for lease in on_host:
            if lease.kind == "native" and lease.expires_at > now and lease.env_id != env_id:
                raise RuntimeError(f"Native execution slot on {host.name} is currently leased to {lease.env_id}")

        ws_rel = f"workspaces/{env_id}"
        res = EnvReservation(
            env_id=env_id,
            host=host.name,
            kind="native",
            created_at=now,
            expires_at=expires_at,
            ttl_seconds=ttl_sec,
            workspace_path=ws_rel,
        )
        b64_lease = base64.b64encode(native_lease_json(res).encode("utf-8")).decode("ascii")
        lease_path = home_shell_path(f"{ws_rel}/{NATIVE_LEASE_FILE}")
        mkdir_res = run_ssh(
            host.ssh_alias,
            f"mkdir -p {home_shell_path(ws_rel)} && echo {shlex.quote(b64_lease)} | base64 -d > {lease_path}",
        )
        if mkdir_res.returncode != 0:
            raise RuntimeError(f"Failed to create workspace on {host.name}: {mkdir_res.stderr}")

        if sync_dir and os.path.isdir(sync_dir):
            env_sync(fleet, res, direction="up", local_path=sync_dir)

    else:
        c_name = f"scavenger-env-{env_id}"
        v_name = f"scavenger-vol-{env_id}"
        selinux_flag = ":Z" if host.needs_selinux_z else ""
        labels = {
            LABEL_ENV_ID: env_id,
            LABEL_EXPIRES_AT: str(int(expires_at)),
            LABEL_CREATED_AT: str(int(now)),
            LABEL_TTL_SECONDS: str(ttl_sec),
        }

        create_script = "\n".join(
            [
                "set -e",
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
                        mem_limit=mem_limit,
                        cpus=cpus,
                        network=network,
                        labels=labels,
                    )
                ),
            ]
        )
        c_res = run_ssh(host.ssh_alias, create_script, timeout=60)
        if c_res.returncode != 0:
            raise RuntimeError(f"Failed to launch container on {host.name}: {c_res.stderr}")

        res = EnvReservation(
            env_id=env_id,
            host=host.name,
            kind="container",
            created_at=now,
            expires_at=expires_at,
            ttl_seconds=ttl_sec,
            container_name=c_name,
            volume_name=v_name,
            image=image,
        )

        if sync_dir and os.path.isdir(sync_dir):
            env_sync(fleet, res, direction="up", local_path=sync_dir)

    # Execute setup_script if provided
    if setup_script and os.path.isfile(setup_script):
        print(f"⚙️ Running setup script for {res.env_id}...", file=sys.stderr)
        with open(setup_script, "r", encoding="utf-8") as sf:
            script_content = sf.read()
        b64_setup = base64.b64encode(script_content.encode("utf-8")).decode("ascii")
        setup_inner = f"echo {shlex.quote(b64_setup)} | base64 -d | sh"
        if res.kind == "native":
            ws = res.workspace_path or f"workspaces/{res.env_id}"
            run_cmd = f"cd {home_shell_path(ws)} && {setup_inner}"
        else:
            c_name = res.container_name or f"scavenger-env-{res.env_id}"
            run_cmd = remote_argv(container_exec_args(host, c_name, setup_inner, interactive=True))
        setup_proc = run_ssh(host.ssh_alias, run_cmd, timeout=300)
        if setup_proc.returncode != 0:
            raise RuntimeError(f"Setup script failed on {host.name}:\n{setup_proc.stderr}")

    def record(leases: Dict[str, EnvReservation]) -> None:
        leases[env_id] = res

    update_leases(record)
    refresh_fleet_lease_metrics()
    if env_vars is not None:
        if merge_env:
            merge_env_vars(env_id, env_vars)
        else:
            save_env_vars(env_id, env_vars)
    return res


def env_exec(
    fleet: Dict[str, HostConfig],
    res: EnvReservation,
    command: str,
    timeout_seconds: int = 1800,
    extra_env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a command inside an active reserved environment.

    The command is passed through `shlex.quote` before it reaches the remote
    shell. Wrapping it in literal single quotes instead (the previous form)
    silently truncated any command that itself contained a single quote —
    heredocs, `python3 -c "..."`, `awk '{print $1}'` and similar all arrived
    mangled or with an "unterminated quoted string" error, and the failure
    looked like a quoting mistake in the caller rather than in this builder.
    """
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host} for environment {res.env_id}")

    env_vars = load_env_vars(res.env_id)
    if extra_env:
        env_vars = dict(env_vars)
        env_vars.update(extra_env)
    if res.kind == "native":
        exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env_vars.items()))
        prefix = f"export {exports} && " if exports else ""
        ws = res.workspace_path or f"workspaces/{res.env_id}"
        remote_cmd = f"cd {home_shell_path(ws)} && {prefix}{command}"
    else:
        c_name = res.container_name or f"scavenger-env-{res.env_id}"
        remote_cmd = remote_argv(container_exec_args(host, c_name, command, env_vars=env_vars, interactive=True))

    return run_ssh(host.ssh_alias, remote_cmd, timeout=timeout_seconds, capture=True)


def env_exec_bg(
    fleet: Dict[str, HostConfig],
    res: EnvReservation,
    command: str,
    log_file: str = ".scavenger_exec.log",
    exit_file: str = ".scavenger_exec.exit",
    extra_env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Execute a command in the background inside an active reserved environment."""
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host} for environment {res.env_id}")

    env_vars = load_env_vars(res.env_id)
    if extra_env:
        env_vars = dict(env_vars)
        env_vars.update(extra_env)
    b64_cmd = base64.b64encode(command.encode("utf-8")).decode("ascii")
    # Native environments have no engine to pass -e through, so the exports ride
    # inside the wrapped script instead.
    exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env_vars.items()))
    prefix = f"export {exports}; " if exports else ""
    inner_script = (
        f"rm -f {shlex.quote(exit_file)}; "
        f"({prefix}echo {shlex.quote(b64_cmd)} | base64 -d | sh) > {shlex.quote(log_file)} 2>&1; "
        f"echo $? > {shlex.quote(exit_file)}"
    )
    b64_full = base64.b64encode(inner_script.encode("utf-8")).decode("ascii")
    wrapped = f"echo {shlex.quote(b64_full)} | base64 -d | sh"

    if res.kind == "native":
        ws = res.workspace_path or f"workspaces/{res.env_id}"
        remote_cmd = f"cd {home_shell_path(ws)} && nohup sh -c {shlex.quote(wrapped)} >/dev/null 2>&1 & echo $!"
    else:
        c_name = res.container_name or f"scavenger-env-{res.env_id}"
        remote_cmd = remote_argv(container_exec_args(host, c_name, wrapped, detach=True))

    proc = run_ssh(host.ssh_alias, remote_cmd, timeout=15)
    pid = proc.stdout.strip().splitlines()[-1] if proc.stdout else "unknown"
    return {
        "env_id": res.env_id,
        "host": res.host,
        "pid": pid,
        "log_file": log_file,
        "exit_file": exit_file,
    }


def env_arm_watch(
    fleet: Dict[str, HostConfig],
    res: EnvReservation,
    watch_type: str,  # "exit", "pattern", "file"
    sentinel_path: str,  # local path on DecafClaw
    target: str = ".scavenger_exec.log",  # file to check or tail
    pattern: str = "",  # regex pattern if watch_type == "pattern"
    timeout_seconds: int = 3600,
) -> Dict[str, Any]:
    """
    Arm an event watch over SSH that writes to local sentinel_path when the event fires.
    Runs asynchronously in a local detached subprocess.
    """
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host}")

    os.makedirs(os.path.dirname(os.path.abspath(sentinel_path)), exist_ok=True)
    if os.path.exists(sentinel_path):
        try:
            os.unlink(sentinel_path)
        except OSError:
            pass

    if res.kind == "native":
        ws = res.workspace_path or f"workspaces/{res.env_id}"
    else:
        c_name = res.container_name or f"scavenger-env-{res.env_id}"

    if watch_type == "exit":
        target_file = target or ".scavenger_exec.exit"
        quoted = shlex.quote(target_file)
        inner = f"while [ ! -f {quoted} ]; do sleep 1; done; cat {quoted}"
    elif watch_type == "file":
        quoted = shlex.quote(target)
        inner = f"while [ ! -f {quoted} ]; do sleep 1; done; ls -ld {quoted}"
    elif watch_type == "pattern":
        quoted = shlex.quote(target)
        inner = f"touch {quoted} && tail -n +1 -f {quoted} | grep -m 1 -E {shlex.quote(pattern)}"
    else:
        raise ValueError(f"Unknown watch_type: {watch_type}")

    if res.kind == "native":
        full_script = f"cd {home_shell_path(ws)} && {inner}"
    else:
        full_script = remote_argv(container_exec_args(host, c_name, inner, interactive=True))

    b64_cmd = base64.b64encode(full_script.encode("utf-8")).decode("ascii")
    remote_cmd = f"echo {shlex.quote(b64_cmd)} | base64 -d | sh"
    meta = json.dumps(
        {
            "env_id": res.env_id,
            "host": res.host,
            "watch_type": watch_type,
            "target": target,
            "pattern": pattern,
        }
    )
    sentinel_json = meta[:-1]  # opening object with the static fields; result/timestamp appended below
    runner_script = f"""
RESULT=$({remote_argv(["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_cmd])} 2>/dev/null || echo 'WATCH_SSH_ERROR')
cat > {shlex.quote(sentinel_path)} <<'SCAVENGER_SENTINEL'
{sentinel_json}
SCAVENGER_SENTINEL
printf ', "result": "%s", "timestamp": %s}}\\n' "$RESULT" "$(date +%s)" >> {shlex.quote(sentinel_path)}
"""
    subprocess.Popen(["sh", "-c", runner_script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "status": "armed",
        "env_id": res.env_id,
        "watch_type": watch_type,
        "sentinel_path": sentinel_path,
        "target": target,
        "pattern": pattern,
    }


class EmptySyncError(RuntimeError):
    """env_sync(down) completed but landed zero entries.

    A remote tar that exits 0 while producing an empty archive (or a
    container-exec that emits no stdout) extracts cleanly and exits 0, so the
    exit codes alone cannot catch it. Reporting success in that case is a
    silent data-loss signal: the caller trusts the sync and then reads an
    empty directory (#2403).
    """


def _count_entries(local_path: str) -> int:
    """Count files under ``local_path`` after a sync-down."""
    count = 0
    for _root, _dirs, files in os.walk(local_path):
        count += len(files)
    return count


def env_sync(
    fleet: Dict[str, HostConfig],
    res: EnvReservation,
    direction: str,
    local_path: str,
) -> Optional[int]:
    """Tar-stream workspace files up to or down from the reserved environment.

    Returns the number of entries that landed for ``down``; ``None`` for
    ``up``. A ``down`` that lands zero entries raises :class:`EmptySyncError`
    instead of reporting a silent success.
    """
    host = fleet.get(res.host)
    if not host:
        raise ValueError(f"Unknown host {res.host}")

    if direction == "up":
        if not os.path.isdir(local_path):
            raise ValueError(f"Local path does not exist: {local_path}")

        tar_proc = subprocess.Popen(
            ["tar", "-czf", "-", "-C", local_path, "."],
            stdout=subprocess.PIPE,
        )

        if res.kind == "native":
            ws = res.workspace_path or f"workspaces/{res.env_id}"
            remote_cmd = f"mkdir -p {home_shell_path(ws)} && tar -xzf - -C {home_shell_path(ws)}"
        else:
            c_name = res.container_name or f"scavenger-env-{res.env_id}"
            remote_cmd = remote_argv(
                container_exec_raw_args(host, c_name, ["tar", "-xzf", "-", "-C", "/workspace"], interactive=True)
            )
        ssh_cmd = ["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_cmd]

        ssh_proc = subprocess.Popen(ssh_cmd, stdin=tar_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if tar_proc.stdout:
            tar_proc.stdout.close()
        out, err = ssh_proc.communicate(timeout=300)
        if ssh_proc.returncode != 0:
            raise RuntimeError(f"Sync-up failed: {err.decode('utf-8')}")

    elif direction == "down":
        os.makedirs(local_path, exist_ok=True)
        if res.kind == "native":
            ws = res.workspace_path or f"workspaces/{res.env_id}"
            remote_cmd = f"tar -czf - -C {home_shell_path(ws)} ."
        else:
            c_name = res.container_name or f"scavenger-env-{res.env_id}"
            remote_cmd = remote_argv(
                container_exec_raw_args(host, c_name, ["tar", "-czf", "-", "-C", "/workspace", "."])
            )
        ssh_cmd = ["ssh", "-o", "BatchMode=yes", host.ssh_alias, remote_cmd]

        # stderr goes to a temp file, not a pipe: reading a pipe stderr while
        # stdout is still streaming into tar can deadlock once the stderr
        # buffer fills, and a remote tar that warns per file will fill it.
        err_file = tempfile.TemporaryFile()
        ssh_proc = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE, stderr=err_file)
        untar_proc = subprocess.Popen(["tar", "-xzf", "-", "-C", local_path], stdin=ssh_proc.stdout)
        if ssh_proc.stdout:
            ssh_proc.stdout.close()
        untar_proc.communicate(timeout=300)
        ssh_proc.wait(timeout=300)
        err_file.seek(0)
        ssh_err = err_file.read().decode("utf-8", "replace")
        err_file.close()
        if untar_proc.returncode != 0:
            # Report both halves: a bad remote command and a bad local tar look
            # identical otherwise, and the message alone sends you hunting in
            # the wrong place.
            detail = f"; remote: {ssh_err.strip()}" if ssh_err.strip() else ""
            raise RuntimeError(
                f"Sync-down untar failed (tar exit {untar_proc.returncode}, ssh exit {ssh_proc.returncode}){detail}"
            )
        if ssh_proc.returncode != 0 and ssh_err.strip():
            raise RuntimeError(f"Sync-down failed: {ssh_err.strip()}")

        # Exit codes are not enough: an empty-but-clean remote tar extracts
        # cleanly and exits 0 while writing nothing. Count what landed so the
        # caller learns about silent success instead of reading an empty
        # directory (#2403).
        entries = _count_entries(local_path)
        if entries == 0:
            detail = f"; remote: {ssh_err.strip()}" if ssh_err.strip() else ""
            raise EmptySyncError(
                f"Sync-down wrote 0 entries to {local_path} "
                f"(tar exit {untar_proc.returncode}, ssh exit {ssh_proc.returncode}){detail}"
            )
        return entries


def _env_still_present(host: HostConfig, res: EnvReservation) -> Optional[bool]:
    """Return whether the environment's container/volume still exist on the host.

    ``True`` — something is still there, ``False`` — confirmed absent, ``None`` —
    undetermined (a check could not reach the host or answered ambiguously).

    A native workspace is confirmed gone by the ``rm -rf`` itself, so it is not
    probed here.
    """
    if res.kind == "native":
        return None
    c_name = res.container_name or f"scavenger-env-{res.env_id}"
    v_name = res.volume_name or f"scavenger-vol-{res.env_id}"
    try:
        c_check = run_ssh(host.ssh_alias, remote_argv(container_exists_args(host, c_name)))
        v_check = run_ssh(host.ssh_alias, remote_argv(volume_exists_args(host, v_name)))
    except Exception:
        return None
    # A non-zero exit from an `exists`/`inspect` probe that could not reach the
    # host is indistinguishable from "absent", so require the probe itself to
    # have completed for a negative answer to count.
    if c_check.returncode not in (0, 1) or v_check.returncode not in (0, 1):
        return None
    return (c_check.returncode == 0) or (v_check.returncode == 0)


def env_destroy(fleet: Dict[str, HostConfig], env_id: str) -> bool:
    """Tear down a reserved environment on its host and drop it from the cache.

    The cache entry is kept when the host teardown fails, so the environment is
    not orphaned. But a non-clean teardown result is *not* proof that the
    environment survives: the remote remove command is ``|| true``, so a non-zero
    exit means the SSH transport failed (or timed out), not that removal failed.
    In that case the environment is re-checked directly, and the lease is dropped
    when the container and volume are confirmed absent — otherwise a destroy that
    actually removed the environment but failed in transit would leave a stale
    lease on a container that is already gone.
    """
    res = find_lease(fleet, env_id)
    if not res:
        return False

    host = fleet.get(res.host)
    if not host:
        return False

    teardown_error: Optional[str] = None
    try:
        if res.kind == "native":
            ws = res.workspace_path or f"workspaces/{env_id}"
            destroy_res = run_ssh(host.ssh_alias, f"rm -rf {home_shell_path(ws)}")
        else:
            c_name = res.container_name or f"scavenger-env-{env_id}"
            v_name = res.volume_name or f"scavenger-vol-{env_id}"
            destroy_res = run_ssh(
                host.ssh_alias,
                f"{remote_argv(container_rm_args(host, c_name))} 2>/dev/null; "
                f"{remote_argv(volume_rm_args(host, v_name))} 2>/dev/null || true",
            )
    except Exception as e:
        teardown_error = str(e)
        destroy_res = None

    if destroy_res is None or destroy_res.returncode != 0:
        # The teardown result is not clean. Before deciding the environment
        # survives, verify what is actually on the host — a timeout or a
        # non-zero transport result says nothing about whether the removal ran.
        present = _env_still_present(host, res)
        if present is False:
            print(
                f"⚠️ Destroy of {env_id} on {host.name} did not return cleanly"
                f"{f' ({teardown_error})' if teardown_error else ''}, but the "
                f"container and volume are both gone; releasing the lease.",
                file=sys.stderr,
            )
        else:
            if teardown_error is not None:
                print(f"⚠️ Failed to destroy {env_id} on {host.name}: {teardown_error}", file=sys.stderr)
            else:
                # destroy_res is None only via the exception path above, which
                # sets teardown_error; the guard keeps the access type-safe.
                rc = destroy_res.returncode if destroy_res is not None else "n/a"
                stderr_text = (destroy_res.stderr or "").strip() if destroy_res is not None else ""
                print(
                    f"⚠️ Destroy of {env_id} on {host.name} failed (rc={rc}): {stderr_text}",
                    file=sys.stderr,
                )
            return False

    def drop(leases: Dict[str, EnvReservation]) -> None:
        leases.pop(env_id, None)

    update_leases(drop)
    refresh_fleet_lease_metrics()
    drop_env_vars(env_id)
    return True


def env_reap(fleet: Dict[str, HostConfig]) -> List[str]:
    """Sweep and purge all expired environments, as reported by each reachable host."""
    leases, unlisted, _ = reconcile_leases(fleet)
    for name in unlisted:
        log.warning("Could not list environments on %s; its environments were not reaped", name)
    now = time.time()
    reaped = []

    for env_id, res in list(leases.items()):
        if res.host in unlisted:
            continue
        if res.expires_at < now:
            try:
                ok = env_destroy(fleet, env_id)
            except Exception as e:
                print(f"⚠️ Reap of {env_id} on {res.host} failed: {e}", file=sys.stderr)
                continue
            if ok:
                reaped.append(env_id)

    refresh_fleet_lease_metrics()
    return reaped


# =============================================================================
# Checkpoints and fast forks (#2612)
# =============================================================================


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


# =============================================================================
# End-to-end selfcheck (manual, against one real host)
# =============================================================================


class SelfcheckFailure(Exception):
    """A selfcheck step failed; the message is shown on the FAIL line."""


@dataclass
class SelfcheckOps:
    """The host operations selfcheck drives. Tests substitute fakes for these."""

    probe: Callable[[HostConfig], HostStatus]
    run_job: Callable[..., int]
    env_create: Callable[..., EnvReservation]
    env_exec: Callable[[EnvReservation, str], "subprocess.CompletedProcess[str]"]
    env_sync: Callable[[EnvReservation, str, str], Optional[int]]
    env_destroy: Callable[[str], bool]
    ssh: Callable[[HostConfig, str], "subprocess.CompletedProcess[str]"]


def build_selfcheck_ops(fleet: Dict[str, HostConfig], wake: bool = True) -> SelfcheckOps:
    """Bind the real fleet operations into a SelfcheckOps."""
    return SelfcheckOps(
        probe=lambda host: probe_host(host, try_wake=wake),
        run_job=execute_job,
        env_create=lambda **kw: env_create(fleet, **kw),
        env_exec=lambda res, cmd: env_exec(fleet, res, cmd, timeout_seconds=120),
        env_sync=lambda res, direction, path: env_sync(fleet, res, direction=direction, local_path=path),
        env_destroy=lambda env_id: env_destroy(fleet, env_id),
        ssh=lambda host, cmd: run_ssh(host.ssh_alias, cmd, timeout=60),
    )


def _sha256_file(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _git_init_repo(path: str, marker: str) -> None:
    """Create a one-commit git repo holding marker.txt for the one-shot run check."""
    with open(os.path.join(path, "marker.txt"), "w", encoding="utf-8") as f:
        f.write(marker + "\n")
    git = ["git", "-C", path, "-c", "user.name=selfcheck", "-c", "user.email=selfcheck@localhost"]
    for args in (["init", "-q"], ["add", "marker.txt"], ["commit", "-q", "-m", "selfcheck"]):
        proc = subprocess.run(git + args, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise SelfcheckFailure(f"local git {args[0]} failed: {proc.stderr.strip()}")


def _leftover_script(host: HostConfig, env_id: str) -> str:
    return f"""
set -e
c=$({remote_argv([host.engine, "ps", "-a", "-q", "--filter", f"name=scavenger-env-{env_id}"])})
v=$({remote_argv([host.engine, "volume", "ls", "-q", "--filter", f"name=scavenger-vol-{env_id}"])})
w=""
if [ -e {home_shell_path(f"workspaces/{env_id}")} ]; then w=present; fi
echo "container=$c"
echo "volume=$v"
echo "workspace=$w"
"""


def run_selfcheck(
    host: HostConfig,
    ops: SelfcheckOps,
    image: str = "alpine:latest",
    emit: Callable[[str], None] = print,
    env_id: Optional[str] = None,
) -> bool:
    """Run the end-to-end steps against one host. Prints one PASS/FAIL line per step.

    Stops at the first failing step. Returns True only if every step passed.
    """
    env_id = env_id or f"selfcheck-{uuid.uuid4().hex[:8]}"
    token = uuid.uuid4().hex
    state: Dict[str, Any] = {"res": None, "destroyed": False}

    with tempfile.TemporaryDirectory(prefix="scavenger-selfcheck-") as tmp:
        payload_dir = os.path.join(tmp, "payload")
        down_dir = os.path.join(tmp, "down")
        repo_dir = os.path.join(tmp, "repo")
        for d in (payload_dir, repo_dir):
            os.makedirs(d)
        payload = os.path.join(payload_dir, "payload.bin")
        with open(payload, "wb") as f:
            f.write(os.urandom(8192))
        payload_sha = _sha256_file(payload)

        def step_probe() -> str:
            st = ops.probe(host)
            if not st.online:
                raise SelfcheckFailure(st.reason or "host unreachable")
            if not st.eligible:
                raise SelfcheckFailure(f"online but not eligible: {st.reason}")
            return f"eligible ({st.engine}, {st.arch})"

        def step_run() -> str:
            _git_init_repo(repo_dir, f"marker-{token}")
            with tempfile.TemporaryFile("w+", encoding="utf-8") as out:
                rc = ops.run_job(
                    host=host,
                    command="cat marker.txt",
                    repo_path=repo_dir,
                    image=image,
                    mem_limit=host.default_memory,
                    cpus=host.default_cpus,
                    timeout_seconds=300,
                    stdout=out,
                )
                out.seek(0)
                output = out.read()
            if rc != 0:
                raise SelfcheckFailure(f"run exited {rc}")
            if f"marker-{token}" not in output:
                raise SelfcheckFailure(f"repo marker missing from output: {output.strip()[:200]!r}")
            return "repo bundle reached the container"

        def step_env_create() -> str:
            state["res"] = ops.env_create(
                env_id=env_id,
                host_name=host.name,
                kind="container",
                image=image,
                mem_limit=host.default_memory,
                cpus=host.default_cpus,
                ttl="15m",
            )
            return f"created {env_id}"

        def step_env_exec() -> str:
            proc = ops.env_exec(state["res"], f"echo exec-{token}")
            if proc.returncode != 0:
                raise SelfcheckFailure(f"exec exited {proc.returncode}: {proc.stderr.strip()[:200]}")
            if f"exec-{token}" not in proc.stdout:
                raise SelfcheckFailure(f"unexpected exec output: {proc.stdout.strip()[:200]!r}")
            return "command output matched"

        def step_sync_up() -> str:
            ops.env_sync(state["res"], "up", payload_dir)
            proc = ops.env_exec(state["res"], "sha256sum payload.bin")
            remote_sha = proc.stdout.split()[0] if proc.returncode == 0 and proc.stdout.split() else ""
            if remote_sha != payload_sha:
                raise SelfcheckFailure(
                    f"checksum mismatch after sync up (local {payload_sha[:12]}, remote {remote_sha[:12] or 'none'})"
                )
            return f"sha256 {payload_sha[:12]} matches on host"

        def step_sync_down() -> str:
            proc = ops.env_exec(state["res"], f"echo remote-{token} > remote.txt")
            if proc.returncode != 0:
                raise SelfcheckFailure(f"could not write remote file: {proc.stderr.strip()[:200]}")
            ops.env_sync(state["res"], "down", down_dir)
            down_payload = os.path.join(down_dir, "payload.bin")
            if not os.path.isfile(down_payload):
                raise SelfcheckFailure("payload.bin missing after sync down")
            if _sha256_file(down_payload) != payload_sha:
                raise SelfcheckFailure("payload.bin checksum changed on the round trip")
            remote_txt = os.path.join(down_dir, "remote.txt")
            if not os.path.isfile(remote_txt):
                raise SelfcheckFailure("remote.txt missing after sync down")
            with open(remote_txt, "r", encoding="utf-8") as f:
                if f.read().strip() != f"remote-{token}":
                    raise SelfcheckFailure("remote.txt content differs after sync down")
            return "round trip checksum matches, host-made file came back"

        def step_env_destroy() -> str:
            ok = ops.env_destroy(env_id)
            state["destroyed"] = True
            if not ok:
                raise SelfcheckFailure("env-destroy reported no such environment")
            return f"destroyed {env_id}"

        def step_leftovers() -> str:
            proc = ops.ssh(host, _leftover_script(host, env_id))
            if proc.returncode != 0:
                raise SelfcheckFailure(f"leftover query failed: {proc.stderr.strip()[:200]}")
            found = []
            for line in proc.stdout.splitlines():
                key, _, value = line.partition("=")
                if key in ("container", "volume", "workspace") and value.strip():
                    found.append(f"{key}={value.strip()}")
            if found:
                raise SelfcheckFailure("left on host: " + ", ".join(found))
            return "no container, volume, or workspace left"

        steps: List[Tuple[str, Callable[[], str]]] = [
            ("probe", step_probe),
            ("run", step_run),
            ("env-create", step_env_create),
            ("env-exec", step_env_exec),
            ("env-sync-up", step_sync_up),
            ("env-sync-down", step_sync_down),
            ("env-destroy", step_env_destroy),
            ("leftovers", step_leftovers),
        ]

        passed = True
        try:
            for name, fn in steps:
                try:
                    detail = fn()
                except SelfcheckFailure as e:
                    emit(f"FAIL {name}: {e}")
                    passed = False
                    break
                except Exception as e:  # noqa: BLE001 - any host or tooling error is a step failure
                    emit(f"FAIL {name}: {type(e).__name__}: {e}")
                    passed = False
                    break
                emit(f"PASS {name}: {detail}")
        finally:
            if state["res"] is not None and not state["destroyed"]:
                try:
                    ops.env_destroy(env_id)
                    emit(f"NOTE cleaned up {env_id} after failure")
                except Exception as e:  # noqa: BLE001
                    emit(f"NOTE cleanup of {env_id} failed ({type(e).__name__}: {e}); remove it by hand")

    return passed


# =============================================================================
# CLI Subcommands
# =============================================================================


def _emit(args: argparse.Namespace, data: Any, text: str = "") -> None:
    """Print `data` as JSON when --json is set, otherwise the human-readable `text`."""
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2))
    elif text:
        print(text)


def _fail(args: argparse.Namespace, message: str, code: int = 1) -> int:
    """Report an error (JSON object on stdout with --json, plain text on stderr) and return the exit code."""
    if getattr(args, "json", False):
        print(json.dumps({"error": message}, indent=2))
    else:
        print(f"Error: {message}", file=sys.stderr)
    return code


def _load_fleet(args: argparse.Namespace) -> Dict[str, HostConfig]:
    fleet = load_fleet_config(args.config)
    if not fleet:
        raise ValueError("No fleet configuration found. Create ~/.config/scavenger/fleet.json or specify --config.")
    return fleet


def _lease_dict(res: EnvReservation, now: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    return {**dataclasses.asdict(res), "expires_in_seconds": int(res.expires_at - now)}


def cmd_probe(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)

    reaped = env_reap(fleet)
    if reaped:
        print(f"Reaped {len(reaped)} expired environment(s): {', '.join(reaped)}", file=sys.stderr)

    targets = [args.host] if args.host else list(fleet.keys())
    results = []
    unknown = []
    for name in targets:
        cfg = fleet.get(name)
        if not cfg:
            unknown.append(name)
            continue
        status = probe_host(cfg, try_wake=args.wake)
        results.append(dataclasses.asdict(status))

    if unknown:
        return _fail(args, f"Unknown host: {', '.join(unknown)}")

    lines = [f"{'HOST':<14} {'ONLINE':<8} {'ARCH':<8} {'ENGINE':<8} {'AC':<6} {'STATUS':<10} {'NOTES'}", "-" * 75]
    for r in results:
        ac_str = "Yes" if r["on_ac_power"] is True else ("No" if r["on_ac_power"] is False else "N/A")
        status_str = "ON HOLD" if r.get("held") else ("ELIGIBLE" if r["eligible"] else "BUSY/OFF")
        lines.append(
            f"{r['name']:<14} {str(r['online']):<8} {r['arch']:<8} {r['engine']:<8} {ac_str:<6} {status_str:<10} {r['reason']}"
        )
    _emit(args, results, "\n".join(lines))
    return 0


def cmd_wake(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    host = fleet.get(args.host)
    if not host:
        return _fail(args, f"Unknown host: {args.host}")

    result = wake_host(host)
    _emit(args, result, result["message"])
    return 0 if result["awake"] else 1


def cmd_hold(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    host = fleet.get(args.host)
    if not host:
        return _fail(args, f"Unknown host: {args.host}")

    result = hold_host(host, minutes=args.minutes, reason=args.reason or "")
    _emit(args, result, result["message"])
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    host = fleet.get(args.host)
    if not host:
        return _fail(args, f"Unknown host: {args.host}")

    result = release_host(host)
    _emit(args, result, result["message"])
    return 0 if result["released"] else 1


def cmd_run(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)

    if args.host:
        host = fleet.get(args.host)
        if not host:
            return _fail(args, f"Unknown host: {args.host}")
        status = probe_host(host, try_wake=args.wake)
        if not status.eligible and not args.force:
            return _fail(args, f"Host {host.name} not eligible: {status.reason} (use --force to bypass)")
    else:
        host, status = select_best_host(fleet, preferred_arch=args.arch, allow_wake=args.wake)

    job_args: Dict[str, Any] = dict(
        host=host,
        command=args.command,
        repo_path=args.repo,
        image=args.image,
        mem_limit=args.mem,
        cpus=args.cpus,
        network=args.network,
        timeout_seconds=args.timeout,
    )
    if not args.json:
        return execute_job(**job_args)

    with tempfile.TemporaryFile(mode="w+") as out_f, tempfile.TemporaryFile(mode="w+") as err_f:
        code = execute_job(**job_args, stdout=out_f, stderr=err_f)
        out_f.seek(0)
        err_f.seek(0)
        _emit(args, {"host": host.name, "exit_code": code, "stdout": out_f.read(), "stderr": err_f.read()})
    return code


def cmd_exec_native(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    host = fleet.get(args.host)
    if not host:
        return _fail(args, f"Unknown host: {args.host}")

    proc = run_ssh(host.ssh_alias, args.command, timeout=args.timeout)
    if args.json:
        _emit(args, {"host": host.name, "exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
    else:
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
    return proc.returncode


def cmd_env_create(args: argparse.Namespace) -> int:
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

    res = env_create(
        fleet=fleet,
        env_id=args.env_id,
        host_name=args.host,
        kind=args.kind,
        image=args.image,
        recipe=args.recipe,
        setup_script=args.setup_script,
        sync_dir=args.sync_dir,
        mem_limit=args.mem,
        cpus=args.cpus,
        network=args.network,
        ttl=args.ttl,
        arch=args.arch,
        recipes_dir=resolve_recipes_dir(args.recipes_dir, args.config),
        env_vars=env_vars,
    )
    # env-create has always printed JSON; keep that regardless of --json.
    print(json.dumps(dataclasses.asdict(res), indent=2))
    return 0


def _get_lease(args: argparse.Namespace, fleet: Optional[Dict[str, HostConfig]] = None) -> Optional[EnvReservation]:
    if fleet is not None:
        return find_lease(fleet, args.env_id)
    cached = load_leases().get(args.env_id)
    if cached:
        return cached
    configured = load_fleet_config(args.config)
    return find_lease(configured, args.env_id) if configured else None


def cmd_env_exec(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    res = find_lease(fleet, args.env_id)
    if not res:
        return _fail(args, f"No active lease for environment '{args.env_id}'")

    extra_env: Optional[Dict[str, str]] = None
    if getattr(args, "env_file", None):
        extra_env = load_env_file(args.env_file)
    if getattr(args, "env", None) is not None:
        parsed = parse_env_assignments(args.env)
        if extra_env is None:
            extra_env = parsed
        else:
            extra_env.update(parsed)

    proc = env_exec(fleet, res, args.command, timeout_seconds=args.timeout, extra_env=extra_env)
    if args.json:
        _emit(args, {"env_id": res.env_id, "exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr})
    else:
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
    return proc.returncode


def cmd_env_set(args: argparse.Namespace) -> int:
    new_vars: Dict[str, str] = {}
    if getattr(args, "env_file", None):
        new_vars.update(load_env_file(args.env_file))
    if getattr(args, "env", None):
        new_vars.update(parse_env_assignments(args.env))

    if not new_vars and not getattr(args, "clear", False):
        return _fail(args, "No environment variables provided. Use --env KEY=VALUE or --env-file PATH.")

    if getattr(args, "clear", False):
        save_env_vars(args.env_id, new_vars if new_vars else None)
    else:
        merge_env_vars(args.env_id, new_vars)

    current = load_env_vars(args.env_id)
    if getattr(args, "json", False):
        _emit(args, {"env_id": args.env_id, "keys": sorted(current.keys()), "count": len(current)})
    else:
        print(
            f"Updated environment variables for '{args.env_id}' ({len(current)} keys: {', '.join(sorted(current.keys()))})"
        )
    return 0


def cmd_env_info(args: argparse.Namespace) -> int:
    res = _get_lease(args)
    if not res:
        return _fail(args, f"No active lease for environment '{args.env_id}'")

    info = _lease_dict(res)
    rem = info["expires_in_seconds"]
    target = res.container_name if res.kind == "container" else (res.workspace_path or "")
    text = (
        f"Environment: {res.env_id}\n"
        f"Host:        {res.host} ({res.kind})\n"
        f"Target:      {target}\n"
        f"Image:       {res.image or 'N/A'}\n"
        f"Expires In:  {f'{rem}s' if rem > 0 else 'EXPIRED'} (TTL: {res.ttl_seconds}s)"
    )
    _emit(args, info, text)
    return 0


def cmd_env_sync(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    res = find_lease(fleet, args.env_id)
    if not res:
        return _fail(args, f"No active lease for environment '{args.env_id}'")

    env_sync(fleet, res, direction=args.direction, local_path=args.local_path)
    message = f"Sync {args.direction} complete for '{args.env_id}' with '{args.local_path}'."
    _emit(
        args,
        {"env_id": args.env_id, "direction": args.direction, "local_path": args.local_path, "ok": True},
        message,
    )
    return 0


def cmd_env_destroy(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    if env_destroy(fleet, args.env_id):
        _emit(args, {"env_id": args.env_id, "destroyed": True}, f"Environment '{args.env_id}' destroyed.")
        return 0
    if load_leases().get(args.env_id):
        return _fail(args, f"Failed to destroy environment '{args.env_id}'; lease retained for retry.")
    return _fail(args, f"Environment '{args.env_id}' not found or already destroyed.")


def cmd_env_list(args: argparse.Namespace) -> int:
    fleet = load_fleet_config(args.config)
    if fleet:
        leases, unlisted, dropped = reconcile_leases(fleet)
        for name in unlisted:
            print(f"Warning: could not list environments on {name}; showing cached records for it", file=sys.stderr)
        if dropped:
            hosts = ", ".join(sorted({host for _, host in dropped}))
            print(f"Warning: dropped cached records for hosts absent from fleet.json: {hosts}", file=sys.stderr)
    else:
        leases = load_leases()
    now = time.time()
    lines = [f"{'ENV_ID':<24} {'HOST':<12} {'KIND':<10} {'EXPIRES_IN':<12} {'TARGET'}", "-" * 75]
    for k, v in leases.items():
        rem = int(v.expires_at - now)
        rem_str = f"{rem}s" if rem > 0 else "EXPIRED"
        target = v.container_name if v.kind == "container" else (v.workspace_path or "")
        lines.append(f"{k:<24} {v.host:<12} {v.kind:<10} {rem_str:<12} {target}")
    # JSON shape (env_id -> lease) is unchanged; consumers read expires_at.
    _emit(args, {k: dataclasses.asdict(v) for k, v in leases.items()}, "\n".join(lines))
    return 0


def cmd_reap(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    reaped = env_reap(fleet)
    text = (
        f"Reaped {len(reaped)} expired environment(s): {', '.join(reaped)}"
        if reaped
        else "No expired environments to reap."
    )
    _emit(args, {"reaped": reaped}, text)
    return 0


def cmd_env_checkpoint(args: argparse.Namespace) -> int:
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


def cmd_checkpoint_list(args: argparse.Namespace) -> int:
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


def cmd_checkpoint_delete(args: argparse.Namespace) -> int:
    fleet = _load_fleet(args)
    warning = checkpoint_delete(fleet, args.checkpoint_id)
    if warning:
        print(f"Warning: {warning}", file=sys.stderr)
    payload = {"checkpoint_id": args.checkpoint_id, "deleted": True}
    if warning:
        payload["warning"] = warning
    _emit(args, payload, f"Checkpoint '{args.checkpoint_id}' deleted.")
    return 0


def cmd_env_fork(args: argparse.Namespace) -> int:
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


def cmd_selfcheck(args: argparse.Namespace) -> None:
    fleet = _load_fleet(args)
    host = fleet.get(args.host)
    if not host:
        sys.exit(_fail(args, f"Unknown host: {args.host}"))

    ops = build_selfcheck_ops(fleet, wake=args.wake)
    ok = run_selfcheck(host, ops, image=args.image)
    text = f"selfcheck {'passed' if ok else 'FAILED'} for {host.name}"
    if args.json:
        _emit(args, {"host": host.name, "passed": ok})
    elif ok:
        print(text)
    else:
        print(text, file=sys.stderr)
    sys.exit(0 if ok else 1)


def cmd_runner(args: argparse.Namespace) -> int:
    try:
        from .runners.opencode_scavenger_runner import run_remote_opencode
    except ImportError:
        try:
            from contrib.skills.scavenger.runners.opencode_scavenger_runner import run_remote_opencode
        except ImportError:
            runners_dir = os.path.join(os.path.dirname(__file__), "runners")
            sys.path.insert(0, os.path.dirname(runners_dir))
            from runners.opencode_scavenger_runner import run_remote_opencode

    runner_args = list(args.runner_args or [])
    if runner_args and runner_args[0] == "--":
        runner_args = runner_args[1:]
    return run_remote_opencode(runner_args, env_id=args.env_id)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="LAN Scavenger Compute Fleet Controller")
    parser.add_argument("--config", help="Path to custom fleet JSON config (default: ~/.config/scavenger/fleet.json)")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    # Every subcommand accepts --json; failures return a non-zero exit code.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    def add(name: str, help_text: str, func: Any, **defaults: Any) -> argparse.ArgumentParser:
        p = subparsers.add_parser(name, help=help_text, parents=[common])
        p.set_defaults(cmd_func=func, **defaults)
        return p

    p_probe = add("probe", "Probe fleet reachability and eligibility", cmd_probe, wake=True)
    p_probe.add_argument("--host", help="Specific host to probe (default: all)")
    p_probe.add_argument("--no-wake", dest="wake", action="store_false", help="Do not fire Wake-on-LAN packets")

    p_wake = add("wake", "Send a Wake-on-LAN packet and wait for SSH", cmd_wake)
    p_wake.add_argument("host", help="Host name from fleet.json")

    p_hold = add("hold", "Place a temporary hold flag on a host so probes skip it", cmd_hold)
    p_hold.add_argument("host", help="Host name from fleet.json")
    p_hold.add_argument("--minutes", type=int, help="Optional hold duration in minutes (omit for indefinite)")
    p_hold.add_argument("--reason", help="Optional reason stored in the hold file")

    p_release = add("release", "Remove a hold flag from a host", cmd_release)
    p_release.add_argument("host", help="Host name from fleet.json")

    p_run = add("run", "Run an ephemeral container job on the scavenger fleet", cmd_run, wake=True)
    p_run.add_argument("command", help="Shell command to run inside the container")
    p_run.add_argument("--host", help="Target specific host (bypasses automatic arbiter)")
    p_run.add_argument("--arch", choices=["arm64", "x86_64"], help="Filter by architecture")
    p_run.add_argument("--repo", help="Path to local git repo to bundle and stream into /workspace")
    p_run.add_argument("--image", default="alpine:latest", help="Container image (default: alpine:latest)")
    p_run.add_argument("--mem", default="16g", help="Memory limit (default: 16g)")
    p_run.add_argument("--cpus", type=int, default=8, help="CPU core limit (default: 8)")
    p_run.add_argument(
        "--network",
        choices=["none", "default"],
        default="default",
        help="Container network: 'none' blocks all network access (use for test runs that need no downloads)",
    )
    p_run.add_argument("--timeout", type=int, default=1800, help="Watchdog timeout in seconds (default: 1800)")
    p_run.add_argument("--no-wake", dest="wake", action="store_false", help="Do not fire WoL packets during selection")
    p_run.add_argument("--force", action="store_true", help="Run on host even if courtesy checks flag busy/battery")

    p_en = add("exec-native", "Run a command natively on a host as the scavenger user", cmd_exec_native)
    p_en.add_argument("host", help="Host name from fleet.json")
    p_en.add_argument("command", help="Command to execute")
    p_en.add_argument("--timeout", type=int, default=1800, help="Timeout in seconds")

    p_ec = add("env-create", "Reserve a stateful environment (always prints JSON)", cmd_env_create)
    p_ec.add_argument("env_id", help="Unique identifier for this environment")
    p_ec.add_argument("--host", help="Target specific host")
    p_ec.add_argument("--kind", choices=["container", "native"], default="container", help="Environment backend")
    p_ec.add_argument("--image", default="alpine:latest", help="Container image")
    p_ec.add_argument("--recipe", help="Recipe name from the recipes directory (e.g. 'android-builder', 'node-dev')")
    p_ec.add_argument(
        "--recipes-dir",
        help="Directory of recipe Dockerfiles (default: `recipes_dir` in fleet.json, then ./dockerfiles)",
    )
    p_ec.add_argument("--setup-script", help="Path to idempotent setup script to run inside environment")
    p_ec.add_argument("--sync-dir", help="Local directory to initial-sync into /workspace")
    p_ec.add_argument("--mem", default="16g", help="Memory limit")
    p_ec.add_argument("--cpus", type=int, default=8, help="CPU limit")
    p_ec.add_argument(
        "--network",
        choices=["none", "default"],
        default="default",
        help="Container network: 'none' blocks all network access (use for environments that need no downloads)",
    )
    p_ec.add_argument("--ttl", default="2h", help="Time to live (e.g. '1h', '30m')")
    p_ec.add_argument("--arch", choices=["arm64", "x86_64"], help="Architecture preference")
    p_ec.add_argument(
        "--env",
        action="append",
        metavar="KEY=VALUE",
        help="Environment variable passed to every env-exec in this environment; repeatable",
    )
    p_ec.add_argument("--env-file", help="Path to .env or .json file containing environment variables")

    p_ee = add("env-exec", "Run command inside a reserved environment", cmd_env_exec)
    p_ee.add_argument("env_id", help="Environment identifier")
    p_ee.add_argument("command", help="Command to execute")
    p_ee.add_argument("--timeout", type=int, default=1800, help="Timeout in seconds")
    p_ee.add_argument(
        "--env",
        action="append",
        metavar="KEY=VALUE",
        help="Extra environment variable for this execution; repeatable",
    )
    p_ee.add_argument("--env-file", help="Path to .env or .json file containing extra environment variables")

    p_eset = add("env-set", "Set or update environment variables for an environment", cmd_env_set)
    p_eset.add_argument("env_id", help="Environment identifier")
    p_eset.add_argument("--env", action="append", metavar="KEY=VALUE", help="KEY=VALUE assignment; repeatable")
    p_eset.add_argument("--env-file", help="Path to .env or .json file containing variable definitions")
    p_eset.add_argument("--clear", action="store_true", help="Clear existing stored variables before setting new ones")

    p_ei = add("env-info", "Show details and remaining TTL for one environment", cmd_env_info)
    p_ei.add_argument("env_id", help="Environment identifier")

    p_es = add("env-sync", "Sync files to/from a reserved environment", cmd_env_sync)
    p_es.add_argument("env_id", help="Environment identifier")
    p_es.add_argument("direction", choices=["up", "down"], help="Sync direction")
    p_es.add_argument("local_path", help="Local directory path")

    p_ed = add("env-destroy", "Destroy a reserved environment", cmd_env_destroy)
    p_ed.add_argument("env_id", help="Environment identifier")

    p_ckpt = add("env-checkpoint", "Snapshot a container environment for fast forking", cmd_env_checkpoint)
    p_ckpt.add_argument("env_id", help="Environment to checkpoint (must have an active lease)")
    p_ckpt.add_argument("checkpoint_id", help="Name for this checkpoint (becomes the image tag suffix)")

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

    add("env-list", "List active environment reservations", cmd_env_list)
    add("reap", "Reap all expired environment reservations", cmd_reap)

    p_sc = add("selfcheck", "Run an end-to-end check against one real host", cmd_selfcheck, wake=True)
    p_sc.add_argument("host", help="Host name from the fleet config")
    p_sc.add_argument("--image", default="alpine:latest", help="Container image (default: alpine:latest)")
    p_sc.add_argument("--no-wake", dest="wake", action="store_false", help="Do not fire Wake-on-LAN packets")

    # Runner (OpenCode proxy adapter)
    p_rn = add("runner", "Run opencode transparently inside a reserved scavenger container", cmd_runner)
    p_rn.add_argument("--env-id", help="Target scavenger environment ID (default: SCAVENGER_ENV_ID or ghflow-worker)")
    p_rn.add_argument("runner_args", nargs=argparse.REMAINDER, help="Arguments passed through to opencode")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.cmd_func(args)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        return _fail(args, str(e))


if __name__ == "__main__":
    sys.exit(main())
