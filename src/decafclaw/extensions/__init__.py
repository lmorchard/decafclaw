"""Runtime middleware extensions protocol and manager."""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Protocol, runtime_checkable

from decafclaw.context_types import INTERACTIVE_ONLY_MODES, ComposerMode, facility_enabled
from decafclaw.events import EventBus

if TYPE_CHECKING:
    from decafclaw.context_types import SourceEntry

log = logging.getLogger(__name__)


class ContextSlot(enum.Enum):
    """Where a ``PRE_COMPOSE`` contribution mounts in the assembled context.

    - HEAD — static instructions mounted after the system prompt and before
      history. Contributions are not archived: replaying them every turn keeps
      the provider prompt-cache prefix stable (#1117).
    - DELTA — chronological append-only items appended to this turn's history
      slice after archived history and before tail envelopes. Contributions are
      archived so later turns replay them in place.
    - TAIL — per-turn envelopes mounted directly before the current user
      message. Contributions are archived like the legacy ``<recalled_facts>``
      envelope.
    - EPILOGUE — generation-boundary hints mounted directly after the current
      user message and before dispatch. Contributions are archived at that
      position so later turns replay them there (#1507).
    - WORKING_MEMORY — per-turn discovery (retrieval, notes, journal, facts)
      bundled into one ``<working_memory>`` envelope after the EPILOGUE
      hints. Contributions are ephemeral: they reach the provider for this
      turn only and are never archived or replayed, so they cannot pollute
      the conversation prefix or compaction input (#1574).
    """

    HEAD = "head"
    DELTA = "delta"
    TAIL = "tail"
    EPILOGUE = "epilogue"
    WORKING_MEMORY = "working_memory"


@dataclass
class ContextContribution:
    """Structured result from a ``TurnLifecycle.PRE_COMPOSE`` hook.

    ``messages`` are normal chat messages. ``source_entry`` is optional
    telemetry for the Context Inspector; when present the composer appends it
    to the turn's ``sources`` list. ``provenance`` maps a source key to the
    JSON-ready items that source injected, for the turn's provenance capsule
    row (#1563). Keys must be strings and values lists of dicts; malformed
    entries are logged and dropped.

    ``WORKING_MEMORY`` contributions are bundled, in hook completion order,
    into one ``<working_memory>`` message with each source wrapped in a tag
    named after its message role. The bundle is mounted after the user
    message and is never archived (#1574).
    """

    slot: ContextSlot
    messages: list[dict] = field(default_factory=list)
    source_entry: "SourceEntry | None" = None
    provenance: dict[str, list[dict]] | None = None


def provenance_excerpt(text: object, limit: int = 400) -> str:
    """Collapse whitespace and bound one provenance snippet for the UI.

    Extensions send capsule items alongside the full prompt injection; the
    popover only needs enough to identify what was ingested (#1563).
    """
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class ExtensionTypeMeta:
    """Registry metadata for one extension type.

    ``default_enabled`` marks core types that config should seed when
    ``config.json`` defines no entry for them.
    """

    name: str
    factory: Callable[[dict[str, Any], Any], "Extension"]
    default_enabled: bool = False


# Extension type registry (#1458): type name -> metadata.
# Built-in extension modules register themselves at import time; third-party
# types may register too. Factories receive extension-owned options verbatim.
_EXTENSION_TYPES: dict[str, ExtensionTypeMeta] = {}


def register_extension_type(
    name: str,
    factory: Callable[[dict[str, Any], Any], "Extension"],
    *,
    default_enabled: bool = False,
) -> None:
    """Register a factory for an extension type name.

    Re-registering a name replaces it with a warning (built-in modules import
    once, but tests and embedders can legitimately swap a type). The
    ``default_enabled`` flag is replaced with the rest of the entry.
    """
    if name in _EXTENSION_TYPES:
        log.warning("Replacing already-registered extension type %r", name)
    _EXTENSION_TYPES[name] = ExtensionTypeMeta(name=name, factory=factory, default_enabled=default_enabled)


def get_extension_type(name: str) -> Callable[[dict[str, Any], Any], "Extension"] | None:
    """Return the factory registered for an extension type, if any."""
    meta = _EXTENSION_TYPES.get(name)
    return meta.factory if meta is not None else None


def get_extension_type_meta(name: str) -> ExtensionTypeMeta | None:
    """Return the registry metadata for an extension type, if any."""
    return _EXTENSION_TYPES.get(name)


def get_default_enabled_extension_types() -> dict[str, ExtensionTypeMeta]:
    """Return a copy of the types marked ``default_enabled``, in registry order."""
    return {name: meta for name, meta in _EXTENSION_TYPES.items() if meta.default_enabled}


def list_extension_types() -> list[str]:
    """List registered extension type names."""
    return sorted(_EXTENSION_TYPES)


def clear_extension_types() -> None:
    """Drop all registered extension types (test isolation)."""
    _EXTENSION_TYPES.clear()


def ensure_builtin_extension_types() -> None:
    """Import built-in extension modules and register any missing type.

    Built-in modules register themselves at import time, but the import only
    runs once. A caller that cleared the registry explicitly (test isolation,
    embedders) needs the registrations restored, so re-register missing names
    here. Modules are imported lazily: ``mem0`` imports ``BaseExtension`` from
    this module, and a top-level import would cycle.
    """
    from . import aside_observer as _aside_observer
    from . import compaction as _compaction
    from . import diagnostics_and_telemetry as _diagnostics_and_telemetry
    from . import ember_observer as _ember_observer
    from . import improvement_scout as _improvement_scout
    from . import mem0 as _mem0
    from . import mentions as _mentions
    from . import output_guard as _output_guard
    from . import preempt_hints as _preempt_hints
    from . import recent_journal as _recent_journal
    from . import reflection as _reflection
    from . import scratchpad_notes as _scratchpad_notes
    from . import standing_models as _standing_models
    from . import vault_guide as _vault_guide
    from . import vault_references as _vault_references
    from . import vault_retrieval as _vault_retrieval
    from . import voice_style as _voice_style

    if get_extension_type("diagnostics_and_telemetry") is None:
        register_extension_type(
            "diagnostics_and_telemetry",
            _diagnostics_and_telemetry.DiagnosticsAndTelemetryExtension,
            default_enabled=True,
        )
    if get_extension_type("scratchpad_notes") is None:
        register_extension_type(
            "scratchpad_notes",
            _scratchpad_notes.ScratchpadNotesExtension,
            default_enabled=True,
        )
    if get_extension_type("vault_retrieval") is None:
        register_extension_type(
            "vault_retrieval",
            _vault_retrieval.VaultRetrievalExtension,
            default_enabled=True,
        )
    if get_extension_type("compaction") is None:
        register_extension_type(
            "compaction",
            _compaction.CompactionExtension,
            default_enabled=True,
        )
    if get_extension_type("reflection") is None:
        # Opt-in (#2580): registered but not default-enabled, so config.json
        # needs an explicit ``extensions.reflection`` entry to mount the hook.
        register_extension_type(
            "reflection",
            _reflection.ReflectionExtension,
        )
    if get_extension_type("output_guard") is None:
        register_extension_type(
            "output_guard",
            _output_guard.OutputGuardExtension,
            default_enabled=True,
        )
    for _name, _cls in (
        ("vault_references", _vault_references.VaultReferencesExtension),
        ("mentions", _mentions.MentionsExtension),
        ("standing_models", _standing_models.StandingModelsExtension),
        ("vault_guide", _vault_guide.VaultGuideExtension),
        ("recent_journal", _recent_journal.RecentJournalExtension),
        ("preempt_hints", _preempt_hints.PreemptHintsExtension),
        ("voice_style", _voice_style.VoiceStyleExtension),
    ):
        if get_extension_type(_name) is None:
            register_extension_type(_name, _cls, default_enabled=True)
    if get_extension_type("mem0") is None:
        register_extension_type("mem0", _mem0.Mem0Extension)
    if get_extension_type("improvement_scout") is None:
        register_extension_type("improvement_scout", _improvement_scout.ImprovementScoutExtension)
    if get_extension_type("aside_observer") is None:
        register_extension_type("aside_observer", _aside_observer.AsideObserverExtension)
    if get_extension_type("ember_observer") is None:
        # Config-gate stub (#2153): the entry switches ambient embers on;
        # the HTTP ingest route in web/browser_routes.py does the work.
        register_extension_type("ember_observer", _ember_observer.EmberObserverExtension)


@runtime_checkable
class Extension(Protocol):
    """Protocol for server runtime middleware extensions."""

    def enable(self, bus: EventBus) -> list[str]:
        """Enable extension, registering hooks on the bus. Returns subscription IDs."""
        ...

    def disable(self, bus: EventBus) -> None:
        """Disable extension, detaching hooks via bus.unsubscribe."""
        ...


class BaseExtension:
    """Convenience base class for extensions that track their own subscriptions."""

    # Optional per-hook bound for ``TurnLifecycle.PRE_COMPOSE`` dispatch. ``None``
    # uses ``lifecycle.pre_compose_timeout``; a heavyweight collector (such as
    # vault retrieval) may declare a larger value (#1489).
    pre_compose_timeout: float | None = None

    # True when the hook trims its contribution to
    # ``ComposerState.dynamic_token_budget``. The composer dispatches these
    # hooks after the fixed-cost phase publishes the budget, so fixed-slot
    # contributions (mentions, references, guides, hints) are charged first
    # (#1365).
    consumes_dynamic_budget: bool = False

    # Turn modes in which this extension is active by default (#2299).
    # Core extensions (telemetry, compaction, output_guard) declare
    # ``ALL_MODES``; interactive-only observers and context contributors keep
    # ``INTERACTIVE_ONLY_MODES`` so non-interactive turns (unattended, scheduled,
    # child, specialist) skip them unless a specialist profile opts in.
    default_modes: frozenset[ComposerMode] = INTERACTIVE_ONLY_MODES

    def __init__(self, name: str = ""):
        self.name = name
        self.subscription_ids: list[str] = []

    def is_enabled_for_turn(self, ctx: Any, *, mode: ComposerMode | None = None) -> bool:
        """Whether this extension should run for ``ctx`` under the turn's facility policy."""
        if not self.name:
            return True
        return facility_enabled(ctx, self.name, default_modes=self.default_modes, mode=mode)

    def enable(self, bus: EventBus) -> list[str]:
        """Override to subscribe hooks and return subscription IDs."""
        return self.subscription_ids

    def disable(self, bus: EventBus) -> None:
        """Detach all registered subscriptions."""
        for sub_id in list(self.subscription_ids):
            bus.unsubscribe(sub_id)
        self.subscription_ids.clear()


class ExtensionManager:
    """Manages extension registration, activation, and deactivation at runtime."""

    def __init__(self, bus: EventBus, config: Any = None):
        self.bus = bus
        self.config = config
        self._extensions: dict[str, Extension] = {}
        self._subscriptions: dict[str, list[str]] = {}

    def register(self, name: str, extension: Extension) -> None:
        """Register an extension."""
        self._extensions[name] = extension

    def get(self, name: str) -> Extension | None:
        """Get an extension by name."""
        return self._extensions.get(name)

    def list_extensions(self) -> list[str]:
        """List registered extension names."""
        return list(self._extensions.keys())

    def enable(self, name: str) -> list[str]:
        """Enable an extension by name. Returns its subscription IDs."""
        ext = self._extensions.get(name)
        if not ext:
            raise KeyError(f"Extension '{name}' not found")
        if name in self._subscriptions:
            self.disable(name)
        sub_ids = ext.enable(self.bus)
        self._subscriptions[name] = list(sub_ids or [])
        return self._subscriptions[name]

    def disable(self, name: str) -> None:
        """Disable an extension by name."""
        ext = self._extensions.get(name)
        if ext:
            try:
                ext.disable(self.bus)
            except Exception as e:
                log.warning("Extension %s raised exception during disable: %s", name, e)
        sub_ids = self._subscriptions.pop(name, [])
        for sub_id in sub_ids:
            self.bus.unsubscribe(sub_id)

    def is_enabled(self, name: str) -> bool:
        """Return True if the extension is currently enabled."""
        return name in self._subscriptions


def init_extensions(config: Any, bus: EventBus) -> ExtensionManager:
    """Initialize runtime extensions from ``config.extensions``.

    Enabled entries are instantiated through their registered type factory and
    enabled on the manager, in config insertion order. Unknown types, factory
    errors, and enable errors are logged and skipped: startup stays fail-open.
    """
    manager = ExtensionManager(bus, config)

    ensure_builtin_extension_types()

    for name, ext_cfg in getattr(config, "extensions", {}).items():
        if ext_cfg.enabled is False:
            continue
        type_name = ext_cfg.type or name
        factory = get_extension_type(type_name)
        if factory is None:
            log.warning("Unknown extension type %r for extension %r; skipping", type_name, name)
            continue
        try:
            ext = factory(ext_cfg.options, config)
        except Exception as e:
            log.warning("Extension %r failed to initialize: %s", name, e)
            continue
        manager.register(name, ext)
        try:
            manager.enable(name)
        except Exception as e:
            log.warning("Extension %r failed to enable: %s", name, e)
    return manager
