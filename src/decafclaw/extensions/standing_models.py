"""Ambient standing models extension (#1817).

Injects the compact L1 abstracts of designated standing model vault pages
as an always-loaded ``system`` section in the ``HEAD`` slot, so settled
domain facts — fleet topology (which service runs on which VM), core
conventions, operator preferences — are ambient on turn 1 of any
interactive conversation: no embeddings, no search latency, and no
similarity gate that can miss a fact the user's message happens not to
echo.

Standing pages are curated under ``agent/pages/standing/`` (convention)
and selected via ``memory.standing_models`` — a list of vault-relative
page paths or glob patterns. Each matched page contributes its L1
abstract (a ``> tl;dr:`` blockquote, then a named overview section, then
the first paragraph — the same extraction tapered retrieval uses, #1815),
not its full body; the full L2 body stays one ``vault_read`` away. The
combined block is capped at ``memory.standing_models_max_tokens``
(default 400): an L1 routing card, not a manual.

``system`` role by design (same posture as the vault guide, #592): these
are the user's own curated ground truth, and the goal is reliable
enforcement. HEAD contributions are not archived; the same prefix replays
each turn (#1117). Pages are read fresh every turn, so a ``dream`` update
or user edit reaches the next turn — at the cost of one provider cache
miss on the turn after the change.

Fail-open: an empty list, missing pages, or read errors yield no
contribution. Skipped for heartbeat / scheduled / child-agent turns (the
same skip rule as the vault guide).
"""

from __future__ import annotations

import logging
from pathlib import Path, PurePath
from typing import Any

from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.prompts import wrap_xml
from decafclaw.util import estimate_tokens

from . import BaseExtension, ContextContribution, ContextSlot, register_extension_type

log = logging.getLogger(__name__)

# Banner rendered above the standing model abstracts. Tells the agent the
# block is ambient ground truth (not user text) and how to pull full bodies.
STANDING_MODELS_BANNER = (
    "[Ambient standing models — pre-compiled ground truth for settled domain "
    "facts, injected without retrieval. These are L1 abstracts; call vault_read "
    "with a page path for the full body.]"
)

_TRUNCATION_MARKER = "\n\n[standing models truncated — call vault_read for full pages]"


class StandingModelsExtension(BaseExtension):
    """Inject ambient standing model abstracts as a HEAD system message."""

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="standing_models")
        self.options = options or {}
        self.config = config

    def enable(self, bus: EventBus) -> list[str]:
        self.disable(bus)
        self.subscription_ids = [bus.subscribe(TurnLifecycle.PRE_COMPOSE, self.pre_compose_hook)]
        return self.subscription_ids

    async def pre_compose_hook(self, ctx: Any, user_message: str = "", history: list | None = None):
        try:
            return self._contribute(ctx)
        except Exception:
            log.warning("Standing models injection failed", exc_info=True)
            return None

    def _contribute(self, ctx: Any):
        from decafclaw.agents import is_specialist
        from decafclaw.context_types import ComposerMode, SourceEntry

        config = getattr(ctx, "config", None) or self.config
        mode = getattr(getattr(ctx, "composer", None), "mode", ComposerMode.INTERACTIVE)
        profile = getattr(ctx, "agent_profile", None)
        specialist = is_specialist(ctx)
        if mode.is_skip and not specialist:
            return None

        # Specialist turns bypass the global config list (#2299): only the
        # profile's own standing models are ambient. An empty profile list
        # means no standing-model block at all, not a fallback to global.
        if specialist:
            patterns = list(getattr(profile, "standing_models", None) or [])
        else:
            patterns = list(config.standing_models or [])
        if not patterns:
            return None

        max_tokens = int(config.standing_models_max_tokens or 0)
        if max_tokens <= 0:
            return None

        vault_root = Path(config.vault_root).resolve()
        pages = _resolve_standing_pages(vault_root, patterns)
        if not pages:
            return None

        blocks: list[str] = []
        included: list[str] = []
        for page in pages:
            excerpt = _read_page_abstract(page)
            if not excerpt:
                continue
            rel = str(page.relative_to(vault_root))
            blocks.append(f"### {rel}\n{excerpt}")
            included.append(rel)

        if not blocks:
            return None

        body = STANDING_MODELS_BANNER + "\n\n" + "\n\n".join(blocks)
        truncated = 0
        text = wrap_xml("standing_models", body)
        if estimate_tokens(text) > max_tokens:
            # Budget the body so the WRAPPED text fits: keep the wrapper
            # overhead and the truncation marker inside max_tokens.
            overhead = len(text) - len(body)
            char_budget = max(0, max_tokens * 4 - len(_TRUNCATION_MARKER) - overhead)
            full_len = len(body)
            body = body[:char_budget].rstrip() + _TRUNCATION_MARKER
            text = wrap_xml("standing_models", body)
            truncated = 1
            log.warning(
                "standing models block exceeds memory.standing_models_max_tokens=%d; truncated from %d chars",
                max_tokens,
                full_len,
            )
        return ContextContribution(
            slot=ContextSlot.HEAD,
            messages=[{"role": "system", "content": text}],
            source_entry=SourceEntry(
                source="standing_models",
                tokens_estimated=estimate_tokens(text),
                items_included=len(blocks),
                items_truncated=truncated,
                details={"pages": included},
            ),
        )


def _resolve_standing_pages(vault_root: Path, patterns: list[str]) -> list[Path]:
    """Resolve configured patterns to existing vault page files.

    Each entry is a vault-relative page path or glob pattern (e.g.
    ``agent/pages/standing/*.md``). Entries that are absolute or escape the
    vault root are rejected with a warning; matches are deduplicated by
    resolved path and returned sorted, so injection order is deterministic
    regardless of config order.
    """
    found: dict[str, Path] = {}
    for raw in patterns:
        pattern = str(raw).strip()
        if not pattern:
            continue
        pure = PurePath(pattern)
        if ".." in pure.parts or pattern.startswith("/") or pure.is_absolute():
            log.warning("standing_models entry %r is not vault-relative; skipping", pattern)
            continue
        try:
            matches = sorted(vault_root.glob(pattern))
        except (OSError, ValueError) as exc:
            log.warning("standing_models pattern %r failed to expand: %s", pattern, exc)
            continue
        for match in matches:
            try:
                resolved = match.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(vault_root) or not resolved.is_file():
                continue
            found[str(resolved)] = resolved
    return [found[key] for key in sorted(found)]


def _read_page_abstract(page: Path) -> str:
    """Return the page's L1 abstract, or "" when it carries nothing usable.

    Reuses the tapered-retrieval extraction (#1815): ``> tl;dr:``
    blockquote first, then a named overview section, then the first
    non-heading paragraph.
    """
    try:
        text = page.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("standing model page %s could not be read: %s", page.name, exc)
        return ""
    # Same-package import; deferred to keep the extension import graph flat.
    from decafclaw.memory_context import _extract_tapered_excerpt

    return _extract_tapered_excerpt(text)


register_extension_type("standing_models", StandingModelsExtension, default_enabled=True)
