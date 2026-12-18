"""Iterative multi-phase deep research pipeline with citations (#2619).

``web_research(query, mode)`` turns one research question into a cited
Markdown report through DecafClaw's own LLM router (``call_llm`` +
``model_configs``):

1. **URL prefetch** — URLs in the question are fetched and analyzed up front;
   their extracted links seed the first iteration.
2. **Planning** — an LLM pass formulates the research objective,
   dependency-ordered sub-questions, a ``complexity`` rating (bounding report
   length and target citations, independent of ``mode``), and search queries.
3. **Search -> fetch -> analyze loop** — queries run against the configured
   providers (#2617); unseen top URLs are fetched (#2618 fetch tiers, skipped
   when inline search passages suffice); a per-page content analyst extracts
   claims, a 2-3 sentence summary, relevance/reliability scores, and
   follow-up links validated against a per-page candidate allowlist. From
   ``balanced`` up, links are aggregated across pages (frequency x parent
   quality) for a bounded second-hop pass. Gap evaluation refines queries
   between iterations (skipped on the final one), and iteration-1 failure
   rates above configured thresholds abort with an insufficient-data error.
4. **Outline & cited writing** — low-quality sources are filtered, summaries
   are fitted to a token budget, and an outliner assigns sections. Each
   analyzed source carries a short opaque ID; only outline-cited sources get
   full text in the Writer prompt, which must cite with ``[id]`` tokens.
   Post-processing rewrites tokens into numbered ``[1]``/``[2]`` citations
   plus a ``## Sources`` section.
5. **Verification judge (``deep`` only)** — scores the draft against the
   analyzed sources and triggers up to 2 revision passes.

Progress streams via ``tool_status`` events. ``mode`` (``fast``/``balanced``/
``deep``) sets the work budget (iterations, page fetches, link following,
judge review); ``complexity`` is inferred by Planning and bounds output size.
"""

import asyncio
import logging
import random
import re
import string
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from decafclaw.llm import call_llm
from decafclaw.media import ToolResult
from decafclaw.skills.web_research.convert import html_to_markdown, is_pdf, pdf_to_text
from decafclaw.skills.web_research.fetch import FetchConfig, FetchError, fetch_page
from decafclaw.skills.web_research.llm_extract import MAX_LLM_CONTENT_CHARS, ExtractionError, parse_llm_json
from decafclaw.skills.web_research.providers import (
    SearchOptions,
    SearchProviderError,
    SearchResult,
    _url_key,
    rrf_merge,
)

if TYPE_CHECKING:
    from decafclaw.context import Context
    from decafclaw.skills.web_research.tools import SkillConfig

log = logging.getLogger(__name__)

_ID_ALPHABET = string.ascii_lowercase + string.digits
_URL_RE = re.compile(r"https?://[^\s<>\"')\]}]+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"\[[a-z0-9]{6}\]")

# Fetch concurrency within one iteration (bounded fan-out per phase).
_FETCH_CONCURRENCY = 4
# Per-source text cap in the Writer prompt (the outline fits summaries in a
# separate, configurable budget).
_WRITER_SOURCE_CHARS = 12_000
# Candidate follow-up links shown to the analyst per page.
_MAX_ALLOWLIST = 12
# Query cap for the planning phase (search fan-out is per-query).
_MAX_PLAN_QUERIES = 6
_MAX_SUB_QUESTIONS = 8


@dataclass(frozen=True)
class ModeBudget:
    """Work budget one ``mode`` buys: iterations, fetches, link hops, judge."""

    iterations: int
    fetches_per_iteration: int
    followup_links: int
    judge: bool
    search_depth: str


# ``mode`` controls the work budget; Planning infers ``complexity``
# independently so deep mode on a simple lookup still produces a short report.
MODE_BUDGETS: dict[str, ModeBudget] = {
    "fast": ModeBudget(iterations=1, fetches_per_iteration=3, followup_links=0, judge=False, search_depth="lite"),
    "balanced": ModeBudget(
        iterations=3, fetches_per_iteration=4, followup_links=3, judge=False, search_depth="balanced"
    ),
    "deep": ModeBudget(iterations=5, fetches_per_iteration=5, followup_links=4, judge=True, search_depth="deep"),
}

# complexity -> (max report words, target citation count)
COMPLEXITY_BUDGETS: dict[str, tuple[int, int]] = {
    "simple": (300, 3),
    "moderate": (600, 6),
    "complex": (1000, 10),
}

_LEVEL_SCORE = {"low": 0, "medium": 1, "high": 2}


class ResearchError(Exception):
    """A pipeline phase produced no usable LLM output."""


@dataclass
class SourceRecord:
    """One analyzed source: provenance plus the analyst's verdict."""

    url: str
    title: str = ""
    text: str = ""
    summary: str = ""
    claims: list[str] = field(default_factory=list)
    relevance: str = "medium"
    reliability: str = "medium"
    fetched: bool = True
    # Origin: "prefetch" (URL from the question), "search", or "followup".
    seed: str = "search"
    source_id: str = ""

    @property
    def quality(self) -> int:
        """0..6 rank score used for ordering and link-vote weighting."""
        return 2 * _LEVEL_SCORE.get(self.relevance, 1) + _LEVEL_SCORE.get(self.reliability, 1)


@dataclass
class ResearchPlan:
    """Planning output: objective, sub-questions, complexity, queries."""

    objective: str = ""
    sub_questions: list[str] = field(default_factory=list)
    complexity: str = "moderate"
    queries: list[str] = field(default_factory=list)


@dataclass
class JudgeVerdict:
    """Verification judge output (deep mode)."""

    verdict: str = "pass"
    factual_fidelity: str = ""
    citation_fidelity: str = ""
    issues: list[str] = field(default_factory=list)


# -- Pure helpers ----------------------------------------------------------------


def split_query_urls(query: str) -> tuple[list[str], str]:
    """Extract http(s) URLs from ``query``; return ``(urls, text_without_them)``.

    URLs are deduplicated (first-seen order) and stripped from the search
    text so providers are not asked to "search" for a known URL.
    """
    query = query or ""
    found = _URL_RE.findall(query)
    if not found:
        return [], query.strip()
    urls = list(dict.fromkeys(url.rstrip(".,;:!?") for url in found if url.rstrip(".,;:!?")))
    stripped = re.sub(r"\s+", " ", _URL_RE.sub(" ", query)).strip()
    return urls, stripped


def new_source_id(taken: set[str]) -> str:
    """Mint a short opaque 6-char ``[a-z0-9]`` ID not in ``taken``.

    The ID is added to ``taken`` (callers pass their run-wide set), so the
    Writer cites opaque tokens while the tool maps them back to URLs.
    """
    while True:
        candidate = "".join(random.choices(_ID_ALPHABET, k=6))
        if candidate not in taken:
            taken.add(candidate)
            return candidate


def _level(value: Any) -> str:
    return value if value in _LEVEL_SCORE else "medium"


def validate_followup_links(entries: Any, links: list[dict]) -> list[str]:
    """Post-validate analyst follow-up picks against the page's link allowlist.

    Entries may be allowlist indices (``"0"`` or ``0``) or exact URLs. Anything
    that does not resolve to an allowlisted URL is dropped — the analyst cannot
    invent URLs. Returns canonical allowlist URLs, deduplicated, first-valid order.
    """
    if not isinstance(entries, list) or not links:
        return []
    ordered_urls = [str(link["url"]) for link in links if isinstance(link, dict) and link.get("url")]
    by_key = {_url_key(url): url for url in ordered_urls}
    validated: list[str] = []
    for entry in entries:
        if not isinstance(entry, (str, int)) or isinstance(entry, bool):
            continue
        text = str(entry).strip()
        url: str | None = None
        if re.fullmatch(r"\d{1,3}", text):
            index = int(text)
            if 0 <= index < len(ordered_urls):
                url = ordered_urls[index]
        else:
            url = by_key.get(_url_key(text))
            if url is None:
                log.info("web_research: dropping invented follow-up URL %r (not in page allowlist)", text)
        if url and url not in validated:
            validated.append(url)
    return validated


def rewrite_citations(text: str, sources: list[SourceRecord]) -> tuple[str, list[dict]]:
    """Deterministically rewrite ``[id]`` tokens into numbered citations.

    Tokens are numbered by first appearance in ``text``; only IDs present in
    ``sources`` are rewritten (unknown tokens stay verbatim). When at least
    one source was cited, a ``## Sources`` section is appended mapping each
    number to ``[title](url)``. Returns ``(final_text, citations)`` where
    ``citations`` is ``[{"number", "id", "url", "title"}, ...]`` in citation
    order — the verified citation-to-URL mapping.
    """
    by_id = {s.source_id: s for s in sources if s.source_id}
    numbers: dict[str, int] = {}

    def _replace(match: re.Match) -> str:
        source_id = match.group(0)[1:-1]
        if source_id not in by_id:
            return match.group(0)
        if source_id not in numbers:
            numbers[source_id] = len(numbers) + 1
        return f"[{numbers[source_id]}]"

    rewritten = _TOKEN_RE.sub(_replace, text)
    citations = [
        {"number": number, "id": source_id, "url": by_id[source_id].url, "title": by_id[source_id].title}
        for source_id, number in sorted(numbers.items(), key=lambda kv: kv[1])
    ]
    if citations:
        lines = [f"{c['number']}. [{c['title'] or c['url']}]({c['url']})" for c in citations]
        rewritten = rewritten.rstrip() + "\n\n## Sources\n\n" + "\n".join(lines) + "\n"
    return rewritten, citations


def select_followups(votes: dict[str, dict], limit: int) -> list[str]:
    """Rank aggregated link votes: frequency x mean parent quality.

    Each vote entry is ``{"url", "count", "quality_sum"}``; a candidate's
    score is ``count * (quality_sum / count)`` (total parent quality), so both
    how often a link is picked and how trustworthy its pickers are count.
    Ties break toward more votes, then discovery order. Returns at most
    ``limit`` URLs.
    """
    if limit <= 0:
        return []

    def score(entry: dict) -> float:
        count = entry["count"]
        return count * (entry["quality_sum"] / count) if count else 0.0

    ranked = sorted(votes.values(), key=lambda entry: (score(entry), entry["count"]), reverse=True)
    return [str(entry["url"]) for entry in ranked[:limit]]


# -- LLM phases ------------------------------------------------------------------

_PLANNER_SYSTEM = (
    "You are a research planner for a web research assistant. Given a research "
    "question, respond with raw JSON only (no prose, no fences) shaped exactly as:\n"
    '{"objective": str, "sub_questions": [str], "complexity": "simple"|"moderate'
    '"|complex", "queries": [str]}\n'
    "Rules:\n"
    "- objective: one sentence stating the research goal.\n"
    "- sub_questions: 2-5 dependency-ordered questions whose answers compose the final report.\n"
    "- complexity: rate how hard the question is to answer well. This bounds report length "
    "and target citations, not effort — a simple factual lookup stays simple even in deep mode.\n"
    "- queries: 2-4 diverse web search queries phrased as search keywords, not sentences."
)

_ANALYST_SYSTEM = (
    "You are a content analyst for a web research assistant. Given page content and a "
    "research question, respond with raw JSON only shaped exactly as:\n"
    '{"summary": str, "claims": [str], "relevance": "low"|"medium"|"high", '
    '"reliability": "low"|"medium"|"high", "followup_links": [str]}\n'
    "Rules:\n"
    "- summary: 2-3 sentences on what this page contributes to the research question.\n"
    "- claims: only query-relevant factual claims the page actually supports; never invent.\n"
    "- relevance/reliability: how on-topic and how trustworthy the page is for the question.\n"
    '- followup_links: at most 3 links worth reading next, given ONLY as indices ("0") or '
    "exact URLs from the provided candidate allowlist; empty list if none. Never invent URLs."
)

_GAP_SYSTEM = (
    "You are a research gap evaluator for a web research assistant. Given sub-questions "
    "and the summaries collected so far, respond with raw JSON only shaped exactly as:\n"
    '{"covered": [str], "gaps": [str], "queries": [str]}\n'
    "Rules:\n"
    "- covered: sub-questions the collected evidence answers.\n"
    "- gaps: sub-questions still weakly answered or unanswered.\n"
    "- queries: refined search queries targeting the gaps (empty list when coverage is complete)."
)

_OUTLINER_SYSTEM = (
    "You are a report outliner for a web research assistant. Given a research objective "
    "and analyzed sources (each tagged with a short [id]), respond with raw JSON only shaped "
    "exactly as:\n"
    '{"title": str, "sections": [{"heading": str, "points": [str], "sources": [str]}]}\n'
    "Rules:\n"
    "- 2-5 sections covering the objective.\n"
    "- points: terse bullet content for the section.\n"
    "- sources: the short IDs of sources supporting the section; cite only listed IDs."
)

_WRITER_SYSTEM = (
    "You are a report writer for a web research assistant. Write the report in Markdown "
    "following the supplied outline, citing sources ONLY with the provided short IDs as "
    "inline [id] tokens (e.g. [a1b2c3]) — never raw URLs, never your own source list. "
    "Every factual claim carries at least one citation token. Respond with the report "
    "Markdown only."
)

_JUDGE_SYSTEM = (
    "You are a verification judge for a web research assistant. Given a draft report and "
    "the analyzed source material, respond with raw JSON only shaped exactly as:\n"
    '{"verdict": "pass"|"revise", "factual_fidelity": "low"|"medium"|"high", '
    '"citation_fidelity": "low"|"medium"|"high", "issues": [str]}\n'
    "Rules:\n"
    "- verdict: 'revise' only for unsupported claims or major gaps; note them in issues.\n"
    "- issues: each a concrete, actionable correction for the writer (empty when passing)."
)


async def _llm(config: Any, system: str, user: str, model_name: str = "") -> str:
    """One non-streaming completion through DecafClaw's LLM router."""
    kwargs: dict[str, Any] = {"model_name": model_name} if model_name else {}
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    response = await call_llm(config, messages, **kwargs)
    text = (response or {}).get("content") or ""
    if not text.strip():
        raise ResearchError("the LLM returned no content")
    return text


async def _llm_json(config: Any, system: str, user: str, model_name: str = "") -> Any:
    text = await _llm(config, system, user, model_name)
    try:
        return parse_llm_json(text)
    except ExtractionError as exc:
        raise ResearchError(f"the LLM returned unparseable JSON: {exc}") from exc


async def _plan(ctx: "Context", cfg: "SkillConfig", question: str, prefetch_lines: list[str]) -> ResearchPlan:
    user = f"Research question: {question}"
    if prefetch_lines:
        user += "\n\nPages already prefetched from URLs in the question:\n" + "\n".join(prefetch_lines)
    try:
        data = await _llm_json(ctx.config, _PLANNER_SYSTEM, user, cfg.synth_model_name)
    except ResearchError as exc:
        log.warning("web_research: planning failed (%s); using a minimal plan", exc)
        return ResearchPlan(objective=question, complexity="moderate", queries=[question])
    if not isinstance(data, dict):
        return ResearchPlan(objective=question, complexity="moderate", queries=[question])
    raw_complexity = data.get("complexity")
    complexity = (
        raw_complexity if isinstance(raw_complexity, str) and raw_complexity in COMPLEXITY_BUDGETS else "moderate"
    )
    queries = [str(q).strip() for q in data.get("queries") or [] if str(q).strip()][:_MAX_PLAN_QUERIES]
    if not queries:
        queries = [question]
    sub_questions = [str(q).strip() for q in data.get("sub_questions") or [] if str(q).strip()][:_MAX_SUB_QUESTIONS]
    return ResearchPlan(
        objective=str(data.get("objective") or question),
        sub_questions=sub_questions,
        complexity=complexity,
        queries=queries,
    )


async def _search_round(providers: list, queries: list[str], options: SearchOptions) -> tuple[list, int]:
    """Per-query provider fall-through; returns ``(rrf-merged results, failures)``.

    Each query is tried against the providers in order; a query whose every
    provider raises counts as a failure (used by the iteration-1 fail-fast
    thresholds). Successful lists are fused with Reciprocal Rank Fusion.
    """
    if not providers or not queries:
        return [], 0

    async def one(query: str) -> list | None:
        for provider in providers:
            try:
                return await provider.search([query], options)
            except SearchProviderError as exc:
                log.warning("web_research: provider %s failed for %r: %s", provider.name, query, exc)
        return None

    outcomes = await asyncio.gather(*(one(query) for query in queries))
    failed = sum(1 for outcome in outcomes if outcome is None)
    lists = [outcome for outcome in outcomes if outcome is not None]
    return rrf_merge(lists), failed


async def _fetch_text(url: str, fetch_config: FetchConfig) -> tuple[str, str, list[dict]]:
    """Fetch ``url`` and convert it to ``(text, title, links)``."""
    page = await fetch_page(url, fetch_config)
    if is_pdf(page.body, page.content_type):
        text = pdf_to_text(page.body)
        if not text.strip():
            raise FetchError("the PDF contained no extractable text")
        return text, page.title, []
    markdown, title, links = html_to_markdown(page.body.decode("utf-8", errors="replace"), page.url)
    if page.links is not None:
        links = page.links  # Exa supplied links with the text; prefer them.
    return markdown, title or page.title, links


def _analyst_user(
    question: str, objective: str, sub_questions: list[str], url: str, title: str, text: str, links: list[dict]
) -> str:
    parts = [f"Research question: {question}", f"Research objective: {objective}"]
    if sub_questions:
        parts.append("Sub-questions:\n" + "\n".join(f"- {q}" for q in sub_questions))
    parts.append(f"Page: {title or '(untitled)'}\nURL: {url}")
    body = text[:MAX_LLM_CONTENT_CHARS]
    parts.append(f"Page content:\n---\n{body}\n---")
    if links:
        listing = "\n".join(
            f"[{i}] {link.get('url', '')}" + (f" ({link['anchor_text']})" if link.get("anchor_text") else "")
            for i, link in enumerate(links[:_MAX_ALLOWLIST])
            if isinstance(link, dict) and link.get("url")
        )
        if listing:
            parts.append("Candidate follow-up links — cite ONLY by index or exact URL from this allowlist:\n" + listing)
    return "\n\n".join(parts)


async def _analyze_url(
    ctx: "Context",
    cfg: "SkillConfig",
    fetch_config: FetchConfig,
    url: str,
    question: str,
    objective: str,
    sub_questions: list[str],
    source_id: str,
    *,
    inline_text: str = "",
    title_hint: str = "",
) -> tuple[SourceRecord, list[str]] | None:
    """Read one URL (or reuse inline passages) and run the content analyst.

    Returns ``(record, validated_followup_urls)`` or ``None`` when the page
    could not be fetched or analyzed (counted by the fail-fast thresholds).
    """
    if inline_text and len(inline_text) >= cfg.research_inline_min_chars:
        text, title, links, fetched = inline_text, title_hint, [], False
    else:
        try:
            text, title, links = await _fetch_text(url, fetch_config)
        except Exception as exc:  # transport-level failures are expected per page
            log.warning("web_research: fetch failed for %s: %s", url, exc)
            return None
        fetched = True
    try:
        user = _analyst_user(question, objective, sub_questions, url, title or title_hint, text, links)
        data = await _llm_json(ctx.config, _ANALYST_SYSTEM, user, cfg.analyst_model_name)
    except ResearchError as exc:
        log.warning("web_research: analysis failed for %s: %s", url, exc)
        return None
    if not isinstance(data, dict):
        return None
    claims = data.get("claims")
    record = SourceRecord(
        url=url,
        title=title or title_hint,
        text=text,
        summary=str(data.get("summary") or ""),
        claims=[str(c).strip() for c in claims if str(c).strip()] if isinstance(claims, list) else [],
        relevance=_level(data.get("relevance")),
        reliability=_level(data.get("reliability")),
        fetched=fetched,
        source_id=source_id,
    )
    return record, validate_followup_links(data.get("followup_links"), links)


async def _evaluate_gaps(
    ctx: "Context", cfg: "SkillConfig", question: str, plan: ResearchPlan, records: list[SourceRecord]
) -> tuple[list[str], bool]:
    """Coverage check between iterations; returns ``(next_queries, complete)``."""
    summaries = (
        "\n".join(f"- [{r.source_id}] {r.title or r.url}: {r.summary}" for r in records) or "(none collected yet)"
    )
    sub_questions = "\n".join(f"- {q}" for q in plan.sub_questions) or "(none)"
    user = (
        f"Research question: {question}\nResearch objective: {plan.objective}\n"
        f"Sub-questions:\n{sub_questions}\n\nCollected source summaries:\n{summaries}"
    )
    try:
        data = await _llm_json(ctx.config, _GAP_SYSTEM, user, cfg.synth_model_name)
    except ResearchError as exc:
        log.warning("web_research: gap evaluation failed (%s); continuing with prior queries", exc)
        return plan.queries, False
    if not isinstance(data, dict):
        return plan.queries, False
    gaps = [str(g).strip() for g in data.get("gaps") or [] if str(g).strip()]
    queries = [str(q).strip() for q in data.get("queries") or [] if str(q).strip()]
    return (queries or plan.queries), not gaps and not queries


def _build_search_options(cfg: "SkillConfig", budget: ModeBudget) -> SearchOptions:
    return SearchOptions(
        search_depth=budget.search_depth,
        max_results=cfg.max_results,
        max_per_domain=cfg.max_per_domain,
        retries=cfg.max_retries,
        retry_backoff_sec=cfg.retry_backoff_sec,
        timeout_sec=cfg.request_timeout_sec,
    )


async def _build_outline(
    ctx: "Context", cfg: "SkillConfig", plan: ResearchPlan, ranked: list[SourceRecord]
) -> tuple[dict, list[SourceRecord]]:
    """Fit summaries into the token budget, generate the outline, pick cited sources.

    Returns ``(outline, cited_records)`` where ``cited_records`` are the
    ranked sources the outline cites (falling back to the top-citation-budget
    sources when the outline cites none).
    """
    by_id = {r.source_id: r for r in ranked}
    lines: list[str] = []
    fitted: list[SourceRecord] = []
    used = 0
    for record in ranked:
        line = f"[{record.source_id}] {record.title or record.url} — {record.summary or '(no summary)'}"
        if lines and used + len(line) > cfg.research_outline_budget_chars:
            log.info("web_research: outline budget exhausted; %d source(s) left out", len(ranked) - len(fitted))
            break
        lines.append(line)
        used += len(line)
        fitted.append(record)

    words, citations = COMPLEXITY_BUDGETS.get(plan.complexity, COMPLEXITY_BUDGETS["moderate"])
    user = f"Research objective: {plan.objective}\nComplexity: {plan.complexity}.\nAnalyzed sources:\n" + "\n".join(
        lines
    )
    data: Any = None
    try:
        data = await _llm_json(ctx.config, _OUTLINER_SYSTEM, user, cfg.synth_model_name)
    except ResearchError as exc:
        log.warning("web_research: outline generation failed (%s); using a default outline", exc)
    sections = data.get("sections") if isinstance(data, dict) else None
    if not isinstance(sections, list) or not sections:
        top = fitted[: max(1, citations)]
        sections = [{"heading": "Findings", "points": [], "sources": [r.source_id for r in top]}]
        data = {"title": "Research Report", "sections": sections}

    cited_ids: set[str] = set()
    for section in sections:
        if not isinstance(section, dict):
            continue
        for source in section.get("sources") or []:
            if str(source) in by_id:
                cited_ids.add(str(source))
    if not cited_ids:
        cited_ids = {r.source_id for r in fitted[: max(1, citations)]}
    cited = [r for r in fitted if r.source_id in cited_ids]
    return data, cited


async def _write_report(
    ctx: "Context",
    cfg: "SkillConfig",
    plan: ResearchPlan,
    outline: dict,
    cited: list[SourceRecord],
    feedback: list[str] | None = None,
) -> str | None:
    words, citations = COMPLEXITY_BUDGETS.get(plan.complexity, COMPLEXITY_BUDGETS["moderate"])
    section_lines: list[str] = []
    for i, section in enumerate(outline.get("sections") or [], 1):
        if not isinstance(section, dict):
            continue
        heading = str(section.get("heading") or f"Section {i}")
        sources = ", ".join(f"[{s}]" for s in section.get("sources") or [])
        points = "; ".join(str(p) for p in section.get("points") or [])
        line = f"Section {i}: {heading}" + (f" — cite {sources}" if sources else "")
        if points:
            line += f"\n  points: {points}"
        section_lines.append(line)
    source_blocks = []
    for record in cited:
        body = record.text[:_WRITER_SOURCE_CHARS] or record.summary
        source_blocks.append(f"[{record.source_id}] {record.title or record.url} ({record.url})\n{body}")
    user = (
        f"Research objective: {plan.objective}\n"
        f"Complexity: {plan.complexity}. Aim for at most {words} words in the report.\n"
        f"Cite at least {citations} of the listed sources where they support your claims.\n\n"
        f"Outline:\n" + "\n".join(section_lines) + "\n\n"
        "Citable sources (use their [id] tokens inline; never raw URLs):\n\n" + "\n\n".join(source_blocks)
    )
    if feedback:
        user += "\n\nA verification judge flagged these issues in the previous draft — fix them:\n" + "\n".join(
            f"- {item}" for item in feedback
        )
    try:
        return await _llm(ctx.config, _WRITER_SYSTEM, user, cfg.synth_model_name)
    except ResearchError as exc:
        log.warning("web_research: writing failed: %s", exc)
        return None


async def _judge_report(
    ctx: "Context", cfg: "SkillConfig", question: str, draft: str, cited: list[SourceRecord]
) -> JudgeVerdict | None:
    source_blocks = "\n".join(
        f"[{r.source_id}] {r.title or r.url} ({r.url})\nSummary: {r.summary}\nClaims:\n"
        + ("\n".join(f"- {c}" for c in r.claims) or "- (none extracted)")
        for r in cited
    )
    user = f"Research question: {question}\n\nAnalyzed sources:\n{source_blocks}\n\nDraft report:\n---\n{draft}\n---"
    try:
        data = await _llm_json(ctx.config, _JUDGE_SYSTEM, user, cfg.synth_model_name)
    except ResearchError as exc:
        log.warning("web_research: judging failed (%s); keeping the draft", exc)
        return None
    if not isinstance(data, dict):
        return None
    issues = data.get("issues")
    return JudgeVerdict(
        verdict="revise" if data.get("verdict") == "revise" else "pass",
        factual_fidelity=str(data.get("factual_fidelity") or ""),
        citation_fidelity=str(data.get("citation_fidelity") or ""),
        issues=[str(item).strip() for item in issues if str(item).strip()] if isinstance(issues, list) else [],
    )


# -- Orchestration ----------------------------------------------------------------


class _Abort(Exception):
    """Internal signal: stop the pipeline and return ``result`` to the caller."""

    def __init__(self, result: ToolResult) -> None:
        super().__init__(result.text)
        self.result = result


@dataclass
class _RunState:
    """Mutable state shared across the iteration loop."""

    records: list[SourceRecord] = field(default_factory=list)
    seen_keys: set[str] = field(default_factory=set)
    seeded_urls: list[str] = field(default_factory=list)
    pending_followups: list[str] = field(default_factory=list)
    queries_used: list[str] = field(default_factory=list)
    prefetch_lines: list[str] = field(default_factory=list)


async def _status(ctx: "Context", message: str) -> None:
    await ctx.publish("tool_status", tool="web_research", message=message)


async def _prefetch(
    ctx: "Context",
    cfg: "SkillConfig",
    fetch_config: FetchConfig,
    urls: list[str],
    question: str,
    used_ids: set[str],
    state: _RunState,
) -> None:
    """Analyze question URLs up front; record them and seed their links."""
    lines: list[str] = []
    for url in urls:
        source_id = new_source_id(used_ids)
        outcome = await _analyze_url(ctx, cfg, fetch_config, url, question, question, [], source_id)
        if outcome is None:
            continue
        record, followups = outcome
        record.seed = "prefetch"
        state.records.append(record)
        lines.append(f"- [{record.source_id}] {record.title or record.url}: {record.summary}")
        for link in followups:
            if link not in state.seeded_urls:
                state.seeded_urls.append(link)
    state.prefetch_lines = lines


def _failfast_search(failures: int, total: int, cfg: "SkillConfig", iteration: int) -> None:
    """Abort when the iteration-1 search failure rate exceeds the threshold."""
    if iteration != 1 or not total:
        return
    if failures / total > cfg.research_failfast_search_rate:
        raise _Abort(
            ToolResult(
                text=(
                    f"[error: insufficient data — {failures}/{total} iteration-1 search "
                    f"queries failed (threshold {cfg.research_failfast_search_rate})]"
                )
            )
        )


def _failfast_analyze(outcomes: list, cfg: "SkillConfig", iteration: int) -> None:
    """Abort when the iteration-1 fetch/analysis failure rate exceeds the threshold."""
    if iteration != 1 or not outcomes:
        return
    failures = sum(1 for outcome in outcomes if outcome is None)
    if failures / len(outcomes) > cfg.research_failfast_analyze_rate:
        raise _Abort(
            ToolResult(
                text=(
                    f"[error: insufficient data — {failures}/{len(outcomes)} iteration-1 page "
                    f"fetch/analysis attempts failed (threshold {cfg.research_failfast_analyze_rate})]"
                )
            )
        )


def _select_fetch_targets(
    results: list, budget: ModeBudget, state: _RunState, *, first: bool
) -> list[tuple[str, str, str, str]]:
    """Pick this iteration's fetch targets: seeds (first), follow-ups, then search hits.

    Returns ``(url, seed, inline_text, title)`` tuples. Selected URLs are
    marked seen so nothing is fetched twice across iterations.
    """
    targets: list[tuple[str, str, str, str]] = []
    if first and state.seeded_urls:
        for url in state.seeded_urls[: budget.fetches_per_iteration]:
            state.seen_keys.add(_url_key(url))
            targets.append((url, "prefetch", "", ""))
        state.seeded_urls = []
    if not first and state.pending_followups:
        for url in state.pending_followups[: budget.followup_links]:
            state.seen_keys.add(_url_key(url))
            targets.append((url, "followup", "", ""))
        state.pending_followups = state.pending_followups[budget.followup_links :]
    remaining = budget.fetches_per_iteration - len(targets)
    for result in results:
        if remaining <= 0:
            break
        key = _url_key(result.url)
        if not result.url or key in state.seen_keys:
            continue
        state.seen_keys.add(key)
        inline = "\n\n".join(p for p in result.passages if p and p.strip())
        targets.append((result.url, "search", inline, result.title))
        remaining -= 1
    return targets


async def _analyze_all(
    ctx: "Context",
    cfg: "SkillConfig",
    fetch_config: FetchConfig,
    targets: list[tuple[str, str, str, str]],
    question: str,
    plan: ResearchPlan,
    used_ids: set[str],
) -> list:
    """Analyze every fetch target concurrently (bounded); None = failed."""
    if not targets:
        return []
    semaphore = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def bounded(target: tuple[str, str, str, str]):
        url, seed, inline, title = target
        async with semaphore:
            source_id = new_source_id(used_ids)
            outcome = await _analyze_url(
                ctx,
                cfg,
                fetch_config,
                url,
                question,
                plan.objective,
                plan.sub_questions,
                source_id,
                inline_text=inline,
                title_hint=title,
            )
            if outcome is not None:
                record, followups = outcome
                record.seed = seed
                return record, followups
            return None

    return list(await asyncio.gather(*(bounded(target) for target in targets)))


def _collect_votes(outcomes: list, state: _RunState) -> dict[str, dict]:
    """Record analyzed pages and tally their follow-up link votes."""
    votes: dict[str, dict] = {}
    for outcome in outcomes:
        if outcome is None:
            continue
        record, followups = outcome
        state.records.append(record)
        for link in followups:
            key = _url_key(link)
            entry = votes.setdefault(key, {"url": link, "count": 0, "quality_sum": 0.0})
            entry["count"] += 1
            entry["quality_sum"] += record.quality
    return votes


async def _judge_phase(
    ctx: "Context",
    cfg: "SkillConfig",
    question: str,
    draft: str,
    plan: ResearchPlan,
    outline: dict,
    cited: list[SourceRecord],
    budget: ModeBudget,
) -> tuple[str, dict | None]:
    """Deep-mode verification: judge the draft, revise up to 2 times."""
    if not budget.judge:
        return draft, None
    verdicts: list[JudgeVerdict] = []
    revisions = 0
    for _ in range(2):
        verdict = await _judge_report(ctx, cfg, question, draft, cited)
        if verdict is None:
            break
        verdicts.append(verdict)
        if verdict.verdict != "revise":
            break
        await _status(ctx, f"judge requested a revision (pass {revisions + 1}/2)")
        revised = await _write_report(ctx, cfg, plan, outline, cited, feedback=verdict.issues)
        if revised is None:
            break
        draft = revised
        revisions += 1
    judge_info = None
    if verdicts:
        last = verdicts[-1]
        judge_info = {
            "verdict": last.verdict,
            "factual_fidelity": last.factual_fidelity,
            "citation_fidelity": last.citation_fidelity,
            "issues": last.issues,
            "revisions": revisions,
        }
    return draft, judge_info


async def _finalize_report(
    ctx: "Context",
    cfg: "SkillConfig",
    plan: ResearchPlan,
    question: str,
    records: list[SourceRecord],
    budget: ModeBudget,
) -> tuple[str, list[dict], dict | None]:
    """Rank/filter sources, outline, write, judge, and rewrite citations."""
    ranked = sorted(records, key=lambda record: -record.quality)
    qualified = [r for r in ranked if r.relevance != "low" and r.reliability != "low"]
    if not qualified:
        log.info("web_research: all sources scored low; keeping the full ranked set")
        qualified = ranked

    await _status(ctx, "building outline")
    outline, cited = await _build_outline(ctx, cfg, plan, qualified)

    await _status(ctx, "writing report")
    draft = await _write_report(ctx, cfg, plan, outline, cited)
    if draft is None:
        raise _Abort(ToolResult(text="[error: the report writer produced no output]"))

    draft, judge_info = await _judge_phase(ctx, cfg, question, draft, plan, outline, cited, budget)
    final_text, citations = rewrite_citations(draft, cited)
    return final_text, citations, judge_info


async def run_research(
    ctx: "Context",
    query: str,
    mode: str = "balanced",
    *,
    cfg: "SkillConfig",
    providers: list,
    fetch_config: FetchConfig,
) -> ToolResult:
    """Run the full deep-research pipeline and return the cited report.

    ``providers`` are the pre-built search providers (``tools._build_providers``);
    ``fetch_config`` carries the fetch tiers and the test-injectable transport.
    """
    query = (query or "").strip()
    if mode not in MODE_BUDGETS:
        log.warning("web_research: unknown mode %r; using balanced", mode)
        mode = "balanced"
    budget = MODE_BUDGETS[mode]

    question_urls, _stripped = split_query_urls(query)
    question = query or " ".join(question_urls)
    if not providers and not question_urls:
        return ToolResult(
            text=(
                "[error: no search provider configured — set SEARXNG_URL, BRAVE_SEARCH_API_KEY, "
                "or EXA_API_KEY (or config.skills.web_research); or pass URLs in the question]"
            )
        )
    if not question:
        return ToolResult(text="[error: web_research requires a research question or URL]")

    await _status(ctx, f"planning research ({mode} mode)")
    used_ids: set[str] = set()
    state = _RunState(seen_keys={_url_key(url) for url in question_urls})
    if question_urls:
        take = question_urls[: max(0, cfg.research_prefetch_max_urls)]
        await _status(ctx, f"prefetching {len(take)} URL(s) from the question")
        await _prefetch(ctx, cfg, fetch_config, take, question, used_ids, state)

    plan = await _plan(ctx, cfg, question, state.prefetch_lines)
    log.info(
        "web_research: plan (complexity=%s, %d sub-questions, %d queries)",
        plan.complexity,
        len(plan.sub_questions),
        len(plan.queries),
    )

    search_options = _build_search_options(cfg, budget)
    current_queries = plan.queries
    iterations_run = 0
    try:
        for iteration in range(1, budget.iterations + 1):
            iterations_run = iteration
            results: list = []
            if providers and current_queries:
                await _status(
                    ctx, f"iteration {iteration}/{budget.iterations}: searching ({len(current_queries)} queries)"
                )
                results, search_failures = await _search_round(providers, current_queries, search_options)
                _failfast_search(search_failures, len(current_queries), cfg, iteration)
                state.queries_used.extend(current_queries)
            targets = _select_fetch_targets(results, budget, state, first=iteration == 1)
            outcomes = await _analyze_all(ctx, cfg, fetch_config, targets, question, plan, used_ids)
            _failfast_analyze(outcomes, cfg, iteration)
            votes = _collect_votes(outcomes, state)
            if iteration < budget.iterations and budget.followup_links > 0 and votes:
                selected = select_followups(votes, budget.followup_links)
                state.pending_followups = [url for url in selected if _url_key(url) not in state.seen_keys]
            if iteration < budget.iterations:
                await _status(ctx, f"iteration {iteration}/{budget.iterations}: evaluating coverage")
                current_queries, complete = await _evaluate_gaps(ctx, cfg, question, plan, state.records)
                if complete:
                    await _status(ctx, "coverage complete — stopping the iteration loop")
                    break
    except _Abort as abort:
        return abort.result

    if not state.records:
        return ToolResult(text="[error: insufficient data — no pages could be searched, fetched, or analyzed]")

    final_text, citations, judge_info = await _finalize_report(ctx, cfg, plan, question, state.records, budget)
    await _status(ctx, f"research complete: {len(state.records)} source(s) analyzed")
    return ToolResult(
        text=final_text,
        data={
            "mode": mode,
            "complexity": plan.complexity,
            "objective": plan.objective,
            "iterations": iterations_run,
            "queries": state.queries_used,
            "prefetched_urls": question_urls,
            "sources": [
                {
                    "id": r.source_id,
                    "url": r.url,
                    "title": r.title,
                    "relevance": r.relevance,
                    "reliability": r.reliability,
                    "fetched": r.fetched,
                    "seed": r.seed,
                }
                for r in state.records
            ],
            "citations": citations,
            "judge": judge_info,
        },
    )
