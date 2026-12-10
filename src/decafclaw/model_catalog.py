"""Model catalog — auto-discovered models sidecar (#1211).

Discovery results, per-model enable/disable flags, and the global
default-model pointer live in a single admin-tier sidecar at
``data/{agent_id}/model_catalog.json``. ``config.json`` stays pure
hand-authored intent: nothing here writes it, and the UI-managed model
state survives restarts through this sidecar alone.

Shape:

```json
{
  "version": 1,
  "providers": {
    "local": {
      "discovered_at": "2026-11-05T12:00:00+00:00",
      "error": "",
      "models": [
        {"id": "llama3.2", "enabled": true, "chat": null, "tools": null,
         "context_window_size": null, "owned_by": ""}
      ]
    }
  },
  "default_model": "local/llama3.2"
}
```

Keyed by ``{provider}/{model_id}`` to avoid collisions with hand-named
``model_configs`` entries. Enabled discovered models are materialized
into the in-memory ``config.model_configs`` under that same key with
safe defaults, so selection resolves through the normal single
``ModelConfig`` path — no catalog-aware resolution anywhere else.
"""

import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dc_fields
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .config_types import ModelConfig
from .llm.types import DiscoveredModel

# Model resolution now lives in the shared leaf (decafclaw.model_resolution) so
# config and llm can import it without a cycle (#1329). Re-exported here for the
# many `from decafclaw.model_catalog import effective_*` call sites. The leaf's
# only back-reference (a deferred load_catalog) runs at call time, so this
# module-level import cannot create a cycle.
from .model_resolution import effective_context_window, effective_default_model  # noqa: F401

if TYPE_CHECKING:
    from .config import Config

log = logging.getLogger(__name__)

CATALOG_FILENAME = "model_catalog.json"

# Published on the event bus after the catalog (or its default-model
# pointer) changed, so connected web UIs refresh their model picker.
MODELS_CHANGED_EVENT_TYPE = "models_changed"

# Serializes sidecar read-modify-write cycles (refresh / toggle /
# set-default) within one server process. The read happens inside the
# lock too — discovery itself runs unlocked, and the lock covers
# reload-merge-save-apply so user changes made during discovery survive.
_catalog_lock = asyncio.Lock()


@dataclass
class CatalogModel:
    """One discovered model and its user-managed enable flag."""

    id: str
    enabled: bool = False
    chat: bool | None = None
    tools: bool | None = None
    context_window_size: int | None = None
    owned_by: str = ""
    input_modalities: tuple[str, ...] = ()
    reasoning: bool | None = None
    thinking_levels: tuple[str, ...] = ()


@dataclass
class CatalogProvider:
    """Discovery state for one configured provider."""

    discovered_at: str = ""
    error: str = ""
    models: list[CatalogModel] = field(default_factory=list)


@dataclass
class ModelCatalog:
    """Root sidecar document."""

    version: int = 1
    providers: dict[str, CatalogProvider] = field(default_factory=dict)
    default_model: str = ""
    # Shell auto-approval judge pointer (#1213). Empty means "ride on the
    # active conversation model" (today's behavior). Same shape and
    # resolution rule as the default-model pointer and the #1212 reflection
    # pointers: sidecar pointer outranks the config seed, which becomes the
    # seed only when the pointer is empty.
    aux_approval_model: str = ""
    # Reflection-judge and verifier model pointers (#1212). Same shape and
    # resolution rule as ``default_model``: empty means "inherit" and the
    # seed (``config.reflection.model`` / ``config.reflection.verifier_model``)
    # takes over. Never written from ``config.json`` — the sidecar is the
    # admin/UI-owned store.
    reflection_model: str = ""
    verifier_model: str = ""


def catalog_path(config: "Config") -> Any:
    """Sidecar location: ``{agent_path}/model_catalog.json`` (admin-tier)."""
    return config.agent_path / CATALOG_FILENAME


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    """Normalize a serialized string list back to the tuple field type."""
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, (list, tuple)):
        return tuple(item for item in raw if isinstance(item, str) and item)
    return ()


def _coerce_model(raw: Any) -> CatalogModel | None:
    if not isinstance(raw, dict):
        return None
    known = {f.name for f in dc_fields(CatalogModel)}
    kwargs = {key: value for key, value in raw.items() if key in known}
    model_id = kwargs.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    if not isinstance(kwargs.get("enabled"), bool):
        kwargs["enabled"] = False
    if "input_modalities" in kwargs:
        kwargs["input_modalities"] = _coerce_str_tuple(kwargs["input_modalities"])
    if "thinking_levels" in kwargs:
        kwargs["thinking_levels"] = _coerce_str_tuple(kwargs["thinking_levels"])
    return CatalogModel(**kwargs)


def _coerce_provider(raw: Any) -> CatalogProvider:
    if not isinstance(raw, dict):
        return CatalogProvider()
    models_raw = raw.get("models")
    models = []
    if isinstance(models_raw, list):
        models = [m for m in (_coerce_model(entry) for entry in models_raw) if m is not None]
    error = raw.get("error")
    discovered_at = raw.get("discovered_at")
    return CatalogProvider(
        discovered_at=discovered_at if isinstance(discovered_at, str) else "",
        error=error if isinstance(error, str) else "",
        models=models,
    )


def catalog_from_dict(raw: Any) -> ModelCatalog:
    """Parse and validate a sidecar document. Malformed parts are dropped."""
    if not isinstance(raw, dict):
        return ModelCatalog()
    providers_raw = raw.get("providers")
    providers: dict[str, CatalogProvider] = {}
    if isinstance(providers_raw, dict):
        for name, entry in providers_raw.items():
            if isinstance(name, str) and name:
                providers[name] = _coerce_provider(entry)
    pointer = raw.get("default_model")
    aux_approval = raw.get("aux_approval_model")
    reflection = raw.get("reflection_model")
    verifier = raw.get("verifier_model")
    return ModelCatalog(
        version=raw.get("version", 1) if isinstance(raw.get("version", 1), int) else 1,
        providers=providers,
        default_model=pointer if isinstance(pointer, str) else "",
        aux_approval_model=aux_approval if isinstance(aux_approval, str) else "",
        reflection_model=reflection if isinstance(reflection, str) else "",
        verifier_model=verifier if isinstance(verifier, str) else "",
    )


def load_catalog(config: "Config") -> ModelCatalog:
    """Load the sidecar, or an empty catalog when missing/unreadable.

    Never raises — a corrupt file logs a warning and the catalog starts
    empty rather than taking the picker down with it.
    """
    path = catalog_path(config)
    try:
        if not path.exists():
            return ModelCatalog()
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("Failed to load model catalog %s: %s", path, exc)
        return ModelCatalog()
    return catalog_from_dict(raw)


def save_catalog(config: "Config", catalog: ModelCatalog) -> bool:
    """Write the sidecar atomically. Failures log a warning; never raise."""
    try:
        path = catalog_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(catalog), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except Exception as exc:
        log.warning("Failed to save model catalog %s: %s", catalog_path(config), exc)
        return False


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_enabled(entry: DiscoveredModel) -> bool:
    """Default-on policy (#1211): a newly discovered model lands enabled
    only when the gateway reports chat + tool support + context-window
    metadata and the id is live-confirmed (a curated static-list guess is
    not); otherwise it lands disabled and the user opts in."""
    return bool(entry.chat and entry.tools and entry.context_window_size and entry.confirmed)


async def _discover_provider(provider_name: str, provider: Any) -> tuple[list[DiscoveredModel] | None, str]:
    """Run one provider's discovery, without the catalog loaded or locked.

    Returns ``(found, error)``. ``found`` is None on any failure —
    unsupported provider or gateway error — and ``error`` carries the
    message; the caller then keeps the cached entries untouched. A
    gateway outage must not wipe the picker.
    """
    if not hasattr(provider, "discover_models"):
        return None, "provider does not support model discovery"
    try:
        found: list[DiscoveredModel] = [m for m in await provider.discover_models() if isinstance(m, DiscoveredModel)]
    except Exception as exc:
        log.warning("Model discovery failed for provider %r: %s", provider_name, exc)
        return None, str(exc)
    return found, ""


def _merge_discovered(catalog: ModelCatalog, name: str, found: list[DiscoveredModel] | None, error: str) -> None:
    """Merge one provider's discovery result into ``catalog`` (in-lock).

    On success the model list is replaced, preserving the enable flag of
    models still present. On failure the cached entries are kept untouched
    and the error recorded. An unknown provider name leaves its cached
    entry (if any) exactly as it was.
    """
    existing = catalog.providers.get(name) or CatalogProvider()
    if found is None:
        if not error:
            return
        catalog.providers[name] = CatalogProvider(
            discovered_at=existing.discovered_at, error=error, models=existing.models
        )
        return
    prev_enabled = {m.id: m.enabled for m in existing.models}
    models = [
        CatalogModel(
            id=d.id,
            enabled=prev_enabled.get(d.id, default_enabled(d)),
            chat=d.chat,
            tools=d.tools,
            context_window_size=d.context_window_size,
            owned_by=d.owned_by,
            input_modalities=d.input_modalities,
            reasoning=d.reasoning,
            thinking_levels=d.thinking_levels,
        )
        for d in found
    ]
    catalog.providers[name] = CatalogProvider(discovered_at=_now_iso(), error="", models=models)


async def refresh_catalog(
    config: "Config", provider_names: list[str] | None = None, event_bus: Any = None
) -> ModelCatalog:
    """Discover models from providers, update the sidecar, apply to config.

    Runs on demand only — at startup and on explicit refresh, never a
    heartbeat poll. Discovers concurrently across providers; one failing
    gateway does not affect the others. Discovery runs without the catalog
    loaded or locked; inside the lock the sidecar is reloaded and the
    results merged into it, so user toggles and default-pointer changes
    made during a slow discovery survive. When ``event_bus`` is given,
    publishes ``models_changed`` so connected UIs refresh their picker.
    """
    # Function-level: resolved at call time so tests can monkeypatch the
    # registry (get_provider/list_providers) and have discovery see it. This is
    # not a cycle guard — the config↔llm↔model_catalog cycle is broken by the
    # shared leaf (decafclaw.model_resolution) — but a module-level binding
    # would capture the originals before any patch lands (#1329).
    from .llm.registry import get_provider, list_providers

    names = list(provider_names) if provider_names else list_providers()

    async def one(name: str) -> tuple[str, list[DiscoveredModel] | None, str]:
        try:
            provider = get_provider(name)
        except KeyError:
            return name, None, ""
        if getattr(provider, "embedding_only", False):
            # Built-in embedding-only providers (fastembed) are not chat model
            # sources; leave the catalog untouched rather than recording a
            # discovery error against them.
            return name, None, ""
        found, error = await _discover_provider(name, provider)
        return name, found, error

    results = await asyncio.gather(*(one(name) for name in names))
    async with _catalog_lock:
        # Reload under the lock and merge into the fresh sidecar — never
        # into a pre-discovery copy, which would revert changes made while
        # discovery ran (lost-update review finding).
        catalog = load_catalog(config)
        for name, found, error in results:
            _merge_discovered(catalog, name, found, error)
        # Reap providers removed from (or renamed in) config. A provider that
        # is still registered but whose discovery failed keeps its cached
        # models: the live set is registry membership, never "did discovery
        # return models" (#1867). A targeted refresh has no full-registry view,
        # so it does not prune.
        if provider_names is None:
            live = set(list_providers())
            for stale in sorted(set(catalog.providers) - live):
                log.info("Pruning catalog provider removed from config: %s", stale)
                del catalog.providers[stale]
        save_catalog(config, catalog)
        apply_catalog(config, catalog)
        warn_unresolvable_model_configs(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def startup_discovery(config: "Config", event_bus: Any = None) -> None:
    """Fire-and-forget startup discovery. Never raises, never blocks turns."""
    try:
        await refresh_catalog(config, event_bus=event_bus)
    except Exception as exc:
        log.warning("Startup model discovery failed (catalog unchanged): %s", exc)


async def _publish_models_changed(event_bus: Any) -> None:
    """Announce a catalog change to connected UIs. Fail-open."""
    if event_bus is None:
        return
    try:
        await event_bus.publish({"type": MODELS_CHANGED_EVENT_TYPE})
    except Exception as exc:
        log.debug("models_changed publish failed: %s", exc)


# ---------------------------------------------------------------------------
# Materialization and resolution
# ---------------------------------------------------------------------------


def materialize_model_config(provider_name: str, entry: CatalogModel) -> ModelConfig:
    """Build a ModelConfig from a catalog entry with safe defaults (#1211).

    ``context_window_size`` from the gateway when reported, else 0 (the
    existing compaction default); ``timeout`` 300; ``streaming`` true;
    ``reasoning_effort`` never guessed. Capability fields (``supports_
    reasoning``, ``thinking_levels``) carry through so capability-aware
    consumers see what discovery reported (#2319). After materialization
    the model resolves through the normal single ModelConfig path.
    """
    return ModelConfig(
        provider=provider_name,
        model=entry.id,
        context_window_size=entry.context_window_size or 0,
        timeout=300,
        streaming=True,
        reasoning_effort=None,
        supports_reasoning=entry.reasoning,
        thinking_levels=list(entry.thinking_levels) if entry.thinking_levels else None,
    )


def catalog_model_key(provider_name: str, model_id: str) -> str:
    """Catalog models are keyed ``{provider}/{model_id}`` in model_configs."""
    return f"{provider_name}/{model_id}"


def apply_catalog(config: "Config", catalog: ModelCatalog) -> None:
    """Sync the in-memory Config with the catalog.

    Materializes every enabled discovered model into ``config.model_configs``
    (never overwriting a hand-authored entry under the same key) and prunes
    materialized entries that were disabled or vanished from the catalog.
    Only entries this function actually creates are tracked in
    ``config.runtime.catalog_materialized`` — a colliding hand-authored entry
    is never catalog-owned, so disabling the discovered model cannot prune
    it. Writes no files; ``config.json`` is untouched.
    """
    live_keys: set[str] = set()
    for provider_name, pentry in catalog.providers.items():
        for entry in pentry.models:
            if not entry.enabled:
                continue
            key = catalog_model_key(provider_name, entry.id)
            live_keys.add(key)
            if key in config.model_configs:
                # Hand-authored entry under the same key: never overwrite it,
                # and never claim it as catalog-owned — disabling the
                # discovered model must not prune the user's config. It is
                # already tracked from the apply that created it.
                continue
            config.model_configs[key] = materialize_model_config(provider_name, entry)
            config.runtime.catalog_materialized.add(key)

    # Drop entries this issue materialized earlier that are no longer
    # enabled. Hand-authored configs are never in catalog_materialized.
    for key in config.runtime.catalog_materialized - live_keys:
        config.model_configs.pop(key, None)
        config.runtime.catalog_materialized.discard(key)


def warn_unresolvable_model_configs(config: "Config", catalog: ModelCatalog) -> list[str]:
    """Log one warning for hand-authored entries that cannot resolve.

    An entry is resolvable when its provider is configured and, for a provider
    with a successful discovery catalog, its ``model`` id appears in that
    catalog. Providers without discovery data are skipped: absence of evidence
    is not evidence of an alias. Catalog-materialized entries are generated,
    not hand-authored, and are skipped. This is a warning, never a hard
    failure, so a gateway outage cannot brick startup (#1618).
    """
    problems: list[str] = []
    for key, entry in config.model_configs.items():
        if key in config.runtime.catalog_materialized:
            continue
        provider = entry.provider
        if not provider:
            problems.append(f"{key}: no provider")
            continue
        if provider not in config.providers:
            problems.append(f"{key}: unknown provider {provider!r}")
            continue
        discovered = catalog.providers.get(provider)
        if discovered is None or discovered.error or not discovered.models:
            continue
        if entry.model not in {model.id for model in discovered.models}:
            problems.append(f"{key}: {provider}/{entry.model} not in the discovered catalog")
    if problems:
        log.warning(
            "model_configs entries are not resolvable (pin an explicit model id; "
            "gateway aliases belong in the gateway): %s",
            "; ".join(problems),
        )
    return problems


def enabled_catalog_keys(catalog: ModelCatalog) -> set[str]:
    return {
        catalog_model_key(provider_name, entry.id)
        for provider_name, pentry in catalog.providers.items()
        for entry in pentry.models
        if entry.enabled
    }


def picker_models(config: "Config") -> list[str]:
    """Model names for the conversation picker (#1211): hand-authored
    configs plus enabled discovered models. Disabled discovered models
    are excluded; the default pointer does not re-add anything."""
    catalog = load_catalog(config)
    hand = set(config.model_configs) - config.runtime.catalog_materialized
    return sorted(hand | enabled_catalog_keys(catalog))


def picker_model_groups(config: "Config") -> list[dict[str, object]]:
    """Grouped model names for the conversation picker (#1441).

    Returns ordered ``[{"name": provider, "models": [...]}]`` groups:
    catalog provider order, sorted keys within each group, and a final
    ``Custom`` group for hand-authored keys that are not enabled
    discovered models. Every :func:`picker_models` key appears exactly
    once; disabled discovered models are excluded. A hand-authored key
    that collides with an enabled discovered key stays in its provider
    group only.
    """
    catalog = load_catalog(config)
    discovered = enabled_catalog_keys(catalog)
    hand = set(config.model_configs) - config.runtime.catalog_materialized

    groups: list[dict[str, object]] = []
    for provider_name, pentry in catalog.providers.items():
        models = sorted(catalog_model_key(provider_name, entry.id) for entry in pentry.models if entry.enabled)
        if models:
            groups.append({"name": provider_name, "models": models})

    custom = sorted(hand - discovered)
    if custom:
        groups.append({"name": "Custom", "models": custom})
    return groups


def picker_model_capabilities(config: "Config") -> dict[str, object]:
    """Per-model reasoning capability map for capability-aware UIs (#2319).

    Keys match :func:`picker_models`; each value is
    ``{"reasoning": bool | None, "thinking_levels": [...]}`` read from the
    resolved ``ModelConfig`` — ``reasoning`` is the tri-state capability
    (explicit ``supports_reasoning`` wins; a configured ``reasoning_effort``
    implies True), and ``thinking_levels`` is the model's enumerated level
    list (empty when the gateway/provider does not enumerate, in which case
    clients fall back to the standard effort ladder).
    """
    caps: dict[str, object] = {}
    for name in picker_models(config):
        mc = config.model_configs.get(name)
        if mc is None:
            continue
        caps[name] = {
            "reasoning": mc.reasoning_supported,
            "thinking_levels": list(mc.thinking_levels) if mc.thinking_levels else [],
        }
    return caps


# ``effective_default_model`` and ``effective_context_window`` now live in the
# shared leaf (decafclaw.model_resolution) and are re-exported at the top of
# this module (#1329); the remaining ladders below build on them.


def effective_active_model(config: "Config", active_model: str = "") -> str:
    """Conversation-model ladder (#1360): the active conversation model, else
    the effective default model.

    The active name is returned verbatim — validating it is the turn
    resolver's job (:func:`effective_turn_model`), and background callers
    pass the name only to reach a provider, which falls back on its own.
    Empty string means "nothing selected"; callers fall through to
    ``config.llm.model``.
    """
    return active_model or effective_default_model(config)


def effective_turn_model(config: "Config", active_model: str = "") -> str:
    """Turn-model ladder (#1360), highest first:

    1. ``active_model`` when it names a ``model_configs`` key.
    2. :func:`effective_default_model` (sidecar pointer → ``config.json``).
    3. Empty string; the caller's LLM call falls through to
       ``config.llm.model``.

    An ``active_model`` that names no key never leaks through — a stale
    schedule/skill/delegate model name resolves to the default, and the
    caller warns (#729).
    """
    if active_model and active_model in config.model_configs:
        return active_model
    return effective_default_model(config)


def effective_aux_model(config: "Config", active_model: str = "") -> str:
    """Auxiliary/background model ladder (#1360), highest first:

    1. ``config.auxiliary_model``.
    2. The active conversation model.
    3. The effective default model.
    4. Empty string; callers fall through to ``config.llm.model``.

    This is the chain ``Context.aux_llm`` rode before this resolver
    existed. ``auxiliary_model`` is not validated against ``model_configs``
    because the legacy LLM path tolerates raw names.
    """
    return config.auxiliary_model or effective_active_model(config, active_model)


def effective_aux_approval_model(config: "Config", active_model: str = "") -> str:
    """Shell auto-approval judge model, resolution order (#1213):

    1. The sidecar's ``aux_approval_model`` pointer, when it names a
       selectable model (enabled discovered or hand-configured).
    2. ``config.json``'s ``shell.aux_approval_model`` (the seed; a
       ``model_configs`` key. The shell group has no legacy endpoint of
       its own, so a non-key value is warned about and treated as unset —
       handing it to the provider layer would only log and fall through).
    3. ``config.auxiliary_model``, mirroring the ``Context.aux_llm`` chain
       the judge rode before dedicated pointers existed.
    4. ``active_model`` — the active conversation model — then the
       effective default model, exactly as ``aux_llm`` falls through.

    An empty pointer means "ride on the legacy chain"; an empty seed falls
    through. A pointer at a disabled or vanished model falls back cleanly
    to the seed, then down the legacy chain.
    """
    pointer = load_catalog(config).aux_approval_model
    if pointer and pointer in config.model_configs:
        return pointer
    seed = config.shell.aux_approval_model
    if seed and seed in config.model_configs:
        return seed
    if seed:
        log.warning("shell.aux_approval_model %r is not a model_configs key; treating as unset", seed)
    # Legacy fallback: the exact chain Context.aux_llm used before the
    # dedicated pointer existed, so installs with auxiliary_model set keep
    # their cheap judge until a user picks a dedicated one (#1213 review).
    return effective_aux_model(config, active_model)


def effective_reflection_model(config: "Config") -> str:
    """Reflection-judge model, resolution order (#1212):

    1. The sidecar's ``reflection_model`` pointer, when it names a
       selectable model (enabled discovered or hand-configured).
    2. ``config.json``'s ``reflection.model`` (the seed — kept pristine,
       the sidecar never overwrites it).
    3. Empty string; callers fall through to the legacy default chain
       via ``ReflectionConfig.resolved``.

    A pointer at a disabled or vanished model falls back cleanly to the
    seed, and an empty pointer inherits the seed — which itself may name
    a ``model_configs`` key or a legacy raw name.
    """
    pointer = load_catalog(config).reflection_model
    if pointer and pointer in config.model_configs:
        return pointer
    return config.reflection.model


def effective_verifier_model(config: "Config") -> str:
    """Verifier (second-opinion judge) model, resolution order (#1212):

    1. The sidecar's ``verifier_model`` pointer, when it names a
       selectable model (enabled discovered or hand-configured).
    2. ``config.json``'s ``reflection.verifier_model`` (the seed).
    3. Empty string; no verifier runs.

    A pointer at a disabled or vanished model falls back cleanly to the
    seed.
    """
    pointer = load_catalog(config).verifier_model
    if pointer and pointer in config.model_configs:
        return pointer
    return config.reflection.verifier_model


@dataclass(frozen=True)
class JudgeModel:
    """Resolved reflection-judge target (#1360).

    A non-empty ``model_name`` routes the judge through a named
    ``model_configs`` entry (``call_llm(model_name=...)``). An empty one
    means the legacy ``llm_url``/``llm_model``/``llm_api_key`` override
    fields from ``ReflectionConfig.resolved``. The key never appears in
    ``repr``.
    """

    model_name: str = ""
    llm_url: str = ""
    llm_model: str = ""
    llm_api_key: str = field(default="", repr=False, metadata={"secret": True})


def effective_judge_model(config: "Config") -> JudgeModel:
    """Reflection-judge ladder (#1360), highest first:

    1. :func:`effective_verifier_model` when it names a ``model_configs``
       key -> that named config.
    2. :func:`effective_reflection_model` when it names a key -> that named
       config.
    3. The effective default model when the reflection model is empty ->
       that name (the pre-#1360 ladder passed it through unchecked).
    4. ``config.reflection.resolved(config)``'s legacy url/model/api_key.

    Only rungs 1-3 in that order route through a named model config. An
    explicitly set reflection model outranks the default model whether or
    not it names a key (#752): rung 4, not rung 3, is reached when it is
    set but unroutable. The ``in config.model_configs`` halves of rungs 1-2
    are load-bearing, not defensive — an unknown name handed to the
    provider layer only logs and falls through to its default, which would
    silently look like the setting was honoured (#591).
    """
    verifier_name = effective_verifier_model(config)
    if verifier_name and verifier_name in config.model_configs:
        return JudgeModel(model_name=verifier_name)

    judge_name = effective_reflection_model(config)
    if judge_name and judge_name in config.model_configs:
        return JudgeModel(model_name=judge_name)

    if not judge_name:
        fallback = effective_default_model(config)
        if fallback:
            return JudgeModel(model_name=fallback)

    rc = config.reflection.resolved(config)
    return JudgeModel(llm_url=rc.url, llm_model=rc.model, llm_api_key=rc.api_key)


# ---------------------------------------------------------------------------
# Mutations (UI write path)
# ---------------------------------------------------------------------------


def _find_entry(catalog: ModelCatalog, key: str) -> CatalogModel | None:
    for provider_name, pentry in catalog.providers.items():
        for entry in pentry.models:
            if catalog_model_key(provider_name, entry.id) == key:
                return entry
    return None


def _save_and_apply(config: "Config", catalog: ModelCatalog) -> None:
    save_catalog(config, catalog)
    apply_catalog(config, catalog)


async def set_model_enabled(config: "Config", key: str, enabled: bool, event_bus: Any = None) -> ModelCatalog | None:
    """Enable or disable a discovered model. Returns the updated catalog,
    or None when the key names no catalog entry.

    The sidecar is loaded inside the lock so a concurrent refresh cannot
    silently revert the toggle (lost-update review finding)."""
    async with _catalog_lock:
        catalog = load_catalog(config)
        entry = _find_entry(catalog, key)
        if entry is None:
            return None
        entry.enabled = enabled
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def set_default_model(config: "Config", name: str, event_bus: Any = None) -> ModelCatalog:
    """Set (name non-empty) or clear (name empty) the default-model pointer.

    The sidecar is loaded inside the lock so a concurrent refresh cannot
    silently revert the change (lost-update review finding)."""
    async with _catalog_lock:
        catalog = load_catalog(config)
        catalog.default_model = name
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def set_aux_approval_model(config: "Config", name: str, event_bus: Any = None) -> ModelCatalog:
    """Set (name non-empty) or clear (name empty) the shell auto-approval judge pointer (#1213).

    Empty means "ride on the active conversation model" — resolution then
    falls through to ``config.shell.aux_approval_model`` and on to the active
    conversation model. The sidecar is loaded inside the lock so a concurrent
    refresh or toggle cannot silently revert the change.
    """
    async with _catalog_lock:
        catalog = load_catalog(config)
        catalog.aux_approval_model = name
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def set_reflection_model(config: "Config", name: str, event_bus: Any = None) -> ModelCatalog:
    """Set (name non-empty) or clear (name empty) the reflection-judge pointer (#1212).

    Empty means "inherit": resolution then falls through to
    ``config.reflection.model`` (the seed) and on to the legacy default
    chain. The sidecar is loaded inside the lock so a concurrent refresh or
    toggle cannot silently revert the change.
    """
    async with _catalog_lock:
        catalog = load_catalog(config)
        catalog.reflection_model = name
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def set_verifier_model(config: "Config", name: str, event_bus: Any = None) -> ModelCatalog:
    """Set (name non-empty) or clear (name empty) the verifier-model pointer (#1212).

    Empty means "inherit": resolution then falls through to
    ``config.reflection.verifier_model``. The sidecar is loaded inside the
    lock so a concurrent refresh or toggle cannot silently revert the
    change.
    """
    async with _catalog_lock:
        catalog = load_catalog(config)
        catalog.verifier_model = name
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


async def set_provider_models_enabled(
    config: "Config", provider_name: str, enabled: bool, event_bus: Any = None
) -> ModelCatalog | None:
    """Enable or disable every discovered model of one provider (bulk action).

    Applies to the provider's catalog entries only — hand-authored
    ``model_configs`` entries (including one under a colliding key) are
    never touched, and ``config.json`` is never written. One lock
    acquisition, one sidecar write, one ``models_changed`` broadcast, so
    the atomicity story matches :func:`set_model_enabled`. Returns the
    updated catalog, or None when the provider has no catalog entry.
    """
    async with _catalog_lock:
        catalog = load_catalog(config)
        pentry = catalog.providers.get(provider_name)
        if pentry is None:
            return None
        for entry in pentry.models:
            entry.enabled = enabled
        _save_and_apply(config, catalog)
    await _publish_models_changed(event_bus)
    return catalog


# ---------------------------------------------------------------------------
# UI payload
# ---------------------------------------------------------------------------


def catalog_payload(config: "Config") -> dict:
    """Payload for the catalog management UI (GET /api/models/catalog)."""
    catalog = load_catalog(config)
    providers: dict[str, dict] = {}
    for provider_name, pentry in catalog.providers.items():
        models = []
        for entry in pentry.models:
            key = catalog_model_key(provider_name, entry.id)
            models.append(
                {
                    **asdict(entry),
                    "key": key,
                    "selectable": key in config.model_configs,
                }
            )
        providers[provider_name] = {
            "discovered_at": pentry.discovered_at,
            "error": pentry.error,
            "models": models,
        }
    aux_pointer = catalog.aux_approval_model
    # Explicit somewhere (pointer, seed, or the legacy auxiliary chain) →
    # name the effective judge. Pure inherit → empty sentinel: the judge is
    # each conversation's own model, which a global payload cannot name, so
    # the picker hint shows "(use conversation model)" instead of implying
    # the global default is judging (#1213 review note).
    aux_explicit = aux_pointer or config.shell.aux_approval_model or config.auxiliary_model
    return {
        "default_model": effective_default_model(config),
        "default_pointer": catalog.default_model,
        "picker_models": picker_models(config),
        "providers": providers,
        # Shell auto-approval judge pointer (#1213): raw sidecar pointer plus
        # the effective model it resolves to (empty = ride on the active
        # conversation model).
        "aux_approval_model": effective_aux_approval_model(config, "") if aux_explicit else "",
        "aux_approval_pointer": aux_pointer,
        # Reflection-judge / verifier pointers (#1212): the raw sidecar
        # pointers plus the effective judge/verifier names they resolve to.
        # An empty pointer resolves to the seed (config-level reflection
        # fields), which in turn inherits the legacy default chain.
        "reflection_model": effective_reflection_model(config),
        "reflection_pointer": catalog.reflection_model,
        "verifier_model": effective_verifier_model(config),
        "verifier_pointer": catalog.verifier_model,
    }
