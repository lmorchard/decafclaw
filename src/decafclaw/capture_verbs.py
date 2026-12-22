"""Expressive capture verbs for the browser sidecar (#2155, #2783).

Bookmarking shouldn't just be an archive operation; it should be an active
dialogue with the user's accumulated memory. The DecafClaw browser
extension's side panel frames the Web UI, which renders pre-composed action
chips — ``rhyme``, ``spark``, ``who`` — in its empty/idle state. A chip tap
posts the active tab's context to ``POST /api/browser/verbs/{verb}`` (see
:mod:`decafclaw.web.browser_verb_routes`). This module is the daemon-side
half of that contract: the verb registry and the prompt assembly that turns
a chip tap into one agent turn, with no manual prompt typing.

The three verbs:

- ``rhyme`` — "Does this article rhyme with anything we've already seen?"
  Cross-references the active tab against the vault and formats a 3-bullet
  thematic comparison. Linkding bookmarks are used only as content already
  ingested into the vault (there is no live Linkding read in this layer).
- ``spark`` — pins selected text directly to today's ``#sparks`` journal
  entry, or links it to an active seedling page under ``seeds/``.
- ``who`` — profiles the author or organization behind the page against
  ``people/`` cards and past interaction logs.

Prompt assembly is pure string work: the agent receives the tab context
(URL, title, byline, selection) plus the verb's instruction and acts with
its normal vault/search tools. Nothing here talks to the model, the vault,
or the event bus, so the registry is fully unit-testable.
"""

from dataclasses import dataclass

# Bounds on what one tab may put into a composed prompt. The extension
# already sends excerpts; these keep a single chip tap from flooding context.
_MAX_URL_CHARS = 500
_MAX_TITLE_CHARS = 300
_MAX_BYLINE_CHARS = 200
_MAX_SELECTION_CHARS = 2000


class UnknownVerbError(ValueError):
    """Raised when a chip name is not in the registry."""


@dataclass(frozen=True)
class CaptureVerb:
    """One pre-composed capture action.

    ``label`` and ``question`` are the chip's human-facing text (the framed
    Web UI renders them in its empty/idle state); ``instruction`` is the
    agent-facing task appended to the composed prompt. ``needs_tab`` records
    whether the verb acts on the active tab — the catalog endpoint exposes it
    so the chip row knows when a tap requires relayed tab context.
    """

    name: str
    label: str
    question: str
    instruction: str
    needs_tab: bool


@dataclass(frozen=True)
class TabContext:
    """The active tab's context as the extension reports it at chip tap.

    Every field is optional; the agent works with whatever the page offers
    (a selection when there is one, the page itself when there is not).
    """

    url: str = ""
    title: str = ""
    byline: str = ""
    selection: str = ""


_VERBS: tuple[CaptureVerb, ...] = (
    CaptureVerb(
        name="rhyme",
        label="Rhyme",
        question="Does this article rhyme with anything we've already seen?",
        instruction=(
            "Cross-reference this page against the user's accumulated memory: search the "
            "vault for pages, notes, and journal entries that resonate with it. Linkding "
            "bookmarks are available only as content already ingested into the vault — "
            "there is no live Linkding search, so use only what memory already holds. "
            "Then reply with exactly 3 bullets of thematic comparison — each names one "
            "thing already in memory that this page rhymes with, what the page is doing, "
            "and why the pairing matters. If memory holds nothing close, say so plainly "
            "instead of forcing a match."
        ),
        needs_tab=True,
    ),
    CaptureVerb(
        name="spark",
        label="Spark",
        question="Pin this to today's sparks journal.",
        instruction=(
            "Pin the selected text — or the page itself when nothing is selected — into the "
            "user's memory: append it, with source attribution (title and URL), to today's "
            "journal entry under the #sparks tag using vault_journal_append. If an active "
            "seedling page under seeds/ in the vault directly grows from this fragment, link "
            "it to that seedling instead of, or alongside, the journal append. Do not create "
            "new pages unless the user asks."
        ),
        needs_tab=True,
    ),
    CaptureVerb(
        name="who",
        label="Who",
        question="Who wrote this, and what do we know?",
        instruction=(
            "Profile the author or organization behind this page against the user's "
            "knowledge: look for a people card under agent/pages/people/ (via vault_read / "
            "vault_search), scan past interaction logs and conversation archives for prior "
            "dealings with this person or domain (via conversation_search), and summarize "
            "what memory holds about them — or report plainly that memory is empty. Keep it "
            "to a short profile: who they are, prior touchpoints, and anything worth "
            "remembering from this page."
        ),
        needs_tab=True,
    ),
)

_VERB_BY_NAME = {verb.name: verb for verb in _VERBS}


def get_verb(name: str) -> CaptureVerb | None:
    """Return the registered verb, or ``None`` for an unknown chip name."""
    return _VERB_BY_NAME.get(name)


def list_verbs() -> list[dict]:
    """The chip catalog for the framed Web UI's empty/idle state (GET endpoint).

    Only human-facing chip text is exposed; the agent-facing instructions
    stay server-side and are attached at prompt-assembly time. ``needs_tab``
    tells the chip row whether a tap requires the active tab's context.
    """
    return [{"name": v.name, "label": v.label, "question": v.question, "needs_tab": v.needs_tab} for v in _VERBS]


def _clamp(text: str, limit: int) -> str:
    """Trim ``text`` to ``limit`` chars, noting the truncation."""
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit] + f"…[truncated at {limit} chars]"


def compose_prompt(verb_name: str, tab: TabContext) -> str:
    """Assemble the agent turn prompt for one chip tap.

    Raises :class:`UnknownVerbError` for an unregistered verb and
    :class:`ValueError` when the tab context is empty — a chip tap with
    nothing to act on should be rejected at the boundary, not turned into
    a vague agent turn.
    """
    verb = get_verb(verb_name)
    if verb is None:
        raise UnknownVerbError(f"unknown capture verb '{verb_name}'")

    url = _clamp(tab.url, _MAX_URL_CHARS)
    title = _clamp(tab.title, _MAX_TITLE_CHARS)
    byline = _clamp(tab.byline, _MAX_BYLINE_CHARS)
    selection = _clamp(tab.selection, _MAX_SELECTION_CHARS)
    if not (url or title or byline or selection):
        raise ValueError("tab context is empty; nothing to capture")

    lines = [
        f"[Browser sidecar capture verb: {verb.label}]",
        f"The user tapped the “{verb.label}” chip in the DecafClaw browser side panel "
        f"while reading ({verb.question} — they did not type this by hand):",
    ]
    if url:
        lines.append(f"URL: {url}")
    if title:
        lines.append(f"Title: {title}")
    if byline:
        lines.append(f"Byline: {byline}")
    if selection:
        lines.append("Selected text:")
        lines.append(f"“{selection}”")
    lines.append("")
    lines.append(verb.instruction)
    return "\n".join(lines)
