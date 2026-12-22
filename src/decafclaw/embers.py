"""Ambient connection embers (#2153) — browser tab fingerprints meeting the vault.

When the user browses, the browser companion extension sends a debounced
tab fingerprint (URL + title + description) to ``POST /api/browser/tab``.
This module evaluates that fingerprint out-of-band against three personal
knowledge sources:

- **People cards** — vault pages under ``agent/pages/people/`` (folder
  convention, case-insensitive); a person's name appearing in the tab
  metadata is a strong match.
- **Vault embeddings** — local semantic search (:mod:`decafclaw.embeddings`)
  over the fingerprint text and any quoted phrase ("meme") in it.
- **Linkding bookmarks** — the self-hosted bookmark service's search API,
  when ``linkding_url``/``linkding_token`` are configured (option or env).

When resonance clears the similarity threshold (or a person/bookmark match
lands), an *ember* record is appended to the shared asides store
(:mod:`decafclaw.asides`) with ``kind="ember"`` plus ember fields
(``ember_kind`` ∈ rhyme/person/meme, ``entity``, ``source``, ``tab_url``,
``tab_title``). The record rides the existing ``aside_created`` wire event
to the sidecar tray, which renders it as a quiet pill; clicking the pill
opens the two-sentence resonance card with the 1-turn actions:

- **Stash** — :func:`stash_ember` appends the connection to today's vault
  journal and closes the record (``status="stashed"``).
- **Discuss** — the aside fork endpoint seeds a dedicated session with the
  connection (``status="forked"``).
- **Dismiss** — the record evaporates (``status="dismissed"``).

Quiet-by-default governors: embers only run when ``config.extensions``
carries an ``ember_observer`` entry (registered by
:mod:`decafclaw.extensions.ember_observer`), share the manual snooze file
with the aside tray, and pass their own :class:`decafclaw.asides.RateGate`
(minimum interval + rolling daily cap). Unclicked embers evaporate when
the fingerprint URL changes (:func:`evaporate_pending_embers`). Every
failure path is logged and swallowed — browsing must never break.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

from . import asides, embeddings

log = logging.getLogger(__name__)

#: Ember resonance kinds, in the order the issue's pills present them.
EMBER_KINDS = ("rhyme", "person", "meme")

#: Tie-break order when two candidates score equally: a named person beats
#: a quoted meme, which beats a looser semantic rhyme.
_KIND_PRIORITY = ("person", "meme", "rhyme")

#: Display icons per kind (mirrored in the tray UI).
EMBER_ICONS = {"rhyme": "⚡", "person": "👤", "meme": "💡"}

DEFAULT_MIN_SIMILARITY = 0.72
DEFAULT_MIN_INTERVAL_SECONDS = 900.0
DEFAULT_MAX_PER_DAY = 6
DEFAULT_LINKDING_TIMEOUT_SEC = 3.0

#: Quoted phrases — the meme shape, same heuristic the aside observer uses.
_QUOTED_RE = re.compile(r"[\"“]([^\"”\n]{3,48})[\"”]")


@dataclass
class TabFingerprint:
    """One debounced tab navigation: where the user is and what it is."""

    url: str
    title: str = ""
    description: str = ""

    def text(self) -> str:
        """The matchable surface: title plus description."""
        return f"{self.title} {self.description}".strip()


@dataclass
class EmberMatch:
    """A resonance candidate that cleared the bar."""

    kind: str
    entity: str
    source: str
    score: float = 0.0
    detail: str = ""


# -- Config gate --------------------------------------------------------------------


def ember_options(config: Any) -> dict[str, Any] | None:
    """Return ``config.extensions.ember_observer`` options, or ``None``.

    ``None`` means embers are dark: no entry, or an explicitly disabled
    one. The entry is the feature's opt-in switch, mirroring
    ``aside_observer``.
    """
    entries = getattr(config, "extensions", None) or {}
    entry = entries.get("ember_observer")
    if entry is None or getattr(entry, "enabled", True) is False:
        return None
    return dict(getattr(entry, "options", None) or {})


def emissions_path(config: Any) -> Path:
    """Ember emission-history path beside the asides store."""
    return Path(config.workspace_path) / "ember_emissions.json"


def rate_gate(config: Any, options: dict[str, Any], *, clock: Callable[[], float] = time.time) -> asides.RateGate:
    """Build the ember governors: shared snooze file, own emission budget."""
    try:
        min_interval = float(options.get("min_interval_seconds", DEFAULT_MIN_INTERVAL_SECONDS))
    except (TypeError, ValueError):
        min_interval = DEFAULT_MIN_INTERVAL_SECONDS
    try:
        max_per_day = int(options.get("max_per_day", DEFAULT_MAX_PER_DAY))
    except (TypeError, ValueError):
        max_per_day = DEFAULT_MAX_PER_DAY
    return asides.RateGate(
        min_interval_seconds=min_interval,
        max_per_day=max_per_day,
        clock=clock,
        snooze_file=asides.snooze_path(config),
        emissions_file=emissions_path(config),
    )


def normalize_url(url: str) -> str:
    """Canonical key for dedupe/evaporation: trimmed, no fragment, no trailing slash."""
    cleaned = (url or "").strip().split("#", 1)[0]
    return cleaned.rstrip("/")


# -- Source 1: people cards -----------------------------------------------------------


def list_people_cards(config: Any) -> list[dict[str, str]]:
    """Vault people cards: ``*.md`` files under a ``people/`` folder in the pages dir.

    The folder convention (``agent/pages/people/``) is the discovery rule;
    the file stem is the person's name (Obsidian-compatible).
    """
    pages_dir = Path(config.vault_agent_pages_dir)
    cards: list[dict[str, str]] = []
    try:
        entries = sorted(pages_dir.iterdir())
    except OSError:
        return []
    for person_dir in entries:
        if not person_dir.is_dir() or person_dir.name.lower() != "people":
            continue
        try:
            md_files = sorted(person_dir.glob("*.md"))
        except OSError:
            continue
        for md in md_files:
            cards.append({"name": md.stem, "path": str(md)})
    return cards


def _name_in_text(name: str, text: str) -> bool:
    """True when ``name`` appears in ``text`` as whole words (case-insensitive)."""
    name = (name or "").strip()
    if not name:
        return False
    pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", re.IGNORECASE)
    return bool(pattern.search(text))


# -- Source 2: quoted memes -------------------------------------------------------------


def extract_meme_phrases(text: str, limit: int = 3) -> list[str]:
    """Quoted phrases (the meme shape) in ``text``, deduped, capped at ``limit``."""
    phrases: list[str] = []
    for match in _QUOTED_RE.finditer(text or ""):
        phrase = match.group(1).strip()
        if phrase and phrase not in phrases:
            phrases.append(phrase)
        if len(phrases) >= limit:
            break
    return phrases


# -- Source 3: Linkding bookmarks --------------------------------------------------------


def _linkding_credentials(options: dict[str, Any]) -> tuple[str, str]:
    url = str(options.get("linkding_url") or os.environ.get("LINKDING_URL") or "").strip()
    token = str(options.get("linkding_token") or os.environ.get("LINKDING_TOKEN") or "").strip()
    return url, token


class LinkdingClient:
    """Minimal Linkding bookmarks search client (``GET /api/bookmarks/?q=``).

    Fail-open: any configuration gap or transport error yields no results
    rather than raising. The underlying :class:`httpx.AsyncClient` is built
    once, off the event loop (its constructor runs synchronous SSL setup —
    the #2216 pattern used by the ntfy channel).
    """

    def __init__(self, base_url: str, token: str, *, timeout: float = DEFAULT_LINKDING_TIMEOUT_SEC):
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            async with self._lock:
                if self._client is None:
                    self._client = await asyncio.to_thread(httpx.AsyncClient, timeout=self._timeout)
        return self._client

    async def search(self, query: str) -> list[dict[str, Any]]:
        """Bookmark dicts matching ``query``; empty on any failure."""
        query = (query or "").strip()
        if not self._base_url or not self._token or not query:
            return []
        try:
            client = await self._get_client()
            response = await client.get(
                f"{self._base_url}/api/bookmarks/",
                params={"q": query},
                headers={"Authorization": f"Bearer {self._token}"},
            )
            response.raise_for_status()
            payload = response.json()
        except Exception as e:  # noqa: BLE001 - a bookmark miss must not break browsing
            log.warning("Linkding search failed: %s", e)
            return []
        results = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(results, list):
            return []
        return [b for b in results if isinstance(b, dict)]

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def linkding_client_from_options(options: dict[str, Any]) -> LinkdingClient | None:
    """Client when both URL and token are configured (option, then env); else ``None``."""
    url, token = _linkding_credentials(options)
    if not url or not token:
        return None
    try:
        timeout = float(options.get("linkding_timeout_sec", DEFAULT_LINKDING_TIMEOUT_SEC))
    except (TypeError, ValueError):
        timeout = DEFAULT_LINKDING_TIMEOUT_SEC
    return LinkdingClient(url, token, timeout=timeout)


# -- Evaluation ------------------------------------------------------------------------


def _page_label(file_path: str) -> str:
    """Human label for a vault hit: the file stem (project names as authored)."""
    if not file_path:
        return "your vault"
    return Path(file_path).stem


def _search_keywords(text: str, limit: int = 6) -> str:
    words = re.findall(r"[A-Za-z0-9']+", text or "")
    return " ".join(words[:limit])


def _host_of(url: str) -> str:
    try:
        return urlparse(url).netloc
    except ValueError:
        return ""


def _threshold_of(options: dict[str, Any]) -> float:
    try:
        return float(options.get("min_similarity", DEFAULT_MIN_SIMILARITY))
    except (TypeError, ValueError):
        return DEFAULT_MIN_SIMILARITY


async def _person_candidates(config: Any, text: str) -> list[EmberMatch]:
    """People cards whose name appears as whole words in the tab metadata."""
    candidates: list[EmberMatch] = []
    for card in await asyncio.to_thread(list_people_cards, config):
        if _name_in_text(card["name"], text):
            candidates.append(EmberMatch(kind="person", entity=card["name"], source="people-card", score=0.95))
    return candidates


async def _meme_candidates(
    config: Any, text: str, search: Callable[..., Awaitable[list[dict]]], linkding: Any, threshold: float
) -> list[EmberMatch]:
    """Quoted phrases that resonate with a vault page or a Linkding bookmark."""
    candidates: list[EmberMatch] = []
    for phrase in extract_meme_phrases(text):
        hits = await search(config, phrase, top_k=1)
        if hits and float(hits[0].get("similarity", 0.0)) >= threshold:
            candidates.append(
                EmberMatch(
                    kind="meme",
                    entity=phrase,
                    source="vault",
                    score=float(hits[0].get("similarity", 0.0)),
                    detail=_page_label(str(hits[0].get("file_path", ""))),
                )
            )
            continue
        if linkding is not None:
            bookmarks = await linkding.search(phrase)
            if bookmarks:
                title = str(bookmarks[0].get("title") or "").strip()
                candidates.append(EmberMatch(kind="meme", entity=phrase, source="linkding", score=0.9, detail=title))
    return candidates


async def _rhyme_candidates(
    config: Any,
    fingerprint: TabFingerprint,
    text: str,
    search: Callable[..., Awaitable[list[dict]]],
    linkding: Any,
    threshold: float,
) -> list[EmberMatch]:
    """The whole fingerprint resonating with a vault page or a bookmark."""
    candidates: list[EmberMatch] = []
    hits = await search(config, text, top_k=1)
    if hits and float(hits[0].get("similarity", 0.0)) >= threshold:
        candidates.append(
            EmberMatch(
                kind="rhyme",
                entity=_page_label(str(hits[0].get("file_path", ""))),
                source="vault",
                score=float(hits[0].get("similarity", 0.0)),
            )
        )
    if linkding is not None:
        bookmarks = await linkding.search(_search_keywords(fingerprint.title or text))
        if bookmarks:
            title = str(bookmarks[0].get("title") or bookmarks[0].get("url") or "").strip()
            candidates.append(EmberMatch(kind="rhyme", entity=title, source="linkding", score=0.85))
    return candidates


async def evaluate_fingerprint(
    config: Any,
    fingerprint: TabFingerprint,
    *,
    options: dict[str, Any] | None = None,
    search: Callable[..., Awaitable[list[dict]]] | None = None,
    linkding: Any | None = None,
) -> EmberMatch | None:
    """Match a tab fingerprint against people cards, embeddings, and Linkding.

    Returns the best :class:`EmberMatch` above the bar, or ``None`` when
    nothing resonates. ``search`` (async, defaults to
    :func:`decafclaw.embeddings.search_similar`) and ``linkding`` (a
    :class:`LinkdingClient`-shaped object) are injectable for tests.
    """
    options = options or {}
    threshold = _threshold_of(options)
    text = fingerprint.text()
    if not text:
        return None
    if search is None:
        search = embeddings.search_similar

    candidates: list[EmberMatch] = []
    candidates += await _person_candidates(config, text)
    candidates += await _meme_candidates(config, text, search, linkding, threshold)
    candidates += await _rhyme_candidates(config, fingerprint, text, search, linkding, threshold)

    if not candidates:
        return None
    candidates.sort(key=lambda c: (-c.score, _KIND_PRIORITY.index(c.kind) if c.kind in _KIND_PRIORITY else 99))
    return candidates[0]


# -- Record building and resolution side effects ------------------------------------------


def resonance_line(match: EmberMatch, fingerprint: TabFingerprint) -> str:
    """The two-sentence resonance card text shown when the pill is clicked."""
    where = (fingerprint.title or "").strip() or _host_of(fingerprint.url) or "this page"
    if match.kind == "person":
        return (
            f"Browsing {where} touches {match.entity}, who has a people card in your vault. "
            "Worth a glance before you move on."
        )
    if match.kind == "meme":
        echo = match.detail or "something in your vault"
        return (
            f'The phrase "{match.entity}" echoes {echo} on this page — a meme you have parked before. '
            "Stash it, or let it glow and fade."
        )
    source_label = "your Linkding bookmarks" if match.source == "linkding" else "your vault"
    return (
        f"{where} rhymes with {match.entity} from {source_label}. "
        "Two sentences is all an ember gets — tap to keep the spark or let it fade."
    )


def build_ember_record(
    match: EmberMatch, fingerprint: TabFingerprint, *, now: datetime | None = None
) -> dict[str, Any]:
    """An aside-store record carrying the ember contract (#2153)."""
    record = asides.new_aside(
        origin_conv_id="",
        topic=match.entity,
        prompt=resonance_line(match, fingerprint),
        now=now,
    )
    record.update(
        {
            "kind": "ember",
            "ember_kind": match.kind,
            "entity": match.entity,
            "source": match.source,
            "tab_url": fingerprint.url,
            "tab_title": fingerprint.title,
        }
    )
    return record


def stash_ember(config: Any, aside: dict[str, Any]) -> bool:
    """Append the connection to today's vault journal entry.

    Best-effort like :func:`decafclaw.asides.record_aside_answer`: a vault
    write failure is logged, never raised — the aside record itself is the
    durable close.
    """
    try:
        now = datetime.now()
        journal_dir = config.vault_agent_journal_dir / str(now.year)
        journal_dir.mkdir(parents=True, exist_ok=True)
        filepath = journal_dir / f"{now:%Y-%m-%d}.md"
        entity = str(aside.get("entity") or aside.get("topic") or "").strip()
        tab = str(aside.get("tab_title") or aside.get("tab_url") or "").strip()
        prompt = str(aside.get("prompt") or "").strip()
        entry = f"\n## {now:%Y-%m-%d %H:%M}\n\n- **tags:** ember, stashed\n\n"
        line = ""
        if entity:
            line += f"**Ember:** {entity}"
        if tab:
            line += f" while browsing {tab}"
        if prompt:
            line += f" — {prompt}"
        entry += line + "\n"
        with open(filepath, "a", encoding="utf-8") as fh:
            fh.write(entry)
        return True
    except Exception as e:  # noqa: BLE001 - journal write is best-effort
        log.warning("Ember stash journal write failed: %s", e)
        return False


def evaporate_pending_embers(config: Any, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Close every pending ember as ``evaporated`` (navigation moved on).

    Called when a new, different fingerprint arrives: unclicked embers from
    the previous page quietly evaporate (acceptance criterion 3). Returns
    the updated records so the route can publish resolution events.
    """
    evaporated: list[dict[str, Any]] = []
    for record in asides.read_asides(config):
        if record.get("kind") != "ember" or record.get("status") != "pending":
            continue
        updated = asides.resolve_aside(config, str(record.get("id") or ""), "evaporated", now=now)
        if updated is not None:
            evaporated.append(updated)
    return evaporated
