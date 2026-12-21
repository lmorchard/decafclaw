"""Configuration loaded from config.json, environment variables, and defaults.

Resolution order (first non-empty wins):
  1. Environment variable (systematic name, then alias)
  2. Config file value (data/{agent_id}/config.json)
  3. Dataclass default
"""

import dataclasses
import json
import logging
import os
import types
from dataclasses import dataclass, field
from dataclasses import fields as dc_fields
from pathlib import Path
from typing import Any, TypeVar, Union, cast, get_args, get_origin

from dotenv import load_dotenv

from .config_types import (
    AgentConfig,
    AuditLogConfig,
    BackgroundConfig,
    CleanupConfig,
    CompactionConfig,
    EmailConfig,
    EmbeddingConfig,
    ExtensionConfig,
    FileWatchConfig,
    HttpConfig,
    ImageBudgetConfig,
    ImportanceConfig,
    LifecycleConfig,
    LinkdingConfig,
    LlmConfig,
    LoggingConfig,
    LoopBreakerConfig,
    MapWidgetConfig,
    MattermostConfig,
    MemoryConfig,
    MiseConfig,
    ModelConfig,
    NotesConfig,
    NotificationsConfig,
    PreScriptConfig,
    ProviderConfig,
    RecentJournalConfig,
    ReflectionConfig,
    RelevanceConfig,
    RemindersConfig,
    RestartConfig,
    ResumeConfig,
    SchedulesConfig,
    SecretPolicyConfig,
    ShellConfig,
    StandingModelsConfig,
    TelemetryConfig,
    TerminalConfig,
    TriggerConfig,
    VaultConfig,
    VaultGuideConfig,
    VaultRetrievalConfig,
    WebFrameWidgetConfig,
    WidgetsConfig,
    WorkflowConfig,
    WorkItemsConfig,
)
from .extensions import ensure_builtin_extension_types, get_default_enabled_extension_types

# Shared leaf for the config ↔ llm boundary (#1329): provider constants and
# model resolution live here so config never imports the llm package or
# model_catalog at module level (which used to require deferred imports).
from .model_resolution import (
    PROVIDER_OPENAI_COMPAT,
    effective_context_window,
    effective_default_model,
    resolve_model,  # noqa: F401  (re-exported for `from decafclaw.config import resolve_model`)
    validate_fallback_chains,
)
from .run_mode import DEFAULT_RUN_MODE, RunMode, parse_run_mode
from .secrets import is_secret_ref, resolve_secret
from .skills import SkillInfo
from .skills.vault._grants import normalize_folder

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

T = TypeVar("T")


def _parse_bool(value: str, default: bool = False) -> bool:
    """Parse a string to boolean. Returns default if empty/None."""
    if not value:
        return default
    return value.strip().lower() in ("true", "1", "yes")


def _parse_list(value: str) -> list[str]:
    """Parse env var to list. Try JSON first, fall back to comma-split."""
    value = value.strip()
    if not value:
        return []
    if value.startswith("["):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except json.JSONDecodeError:
            pass
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_dict(value: str) -> dict[str, Any]:
    """Parse a JSON object string into a dictionary.

    Values keep their JSON types (numbers, booleans, null, nested objects and
    arrays) so env-provided mappings don't need downstream re-parsing. Object
    keys are always strings in JSON, so the result stays string-keyed.
    """
    value = value.strip()
    if value.startswith("{") and value.endswith("}"):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return {str(k): v for k, v in parsed.items()}
        except json.JSONDecodeError:
            pass
    return {}


def _coerce_scalar(raw: object, key: str, default: T) -> T | None:
    """Coerce a raw env/file value to the field's type (inferred from ``default``).

    A malformed value warns and falls back to ``default``.
    """
    if isinstance(default, str):
        if isinstance(raw, str):
            return cast(T, raw)
        log.warning("Invalid %s value %r; using default %r", key, raw, default)
        return default
    if isinstance(default, list):
        # Env values arrive as strings (JSON array or comma-separated); JSON
        # file values are already lists. Both map through the same forms that
        # load_sub_config accepts for list fields.
        if isinstance(raw, str):
            return cast(T, _parse_list(raw))
        if isinstance(raw, list):
            return cast(T, [str(item) for item in raw])
        log.warning("Invalid %s value %r; using default", key, raw)
        return default
    if isinstance(default, (int, float)) and not isinstance(default, bool):
        # Env values arrive as strings; JSON file values are already numeric.
        if not isinstance(raw, (str, int, float)):
            log.warning("Invalid %s value %r; using default %r", key, raw, default)
            return default
        try:
            if type(default) is int:
                return cast(T, int(raw))
            return cast(T, float(raw))
        except (TypeError, ValueError):
            log.warning("Invalid %s value %r; using default %r", key, raw, default)
            return default
    return cast(T, raw)


def _resolve_top_level_scalar(
    file_data: dict,
    key: str,
    env_keys: tuple[str, ...],
    default: T,
) -> T | None:
    """Resolve a top-level scalar field: env var > config.json > default.

    Top-level fields don't go through load_sub_config (no env prefix), so
    each needs an explicit lookup. ``env_keys`` are checked in order and the
    first non-empty value wins; it is coerced to the field's type (inferred
    from ``default``). An explicit null in config.json resolves to None —
    callers of non-optional fields map it back to ``default`` (max_tool_output_bytes
    is the exception: its null means "cap disabled"). A malformed value warns
    and falls back to ``default``.
    """
    for env_name in env_keys:
        raw = os.getenv(env_name)
        if raw is not None and raw != "":
            return _coerce_scalar(raw, key, default)

    if key not in file_data:
        return default
    raw = file_data[key]
    if raw is None:
        return None
    return _coerce_scalar(raw, key, default)


def _resolve_top_level_str(file_data: dict, key: str, env_name: str, default: str = "") -> str:
    """Resolve a top-level string field: env var > config.json > default.

    Top-level fields don't go through load_sub_config (no env prefix), so each
    needs an explicit lookup — same pattern as EXTRA_SKILL_PATHS. An unset or
    empty env var falls through to the config file value (first non-empty wins);
    a null or absent file value resolves to ``default``.
    """
    raw = os.getenv(env_name)
    if raw is None or raw == "":
        val = file_data.get(key, default)
        return val if isinstance(val, str) else default
    return raw


def _coerce(value: str, field_type) -> object:
    """Coerce a string value to the target field type."""
    origin = get_origin(field_type)
    if origin is Union or (hasattr(types, "UnionType") and origin is types.UnionType):
        if not value or value.strip().lower() in ("none", "null"):
            return None
        args = [a for a in get_args(field_type) if a is not type(None)]
        if len(args) == 1:
            return _coerce(value, args[0])
    if origin is list:
        return _parse_list(value)
    if origin is tuple:
        return tuple(_parse_list(value))
    if origin is dict or field_type is dict:
        return _parse_dict(value)
    if field_type is bool:
        return _parse_bool(value)
    if field_type is int:
        return int(value)
    if field_type is float:
        return float(value)
    return value


# ---------------------------------------------------------------------------
# Generic sub-config loader
# ---------------------------------------------------------------------------


def load_sub_config(
    dc_class: type[T],
    json_data: dict[str, Any],
    env_prefix: str,
    env_aliases: dict[str, str] | None = None,
) -> T:
    """Build a sub-config dataclass from JSON data + env vars + defaults.

    For each field:
      1. Check env var {ENV_PREFIX}_{FIELD_UPPER} (skipped if prefix empty)
      2. Check env alias from field metadata or env_aliases dict
      3. Check json_data[field_name]
      4. Fall through to dataclass default
    """
    kwargs: dict[str, object] = {}
    aliases = env_aliases or {}

    # Resolve type hints (may be strings due to __future__.annotations)
    import typing

    hints = typing.get_type_hints(dc_class)

    # dataclasses.fields() wants type[DataclassInstance]; the generic T is
    # only ever a dataclass type in practice (all callers pass sub-config
    # dataclasses), so widen at the call site rather than bound T.
    for f in dc_fields(cast(type[Any], dc_class)):
        field_type = hints.get(f.name, f.type)
        env_val = None

        # 1. Systematic env var: PREFIX_FIELDNAME
        if env_prefix:
            env_name = f"{env_prefix}_{f.name.upper()}"
            env_val = os.getenv(env_name)

        # 2. Env alias from field metadata or explicit aliases dict
        if not env_val:
            alias = f.metadata.get("env_alias") or aliases.get(f.name)
            if alias:
                env_val = os.getenv(alias)

        if env_val is not None and env_val != "":
            kwargs[f.name] = _coerce(env_val, field_type)
        elif f.name in json_data:
            json_val = json_data[f.name]
            # Nested dataclass: recurse to build it from a dict, preserving
            # systematic env var lookup via a derived prefix.
            if hasattr(field_type, "__dataclass_fields__") and isinstance(json_val, dict):
                nested_env_prefix = f"{env_prefix}_{f.name.upper()}" if env_prefix else ""
                kwargs[f.name] = load_sub_config(
                    field_type,
                    json_val,
                    nested_env_prefix,
                )
            # JSON already has correct types for most things
            elif isinstance(json_val, list) and get_origin(field_type) is tuple:
                kwargs[f.name] = tuple(json_val)
            elif isinstance(json_val, str) and field_type not in (str, "str"):
                kwargs[f.name] = _coerce(json_val, field_type)
            else:
                kwargs[f.name] = json_val
        # else: use dataclass default

        # Secret fields (#1032): resolve ``${VAR_NAME}`` references to their
        # value from the secret store; literal values are accepted with a
        # deprecation warning during the transition.
        if f.metadata.get("secret"):
            secret_val = kwargs.get(f.name)
            if isinstance(secret_val, str) and secret_val != "":
                if is_secret_ref(secret_val):
                    kwargs[f.name] = resolve_secret(secret_val)
                elif not (env_val is not None and env_val != ""):
                    log.warning(
                        "Config %s.%s holds a literal secret value; prefer a ${VAR} reference (#1032)",
                        env_prefix or "config",
                        f.name,
                    )

    return dc_class(**kwargs)


# ---------------------------------------------------------------------------
# Generic extension configuration (#1458)
# ---------------------------------------------------------------------------

_EXTENSION_ENTRY_KEYS = frozenset({"enabled", "type", "options"})


def _load_extensions(file_data: dict[str, Any]) -> dict[str, ExtensionConfig]:
    """Build ``Config.extensions`` from the raw ``extensions`` object.

    Malformed entries are skipped with a warning rather than crashing startup.
    The legacy top-level ``memory`` block is migrated in memory (never written
    back) when it selects the built-in mem0 provider.
    """
    raw = file_data.get("extensions", {})
    if not isinstance(raw, dict):
        log.warning(
            "Invalid 'extensions' section in config.json: expected an object, got %s; defaulting to empty dict.",
            type(raw).__name__,
        )
        raw = {}

    extensions: dict[str, ExtensionConfig] = {}
    for name, entry in raw.items():
        key = str(name)
        if not isinstance(entry, dict):
            log.warning(
                "Invalid extension %r in config.json: expected an object, got %s; skipping.",
                key,
                type(entry).__name__,
            )
            continue
        unknown = sorted(set(entry) - _EXTENSION_ENTRY_KEYS)
        if unknown:
            log.warning(
                "Extension %r has unknown key(s) %s; ignoring them.",
                key,
                ", ".join(repr(k) for k in unknown),
            )
        options = entry.get("options", {})
        if not isinstance(options, dict):
            log.warning(
                "Extension %r options must be an object, got %s; using empty options.",
                key,
                type(options).__name__,
            )
            options = {}
        enabled = entry.get("enabled", True)
        if isinstance(enabled, str):
            enabled = _coerce(enabled, bool)
        ext_type = entry.get("type", "")
        if ext_type is None:
            ext_type = ""
        elif not isinstance(ext_type, str):
            ext_type = str(ext_type)
        extensions[key] = ExtensionConfig(enabled=bool(enabled), type=ext_type, options=dict(options))

    # Legacy migration: parse the old block through load_sub_config so
    # MEMORY_* env vars keep their precedence. Nothing is written back.
    legacy_raw = file_data.get("memory")
    if legacy_raw is not None and not isinstance(legacy_raw, dict):
        log.warning(
            "Invalid 'memory' section in config.json: expected an object, got %s; ignoring.",
            type(legacy_raw).__name__,
        )
        legacy_raw = {}
    # The block is always parsed (even when absent) so MEMORY_* env vars still
    # enable mem0 the way they did before extensions existed.
    memory = load_sub_config(MemoryConfig, legacy_raw or {}, "MEMORY")
    if "mem0" in extensions:
        # Only mem0-specific keys make the block "legacy" — a block carrying
        # just standing_models (#1817) shares the namespace but is not the
        # deprecated mem0 config, so it must not be urged away.
        mem0_keys = {f.name for f in dc_fields(MemoryConfig)} & set(legacy_raw or {})
        if mem0_keys:
            log.warning(
                "config.json 'memory' block is ignored because extensions.mem0 is configured; "
                "remove the legacy 'memory' block."
            )
    elif memory.provider == "mem0":
        extensions["mem0"] = ExtensionConfig(
            enabled=True,
            type="mem0",
            options={
                "qdrant_path": memory.qdrant_path,
                "embedder_model": memory.embedder_model,
                "llm_base_url": memory.llm_base_url,
                "llm_model": memory.llm_model,
                "api_key": memory.api_key,
                "top_k": memory.top_k,
            },
        )
        log.warning(
            "Migrating legacy 'memory' configuration to extensions.mem0; "
            "move these settings under config.json 'extensions'."
        )

    # Default-enabled extensions (#1496) need no config.json entry: seed one
    # `enabled: true` entry per registered default type. Seeding runs after
    # user entries so `config.extensions` keeps user-configured entries first.
    # Any explicit entry selecting the same type wins, including
    # `enabled: false` (yank) and an alias binding via `type:`.
    ensure_builtin_extension_types()
    for type_name in get_default_enabled_extension_types():
        if not any((cfg.type or name) == type_name for name, cfg in extensions.items()):
            extensions[type_name] = ExtensionConfig(enabled=True, type=type_name, options={})
    return extensions


# ---------------------------------------------------------------------------
# Runtime state holder (#1330)
# ---------------------------------------------------------------------------


@dataclass
class ConfigRuntime:
    """Process-lifetime runtime state, kept off the config data fields (#1330).

    ``Config`` is resolved data (defaults → config.json → env); this holder
    carries the state that side-effecting operations apply at runtime, so a
    config reload mutates this holder rather than the Config's data fields:

    - ``applied_env`` — the config.json "env" section as last applied to
      ``os.environ``, which :meth:`apply_env_update` diffs against a fresh
      section to decide which live variables the config owns (#149).
    - ``catalog_materialized`` — model names this process materialized into
      ``model_configs`` from the model catalog sidecar (#1211), letting
      enable/disable and picker computation distinguish hand-authored entries
      from discovered ones without touching config.json.
    """

    applied_env: dict[str, str] = field(default_factory=dict)
    catalog_materialized: set[str] = field(default_factory=set)

    def apply_env(self, env_section: dict[str, str]) -> None:
        """Apply the config's env section to ``os.environ``.

        Only sets vars not already in the environment (real env > .env >
        config.json). Records the section as applied so a later
        :meth:`apply_env_update` knows which live variables it owns. Call at
        startup and after a config reload.
        """
        for key, value in env_section.items():
            if key not in os.environ:
                os.environ[key] = value
        self.applied_env = dict(env_section)

    def apply_env_update(self, env_section: dict[str, str]) -> None:
        """Apply an env-section hot-reload, honoring apply_env's priority rule.

        Diffs the freshly loaded section against :attr:`applied_env` (the
        previous section). A reload may only touch variables the previous
        section owned — detected by the live environment still holding the
        previous config value. Changed keys are updated, dropped keys are
        unset, and brand-new keys are set only when absent, exactly like
        :meth:`apply_env` at startup.
        """
        previous = self.applied_env
        for key in set(previous) | set(env_section):
            old = previous.get(key)
            new = env_section.get(key)
            if old == new:
                continue
            current = os.environ.get(key)
            # A key the previous section did not set but that already exists
            # belongs to the real env/.env — apply_env would have skipped it.
            if old is None and current is not None:
                continue
            # The previous section set it, but the live value differs — the
            # real env/.env overrode us. Leave it alone.
            if old is not None and current != old:
                continue
            if new is None:
                del os.environ[key]
            else:
                os.environ[key] = new
        self.applied_env = dict(env_section)


# ---------------------------------------------------------------------------
# Top-level Config
# ---------------------------------------------------------------------------


@dataclass
class Config:
    llm: LlmConfig = field(default_factory=LlmConfig)
    mattermost: MattermostConfig = field(default_factory=MattermostConfig)
    linkding: LinkdingConfig = field(default_factory=LinkdingConfig)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    cleanup: CleanupConfig = field(default_factory=CleanupConfig)
    image_budget: ImageBudgetConfig = field(default_factory=ImageBudgetConfig)
    notes: NotesConfig = field(default_factory=NotesConfig)
    reminders: RemindersConfig = field(default_factory=RemindersConfig)
    recent_journal: RecentJournalConfig = field(default_factory=RecentJournalConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    schedules: SchedulesConfig = field(default_factory=SchedulesConfig)
    restart: RestartConfig = field(default_factory=RestartConfig)
    http: HttpConfig = field(default_factory=HttpConfig)
    terminal: TerminalConfig = field(default_factory=TerminalConfig)
    shell: ShellConfig = field(default_factory=ShellConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    skills: dict[str, dict[str, Any]] = field(default_factory=dict)
    reflection: ReflectionConfig = field(default_factory=ReflectionConfig)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    model_configs: dict[str, ModelConfig] = field(default_factory=dict)
    default_model: str = ""
    auxiliary_model: str = ""
    # Unattended-work trust dial (#2167, #2653): "auto" (default) preserves
    # the pre-#2167 behavior — schedules dispatch themselves and pipelines may
    # land gated work; "supervised" grants autonomous planning/coding/testing
    # but requires an operator barrier before landing; "manual" runs nothing
    # unattended. Resolution: env (DECAFCLAW_RUN_MODE, RUN_MODE) >
    # config.json > default; an invalid value warns and resolves to the
    # default. See run_mode.py. Nothing gates on the value in this slice.
    run_mode: str = RunMode.AUTO.value
    extra_skill_paths: list[str] = field(default_factory=list)
    # External agent-profile directories (`agents/<name>.md`), lowest
    # discovery precedence. Resolved like extra_skill_paths.
    extra_agent_paths: list[str] = field(default_factory=list)
    max_tool_output_bytes: int | None = 51200
    # Tool-output preview line limit (#922) — paired with max_tool_output_bytes
    # in the shared truncation (output_truncation.py).
    max_tool_output_lines: int = 2000
    # Cap on spilled tool-output artifact size (#922) — a runaway command must
    # not fill the disk. The preview keeps collecting; only the file stops growing.
    max_tool_output_disk_bytes: int = 10 * 1024 * 1024
    # Largest file `file_share` reads into a media attachment (#2044). An
    # over-size share returns an explicit error rather than an unbounded read.
    max_file_share_bytes: int = 25 * 1024 * 1024
    # Skill names to treat as always-loaded regardless of frontmatter.
    # Lets a user opt a trusted-tier skill (bundled / admin / extra)
    # into the system prompt without editing its SKILL.md. Workspace
    # skills are ignored — they cannot self-elevate via either path.
    skills_always_loaded: list[str] = field(default_factory=list)
    # Promotion allowlist (#2099): workspace skill names (matched against
    # frontmatter `name`, not directory paths) the user trusts to run on
    # scheduled (unattended) turns. A listed workspace skill may be
    # pre-activated from a schedule's `required-skills` and have its body
    # injected into `<loaded_skills>`, while the file stays in
    # `workspace/skills/` so the frictionless edit loop is preserved.
    # Deliberately narrow: placement-based trust is unchanged everywhere
    # else — interactive activation still confirms, `tools.py` is still
    # not imported before activation, and `always-loaded`/`auto-approve`
    # stay stripped for workspace placement. Revoke by removing a name.
    trusted_workspace_skills: list[str] = field(default_factory=list)
    vault_retrieval: VaultRetrievalConfig = field(default_factory=VaultRetrievalConfig)
    relevance: RelevanceConfig = field(default_factory=RelevanceConfig)
    importance: ImportanceConfig = field(default_factory=ImportanceConfig)
    vault: VaultConfig = field(default_factory=VaultConfig)
    vault_guide: VaultGuideConfig = field(default_factory=VaultGuideConfig)
    # Ambient standing models (#1817): vault-relative page paths or glob
    # patterns whose L1 abstracts are injected as HEAD context on every
    # interactive turn. Resolved from the ``memory`` block in config.json
    # (``memory.standing_models``); flattened onto Config here so callers
    # read ``config.standing_models`` / ``config.standing_models_max_tokens``.
    standing_models: list[str] = field(default_factory=list)
    standing_models_max_tokens: int = 400
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)
    audit_log: AuditLogConfig = field(default_factory=AuditLogConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    email: EmailConfig = field(default_factory=EmailConfig)
    background: BackgroundConfig = field(default_factory=BackgroundConfig)
    file_watch: FileWatchConfig = field(default_factory=FileWatchConfig)
    triggers: TriggerConfig = field(default_factory=TriggerConfig)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)
    resume: ResumeConfig = field(default_factory=ResumeConfig)
    loop_breaker: LoopBreakerConfig = field(default_factory=LoopBreakerConfig)
    lifecycle: LifecycleConfig = field(default_factory=LifecycleConfig)
    mise: MiseConfig = field(default_factory=MiseConfig)
    work_items: WorkItemsConfig = field(default_factory=WorkItemsConfig)
    extensions: dict[str, ExtensionConfig] = field(default_factory=dict)
    pre_script: PreScriptConfig = field(default_factory=PreScriptConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    widgets: WidgetsConfig = field(default_factory=WidgetsConfig)
    secret_policy: SecretPolicyConfig = field(default_factory=SecretPolicyConfig)

    # Custom environment variables from config.json "env" section
    env: dict[str, str] = field(default_factory=dict)

    # Runtime-only (not in config file). Marked with metadata so the
    # config hot-reload watcher (#149) skips them when diffing a fresh
    # load against the live config — a fresh load always differs here,
    # and applying would clobber in-memory state like the assembled
    # system prompt or discovered skills.
    system_prompt: str = field(default="", metadata={"runtime_only": True})
    discovered_skills: list[SkillInfo] = field(default_factory=list, metadata={"runtime_only": True})
    always_loaded_skill_tools: set[str] = field(default_factory=set, metadata={"runtime_only": True})
    # Tool name → owning skill name. Built at skill discovery for the
    # subset of skills with has_native_tools. Used by the unknown-tool
    # error path and by tool_search to route hidden-tool-name guesses
    # back to the skill that owns the tool.
    skill_tool_owners: dict[str, str] = field(default_factory=dict, metadata={"runtime_only": True})
    # Process-lifetime runtime state holder (#1330): the env section as last
    # applied to os.environ and the catalog-materialized tracking set live on
    # this holder, not on config data fields. Runtime-only like the fields
    # above — a fresh load always differs, and applying it would clobber the
    # live holder.
    runtime: ConfigRuntime = field(default_factory=ConfigRuntime, metadata={"runtime_only": True})

    @property
    def agent_path(self) -> Path:
        """Admin-level agent directory (read-only to agent)."""
        return Path(self.agent.data_home) / self.agent.id

    @property
    def workspace_path(self) -> Path:
        """Agent read/write sandbox."""
        return self.agent_path / "workspace"

    @property
    def http_callback_base(self) -> str:
        """Base URL for HTTP callbacks. Auto-detected from host/port if not set."""
        if self.http.base_url:
            return self.http.base_url.rstrip("/")
        return f"http://{self.http.host}:{self.http.port}"

    @property
    def vault_root(self) -> Path:
        """Vault root directory (configurable, default workspace/vault/)."""
        p = Path(self.vault.vault_path)
        return p if p.is_absolute() else self.agent_path / p

    @property
    def vault_agent_dir(self) -> Path:
        """Agent's home folder within the vault."""
        p = Path(self.vault.agent_folder)
        return p if p.is_absolute() else self.vault_root / p

    @property
    def vault_agent_pages_dir(self) -> Path:
        """Agent's curated wiki pages directory."""
        return self.vault_agent_dir / "pages"

    @property
    def vault_agent_journal_dir(self) -> Path:
        """Agent's daily journal directory."""
        return self.vault_agent_dir / "journal"

    def tool_context_budget_for(self, model_name: str = "") -> int:
        """Token budget for active tool definitions on the selected model (#1718, #2381).

        ``agent.tool_context_budget_pct`` is a fraction of the model's
        effective context window, not the global ``compaction.max_tokens``
        proxy. An empty ``model_name`` resolves through
        ``config.default_model``. When no window is declared,
        :func:`effective_context_window` falls back to
        ``compaction.max_tokens`` and the result matches the old proxy.

        The result is capped by ``agent.tool_context_budget_max_tokens``
        when positive (#2381): percentage budgets on 1M-window models would
        otherwise afford nearly every tool eagerly, defeating incremental
        disclosure. Tools past the ceiling stay deferred for ``tool_search``.
        """
        budget = int(effective_context_window(self, model_name) * self.agent.tool_context_budget_pct)
        ceiling = self.agent.tool_context_budget_max_tokens
        if ceiling and ceiling > 0:
            budget = min(budget, ceiling)
        return budget

    @property
    def compaction_context_budget(self) -> int:
        return self.compaction.llm_max_tokens or self.compaction.max_tokens


# ---------------------------------------------------------------------------
# Effort level resolution
# ---------------------------------------------------------------------------

# ``resolve_model`` now lives in the shared leaf (decafclaw.model_resolution)
# and is re-exported above; it no longer needs a deferred model_catalog import.


def resolve_streaming(config: "Config", active_model: str = "") -> bool:
    """Resolve whether streaming is enabled for the given model.

    Checks the active model config first, then the effective default
    model (catalog pointer → default_model, #1211), then config.llm.
    """
    name = active_model or effective_default_model(config)
    if name and name in config.model_configs:
        return config.model_configs[name].streaming
    return config.llm.streaming


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def _load_providers(raw: dict) -> dict[str, ProviderConfig]:
    """Parse providers section from config.json into ProviderConfig instances."""
    if not isinstance(raw, dict):
        log.warning("Invalid 'providers' section: expected object, got %s", type(raw).__name__)
        return {}
    result: dict[str, ProviderConfig] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            log.warning("Invalid provider '%s': expected object, got %s", name, type(entry).__name__)
            continue
        result[name] = ProviderConfig(
            type=entry.get("type", ""),
            api_key=entry.get("api_key", ""),
            url=entry.get("url", ""),
            project=entry.get("project", ""),
            region=entry.get("region", ""),
            service_account_file=entry.get("service_account_file", ""),
        )
    return result


def _load_model_configs(raw: dict) -> dict[str, ModelConfig]:
    """Parse model_configs section from config.json into ModelConfig instances."""
    if not isinstance(raw, dict):
        log.warning("Invalid 'model_configs' section: expected object, got %s", type(raw).__name__)
        return {}
    result: dict[str, ModelConfig] = {}
    for name, entry in raw.items():
        if not isinstance(entry, dict):
            log.warning("Invalid model config '%s': expected object, got %s", name, type(entry).__name__)
            continue
        known = {f.name for f in dc_fields(ModelConfig)}
        result[name] = ModelConfig(**{key: value for key, value in entry.items() if key in known})
    return result


def _resolve_run_mode(file_data: dict) -> str:
    """Resolve the unattended-work trust dial (#2167, #2653): env > config.json > default.

    Normalized through parse_run_mode so an invalid value warns and resolves
    to the default instead of crashing config loading; an explicit null in
    config.json behaves like an absent key (the helper's None contract).
    Extracted from load_config to keep its complexity at the code-health
    baseline.
    """
    raw = _resolve_top_level_scalar(file_data, "run_mode", ("DECAFCLAW_RUN_MODE", "RUN_MODE"), RunMode.AUTO.value)
    if raw is None:
        raw = DEFAULT_RUN_MODE
    parsed = parse_run_mode(raw, context="run_mode")
    return parsed.value if parsed is not None else DEFAULT_RUN_MODE


def load_config() -> Config:
    """Load config from defaults → config.json → env vars."""
    # The ephemeral test server (#957) sets DECACLAW_LOAD_DOTENV=0 so a child
    # process started from a checkout never imports the checkout's .env,
    # which can hold real credentials and a real DATA_HOME.
    if os.getenv("DECACLAW_LOAD_DOTENV", "1").strip().lower() not in ("0", "false", "no", "off"):
        load_dotenv()

    # Bootstrap: resolve data_home and agent_id from env only
    data_home = os.getenv("DATA_HOME", AgentConfig.data_home)
    agent_id = os.getenv("AGENT_ID", AgentConfig.id)

    # Load config file if it exists
    config_path = Path(data_home) / agent_id / "config.json"
    file_data: dict = {}
    if config_path.exists():
        try:
            file_data = json.loads(config_path.read_text())
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Failed to load %s: %s", config_path, exc)

    # Build each sub-config
    llm = load_sub_config(LlmConfig, file_data.get("llm", {}), "LLM")

    mattermost = load_sub_config(
        MattermostConfig,
        file_data.get("mattermost", {}),
        "MATTERMOST",
        env_aliases={"stream_throttle_ms": "LLM_STREAM_THROTTLE_MS"},
    )

    # Linkding bookmark service (#2154): systematic LINKDING_ env vars
    # (LINKDING_URL, LINKDING_TOKEN, LINKDING_TIMEOUT_SEC) over the
    # config.json "linkding" block.
    linkding = load_sub_config(LinkdingConfig, file_data.get("linkding", {}), "LINKDING")

    compaction = load_sub_config(
        CompactionConfig,
        file_data.get("compaction", {}),
        "COMPACTION",
        env_aliases={
            "url": "COMPACTION_LLM_URL",
            "model": "COMPACTION_LLM_MODEL",
            "api_key": "COMPACTION_LLM_API_KEY",
            "llm_max_tokens": "COMPACTION_LLM_MAX_TOKENS",
        },
    )

    cleanup = load_sub_config(CleanupConfig, file_data.get("cleanup", {}), "CLEANUP")

    image_budget = load_sub_config(ImageBudgetConfig, file_data.get("image_budget", {}), "IMAGE_BUDGET")

    notes = load_sub_config(NotesConfig, file_data.get("notes", {}), "NOTES")

    reminders = load_sub_config(RemindersConfig, file_data.get("reminders", {}), "REMINDERS")

    recent_journal = load_sub_config(RecentJournalConfig, file_data.get("recent_journal", {}), "RECENT_JOURNAL")

    embedding = load_sub_config(
        EmbeddingConfig,
        file_data.get("embedding", {}),
        "EMBEDDING",
        env_aliases={"search_strategy": "MEMORY_SEARCH_STRATEGY"},
    )

    schedules = load_sub_config(
        SchedulesConfig,
        file_data.get("schedules", {}),
        "SCHEDULES",
        env_aliases={"enabled": "SCHEDULES_ENABLED"},
    )

    restart = load_sub_config(RestartConfig, file_data.get("restart", {}), "RESTART")

    http = load_sub_config(HttpConfig, file_data.get("http", {}), "HTTP")

    terminal = load_sub_config(TerminalConfig, file_data.get("terminal", {}), "TERMINAL")

    shell = load_sub_config(
        ShellConfig,
        file_data.get("shell", {}),
        "SHELL",
        env_aliases={
            "max_runtime_sec": "SHELL_MAX_RUNTIME_SEC",
            "resource_limits_enabled": "SHELL_RESOURCE_LIMITS_ENABLED",
            "memory_max": "SHELL_MEMORY_MAX",
            "memory_high": "SHELL_MEMORY_HIGH",
            "memory_swap_max": "SHELL_MEMORY_SWAP_MAX",
            "cpu_weight": "SHELL_CPU_WEIGHT",
            "tasks_max": "SHELL_TASKS_MAX",
        },
    )

    agent = load_sub_config(
        AgentConfig,
        file_data.get("agent", {}),
        "",
        env_aliases={
            "data_home": "DATA_HOME",
            "id": "AGENT_ID",
            "user_id": "AGENT_USER_ID",
            "max_tool_iterations": "MAX_TOOL_ITERATIONS",
            "max_concurrent_tools": "MAX_CONCURRENT_TOOLS",
            "max_message_length": "MAX_MESSAGE_LENGTH",
            "tool_context_budget_pct": "TOOL_CONTEXT_BUDGET_PCT",
            "tool_context_budget_max_tokens": "TOOL_CONTEXT_BUDGET_MAX_TOKENS",
            "critical_tools": "CRITICAL_TOOLS",
            "child_max_tool_iterations": "CHILD_MAX_TOOL_ITERATIONS",
            "child_timeout_sec": "CHILD_TIMEOUT_SEC",
            "delegate_prefix_stagger_sec": "DELEGATE_PREFIX_STAGGER_SEC",
            "tool_timeout_sec": "TOOL_TIMEOUT_SEC",
            "tool_error_budget": "TOOL_ERROR_BUDGET",
            "tool_breaker_cooldown_sec": "TOOL_BREAKER_COOLDOWN_SEC",
            "confirmation_timeout_sec": "CONFIRMATION_TIMEOUT_SEC",
            "ask_timeout_sec": "ASK_TIMEOUT_SEC",
            "turn_on_new_message": "AGENT_TURN_ON_NEW_MESSAGE",
        },
    )

    # Force bootstrap values — these determine the config file location,
    # so the JSON file must not override them
    agent.data_home = data_home
    agent.id = agent_id

    # Skills — raw dict, resolved per-skill at activation time
    raw_skills = file_data.get("skills", {})
    if not isinstance(raw_skills, dict):
        log.warning(
            "Invalid 'skills' section in config.json: expected an object, got %s; defaulting to empty dict.",
            type(raw_skills).__name__,
        )
        skills: dict[str, dict[str, Any]] = {}
    else:
        skills = raw_skills

    reflection = load_sub_config(ReflectionConfig, file_data.get("reflection", {}), "REFLECTION")

    vault_retrieval = load_sub_config(
        VaultRetrievalConfig,
        file_data.get("vault_retrieval", {}),
        "MEMORY_CONTEXT",
        env_aliases={
            "enabled": "VAULT_RETRIEVAL_ENABLED",
            "similarity_threshold": "VAULT_RETRIEVAL_SIMILARITY_THRESHOLD",
            "max_results": "VAULT_RETRIEVAL_MAX_RESULTS",
            "max_tokens": "VAULT_RETRIEVAL_MAX_TOKENS",
            "show_in_ui": "VAULT_RETRIEVAL_SHOW_IN_UI",
            "mode": "VAULT_RETRIEVAL_MODE",
            "headline_summary_max_chars": "VAULT_RETRIEVAL_HEADLINE_SUMMARY_MAX_CHARS",
            "tapered_top_n_detailed": "VAULT_RETRIEVAL_TAPERED_TOP_N_DETAILED",
            "tapered_summary_max_chars": "VAULT_RETRIEVAL_TAPERED_SUMMARY_MAX_CHARS",
            "hybrid_enabled": "VAULT_RETRIEVAL_HYBRID_ENABLED",
            "rrf_k": "VAULT_RETRIEVAL_RRF_K",
            "fts_weight": "VAULT_RETRIEVAL_FTS_WEIGHT",
            "vector_weight": "VAULT_RETRIEVAL_VECTOR_WEIGHT",
            "hybrid_candidates": "VAULT_RETRIEVAL_HYBRID_CANDIDATES",
        },
    )

    relevance = load_sub_config(RelevanceConfig, file_data.get("relevance", {}), "RELEVANCE")

    importance = load_sub_config(ImportanceConfig, file_data.get("importance", {}), "IMPORTANCE")

    vault = load_sub_config(VaultConfig, file_data.get("vault", {}), "VAULT")

    vault_guide = load_sub_config(VaultGuideConfig, file_data.get("vault_guide", {}), "VAULT_GUIDE")

    # Ambient standing models (#1817) live under the ``memory`` block in
    # config.json (``memory.standing_models``). The same block feeds the
    # deprecated mem0 migration in _load_extensions; StandingModelsConfig
    # declares only its own fields, so the two parsers ignore each other's
    # keys. A non-object memory block is normalized here without warning —
    # _load_extensions already logs that case.
    memory_block = file_data.get("memory")
    if not isinstance(memory_block, dict):
        memory_block = {}
    standing_models_cfg = load_sub_config(StandingModelsConfig, memory_block, "MEMORY")
    standing_models = standing_models_cfg.standing_models
    standing_models_max_tokens = standing_models_cfg.standing_models_max_tokens
    # load_sub_config passes a JSON scalar/null through untouched (see the
    # vault.user_writable_paths guard below); a standing_models value that
    # is not a list would iterate as characters at compose time.
    if not isinstance(standing_models, list):
        log.warning(
            "memory.standing_models must be a list of vault page paths or glob patterns; got %s. Treating as empty.",
            type(standing_models).__name__,
        )
        standing_models = []

    notifications = load_sub_config(NotificationsConfig, file_data.get("notifications", {}), "NOTIFICATIONS")

    audit_log = load_sub_config(AuditLogConfig, file_data.get("audit_log", {}), "AUDIT_LOG")

    # Local named after the Config field on purpose: load_config builds the
    # Config via locals() introspection, so the resolver name must match.
    # Nothing inside this function references the logging module.
    logging = load_sub_config(LoggingConfig, file_data.get("logging", {}), "LOGGING")

    email = load_sub_config(EmailConfig, file_data.get("email", {}), "EMAIL")

    background = load_sub_config(BackgroundConfig, file_data.get("background", {}), "BACKGROUND")

    file_watch = load_sub_config(FileWatchConfig, file_data.get("file_watch", {}), "FILE_WATCH")

    triggers = load_sub_config(TriggerConfig, file_data.get("triggers", {}), "TRIGGERS")

    workflow = load_sub_config(WorkflowConfig, file_data.get("workflow", {}), "WORKFLOW")

    resume = load_sub_config(ResumeConfig, file_data.get("resume", {}), "RESUME")

    loop_breaker = load_sub_config(LoopBreakerConfig, file_data.get("loop_breaker", {}), "LOOP_BREAKER")

    lifecycle = load_sub_config(LifecycleConfig, file_data.get("lifecycle", {}), "LIFECYCLE")

    mise = load_sub_config(MiseConfig, file_data.get("mise", {}), "MISE")

    work_items = load_sub_config(WorkItemsConfig, file_data.get("work_items", {}), "WORK_ITEMS")

    extensions = _load_extensions(file_data)

    pre_script = load_sub_config(PreScriptConfig, file_data.get("pre_script", {}), "PRE_SCRIPT")

    telemetry = load_sub_config(TelemetryConfig, file_data.get("telemetry", {}), "TELEMETRY")

    secret_policy = load_sub_config(SecretPolicyConfig, file_data.get("secret_policy", {}), "SECRET_POLICY")

    # Build the doubly-nested widgets.map leaf explicitly so its systematic
    # env vars (WIDGETS_MAP_*) resolve. load_sub_config only recurses into a
    # nested dataclass field when that key is present in JSON, so a bare
    # load_sub_config(WidgetsConfig, ...) would never read WIDGETS_MAP_TILE_URL.
    widgets_data = file_data.get("widgets", {})
    if not isinstance(widgets_data, dict):
        widgets_data = {}
    map_data = widgets_data.get("map", {})
    if not isinstance(map_data, dict):
        map_data = {}
    map_widget = load_sub_config(MapWidgetConfig, map_data, "WIDGETS_MAP")
    web_frame_data = widgets_data.get("web_frame", {})
    if not isinstance(web_frame_data, dict):
        web_frame_data = {}
    web_frame_widget = load_sub_config(WebFrameWidgetConfig, web_frame_data, "WIDGETS_WEB_FRAME")
    widgets = WidgetsConfig(map=map_widget, web_frame=web_frame_widget)

    # Providers — named provider connection configs
    providers = _load_providers(file_data.get("providers", {}))
    model_configs = _load_model_configs(file_data.get("model_configs", {}))
    # Top-level scalars (#1327): one generic env-alias path each —
    # env var > config.json > dataclass default. An explicit null in
    # config.json resolves to None; non-optional fields map it back to the
    # default (max_tool_output_bytes is the exception: its null means "cap
    # disabled", which stays None downstream).
    default_model = _resolve_top_level_scalar(
        file_data, "default_model", ("DECAFCLAW_DEFAULT_MODEL", "DEFAULT_MODEL"), ""
    )
    if default_model is None:
        default_model = ""

    auxiliary_model = _resolve_top_level_scalar(
        file_data, "auxiliary_model", ("DECAFCLAW_AUXILIARY_MODEL", "AUXILIARY_MODEL"), ""
    )
    if auxiliary_model is None:
        auxiliary_model = ""

    extra_skill_paths = _resolve_top_level_scalar(file_data, "extra_skill_paths", ("EXTRA_SKILL_PATHS",), [])
    if extra_skill_paths is None:
        extra_skill_paths = []

    extra_agent_paths = _resolve_top_level_scalar(file_data, "extra_agent_paths", ("EXTRA_AGENT_PATHS",), [])
    if extra_agent_paths is None:
        extra_agent_paths = []

    skills_always_loaded = _resolve_top_level_scalar(file_data, "skills_always_loaded", ("SKILLS_ALWAYS_LOADED",), [])
    if skills_always_loaded is None:
        skills_always_loaded = []

    trusted_workspace_skills = _resolve_top_level_scalar(
        file_data, "trusted_workspace_skills", ("TRUSTED_WORKSPACE_SKILLS",), []
    )
    if trusted_workspace_skills is None:
        trusted_workspace_skills = []

    # Tool-output bounds (#922). max_tool_output_bytes existed but was never
    # wired into load_config — it could not be overridden; wire all three now.
    max_tool_output_bytes = _resolve_top_level_scalar(
        file_data, "max_tool_output_bytes", ("MAX_TOOL_OUTPUT_BYTES",), 51200
    )
    max_tool_output_lines = _resolve_top_level_scalar(
        file_data, "max_tool_output_lines", ("MAX_TOOL_OUTPUT_LINES",), 2000
    )
    # The line and disk bounds are hard safety limits — they are never "turned
    # off" — so an explicit null in config.json falls back to the default
    # instead of resolving to None. (max_tool_output_bytes is the exception:
    # its null means "cap disabled", which is why it stays int | None.)
    if max_tool_output_lines is None:
        max_tool_output_lines = 2000
    max_tool_output_disk_bytes = _resolve_top_level_scalar(
        file_data, "max_tool_output_disk_bytes", ("MAX_TOOL_OUTPUT_DISK_BYTES",), 10 * 1024 * 1024
    )
    if max_tool_output_disk_bytes is None:
        max_tool_output_disk_bytes = 10 * 1024 * 1024

    # `file_share` byte ceiling (#2044): a hard safety limit, so an explicit
    # null in config.json falls back to the default instead of disabling it.
    max_file_share_bytes = _resolve_top_level_scalar(
        file_data, "max_file_share_bytes", ("MAX_FILE_SHARE_BYTES",), 25 * 1024 * 1024
    )
    if max_file_share_bytes is None:
        max_file_share_bytes = 25 * 1024 * 1024

    # Unattended-work trust dial (#2167, #2653); resolution lives in
    # _resolve_run_mode to keep this function at its complexity baseline.
    run_mode = _resolve_run_mode(file_data)

    # Migration: if no providers/model_configs but old-style llm config exists,
    # auto-generate a "default" openai-compat provider + model config
    if not providers and llm.url:
        providers["default"] = ProviderConfig(
            type=PROVIDER_OPENAI_COMPAT,
            url=llm.url,
            api_key=llm.api_key,
        )
        model_configs["default"] = ModelConfig(
            provider="default",
            model=llm.model,
            context_window_size=llm.context_window_size,
            timeout=llm.timeout,
            streaming=llm.streaming,
        )
        if not default_model:
            default_model = "default"

    if not default_model and llm.model in model_configs:
        default_model = llm.model
    elif not default_model and model_configs:
        default_model = next(iter(model_configs))

    # Custom env vars from config file. The local is named after the Config
    # field: construction below resolves fields by name.
    env: dict[str, str] = {str(k): str(v) for k, v in file_data.get("env", {}).items()}

    # Runtime-only field
    system_prompt = os.getenv("SYSTEM_PROMPT", "")

    # Build Config from field introspection (#1326): every declared field
    # takes the value resolved above under its own name, falling back to
    # its dataclass default when no local exists (the runtime-only fields
    # other than system_prompt). Declaring a new field on Config needs no
    # change here.
    local_values = locals()
    resolved = {f.name: local_values[f.name] for f in dc_fields(Config) if f.name in local_values}
    config = Config(**resolved)

    # Apply custom env vars (only sets those not already in environment) and
    # record the applied section on the runtime holder for hot-reload diffs.
    config.runtime.apply_env(config.env)

    # Validate vault.user_writable_paths once at load time so misconfigured
    # entries surface in the logs without spamming per-call (the gate runs
    # this check on every vault write/delete/rename). load_sub_config does
    # not coerce types from JSON, so a malformed value (e.g. null, or a
    # string) would otherwise blow up here at startup or iterate characters.
    paths = config.vault.user_writable_paths
    if not isinstance(paths, list):
        log.warning(
            "vault.user_writable_paths must be a list; got %s. Treating as empty.",
            type(paths).__name__,
        )
        config.vault.user_writable_paths = []
    else:
        for entry in paths:
            normalize_folder(entry, warn_on_invalid=True)

    # Guard: a JSON scalar/null where a list is expected passes through
    # load_sub_config untouched (see vault.user_writable_paths precedent).
    if not isinstance(config.terminal.allowed_cwd_roots, list):
        config.terminal = dataclasses.replace(config.terminal, allowed_cwd_roots=[])
    if not isinstance(config.shell.read_only_allowed_roots, list):
        config.shell = dataclasses.replace(config.shell, read_only_allowed_roots=[])

    _validate_notification_delivery(config)

    # Fallback-chain hygiene (#2737): warn once per load/reload about
    # unknown fallback names and cycles instead of failing a turn later.
    validate_fallback_chains(config)

    return config


def _validate_notification_delivery(config) -> None:
    """Reject deferred-delivery settings that cannot work (#1664).

    A confirmation escalation at or after ``agent.confirmation_timeout_sec``
    would push a phone alert for a command the agent already denied. The
    check only applies when ntfy confirmation pushes can actually happen.
    Invalid delivery modes and negative delays are startup errors too,
    instead of becoming a silent immediate/immediate-coerced delivery.
    """
    channels = config.notifications.channels
    for name, channel in (
        ("mattermost_dm", channels.mattermost_dm),
        ("email", channels.email),
        ("ntfy", channels.ntfy),
    ):
        if channel.delivery not in ("immediate", "deferred"):
            raise ValueError(
                f"notifications.channels.{name}.delivery must be 'immediate' or 'deferred'; got {channel.delivery!r}"
            )
        if not isinstance(channel.escalate_after_sec, (int, float)) or channel.escalate_after_sec < 0:
            raise ValueError(
                f"notifications.channels.{name}.escalate_after_sec must be a number >= 0; "
                f"got {channel.escalate_after_sec!r}"
            )

    ntfy = channels.ntfy
    if not isinstance(ntfy.confirmation_escalate_after_sec, (int, float)) or ntfy.confirmation_escalate_after_sec < 0:
        raise ValueError(
            "notifications.channels.ntfy.confirmation_escalate_after_sec must be a number >= 0; "
            f"got {ntfy.confirmation_escalate_after_sec!r}"
        )
    timeout = config.agent.confirmation_timeout_sec
    if (
        ntfy.enabled
        and ntfy.notify_on_confirmation
        and ntfy.confirmation_escalate_after_sec > 0
        and timeout is not None
        and timeout > 0
        and ntfy.confirmation_escalate_after_sec >= timeout
    ):
        raise ValueError(
            "notifications.channels.ntfy.confirmation_escalate_after_sec "
            f"({ntfy.confirmation_escalate_after_sec}) must be less than "
            f"agent.confirmation_timeout_sec ({timeout}): the timeout denies the "
            "request, so a push at that point would alert on a refused command"
        )
