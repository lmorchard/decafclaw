"""CLI tool for config inspection and editing.

Usage:
    python -m decafclaw config show [group] [--reveal]
    python -m decafclaw config get <path>
    python -m decafclaw config set <path> <value>
    python -m decafclaw mode [set <mode>] [--json]
"""

import argparse
import json
import sys
from dataclasses import fields, replace
from typing import get_origin

from .config import Config, load_config
from .run_mode import VALID_RUN_MODES, global_run_mode, parse_run_mode


def _print_group(prefix: str, dc_instance, reveal: bool) -> None:
    """Print all fields of a dataclass with dotted prefix."""
    for f in fields(dc_instance):
        value = getattr(dc_instance, f.name)
        if hasattr(value, "__dataclass_fields__"):
            _print_group(f"{prefix}.{f.name}", value, reveal)
            continue
        display = _format_value(value, f, reveal)
        print(f"{prefix}.{f.name} = {display}")


def _format_value(value, field_info, reveal: bool) -> str:
    if not reveal and field_info.metadata.get("secret") and value:
        return "****"
    if isinstance(value, list):
        return json.dumps(value)
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


# Top-level Config fields handled by dedicated renderers or that are
# runtime-only (assembled at startup, never read from config.json) — these
# are excluded from the generic scalar/list printing in cmd_show.
_SHOW_SPECIAL_FIELDS = {"skills", "env"}
_SHOW_RUNTIME_ONLY_FIELDS = {
    "system_prompt",
    "discovered_skills",
    "always_loaded_skill_tools",
    "skill_tool_owners",
    # The runtime state holder (#1330) is a dataclass; without this it would
    # print its applied_env/catalog_materialized state as if it were config.
    "runtime",
}


def _print_dict_of_dataclasses(prefix: str, mapping: dict, reveal: bool) -> None:
    """Print each entry of a dict-of-dataclasses (providers, model_configs)."""
    for key in sorted(mapping):
        entry = mapping[key]
        if hasattr(entry, "__dataclass_fields__"):
            _print_group(f"{prefix}.{key}", entry, reveal)
        else:
            print(f"{prefix}.{key} = {entry}")


def _print_extensions(mapping: dict, reveal: bool) -> None:
    """Print extension entries, masking the known secret option by default."""
    for name in sorted(mapping):
        entry = mapping[name]
        print(f"extensions.{name}.enabled = {str(entry.enabled).lower()}")
        print(f"extensions.{name}.type = {entry.type}")
        options = dict(entry.options)
        if not reveal and options.get("api_key"):
            options["api_key"] = "****"
        print(f"extensions.{name}.options = {json.dumps(options, sort_keys=True)}")


def _resolve_field(config: Config, path: str):
    """Walk dotted path and return (parent_obj, field_info, value)."""
    parts = path.split(".")
    obj = config
    for part in parts[:-1]:
        obj = obj.get(part) if isinstance(obj, dict) else getattr(obj, part, None)
        if obj is None:
            return None
    if not hasattr(obj, "__dataclass_fields__"):
        return None
    for f in fields(obj):
        if f.name == parts[-1]:
            return (obj, f, getattr(obj, f.name))
    return None


def _coerce_cli_value(field_info, raw: str):
    """Coerce a CLI string value based on the field's type."""
    field_type = field_info.type
    if field_type == "str | None" and raw == "null":
        return None
    # Handle string type annotations
    if field_type in (bool, "bool"):
        return raw.strip().lower() in ("true", "1", "yes")
    if field_type in (int, "int"):
        return int(raw)
    if field_type in (float, "float"):
        return float(raw)
    if field_type in ("list[str]",) or get_origin(field_type) is list:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            return [s.strip() for s in raw.split(",") if s.strip()]
    return raw


def cmd_show(args) -> None:
    """Show resolved config, optionally filtered by group."""
    config = load_config()

    valid_groups = set()
    for group_field in fields(config):
        name = group_field.name
        if name in _SHOW_SPECIAL_FIELDS or name in _SHOW_RUNTIME_ONLY_FIELDS:
            continue
        value = getattr(config, name)
        valid_groups.add(name)
        if args.group and args.group != name:
            continue
        if hasattr(value, "__dataclass_fields__"):
            _print_group(name, value, args.reveal)
        elif name == "extensions":
            _print_extensions(value, args.reveal)
        elif name in ("providers", "model_configs"):
            _print_dict_of_dataclasses(name, value, args.reveal)
        else:
            # Top-level scalar/list field — printed with its bare name as the
            # path so `make config` surfaces it (issue #431).
            print(f"{name} = {_format_value(value, group_field, args.reveal)}")

    # Show skills section (raw dict, schema unknown — mask all values)
    valid_groups.add("skills")
    if not args.group or args.group == "skills":
        for skill_name in sorted(config.skills):
            skill_data = config.skills[skill_name]
            if isinstance(skill_data, dict):
                for key in sorted(skill_data):
                    display = str(skill_data[key]) if args.reveal else "****"
                    print(f"skills.{skill_name}.{key} = {display}")
            else:
                print(f"skills.{skill_name} = {skill_data}")

    # Show env section (treated as secrets by default)
    valid_groups.add("env")
    if not args.group or args.group == "env":
        for key in sorted(config.env):
            display = config.env[key] if args.reveal else "****"
            print(f"env.{key} = {display}")

    if args.group and args.group not in valid_groups:
        print(f"Unknown group: {args.group}", file=sys.stderr)
        sys.exit(1)


def cmd_get(args) -> None:
    """Get a single config value."""
    config = load_config()
    # Handle env.* paths specially
    if args.path.startswith("env."):
        key = args.path[4:]
        if key in config.env:
            print(config.env[key])
        else:
            print(f"Unknown config path: {args.path}", file=sys.stderr)
            sys.exit(1)
        return
    # Handle skills.* paths (raw dict)
    if args.path.startswith("skills."):
        parts = args.path.split(".", 2)
        if len(parts) == 2:
            skill_data = config.skills.get(parts[1], {})
            print(json.dumps(skill_data, indent=2))
        elif len(parts) == 3:
            skill_data = config.skills.get(parts[1], {})
            if isinstance(skill_data, dict) and parts[2] in skill_data:
                print(skill_data[parts[2]])
            else:
                print(f"Unknown config path: {args.path}", file=sys.stderr)
                sys.exit(1)
        return
    resolved = _resolve_field(config, args.path)
    if resolved is None:
        print(f"Unknown config path: {args.path}", file=sys.stderr)
        sys.exit(1)
    _, _, value = resolved
    if isinstance(value, list):
        print(json.dumps(value))
    elif isinstance(value, bool):
        print(str(value).lower())
    else:
        print(value)


def cmd_set(args) -> None:
    """Set a config value in config.json."""
    config = load_config()
    config_path = config.agent_path / "config.json"

    # env.* and skills.* paths are freeform — always strings, no validation
    is_freeform = args.path.startswith("env.") or args.path.startswith("skills.")
    if not is_freeform:
        resolved = _resolve_field(config, args.path)
        if resolved is None:
            print(f"Unknown config path: {args.path}", file=sys.stderr)
            sys.exit(1)
        parent, field_info, _ = resolved
        value = _coerce_cli_value(field_info, args.value)
        if args.path == "run_mode":
            # The trust dial is a closed set (#2656): validate through the
            # contract parser instead of accepting any string, and reject a
            # bad value before config.json is opened for writing.
            parsed = parse_run_mode(value, context="run_mode")
            if parsed is None:
                print(
                    f"Invalid config value for run_mode: {args.value!r}; expected one of: {', '.join(VALID_RUN_MODES)}",
                    file=sys.stderr,
                )
                sys.exit(1)
            value = parsed.value
        try:
            replace(parent, **{field_info.name: value})
        except (TypeError, ValueError) as exc:
            print(f"Invalid config value for {args.path}: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        value = args.value

    # Load existing file or start fresh
    if config_path.exists():
        file_data = json.loads(config_path.read_text())
    else:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        file_data = {}

    # Set in nested dict, validating intermediate keys are dicts
    parts = args.path.split(".")
    d = file_data
    for part in parts[:-1]:
        if part not in d:
            d[part] = {}
        elif not isinstance(d[part], dict):
            print(
                f"Cannot set {args.path}: key '{part}' is not a JSON object",
                file=sys.stderr,
            )
            sys.exit(1)
        d = d[part]
    d[parts[-1]] = value

    config_path.write_text(json.dumps(file_data, indent=2) + "\n")
    print(f"Set {args.path} = {json.dumps(value) if isinstance(value, list) else value}")


def _write_config_value(config: Config, path: str, value: object) -> None:
    """Write one value into the agent's config.json, preserving every other key.

    Reads the existing file from ``config.agent_path`` (or starts fresh when
    absent), sets ``path`` (dotted) in the parsed JSON, and writes formatted
    JSON with a trailing newline. Callers validate the value first — this
    helper never rejects input.
    """
    config_path = config.agent_path / "config.json"
    if config_path.exists():
        try:
            file_data = json.loads(config_path.read_text())
        except json.JSONDecodeError:
            file_data = {}
        if not isinstance(file_data, dict):
            file_data = {}
    else:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        file_data = {}

    parts = path.split(".")
    d = file_data
    for part in parts[:-1]:
        if not isinstance(d.get(part), dict):
            d[part] = {}
        d = d[part]
    d[parts[-1]] = value
    config_path.write_text(json.dumps(file_data, indent=2) + "\n")


def mode_main(argv: list[str] | None = None) -> None:
    """Read or switch the global run-mode trust dial (#2656).

    ``decafclaw mode`` prints the effective mode (env > config.json >
    default, via ``load_config``). ``decafclaw mode set <mode>`` validates
    with :func:`parse_run_mode`, persists ``run_mode`` into config.json, and
    prints the stored value. ``--json`` prints a single ``{"run_mode": ...}``
    object for machine read-back. Invalid input exits 1 before any file is
    written.
    """
    parser = argparse.ArgumentParser(
        prog="decafclaw mode",
        description="Read or switch the global run-mode trust dial (auto, supervised, manual).",
    )
    parser.add_argument("command", nargs="?", help="'set <mode>' persists a new run mode")
    parser.add_argument("mode_value", nargs="?", metavar="mode", help="New run mode value (with 'set')")
    parser.add_argument("--json", action="store_true", help='Print {"run_mode": "..."} for machine read-back')
    args = parser.parse_args(argv)

    if args.command == "set":
        if not args.mode_value:
            parser.error(f"a run mode value is required (one of: {', '.join(VALID_RUN_MODES)})")
        parsed = parse_run_mode(args.mode_value, context="mode set")
        if parsed is None:
            print(
                f"Invalid run mode {args.mode_value!r}; expected one of: {', '.join(VALID_RUN_MODES)}",
                file=sys.stderr,
            )
            sys.exit(1)
        config = load_config()
        _write_config_value(config, "run_mode", parsed.value)
        effective = parsed.value
    elif args.command is not None:
        parser.error(f"unknown mode command: {args.command!r} (expected 'set')")
        return  # unreachable: parser.error exits
    else:
        config = load_config()
        effective = global_run_mode(config).value

    if args.json:
        print(json.dumps({"run_mode": effective}))
    else:
        print(effective)


# Mapping of env var names → JSON config paths
_ENV_TO_PATH: dict[str, str] = {
    # llm
    "LLM_URL": "llm.url",
    "LLM_MODEL": "llm.model",
    "LLM_API_KEY": "llm.api_key",
    "LLM_STREAMING": "llm.streaming",
    # mattermost
    "MATTERMOST_URL": "mattermost.url",
    "MATTERMOST_TOKEN": "mattermost.token",
    "MATTERMOST_BOT_USERNAME": "mattermost.bot_username",
    "MATTERMOST_IGNORE_BOTS": "mattermost.ignore_bots",
    "MATTERMOST_IGNORE_WEBHOOKS": "mattermost.ignore_webhooks",
    "MATTERMOST_DEBOUNCE_MS": "mattermost.debounce_ms",
    "MATTERMOST_COOLDOWN_MS": "mattermost.cooldown_ms",
    "MATTERMOST_REQUIRE_MENTION": "mattermost.require_mention",
    "MATTERMOST_USER_RATE_LIMIT_MS": "mattermost.user_rate_limit_ms",
    "MATTERMOST_CHANNEL_BLOCKLIST": "mattermost.channel_blocklist",
    "MATTERMOST_CIRCUIT_BREAKER_MAX": "mattermost.circuit_breaker_max",
    "MATTERMOST_CIRCUIT_BREAKER_WINDOW_SEC": "mattermost.circuit_breaker_window_sec",
    "MATTERMOST_CIRCUIT_BREAKER_PAUSE_SEC": "mattermost.circuit_breaker_pause_sec",
    "MATTERMOST_ENABLE_EMOJI_CONFIRMS": "mattermost.enable_emoji_confirms",
    "LLM_STREAM_THROTTLE_MS": "mattermost.stream_throttle_ms",
    "MATTERMOST_STREAM_THROTTLE_MS": "mattermost.stream_throttle_ms",
    # compaction
    "COMPACTION_LLM_URL": "compaction.url",
    "COMPACTION_LLM_MODEL": "compaction.model",
    "COMPACTION_LLM_API_KEY": "compaction.api_key",
    "COMPACTION_MAX_TOKENS": "compaction.max_tokens",
    "COMPACTION_LLM_MAX_TOKENS": "compaction.llm_max_tokens",
    "COMPACTION_PRESERVE_TURNS": "compaction.preserve_turns",
    # embedding
    "EMBEDDING_MODEL": "embedding.model",
    "EMBEDDING_URL": "embedding.url",
    "EMBEDDING_API_KEY": "embedding.api_key",
    "MEMORY_SEARCH_STRATEGY": "embedding.search_strategy",
    # http
    "HTTP_ENABLED": "http.enabled",
    "HTTP_HOST": "http.host",
    "HTTP_PORT": "http.port",
    "HTTP_SECRET": "http.secret",
    "HTTP_BASE_URL": "http.base_url",
    # agent (DATA_HOME and AGENT_ID excluded — they're bootstrap-only,
    # determined by env vars, not the config file)
    "AGENT_USER_ID": "agent.user_id",
    "MAX_TOOL_ITERATIONS": "agent.max_tool_iterations",
    "MAX_CONCURRENT_TOOLS": "agent.max_concurrent_tools",
    "MAX_MESSAGE_LENGTH": "agent.max_message_length",
    "TOOL_CONTEXT_BUDGET_PCT": "agent.tool_context_budget_pct",
    "TOOL_CONTEXT_BUDGET_MAX_TOKENS": "agent.tool_context_budget_max_tokens",
    "CRITICAL_TOOLS": "agent.critical_tools",
    "CHILD_MAX_TOOL_ITERATIONS": "agent.child_max_tool_iterations",
    "CHILD_TIMEOUT_SEC": "agent.child_timeout_sec",
}


def cmd_import_env(args) -> None:
    """Convert .env file to config.json."""
    from pathlib import Path

    env_path = Path(args.file)
    if not env_path.exists():
        print(f"File not found: {env_path}", file=sys.stderr)
        sys.exit(1)

    config = load_config()
    config_path = config.agent_path / "config.json"

    # Load existing config.json or start fresh
    if config_path.exists():
        file_data = json.loads(config_path.read_text())
    else:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        file_data = {}

    # Parse .env file
    imported = 0
    env_imported = 0
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()

        # Strip surrounding quotes
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]

        path = _ENV_TO_PATH.get(key)
        if path is not None:
            # Known config field — resolve type and set at the mapped path
            resolved = _resolve_field(config, path)
            if resolved is not None:
                _, field_info, _ = resolved
                coerced = _coerce_cli_value(field_info, value)
                parts = path.split(".")
                d = file_data
                for part in parts[:-1]:
                    d = d.setdefault(part, {})
                d[parts[-1]] = coerced
                imported += 1
                continue

        # Unknown var → import into env section
        env_section = file_data.setdefault("env", {})
        env_section[key] = value
        env_imported += 1

    config_path.write_text(json.dumps(file_data, indent=2) + "\n")
    parts = [f"Imported {imported} settings"]
    if env_imported:
        parts.append(f"{env_imported} env vars")
    print(f"{' + '.join(parts)} to {config_path}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="decafclaw config")
    sub = parser.add_subparsers(dest="command")

    show_p = sub.add_parser("show", help="Show resolved config values")
    show_p.add_argument("group", nargs="?", help="Filter by config group")
    show_p.add_argument("--reveal", action="store_true", help="Show secret values (masked by default)")

    get_p = sub.add_parser("get", help="Get a single config value")
    get_p.add_argument("path", help="Dotted path (e.g. mattermost.url)")

    set_p = sub.add_parser("set", help="Set a value in config.json")
    set_p.add_argument("path", help="Dotted path (e.g. mattermost.url)")
    set_p.add_argument("value", help="Value to set")

    import_p = sub.add_parser("import", help="Import settings from .env file")
    import_p.add_argument("file", nargs="?", default=".env", help="Path to .env file (default: .env)")

    args = parser.parse_args()
    if args.command == "show":
        cmd_show(args)
    elif args.command == "get":
        cmd_get(args)
    elif args.command == "set":
        cmd_set(args)
    elif args.command == "import":
        cmd_import_env(args)
    else:
        parser.print_help()
