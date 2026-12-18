"""Scripted/mocked end-to-end tests for the deep research pipeline (#2619).

Every test drives the real pipeline with three faked seams: the LLM layer
(``research.call_llm`` replaced by a prompt-dispatching ``ScriptedLLM``),
search providers (``FakeProvider``), and page fetching (``httpx.MockTransport``
behind ``FetchConfig``). No network, no API keys, no live models.
"""

import json
import re
from types import SimpleNamespace

import httpx
import pytest

from decafclaw.skill_state import skill_state
from decafclaw.skills.web_research import research, tools
from decafclaw.skills.web_research.fetch import FetchConfig
from decafclaw.skills.web_research.providers import SearchProviderError, SearchResult

# System-prompt markers the ScriptedLLM dispatches on — these substrings must
# appear in exactly one role's system prompt in research.py.
PLANNER = "research planner"
ANALYST = "content analyst"
GAP = "gap evaluator"
OUTLINER = "report outliner"
WRITER = "report writer"
JUDGE = "verification judge"

_MISSING = object()

PLAN_RESPONSE = {
    "objective": "Assess the current state of X",
    "sub_questions": ["What is X?", "Why does X matter?"],
    "complexity": "moderate",
    "queries": ["X overview", "X recent developments"],
}


def _analyst_dict(summary="A solid overview of X.", claims=("X is important.",), followups=()):
    return {
        "summary": summary,
        "claims": list(claims),
        "relevance": "high",
        "reliability": "high",
        "followup_links": list(followups),
    }


GAP_DONE = {"covered": ["What is X?", "Why does X matter?"], "gaps": [], "queries": []}
JUDGE_PASS = {"verdict": "pass", "factual_fidelity": "high", "citation_fidelity": "high", "issues": []}
JUDGE_REVISE = {
    "verdict": "revise",
    "factual_fidelity": "low",
    "citation_fidelity": "low",
    "issues": ["Add a citation for the growth claim."],
}


def _ids_in(text: str) -> list[str]:
    """Short opaque source IDs as they appear in prompts, first-seen order."""
    return list(dict.fromkeys(re.findall(r"\[([a-z0-9]{6})\]", text)))


def _outline_from_prompt(system: str, user: str):
    ids = _ids_in(user)
    sources = ids[:2] if len(ids) >= 2 else ids[:1]
    return {
        "title": "The State of X",
        "sections": [{"heading": "Overview", "points": ["X is significant."], "sources": sources}],
    }


def _writer_from_prompt(system: str, user: str):
    ids = _ids_in(user)
    if not ids:
        return "X matters."
    tokens = " ".join(f"[{sid}]" for sid in ids[:2])
    return f"X matters — {tokens}. The evidence is consistent [{ids[0]}]."


class ScriptedLLM:
    """Fake ``call_llm`` dispatching on system-prompt markers.

    A marker's value may be a dict (json-encoded), a string (raw content),
    an exception instance (raised), a callable ``(system, user)`` returning
    any of those, or a list of those (consumed in order, last one repeats).
    """

    def __init__(self, by_marker=None, *, router=None):
        self._by_marker = {}
        for marker, value in (by_marker or {}).items():
            self._by_marker[marker] = {"items": value if isinstance(value, list) else [value], "index": 0}
        self.router = router
        self.requests = []

    def _take(self, marker):
        entry = self._by_marker[marker]
        items = entry["items"]
        item = items[min(entry["index"], len(items) - 1)]
        entry["index"] += 1
        return item

    async def __call__(self, config, messages, **kwargs):
        self.requests.append(SimpleNamespace(messages=list(messages), kwargs=kwargs))
        system = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
        user = next((m.get("content", "") for m in messages if m.get("role") == "user"), "")
        response = self.router(system, user, self) if self.router else _MISSING
        if response is _MISSING:
            for marker in self._by_marker:
                if marker in system:
                    response = self._take(marker)
                    break
        if response is _MISSING:
            raise AssertionError(f"ScriptedLLM: no scripted response for system prompt {system[:100]!r}")
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(system, user)
        if isinstance(response, dict):
            response = json.dumps(response)
        return {"content": response}

    def systems(self):
        return [
            r.messages[0].get("content", "")
            for r in self.requests
            if r.messages and r.messages[0].get("role") == "system"
        ]

    def users(self, marker):
        out = []
        for r in self.requests:
            system = r.messages[0].get("content", "") if r.messages else ""
            if marker in system:
                out.append(next((m.get("content", "") for m in r.messages if m.get("role") == "user"), ""))
        return out

    def count(self, marker):
        return sum(1 for s in self.systems() if marker in s)

    def model_names(self, marker):
        return [
            r.kwargs.get("model_name")
            for r in self.requests
            if marker in (r.messages[0].get("content", "") if r.messages else "")
        ]


class FakeProvider:
    """Search provider stub recording queries; per-query results or failure."""

    name = "fake"

    def __init__(self, results_by_query=None, default_results=None, failing=()):
        self.results_by_query = dict(results_by_query or {})
        self.default_results = list(default_results or [])
        self.failing = set(failing)
        self.fail_all = False
        self.queries = []

    async def search(self, queries, options):
        for q in queries:
            self.queries.append(q)
            if self.fail_all or q in self.failing:
                raise SearchProviderError(f"fake: {q!r} failed")
        return [r for q in queries for r in self.results_by_query.get(q, self.default_results)]


def make_fetch(pages=None, *, missing_status=404):
    """MockTransport serving ``pages`` (url prefix -> html); records requests."""
    seen = []

    def handler(request):
        url = str(request.url)
        seen.append(url)
        for prefix, html in (pages or {}).items():
            if url.startswith(prefix):
                return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        return httpx.Response(missing_status)

    return SimpleNamespace(transport=httpx.MockTransport(handler), seen=seen)


def page_html(title, body, links=()):
    # The fetch layer rejects pages with under 60 visible characters as empty
    # JS shells (convert._MIN_VISIBLE_CHARS); pad short test bodies so the
    # fixture stays readable while clearing the guard.
    if len(title) + len(body) < 80:
        body = f"{body} {'extended body text ' * 6}".strip()
    anchors = "".join(f'<p><a href="{href}">{text}</a></p>' for href, text in links)
    return (
        f"<html><head><title>{title}</title></head>"
        f"<body><article><h1>{title}</h1><p>{body}</p>{anchors}</article></body></html>"
    )


@pytest.fixture
def deterministic_ids(monkeypatch):
    """Make source-ID assignment deterministic: pool order, skipping taken."""
    pool = ["abc123", "def456", "ghi789", "jkl012", "mno345", "pqr678"]

    def factory(taken):
        for candidate in pool:
            if candidate not in taken:
                taken.add(candidate)  # mirror the real contract: the id is consumed
                return candidate
        raise AssertionError("deterministic id pool exhausted")

    monkeypatch.setattr(research, "new_source_id", factory)


@pytest.fixture
def configure(monkeypatch):
    """Install a SkillConfig as the module-level skill config."""

    def _apply(**kwargs):
        monkeypatch.setattr(tools, "_skill_config", skill_state(tools.SkillConfig(**kwargs)))

    return _apply


def one_page_provider(url="https://a.example/one", title="One"):
    return FakeProvider(default_results=[SearchResult(url=url, title=title)])


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_split_query_urls_extracts_and_strips():
    urls, stripped = research.split_query_urls("compare https://a.example/x and https://b.example/y?z=1 now")
    assert urls == ["https://a.example/x", "https://b.example/y?z=1"]
    assert "http" not in stripped
    assert "compare" in stripped and "now" in stripped


def test_split_query_urls_plain_query_unchanged():
    urls, stripped = research.split_query_urls("what is the state of X?")
    assert urls == []
    assert stripped == "what is the state of X?"


def test_split_query_urls_dedupes():
    urls, _ = research.split_query_urls("see https://a.example/x and https://a.example/x again")
    assert urls == ["https://a.example/x"]


def test_new_source_id_shape_and_uniqueness():
    taken = set()
    ids = {research.new_source_id(taken) for _ in range(50)}
    assert len(ids) == 50  # each added to `taken`, so no repeats
    assert all(re.fullmatch(r"[a-z0-9]{6}", i) for i in ids)


def test_validate_followup_links_accepts_index():
    links = [{"url": "https://a.example/b", "anchor_text": "B"}, {"url": "https://a.example/c"}]
    assert research.validate_followup_links(["0"], links) == ["https://a.example/b"]


def test_validate_followup_links_accepts_allowlisted_url():
    links = [{"url": "https://a.example/b"}]
    assert research.validate_followup_links(["https://a.example/b"], links) == ["https://a.example/b"]


def test_validate_followup_links_drops_invented_urls():
    links = [{"url": "https://a.example/b"}]
    assert research.validate_followup_links(["https://evil.example/x", "nonsense"], links) == []


def test_validate_followup_links_drops_out_of_range_index_and_dedupes():
    links = [{"url": "https://a.example/b"}, {"url": "https://a.example/c"}]
    assert research.validate_followup_links(["9", "0", "0", 1, None], links) == [
        "https://a.example/b",
        "https://a.example/c",
    ]


def test_rewrite_citations_numbers_and_sources():
    sources = [
        research.SourceRecord(url="https://a.example/one", title="One", source_id="abc123"),
        research.SourceRecord(url="https://b.example/two", title="Two", source_id="def456"),
    ]
    text, citations = research.rewrite_citations(
        "First claim [abc123]. Second [def456]. First again [abc123].", sources
    )
    assert "[abc123]" not in text and "[def456]" not in text
    assert text.startswith("First claim [1]. Second [2]. First again [1].")
    assert "## Sources" in text
    assert "1. [One](https://a.example/one)" in text
    assert "2. [Two](https://b.example/two)" in text
    assert citations == [
        {"number": 1, "id": "abc123", "url": "https://a.example/one", "title": "One"},
        {"number": 2, "id": "def456", "url": "https://b.example/two", "title": "Two"},
    ]


def test_rewrite_citations_leaves_unknown_tokens_and_skips_sources_when_uncited():
    sources = [research.SourceRecord(url="https://a.example/one", title="One", source_id="abc123")]
    text, citations = research.rewrite_citations("Uses [zzzzzz] which is invented.", sources)
    assert "[zzzzzz]" in text
    assert citations == []
    assert "## Sources" not in text


def test_mode_budgets():
    assert research.MODE_BUDGETS["fast"].iterations == 1
    assert research.MODE_BUDGETS["fast"].judge is False
    assert research.MODE_BUDGETS["balanced"].iterations == 3
    assert research.MODE_BUDGETS["balanced"].followup_links > 0
    assert research.MODE_BUDGETS["deep"].iterations == 5
    assert research.MODE_BUDGETS["deep"].judge is True


def test_complexity_budgets_bound_words_and_citations():
    simple_words, simple_citations = research.COMPLEXITY_BUDGETS["simple"]
    complex_words, complex_citations = research.COMPLEXITY_BUDGETS["complex"]
    assert simple_words < research.COMPLEXITY_BUDGETS["moderate"][0] < complex_words
    assert simple_citations < complex_citations


def test_select_followups_scores_frequency_and_parent_quality():
    votes = {
        "a": {"url": "https://x.test/a", "count": 3, "quality_sum": 3.0},  # 3 x low parents = 3
        "b": {"url": "https://x.test/b", "count": 1, "quality_sum": 5.0},  # 1 x strong parent = 5
        "c": {"url": "https://x.test/c", "count": 2, "quality_sum": 8.0},  # 2 x good parents = 8
        "d": {"url": "https://x.test/d", "count": 2, "quality_sum": 6.0},  # tie with e at 6
        "e": {"url": "https://x.test/e", "count": 1, "quality_sum": 6.0},
    }
    # Scores are count x mean parent quality: c=8, d=e=6 (d first: more votes),
    # b=5 (quality beats a's frequency), a=3.
    assert research.select_followups(votes, 5) == [
        "https://x.test/c",
        "https://x.test/d",
        "https://x.test/e",
        "https://x.test/b",
        "https://x.test/a",
    ]


def test_select_followups_respects_limit():
    votes = {"a": {"url": "https://x.test/a", "count": 1, "quality_sum": 6.0}}
    assert research.select_followups(votes, 0) == []
    assert research.select_followups(votes, 1) == ["https://x.test/a"]


# ---------------------------------------------------------------------------
# End-to-end pipeline
# ---------------------------------------------------------------------------


async def test_fast_end_to_end_cited_report(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = one_page_provider()
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body text about X.")})
    result = await research.run_research(
        ctx,
        "What is the state of X?",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert "[1]" in result.text
    assert "[abc123]" not in result.text
    assert "## Sources" in result.text
    assert "1. [One](https://a.example/one)" in result.text
    assert result.data["mode"] == "fast"
    assert result.data["complexity"] == "moderate"
    assert result.data["citations"] == [{"number": 1, "id": "abc123", "url": "https://a.example/one", "title": "One"}]
    assert result.data["sources"][0]["id"] == "abc123"
    assert result.data["sources"][0]["fetched"] is True
    # fast mode: one search round, no gap evaluation, no judge
    assert sorted(provider.queries) == ["X overview", "X recent developments"]
    assert llm.count(GAP) == 0
    assert llm.count(JUDGE) == 0


async def test_tool_status_events_stream_per_phase(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    published = []
    ctx.event_bus.subscribe(lambda event: published.append(event))
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    statuses = [e for e in published if e.get("type") == "tool_status"]
    assert statuses, "expected tool_status events on the bus"
    assert all(e["tool"] == "web_research" for e in statuses)
    messages = " | ".join(e["message"] for e in statuses)
    assert "planning" in messages
    assert "iteration 1" in messages
    assert "writing report" in messages


async def test_two_pages_yield_two_citations(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        default_results=[
            SearchResult(url="https://a.example/one", title="One"),
            SearchResult(url="https://b.example/two", title="Two"),
        ]
    )
    fetch = make_fetch(
        {
            "https://a.example/one": page_html("One", "Body one."),
            "https://b.example/two": page_html("Two", "Body two."),
        }
    )
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert "[1]" in result.text and "[2]" in result.text
    assert "1. [One](https://a.example/one)" in result.text
    assert "2. [Two](https://b.example/two)" in result.text
    assert [c["id"] for c in result.data["citations"]] == ["abc123", "def456"]


async def test_unknown_mode_falls_back_to_balanced(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="turbo",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert result.data["mode"] == "balanced"


async def test_balanced_early_exit_when_coverage_complete(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = one_page_provider()
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="balanced",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert llm.count(GAP) == 1  # evaluated once, coverage complete -> loop breaks
    assert sorted(provider.queries) == ["X overview", "X recent developments"]
    assert result.data["iterations"] == 1


async def test_gap_refinement_drives_second_iteration(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: [
                {"covered": [], "gaps": ["thin coverage"], "queries": ["gamma topic"]},
                GAP_DONE,
            ],
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        results_by_query={
            "X overview": [SearchResult(url="https://a.example/one", title="One")],
        }
    )
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="balanced",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert llm.count(GAP) == 2
    assert "gamma topic" in provider.queries  # refined query actually searched
    assert result.data["iterations"] == 2
    assert "gamma topic" in result.data["queries"]


async def test_second_hop_follows_aggregated_link(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(followups=("0", "https://evil.example/invented")),
            GAP: [
                {"covered": [], "gaps": ["need more"], "queries": ["gamma topic"]},
                GAP_DONE,
            ],
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        results_by_query={"X overview": [SearchResult(url="https://a.example/page-a", title="Page A")]}
    )
    fetch = make_fetch(
        {
            "https://a.example/page-a": page_html("Page A", "Content A.", links=(("/page-b", "Page B"),)),
            "https://a.example/page-b": page_html("Page B", "Content B."),
        }
    )
    result = await research.run_research(
        ctx,
        "state of X",
        mode="balanced",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    # The allowlisted second hop was fetched in iteration 2 ...
    assert any(u.startswith("https://a.example/page-b") for u in fetch.seen)
    # ... while the invented URL was dropped by post-validation.
    assert not any("evil.example" in u for u in fetch.seen)
    followup_sources = [s for s in result.data["sources"] if s["seed"] == "followup"]
    assert [s["url"] for s in followup_sources] == ["https://a.example/page-b"]


async def test_fast_mode_does_not_second_hop(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(followups=("0",)),
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        results_by_query={"X overview": [SearchResult(url="https://a.example/page-a", title="Page A")]}
    )
    fetch = make_fetch(
        {
            "https://a.example/page-a": page_html("Page A", "Content A.", links=(("/page-b", "Page B"),)),
            "https://a.example/page-b": page_html("Page B", "Content B."),
        }
    )
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert not any("page-b" in u for u in fetch.seen)


async def test_url_prefetch_strips_urls_and_seeds_links(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(followups=("0",)),
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(default_results=[])
    fetch = make_fetch(
        {
            "https://seed.example/doc": page_html("Seed doc", "Seed content about X.", links=(("/next", "Next page"),)),
            "https://seed.example/next": page_html("Next page", "Seeded follow-up content."),
        }
    )
    result = await research.run_research(
        ctx,
        "Summarize https://seed.example/doc and compare",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    # The URL was stripped from the search queries sent to providers.
    assert provider.queries and not any("seed.example" in q for q in provider.queries)
    # Prefetched content reached the planner's prompt.
    assert "A solid overview of X." in llm.users(PLANNER)[0]
    # The seeded link was followed in iteration 1.
    assert any(u.startswith("https://seed.example/next") for u in fetch.seen)
    seeds = {s["seed"] for s in result.data["sources"]}
    assert "prefetch" in seeds


async def test_url_prefetch_honors_max_urls_cap(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch(
        {
            "https://seed.example/one": page_html("One", "Content one."),
            "https://seed.example/two": page_html("Two", "Content two."),
        }
    )
    await research.run_research(
        ctx,
        "compare https://seed.example/one and https://seed.example/two",
        mode="fast",
        cfg=tools.SkillConfig(research_prefetch_max_urls=1),
        providers=[],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert any("seed.example/one" in u for u in fetch.seen)
    assert not any("seed.example/two" in u for u in fetch.seen)


async def test_prefetch_only_without_search_providers(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/doc": page_html("Doc", "Content of the doc.")})
    result = await research.run_research(
        ctx,
        "read https://a.example/doc",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert result.data["sources"][0]["seed"] == "prefetch"


# ---------------------------------------------------------------------------
# Fail-fast thresholds
# ---------------------------------------------------------------------------


async def test_failfast_search_rate_aborts(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = one_page_provider()
    provider.fail_all = True
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert result.text.startswith("[error: insufficient data"), result.text


async def test_failfast_search_threshold_is_strict(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    # 1 of 2 queries fails = rate 0.5; the default threshold is 0.5, and
    # only rates *exceeding* it abort.
    provider = FakeProvider(
        results_by_query={"X recent developments": [SearchResult(url="https://a.example/one", title="One")]},
        failing=["X overview"],
    )
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert "[1]" in result.text


async def test_failfast_search_custom_threshold(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        results_by_query={"X recent developments": [SearchResult(url="https://a.example/one", title="One")]},
        failing=["X overview"],
    )
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(research_failfast_search_rate=0.4),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert result.text.startswith("[error: insufficient data"), result.text


async def test_failfast_analyze_rate_aborts(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    # Every fetch 404s: the single iteration-1 page fails analysis -> rate 1.0.
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=make_fetch({}).transport),
    )
    assert result.text.startswith("[error: insufficient data"), result.text


async def test_failfast_analyze_partial_failure_continues(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        default_results=[
            SearchResult(url="https://a.example/good", title="Good"),
            SearchResult(url="https://a.example/bad", title="Bad"),
        ]
    )
    fetch = make_fetch({"https://a.example/good": page_html("Good", "Usable content.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    # 1 of 2 pages failed = 0.5, not above the 0.5 threshold: keep going.
    assert not result.text.startswith("[error"), result.text
    assert "[1]" in result.text


async def test_no_sources_at_all_is_insufficient_data(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[FakeProvider(default_results=[])],
        fetch_config=FetchConfig(http_transport=make_fetch({}).transport),
    )
    assert result.text.startswith("[error: insufficient data"), result.text


# ---------------------------------------------------------------------------
# Inline passages, complexity, models, judge
# ---------------------------------------------------------------------------


async def test_inline_passages_skip_fetch(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    long_passage = "inline passage text about X. " * 20  # >= 400 chars
    provider = FakeProvider(
        default_results=[SearchResult(url="https://a.example/one", title="One", passages=[long_passage])]
    )
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert fetch.seen == []  # no HTTP fetch: inline content sufficed
    assert result.data["sources"][0]["fetched"] is False


async def test_short_passages_still_fetch(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = FakeProvider(
        default_results=[SearchResult(url="https://a.example/one", title="One", passages=["too short"])]
    )
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[provider],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert any("a.example/one" in u for u in fetch.seen)
    assert result.data["sources"][0]["fetched"] is True


async def test_deep_mode_simple_complexity_stays_concise(ctx, monkeypatch, deterministic_ids):
    plan = {**PLAN_RESPONSE, "complexity": "simple"}
    llm = ScriptedLLM(
        {
            PLANNER: plan,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
            JUDGE: JUDGE_PASS,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="deep",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    words, _citations = research.COMPLEXITY_BUDGETS["simple"]
    assert f"at most {words} words" in llm.users(WRITER)[0]
    assert result.data["complexity"] == "simple"
    # deep mode still runs the judge even for simple complexity (mode-driven).
    assert llm.count(JUDGE) == 1


async def test_role_model_overrides_forwarded(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    cfg = tools.SkillConfig(analyst_model_name="cheap-extract", synth_model_name="strong-reason")
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=cfg,
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert set(llm.model_names(ANALYST)) == {"cheap-extract"}
    assert set(llm.model_names(PLANNER)) == {"strong-reason"}
    assert set(llm.model_names(OUTLINER)) == {"strong-reason"}
    assert set(llm.model_names(WRITER)) == {"strong-reason"}


async def test_no_model_override_uses_default_resolution(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {PLANNER: PLAN_RESPONSE, ANALYST: _analyst_dict(), OUTLINER: _outline_from_prompt, WRITER: _writer_from_prompt}
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    await research.run_research(
        ctx,
        "state of X",
        mode="fast",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert llm.requests
    assert all(r.kwargs.get("model_name") is None for r in llm.requests)


async def test_deep_judge_pass_single_draft(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
            JUDGE: JUDGE_PASS,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="deep",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert llm.count(WRITER) == 1
    assert llm.count(JUDGE) == 1
    assert result.data["judge"]["verdict"] == "pass"
    assert result.data["judge"]["revisions"] == 0


async def test_deep_judge_revision_reruns_writer_with_feedback(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
            JUDGE: [JUDGE_REVISE, JUDGE_PASS],
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="deep",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert llm.count(WRITER) == 2  # draft + one revision pass
    assert llm.count(JUDGE) == 2
    # The judge's issue reached the second writer call.
    assert "Add a citation for the growth claim." in llm.users(WRITER)[1]
    assert result.data["judge"]["revisions"] == 1
    # Citations survive revision rewriting.
    assert "[1]" in result.text


async def test_deep_judge_revision_budget_is_two(ctx, monkeypatch, deterministic_ids):
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
            JUDGE: JUDGE_REVISE,  # always revise
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    result = await research.run_research(
        ctx,
        "state of X",
        mode="deep",
        cfg=tools.SkillConfig(),
        providers=[one_page_provider()],
        fetch_config=FetchConfig(http_transport=fetch.transport),
    )
    assert not result.text.startswith("[error"), result.text
    assert llm.count(WRITER) == 3  # draft + at most 2 revision passes
    assert llm.count(JUDGE) == 2


async def test_fast_and_balanced_skip_judge(ctx, monkeypatch, deterministic_ids):
    for mode in ("fast", "balanced"):
        llm = ScriptedLLM(
            {
                PLANNER: PLAN_RESPONSE,
                ANALYST: _analyst_dict(),
                GAP: GAP_DONE,
                OUTLINER: _outline_from_prompt,
                WRITER: _writer_from_prompt,
            }
        )
        monkeypatch.setattr(research, "call_llm", llm)
        fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
        result = await research.run_research(
            ctx,
            "state of X",
            mode=mode,
            cfg=tools.SkillConfig(),
            providers=[one_page_provider()],
            fetch_config=FetchConfig(http_transport=fetch.transport),
        )
        assert not result.text.startswith("[error"), result.text
        assert llm.count(JUDGE) == 0
        assert result.data["judge"] is None


# ---------------------------------------------------------------------------
# Tool wiring
# ---------------------------------------------------------------------------


async def test_tool_web_research_wiring(ctx, monkeypatch, deterministic_ids, configure):
    configure()
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    provider = one_page_provider()
    monkeypatch.setattr(tools, "_build_providers", lambda cfg: [provider])
    fetch = make_fetch({"https://a.example/one": page_html("One", "Body.")})
    monkeypatch.setattr(tools, "_fetch_config", lambda: FetchConfig(http_transport=fetch.transport))
    result = await tools.tool_web_research(ctx, "What is the state of X?")
    assert not result.text.startswith("[error"), result.text
    assert "[1]" in result.text
    assert "## Sources" in result.text
    assert result.data["mode"] == "balanced"


async def test_tool_web_research_requires_provider_or_url(ctx, monkeypatch, configure):
    configure()
    monkeypatch.setattr(tools, "_build_providers", lambda cfg: [])
    result = await tools.tool_web_research(ctx, "what is the state of X?")
    assert result.text.startswith("[error:")
    assert "provider" in result.text


async def test_tool_web_research_url_only_query_needs_no_provider(ctx, monkeypatch, deterministic_ids, configure):
    configure()
    monkeypatch.setattr(tools, "_build_providers", lambda cfg: [])
    llm = ScriptedLLM(
        {
            PLANNER: PLAN_RESPONSE,
            ANALYST: _analyst_dict(),
            GAP: GAP_DONE,
            OUTLINER: _outline_from_prompt,
            WRITER: _writer_from_prompt,
        }
    )
    monkeypatch.setattr(research, "call_llm", llm)
    fetch = make_fetch({"https://a.example/doc": page_html("Doc", "Content of the doc.")})
    monkeypatch.setattr(tools, "_fetch_config", lambda: FetchConfig(http_transport=fetch.transport))
    result = await tools.tool_web_research(ctx, "read https://a.example/doc")
    assert not result.text.startswith("[error"), result.text


def test_research_tool_definition_registered():
    names = [d["function"]["name"] for d in tools.TOOL_DEFINITIONS]
    assert "web_research" in names
    assert tools.TOOLS["web_research"] is tools.tool_web_research
    definition = next(d for d in tools.TOOL_DEFINITIONS if d["function"]["name"] == "web_research")
    assert definition["writes"] is False
    assert definition["timeout"] is None  # multi-phase pipeline: no watchdog cap
    params = definition["function"]["parameters"]
    assert params["required"] == ["query"]
    assert params["properties"]["mode"]["enum"] == ["fast", "balanced", "deep"]


def test_skill_config_research_defaults():
    cfg = tools.SkillConfig()
    assert cfg.analyst_model_name == ""
    assert cfg.synth_model_name == ""
    assert cfg.research_prefetch_max_urls == 3
    assert cfg.research_inline_min_chars == 400
    assert cfg.research_failfast_search_rate == 0.5
    assert cfg.research_failfast_analyze_rate == 0.5
    assert cfg.research_outline_budget_chars == 20_000
