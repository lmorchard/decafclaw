"""Proactive vault retrieval core extension (#1489).

Moves semantic vault retrieval (#301, #1048, #1157) out of
``ContextComposer`` into a ``PRE_COMPOSE`` contribution. The extension
queries ``embeddings.db`` through ``memory_context.retrieve_memory_context``,
scores candidates with the configured relevance weights, filters pages the
conversation already surfaced, trims to the turn's token budget, and returns a
``WORKING_MEMORY`` ``ContextContribution`` holding the ``vault_retrieval``
block. The block reaches the provider for the current turn only and is never
archived (#1574).

Retrieval runs on every interactive turn unless
``ctx.skip_vault_retrieval`` is set. Modes (``vault_retrieval.mode``):

- ``always`` — scored full-body candidates (default, back-compatible).
- ``headlines`` — title + summary + score only; the model pulls bodies with
  ``vault_read``.
- ``tapered`` — L0 summary + L1 abstract for the top candidates, L0
  headlines for the rest; the model pulls full bodies with ``vault_read``
  (#1815).
- ``on_demand`` — no injection; the model drives ``vault_search`` /
  ``vault_read`` itself. A skipped source entry still reaches diagnostics.

The composer owns the fixed-cost accounting and publishes the remaining
dynamic budget on ``ComposerState.dynamic_token_budget``; the extension trims
retrieval to it, falling back to ``vault_retrieval.max_tokens`` when the model
window is unknown.

Side effects the extension owns: the ``vault_retrieval`` UI event, retrieval
telemetry (``retrieval_event``), and the per-conversation injected-path set
that suppresses repeats. ``ctx.composer.last_retrieved_context_text`` and
``last_memory_results`` carry the results to the composer's ``ComposedContext``
for reflection and the Context Inspector.

Disabled (``extensions.vault_retrieval.enabled: false``) leaves the agent with
manual ``vault_search`` / ``vault_read`` tools and no proactive injection.
Fail-open: retrieval, scoring, formatting, telemetry, and the publish all log
and degrade instead of failing the turn.

Hard retraction (#2663): candidates whose page carries ``retracted: true``
frontmatter are withdrawn from proactive injection (telemetry drop_reason
``retracted``); claim-level forgetting lives in ``agent/retractions.jsonl``
and is consulted by ``dream`` (see ``skills/vault/_retraction.py``).

There is no in-memory retrieval cache: every turn queries ``embeddings.db``
through the retrieval provider, so a vault write needs no cache invalidation
hook (the issue's optional ``ON_VAULT_WRITE`` subscription).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AbstractSet
from datetime import datetime
from pathlib import Path
from typing import Any

from decafclaw.config_types import RetrievalMode
from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.frontmatter import parse_frontmatter
from decafclaw.memory_context import (
    _trim_to_token_budget,
    format_memory_context,
    format_memory_headlines,
    format_memory_tapered,
    get_already_retrieved_paths,
    retrieve_memory_context,
)
from decafclaw.util import estimate_tokens

from . import BaseExtension, ContextContribution, ContextSlot, provenance_excerpt, register_extension_type

log = logging.getLogger(__name__)


def resolve_retrieval_mode(config: Any, raw: Any = None) -> RetrievalMode:
    """Validate a retrieval mode; unknown values fall back to always."""
    if raw is None:
        raw = getattr(getattr(config, "vault_retrieval", None), "mode", None) or RetrievalMode.ALWAYS
    try:
        return RetrievalMode(raw)
    except ValueError:
        log.warning("Unknown vault_retrieval.mode %r; falling back to 'always'", raw)
        return RetrievalMode.ALWAYS


def score_candidates(candidates: list[dict], config: Any) -> list[dict]:
    """Score candidates by relevance, then order ties by structural importance.

    The threshold-bearing ``composite_score`` is similarity + recency only,
    renormalized over their configured sum. Importance is deliberately not in
    that sum: a global structural prior may reorder equally relevant
    candidates, but must not push a below-threshold candidate into context
    (#1713). Renormalizing keeps ``min_composite_score`` comparable after the
    importance term was removed.

    Hybrid candidates (#1816) carry ``rrf_score_normalized`` from reciprocal
    rank fusion. That fused rank is authoritative: re-scoring by cosine
    similarity would undo the lexical boost, so their composite score is the
    normalized RRF value and recency/importance only break ties.
    """
    relevance = config.relevance
    now = datetime.now()
    weight_sum = relevance.w_similarity + relevance.w_recency
    if weight_sum > 0:
        w_similarity = relevance.w_similarity / weight_sum
        w_recency = relevance.w_recency / weight_sum
    else:
        w_similarity = 0.0
        w_recency = 0.0

    for c in candidates:
        similarity = min(1.0, max(0.0, c.get("similarity", 0.0)))

        modified_at = c.get("modified_at", "")
        if modified_at:
            try:
                mod_time = datetime.fromisoformat(modified_at)
                hours = max(0.0, (now - mod_time).total_seconds() / 3600)
                recency = min(1.0, max(0.0, relevance.recency_decay_rate**hours))
            except (ValueError, TypeError):
                recency = 0.5
        else:
            recency = 0.5

        importance = min(1.0, max(0.0, c.get("importance", 0.5)))

        c["recency"] = recency
        c["importance"] = importance
        if c.get("rrf_score_normalized") is not None:
            c["composite_score"] = min(1.0, max(0.0, float(c["rrf_score_normalized"])))
        else:
            c["composite_score"] = w_similarity * similarity + w_recency * recency

    candidates.sort(
        key=lambda c: (
            c.get("composite_score", 0.0),
            c.get("importance", 0.0),
            c.get("recency", 0.0),
        ),
        reverse=True,
    )
    return candidates


def _is_retracted_page(config: Any, file_path: str) -> bool:
    """True when a vault page is marked ``retracted: true`` in frontmatter.

    Hard retraction / forget (#2663): a page a human or the agent has
    withdrawn from knowledge is suppressed from proactive retrieval
    injection. Fail-open — a missing, unreadable, or unparseable page is
    treated as *not* retracted, so a transient error never silently hides a
    healthy page; exclusion requires an explicit frontmatter marker.
    """
    if not file_path:
        return False
    vault_root = getattr(config, "vault_root", None)
    if vault_root is None:
        return False
    try:
        full_path = Path(vault_root) / file_path
        if not full_path.is_file():
            return False
        text = full_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        log.debug("Retraction check failed for %s; treating as not retracted", file_path, exc_info=True)
        return False
    metadata, _ = parse_frontmatter(text)
    value = metadata.get("retracted")
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def retracted_candidate_paths(config: Any, candidates: list[dict]) -> set[str]:
    """Return the ``file_path`` values whose page is marked retracted.

    Reads each candidate's frontmatter once (memoized per path) so the
    per-turn retrieval cost stays bounded. Used by ``VaultRetrievalExtension``
    to exclude hard-retracted pages from injection (#2663).
    """
    cache: dict[str, bool] = {}
    retracted: set[str] = set()
    for c in candidates:
        path = c.get("file_path", "")
        if not path:
            continue
        if path not in cache:
            cache[path] = _is_retracted_page(config, path)
        if cache[path]:
            retracted.add(path)
    return retracted


def _empty_drop_reason(all_scored: list[dict], retracted_paths: set[str]) -> str:
    """Coarse drop reason for the nothing-survived branch (#2663).

    ``"retracted"`` when every scored candidate was withdrawn by hard
    retraction, else the historical ``"already_injected"`` summary.
    """
    if all_scored and all(r.get("file_path", "") in retracted_paths for r in all_scored):
        return "retracted"
    return "already_injected"


class VaultRetrievalExtension(BaseExtension):
    """Inject scored proactive vault retrieval as a WORKING_MEMORY contribution."""

    # Local embedding plus SQLite query; the shared 300 ms collector bound is
    # too tight for the first call that loads the embedding model. A cold or
    # recycled fastembed worker adds ~5.1-5.5 s (process spawn + ONNX load +
    # query embed + hybrid search + graph expansion), so this bound carries
    # head-room for that cold path instead of dropping retrieval on turns
    # after idle (#2651).
    pre_compose_timeout = 10.0

    # Trims to the dynamic pool, so the composer runs this hook after fixed
    # contributions are charged and the budget is published (#1365).
    consumes_dynamic_budget = True

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="vault_retrieval")
        self.options = options or {}
        self.config = config

    def enable(self, bus: EventBus) -> list[str]:
        self.disable(bus)
        self.subscription_ids = [bus.subscribe(TurnLifecycle.PRE_COMPOSE, self.pre_compose_hook)]
        return self.subscription_ids

    def _option(self, config: Any, name: str, default: Any) -> Any:
        if name in self.options:
            return self.options[name]
        return getattr(getattr(config, "vault_retrieval", None), name, default)

    async def pre_compose_hook(
        self,
        ctx: Any,
        user_message: str = "",
        history: list | None = None,
    ) -> ContextContribution | None:
        """Retrieve and format vault context; fail open on any error."""
        try:
            return await self._contribution(ctx, user_message, history)
        except Exception:
            log.warning("Vault retrieval injection failed", exc_info=True)
            self._clear_turn_state(ctx)
            return None

    async def _contribution(
        self,
        ctx: Any,
        user_message: str,
        history: list | None,
    ) -> ContextContribution | None:
        config = getattr(ctx, "config", None) or self.config
        self._clear_turn_state(ctx)

        if not self.is_enabled_for_turn(ctx):
            return None

        retrieval_mode = resolve_retrieval_mode(config, self._option(config, "mode", RetrievalMode.ALWAYS))
        if retrieval_mode == RetrievalMode.ON_DEMAND:
            return ContextContribution(
                slot=ContextSlot.WORKING_MEMORY,
                messages=[],
                source_entry=self._source_entry(
                    tokens=0,
                    included=0,
                    truncated=0,
                    details={"mode": retrieval_mode, "injection_skipped": True},
                ),
            )

        results = await retrieve_memory_context(config, user_message)
        if not results:
            return ContextContribution(
                slot=ContextSlot.WORKING_MEMORY,
                messages=[],
                source_entry=self._source_entry(
                    tokens=0,
                    included=0,
                    truncated=0,
                    details={"mode": retrieval_mode, "injection_skipped": True},
                ),
            )

        budget = getattr(getattr(ctx, "composer", None), "dynamic_token_budget", None)
        if budget is None:
            budget = self._option(config, "max_tokens", 4000)
        score_threshold = config.relevance.min_composite_score

        # Score the full pool before dedupe so suppressed candidates remain
        # observable in retrieval telemetry (#197, #1157).
        all_scored = score_candidates(list(results), config)
        total_candidates = len(all_scored)

        composer_state = getattr(ctx, "composer", None)
        already_injected = get_already_retrieved_paths(history) if history is not None else set()
        already_injected |= set(getattr(composer_state, "injected_paths", set()))
        # Hard retraction (#2663): pages whose frontmatter carries
        # ``retracted: true`` are withdrawn from proactive injection. The
        # frontmatter reads run off the event loop and fail open, so a
        # transient error never hides a healthy page.
        retracted_paths = await asyncio.to_thread(retracted_candidate_paths, config, all_scored)
        blocked = already_injected | retracted_paths
        results = [r for r in all_scored if r.get("file_path", "") not in blocked]
        suppressed = total_candidates - len(results)
        if suppressed:
            log.debug("Memory context: suppressed %d already-injected/retracted candidates", suppressed)

        if not results:
            await self._publish_retrieval_telemetry(
                ctx,
                all_scored=all_scored,
                survived_paths=set(),
                already_injected=already_injected,
                score_threshold=score_threshold,
                retracted_paths=retracted_paths,
            )
            return ContextContribution(
                slot=ContextSlot.WORKING_MEMORY,
                messages=[],
                source_entry=self._source_entry(
                    tokens=0,
                    included=0,
                    truncated=suppressed,
                    details={
                        "mode": retrieval_mode,
                        "injection_skipped": True,
                        "drop_reason": _empty_drop_reason(all_scored, retracted_paths),
                        "suppressed": suppressed,
                        "candidates_considered": total_candidates,
                        "token_budget": budget,
                        "budget_source": "dynamic"
                        if getattr(composer_state, "dynamic_token_budget", None) is not None
                        else "fixed",
                    },
                ),
            )

        results = [r for r in results if r.get("composite_score", 0) >= score_threshold]

        max_results = self._option(config, "max_results", 5)
        if max_results and max_results > 0:
            results = results[:max_results]

        if budget <= 0:
            results = []
        else:
            results = _trim_to_token_budget(results, budget)

        await self._publish_retrieval_telemetry(
            ctx,
            all_scored=all_scored,
            survived_paths={r.get("file_path", "") for r in results},
            already_injected=already_injected,
            score_threshold=score_threshold,
            retracted_paths=retracted_paths,
        )

        if not results:
            return ContextContribution(
                slot=ContextSlot.WORKING_MEMORY,
                messages=[],
                source_entry=self._source_entry(
                    tokens=0,
                    included=0,
                    truncated=total_candidates,
                    details={
                        "mode": retrieval_mode,
                        "injection_skipped": True,
                        "token_budget": budget,
                        "budget_source": "dynamic"
                        if getattr(composer_state, "dynamic_token_budget", None) is not None
                        else "fixed",
                    },
                ),
            )

        for r in results:
            r["tokens_estimated"] = estimate_tokens(r.get("entry_text", ""))

        if retrieval_mode == RetrievalMode.TAPERED:
            retrieval_config = getattr(config, "vault_retrieval", None)
            max_summary_chars = self.options.get("tapered_summary_max_chars")
            if max_summary_chars is None:
                max_summary_chars = self.options.get("headline_summary_max_chars")
            if max_summary_chars is None:
                max_summary_chars = getattr(retrieval_config, "tapered_summary_max_chars", 140)
            top_n_detailed = self.options.get(
                "top_n_detailed",
                getattr(retrieval_config, "tapered_top_n_detailed", 1),
            )
            formatted = format_memory_tapered(
                results,
                top_n_detailed=int(top_n_detailed),
                max_summary_chars=int(max_summary_chars),
            )
        elif retrieval_mode == RetrievalMode.HEADLINES:
            formatted = format_memory_headlines(
                results,
                max_summary_chars=self._option(config, "headline_summary_max_chars", 200),
            )
        else:
            formatted = format_memory_context(results)

        msg: dict = {"role": "vault_retrieval", "content": formatted}
        msg["file_paths"] = [r.get("file_path", "") for r in results if r.get("file_path")]

        if results and self._option(config, "show_in_ui", True):
            await ctx.publish("vault_retrieval", text=formatted, results=results)

        # Record the injection only after the publish, so a cancellation
        # cannot suppress pages that were never delivered.
        if composer_state is not None:
            for r in results:
                path = r.get("file_path", "")
                if path:
                    composer_state.injected_paths.add(path)
            composer_state.last_retrieved_context_text = formatted
            composer_state.last_memory_results = results

        top_score = results[0].get("composite_score", 0)
        min_score = results[-1].get("composite_score", 0)
        return ContextContribution(
            slot=ContextSlot.WORKING_MEMORY,
            messages=[msg],
            source_entry=self._source_entry(
                tokens=estimate_tokens(formatted),
                included=len(results),
                truncated=total_candidates - len(results),
                details={
                    "mode": retrieval_mode,
                    "injection_skipped": False,
                    "top_score": round(top_score, 3),
                    "min_score": round(min_score, 3),
                    "candidates_considered": total_candidates,
                    "token_budget": budget,
                    "budget_source": "dynamic"
                    if getattr(composer_state, "dynamic_token_budget", None) is not None
                    else "fixed",
                },
            ),
            provenance={
                "vault": [
                    {
                        "page": r.get("file_path", ""),
                        "score": round(r.get("composite_score", 0.0), 3),
                        "excerpt": provenance_excerpt(r.get("summary") or r.get("entry_text", "")),
                    }
                    for r in results
                ]
            },
        )

    @staticmethod
    def _clear_turn_state(ctx: Any) -> None:
        composer_state = getattr(ctx, "composer", None)
        if composer_state is None:
            return
        composer_state.last_retrieved_context_text = ""
        composer_state.last_memory_results = []

    @staticmethod
    def _source_entry(*, tokens: int, included: int, truncated: int, details: dict) -> Any:
        from decafclaw.context_types import SourceEntry

        return SourceEntry(
            source="memory",
            tokens_estimated=tokens,
            items_included=included,
            items_truncated=truncated,
            details=details,
        )

    @staticmethod
    async def _publish_retrieval_telemetry(
        ctx: Any,
        all_scored: list[dict],
        survived_paths: set[str],
        already_injected: set[str],
        score_threshold: float,
        retracted_paths: AbstractSet[str] = frozenset(),
    ) -> None:
        """Publish the full scored candidate list tagged with include/drop verdicts."""
        try:
            candidates_payload = []
            for c in all_scored:
                path = c.get("file_path", "")
                included = path in survived_paths
                if included:
                    drop_reason = None
                elif path in retracted_paths:
                    drop_reason = "retracted"
                elif path in already_injected:
                    drop_reason = "already_injected"
                elif c.get("composite_score", 0) < score_threshold:
                    drop_reason = "score"
                else:
                    drop_reason = "budget"
                candidates_payload.append(
                    {
                        "file_path": path,
                        "source_type": c.get("source_type", ""),
                        "similarity": c.get("similarity", 0.0),
                        "recency": c.get("recency", 0.0),
                        "importance": c.get("importance", 0.0),
                        "composite_score": c.get("composite_score", 0.0),
                        "rrf_score": c.get("rrf_score"),
                        "vector_rank": c.get("vector_rank"),
                        "fts_rank": c.get("fts_rank"),
                        "included": included,
                        "drop_reason": drop_reason,
                    }
                )
            await ctx.publish("retrieval_event", conv_id=ctx.conv_id, candidates=candidates_payload)
        except Exception as exc:  # fail-open telemetry
            log.debug("Retrieval telemetry emit failed: %s", exc)


register_extension_type("vault_retrieval", VaultRetrievalExtension, default_enabled=True)
