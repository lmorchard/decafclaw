"""Model resolution — the shared leaf for the config ↔ llm boundary (#1329).

Both the configuration layer (``config``, ``config_types``) and the LLM layer
(``llm``) need two things that used to live in each other's modules:

- **Provider-type constants** — the ``type`` values used in a config.json
  ``providers`` entry. These moved out of :mod:`decafclaw.llm.types` so that
  importing them never triggers the ``llm`` package ``__init__`` (which is what
  made ``config_types → llm.types`` a latent cycle).
- **Model resolution** — mapping a named model to its provider + config, and the
  effective-default / context-window ladders. These moved out of ``config`` and
  :mod:`decafclaw.model_catalog` so neither layer has to import the other.

This module is a true leaf: at runtime it imports nothing from ``decafclaw``
(the one exception is a deferred :func:`load_catalog` import inside
:func:`effective_default_model`, which cannot create a cycle because it runs at
call time, after every module is fully loaded). Type-only names are imported
under ``TYPE_CHECKING``. Both layers import this module at the top level with no
import cycle.

No runtime behavior changes — these are the same functions and constants, only
re-homed so the deferred imports that papered over the cycle can be removed.
"""

from __future__ import annotations

import logging
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Config
    from .config_types import ModelConfig, ProviderConfig

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Provider type constants — used in config.json "providers" section.
# (Moved from llm.types; re-exported there for backward compatibility.)
# ---------------------------------------------------------------------------

PROVIDER_OPENAI_COMPAT = "openai-compat"
PROVIDER_OPENAI = "openai"
PROVIDER_OPENAI_RESPONSES = "openai-responses"
PROVIDER_VERTEX = "vertex"
# Built-in in-process provider: local ONNX embeddings, registered without a
# config.providers entry (see registry.init_providers).
PROVIDER_FASTEMBED = "fastembed"
# Legacy alias
PROVIDER_LITELLM = "litellm"
# Test-only: replayed in-memory provider (decafclaw.testing.ScriptedProvider).
# Registered directly via the registry — init_providers never instantiates it.
PROVIDER_SCRIPTED = "scripted"


# ---------------------------------------------------------------------------
# Model resolution (new provider-based system)
# ---------------------------------------------------------------------------


def resolve_model(
    config: "Config",
    name: str = "",
) -> tuple["ProviderConfig", "ModelConfig"]:
    """Resolve a named model config to its provider + model config.

    Falls back to the effective default model if name is empty — the
    model catalog sidecar's pointer when it names a selectable model,
    else config.default_model (#1211).
    Raises KeyError if the model or its provider isn't found.
    """
    model_name = name or effective_default_model(config)
    if not model_name:
        raise KeyError("No model name given and no default_model configured")

    if model_name not in config.model_configs:
        available = ", ".join(sorted(config.model_configs.keys())) or "(none)"
        raise KeyError(f"Unknown model config '{model_name}'. Available: {available}")

    mc = config.model_configs[model_name]
    if mc.provider not in config.providers:
        available = ", ".join(sorted(config.providers.keys())) or "(none)"
        raise KeyError(f"Model '{model_name}' references unknown provider '{mc.provider}'. Available: {available}")

    return config.providers[mc.provider], mc


def effective_default_model(config: "Config") -> str:
    """Global default model, resolution order (#1211):

    1. The sidecar's ``default_model`` pointer, when it names a
       selectable model (enabled discovered or hand-configured).
    2. ``config.json``'s ``default_model`` (the ``Config`` field, kept
       pristine — the sidecar never overwrites it).
    3. Empty string; callers fall through to ``config.llm.model`` exactly
       as they did before this feature existed.

    A pointer at a disabled or vanished model falls back cleanly.
    """
    # Deferred: this module is the shared leaf imported by both config and llm;
    # model_catalog imports it back (for re-export) at module level, so the
    # sidecar read is resolved at call time to keep the import graph acyclic.
    from .model_catalog import load_catalog

    pointer = load_catalog(config).default_model
    if pointer and pointer in config.model_configs:
        return pointer
    return config.default_model


def effective_context_window(config: "Config", model_name: str = "") -> int:
    """Context-window ladder (#1360), highest first:

    1. The named model's configured ``context_window_size``, when positive
       (``model_name`` empty means ``config.default_model``).
    2. ``config.llm.context_window_size``, when positive.
    3. ``config.compaction.max_tokens`` — the conservative proxy.

    Configured values only: discovery of a provider-reported window is an
    async enrichment (``llm.ensure_model_context_window``) that writes the
    model config and then reads this ladder.
    """
    name = model_name or config.default_model
    if name and name in config.model_configs:
        window = config.model_configs[name].context_window_size
        if window and window > 0:
            return window
    window = config.llm.context_window_size
    if window and window > 0:
        return window
    return config.compaction.max_tokens


# ---------------------------------------------------------------------------
# Ordered provider fallback chains (#2737)
# ---------------------------------------------------------------------------


def fallback_chain(config: "Config", model_name: str = "") -> list[str]:
    """Ordered, cycle-safe fallback chain for a named model (#2737).

    Returns ``[requested, *fallbacks...]`` flattened breadth-first: each
    fallback's own chain follows it, so ``a -> [b], b -> [c]`` resolves to
    ``["a", "b", "c"]``. A visited set drops duplicates and cycle members
    beyond the first visit, so circular references (``a -> b -> a``)
    terminate instead of looping. Names that resolve to no ``model_configs``
    entry are skipped (config-load validation warns about them). Returns
    ``[]`` when the requested model names no configured model — the legacy
    ``config.llm`` path has no chain.
    """
    start = model_name or effective_default_model(config)
    if not start or start not in config.model_configs:
        return []
    chain: list[str] = []
    seen: set[str] = set()
    queue: deque[str] = deque([start])
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        mc = config.model_configs.get(name)
        if mc is None:
            # Unvalidated configs (tests, partial reloads) degrade quietly
            # here; load-time validation owns the warning.
            log.debug("Fallback model %r names no model_configs entry; skipping", name)
            continue
        chain.append(name)
        queue.extend(mc.fallback_models or [])
    return chain


def validate_fallback_chains(config: "Config") -> list[str]:
    """Warn about broken fallback chains at config load/reload (#2737).

    Checks every ``ModelConfig.fallback_models`` entry twice over:

    - **Unknown names** — a fallback that names no ``model_configs`` entry
      warns. A ``provider/model``-shaped name whose provider *is* configured
      is accepted: that is the catalog-materialized key shape, and the
      catalog adds those entries at runtime after this check runs.
    - **Cycles** — a three-color DFS reports each cycle once (``a -> b ->
      a`` warns; resolution stays safe regardless — the visited set in
      :func:`fallback_chain` bounds every walk).

    Returns the warning messages (also logged) so callers and tests can
    assert on them without scraping log records.
    """
    messages: list[str] = []
    known = set(config.model_configs)

    def warn(message: str) -> None:
        log.warning(message)
        messages.append(message)

    for model_name, mc in sorted(config.model_configs.items()):
        for fallback in mc.fallback_models or []:
            if fallback in known:
                continue
            prefix = fallback.split("/", 1)[0] if "/" in fallback else ""
            if prefix and prefix in config.providers:
                # Catalog-style key: materialized at runtime by apply_catalog.
                continue
            available = ", ".join(sorted(known)) or "(none)"
            warn(
                f"Model '{model_name}' fallback_models names unknown model '{fallback}'. Configured models: {available}"
            )

    messages.extend(_fallback_cycle_warnings(config))
    return messages


def _fallback_cycle_warnings(config: "Config") -> list[str]:
    """Report fallback cycles with a three-color DFS (#2737).

    Iterative over the fallback graph: each cycle is reported once (keyed
    by its member set). Resolution stays safe regardless — the visited set
    in :func:`fallback_chain` bounds every walk — so this is diagnostic,
    not protective.
    """
    messages: list[str] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {name: WHITE for name in config.model_configs}
    reported: set[frozenset[str]] = set()
    for start in sorted(config.model_configs):
        if color.get(start, WHITE) != WHITE:
            continue
        color[start] = GRAY
        path: list[str] = [start]
        # Iterators (not lists): a `break` into a descended child must
        # resume where it left off, not restart the sibling scan.
        stack: list[tuple[str, Any]] = [(start, iter(config.model_configs[start].fallback_models or []))]
        while stack:
            node, successors = stack[-1]
            descended = False
            for nxt in successors:
                if nxt not in color:
                    continue  # unknown name — reported by the caller
                if color[nxt] == GRAY:
                    cycle = path[path.index(nxt) :] + [nxt] if nxt in path else [nxt, node]
                    key = frozenset(cycle)
                    if key not in reported:
                        reported.add(key)
                        message = f"Model fallback cycle detected: {' -> '.join(cycle)}"
                        log.warning(message)
                        messages.append(message)
                elif color[nxt] == WHITE:
                    color[nxt] = GRAY
                    path.append(nxt)
                    stack.append((nxt, iter(config.model_configs[nxt].fallback_models or [])))
                    descended = True
                    break
            if not descended:
                color[node] = BLACK
                stack.pop()
                if path and path[-1] == node:
                    path.pop()
    return messages
