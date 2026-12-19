"""Unit tests for ambient connection embers (#2153).

Embers are quiet pills the sidecar shows when a browser tab's fingerprint
(URL + title + description) resonates with the vault: people cards, vault
embeddings, or Linkding bookmarks. These tests cover the matching logic,
the opt-in config gate, the evaporation-on-navigation rule, and the
stash-to-journal side effect — all with injected search/linkding stubs so
no network or embedding model is needed.
"""

import time
from types import SimpleNamespace

import pytest

from decafclaw import asides, embers
from decafclaw.config_types import ExtensionConfig


def _fp(title: str, description: str = "", url: str = "https://example.org/page") -> embers.TabFingerprint:
    return embers.TabFingerprint(url=url, title=title, description=description)


def _hit(similarity: float, file_path: str = "agent/pages/projects/thing.md") -> dict:
    return {
        "id": "x",
        "entry_text": "snippet",
        "file_path": file_path,
        "similarity": similarity,
        "source_type": "vault_page",
    }


def _search_stub(results_by_query: dict[str, list[dict]] | None = None, default: list[dict] | None = None):
    """Build an async search(config, query, top_k=...) stub."""
    results_by_query = results_by_query or {}

    async def _search(config, query, top_k=5, source_type=None):
        for key, hits in results_by_query.items():
            if key in query:
                return hits[:top_k]
        return (default or [])[:top_k]

    return _search


def _linkding_stub(bookmarks_by_query: dict[str, list[dict]] | None = None, default: list[dict] | None = None):
    results = bookmarks_by_query or {}

    class _Stub:
        def __init__(self):
            self.queries: list[str] = []

        async def search(self, query: str) -> list[dict]:
            self.queries.append(query)
            for key, hits in results.items():
                if key.lower() in query.lower():
                    return hits
            return list(default or [])

    return _Stub()


def _seed_people_card(config, name: str, body: str = "A pen plotter artist.") -> None:
    people_dir = config.vault_agent_pages_dir / "people"
    people_dir.mkdir(parents=True, exist_ok=True)
    (people_dir / f"{name}.md").write_text(f"# {name}\n\n{body}\n", encoding="utf-8")


# -- Config gate ----------------------------------------------------------------


def test_ember_options_absent(config):
    assert embers.ember_options(config) is None


def test_ember_options_disabled(config):
    config.extensions = {"ember_observer": ExtensionConfig(enabled=False)}
    assert embers.ember_options(config) is None


def test_ember_options_returns_options(config):
    config.extensions = {"ember_observer": ExtensionConfig(options={"min_similarity": 0.8})}
    options = embers.ember_options(config)
    assert options == {"min_similarity": 0.8}


def test_rate_gate_shares_snooze_but_has_own_emissions(config):
    config.extensions = {"ember_observer": ExtensionConfig()}
    options = embers.ember_options(config)
    gate = embers.rate_gate(config, options, clock=time.time)
    # The manual snooze file is shared with the aside tray's Snooze button.
    asides.write_snooze(config, 3600)
    assert gate.is_snoozed() is True
    # Emissions are tracked in their own file beside the asides store.
    assert embers.emissions_path(config).name == "ember_emissions.json"
    assert embers.emissions_path(config).parent == asides.asides_path(config).parent


# -- Person cards ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_person_card_match(config):
    _seed_people_card(config, "Jane Doe")
    match = await embers.evaluate_fingerprint(
        config,
        _fp("An interview with Jane Doe about plotters"),
        search=_search_stub(),
    )
    assert match is not None
    assert match.kind == "person"
    assert match.entity == "Jane Doe"
    assert match.source == "people-card"


@pytest.mark.asyncio
async def test_person_card_no_name_no_match(config):
    _seed_people_card(config, "Jane Doe")
    match = await embers.evaluate_fingerprint(config, _fp("Something else entirely"), search=_search_stub())
    assert match is None


@pytest.mark.asyncio
async def test_person_name_must_be_whole_word(config):
    _seed_people_card(config, "Jo")
    # "Joan" contains "Jo" as a substring but is a different name.
    match = await embers.evaluate_fingerprint(config, _fp("Joan is here"), search=_search_stub())
    assert match is None
    _seed_people_card(config, "Ann Lee")
    match = await embers.evaluate_fingerprint(config, _fp("chatting with Ann Lee"), search=_search_stub())
    assert match is not None and match.entity == "Ann Lee"


# -- Memes (quoted phrases) ------------------------------------------------------


@pytest.mark.asyncio
async def test_meme_quoted_phrase_resonates(config):
    search = _search_stub({"pen plotter": [_hit(0.91, "agent/pages/memes/pen-plotter.md")]})
    match = await embers.evaluate_fingerprint(config, _fp('A day with a "pen plotter"'), search=search)
    assert match is not None
    assert match.kind == "meme"
    assert match.entity == "pen plotter"


@pytest.mark.asyncio
async def test_meme_below_threshold_is_silent(config):
    search = _search_stub({"pen plotter": [_hit(0.5)]})
    match = await embers.evaluate_fingerprint(config, _fp('A day with a "pen plotter"'), search=search)
    assert match is None


@pytest.mark.asyncio
async def test_threshold_option_raises_bar(config):
    search = _search_stub({"plotter": [_hit(0.9)]})
    match = await embers.evaluate_fingerprint(
        config,
        _fp("reading about a pen plotter"),
        options={"min_similarity": 0.95},
        search=search,
    )
    assert match is None


# -- Rhymes (vault embeddings + Linkding) -----------------------------------------


@pytest.mark.asyncio
async def test_rhyme_vault_embedding_match(config):
    search = _search_stub(default=[_hit(0.88, "agent/pages/projects/linkding-wishlist-ssg.md")])
    match = await embers.evaluate_fingerprint(config, _fp("building a static site wishlist"), search=search)
    assert match is not None
    assert match.kind == "rhyme"
    assert match.entity == "linkding-wishlist-ssg"
    assert match.source == "vault"


@pytest.mark.asyncio
async def test_rhyme_linkding_bookmark_match(config):
    linkding = _linkding_stub(default=[{"title": "Pen plotter gallery", "url": "https://example.org/g"}])
    match = await embers.evaluate_fingerprint(
        config, _fp("plotter art movements"), search=_search_stub(), linkding=linkding
    )
    assert match is not None
    assert match.kind == "rhyme"
    assert match.entity == "Pen plotter gallery"
    assert match.source == "linkding"


@pytest.mark.asyncio
async def test_meme_from_linkding_bookmark(config):
    linkding = _linkding_stub({"pen plotter": [{"title": "Pen plotter manifesto", "url": "https://example.org/m"}]})
    match = await embers.evaluate_fingerprint(
        config,
        _fp('notes on the "pen plotter" renaissance'),
        search=_search_stub(),
        linkding=linkding,
    )
    assert match is not None
    assert match.kind == "meme"
    assert match.entity == "pen plotter"
    assert match.source == "linkding"


@pytest.mark.asyncio
async def test_person_outranks_rhyme_on_tie(config):
    _seed_people_card(config, "Jane Doe")
    search = _search_stub(default=[_hit(0.95)])
    match = await embers.evaluate_fingerprint(config, _fp("Jane Doe and her plotter"), search=search)
    assert match is not None
    assert match.kind == "person"


@pytest.mark.asyncio
async def test_empty_fingerprint_is_silent(config):
    match = await embers.evaluate_fingerprint(
        config, embers.TabFingerprint(url="https://x.test"), search=_search_stub(default=[_hit(0.99)])
    )
    assert match is None


# -- Record building --------------------------------------------------------------


def test_build_ember_record_contract(config):
    match = embers.EmberMatch(kind="person", entity="Jane Doe", source="people-card", score=0.95)
    record = embers.build_ember_record(match, _fp("Jane Doe today", url="https://example.org/jane"))
    assert record["kind"] == "ember"
    assert record["ember_kind"] == "person"
    assert record["entity"] == "Jane Doe"
    assert record["topic"] == "Jane Doe"
    assert record["status"] == "pending"
    assert record["tab_url"] == "https://example.org/jane"
    assert record["tab_title"] == "Jane Doe today"
    # The resonance card text is two sentences of context, never empty.
    assert record["prompt"].strip()


def test_resonance_line_mentions_entity_and_page():
    match = embers.EmberMatch(kind="rhyme", entity="linkding-wishlist-ssg", source="vault", score=0.9)
    line = embers.resonance_line(match, _fp("a wishlist for my links", url="https://example.org/w"))
    assert "linkding-wishlist-ssg" in line
    assert "a wishlist for my links" in line


# -- Evaporation ------------------------------------------------------------------


def _seed_ember(config, **overrides) -> dict:
    record = asides.new_aside(origin_conv_id="", topic="Jane Doe", prompt="touches Jane Doe.")
    record.update({"kind": "ember", "ember_kind": "person", "entity": "Jane Doe", "source": "people-card"})
    record.update(overrides)
    asides.append_aside(config, record)
    return record


def test_evaporate_pending_embers_only(config):
    ember_a = _seed_ember(config)
    ember_b = _seed_ember(config, topic="Ann Lee", entity="Ann Lee")
    note = asides.new_aside(origin_conv_id="conv-1", topic="a note", prompt="ask later")
    asides.append_aside(config, note)

    evaporated = embers.evaporate_pending_embers(config)
    ids = {r["id"] for r in evaporated}
    assert ids == {ember_a["id"], ember_b["id"]}
    assert asides.get_aside(config, note["id"])["status"] == "pending"
    for record in evaporated:
        assert record["status"] == "evaporated"


def test_evaporate_is_idempotent(config):
    ember = _seed_ember(config)
    embers.evaporate_pending_embers(config)
    assert embers.evaporate_pending_embers(config) == []
    assert asides.get_aside(config, ember["id"])["status"] == "evaporated"


# -- Stash to journal ---------------------------------------------------------------


def test_stash_ember_writes_journal(config):
    record = _seed_ember(config, tab_title="Jane Doe interview", tab_url="https://example.org/jane")
    assert embers.stash_ember(config, record) is True
    journal = config.vault_agent_journal_dir
    files = list(journal.rglob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "Jane Doe" in text
    assert "Jane Doe interview" in text
    assert "ember" in text


def test_stash_ember_failure_is_soft(config):
    # A file blocking the journal directory makes the write fail; stash must
    # log and return False rather than raise.
    journal = config.vault_agent_journal_dir
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text("not a directory", encoding="utf-8")
    record = _seed_ember(config)
    assert embers.stash_ember(config, record) is False


# -- URL normalization ---------------------------------------------------------------


def test_normalize_url_strips_fragment_and_trailing_slash():
    assert embers.normalize_url("https://example.org/a/#section") == "https://example.org/a"
    assert embers.normalize_url("https://example.org/a/") == "https://example.org/a"
    assert embers.normalize_url("  https://example.org/a  ") == "https://example.org/a"
