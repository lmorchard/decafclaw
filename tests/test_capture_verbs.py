"""Tests for the browser sidecar capture-verb registry (#2155, #2783).

The capture verbs (``rhyme``, ``spark``, ``who``) are pre-composed quick
actions: a chip tap in the framed Web UI turns into one agent turn whose
prompt is assembled server-side from the verb's instruction plus the
active tab's context. These tests cover the pure prompt-assembly layer
(:mod:`decafclaw.capture_verbs`); the HTTP trigger lives in
``tests/test_web_browser_verbs.py``.
"""

import pytest

from decafclaw.capture_verbs import (
    TabContext,
    UnknownVerbError,
    compose_prompt,
    get_verb,
    list_verbs,
)

# -- Registry ------------------------------------------------------------------


def test_registry_holds_the_three_verbs():
    names = [verb["name"] for verb in list_verbs()]
    assert names == ["rhyme", "spark", "who"]


def test_every_verb_has_label_and_question():
    for verb in list_verbs():
        assert verb["label"], f"{verb['name']} has no chip label"
        assert verb["question"], f"{verb['name']} has no chip question"


def test_every_verb_reports_whether_it_needs_the_active_tab():
    # AC1: the catalog must tell the chip row whether a tap requires the
    # active tab's context.
    for verb in list_verbs():
        assert isinstance(verb["needs_tab"], bool), f"{verb['name']} needs_tab is not a bool"


def test_get_verb_resolves_by_name():
    assert get_verb("spark") is not None
    assert get_verb("spark").name == "spark"
    assert get_verb("nope") is None


def test_compose_prompt_rejects_unknown_verb():
    with pytest.raises(UnknownVerbError):
        compose_prompt("nope", TabContext(url="https://example.test/"))


# -- Prompt assembly -----------------------------------------------------------


def test_compose_prompt_includes_tab_context():
    tab = TabContext(
        url="https://example.test/article",
        title="An Interesting Article",
        byline="Ada Byron",
        selection="Knowledge is a delta between two models.",
    )
    prompt = compose_prompt("rhyme", tab)
    assert "https://example.test/article" in prompt
    assert "An Interesting Article" in prompt
    assert "Ada Byron" in prompt
    assert "Knowledge is a delta between two models." in prompt


def test_compose_prompt_carries_the_verb_instruction():
    tab = TabContext(url="https://example.test/")
    rhyme = compose_prompt("rhyme", tab).lower()
    # Rhyme cross-references the tab against memory and formats a 3-bullet
    # comparison.
    assert "vault" in rhyme
    assert "3" in rhyme

    spark = compose_prompt("spark", tab)
    # Spark pins the selection to today's #sparks journal or a seedling page.
    assert "#sparks" in spark
    assert "journal" in spark.lower()
    assert "seeds/" in spark

    who = compose_prompt("who", tab).lower()
    # Who profiles the author/domain against people cards + interaction logs.
    assert "people" in who
    assert "author" in who or "organization" in who


def test_rhyme_uses_vault_ingested_linkding_content():
    # AC5: linkding.py has no search/list call, so Rhyme must not promise a
    # live Linkding read. Its instruction must ground the bookmark side of the
    # comparison in content already ingested into the vault.
    prompt = compose_prompt("rhyme", TabContext(url="https://example.test/")).lower()
    assert "linkding" in prompt
    assert "ingested" in prompt, "rhyme must state Linkding content is vault-ingested"
    assert "no live linkding" in prompt, "rhyme must not promise a live Linkding read"


def test_compose_prompt_omits_absent_fields():
    prompt = compose_prompt("spark", TabContext(selection="Only the selection."))
    assert "Only the selection." in prompt
    assert "Byline:" not in prompt


def test_compose_prompt_notes_missing_selection_for_spark():
    # Spark works from the page itself when nothing is selected; the prompt
    # must not fabricate a selection section.
    prompt = compose_prompt("spark", TabContext(url="https://example.test/"))
    assert "Selected text" not in prompt
    assert "https://example.test/" in prompt


def test_compose_prompt_caps_selection_length():
    long_selection = "x" * 5000
    prompt = compose_prompt("spark", TabContext(selection=long_selection))
    assert "x" * 5000 not in prompt
    assert "truncated" in prompt.lower()
    # The cap keeps a meaningful fragment, not a gutted one.
    assert "x" * 1000 in prompt


def test_compose_prompt_caps_url_and_title():
    prompt = compose_prompt(
        "who",
        TabContext(url="https://example.test/" + "u" * 2000, title="t" * 2000),
    )
    assert len(prompt) < 5000


def test_compose_prompt_requires_some_context():
    # An empty tab context gives the agent nothing to act on.
    with pytest.raises(ValueError):
        compose_prompt("rhyme", TabContext())


def test_list_verbs_catalog_shape():
    verbs = list_verbs()
    assert len(verbs) == 3
    for verb in verbs:
        assert set(verb) == {"name", "label", "question", "needs_tab"}
