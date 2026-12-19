"""Linkding bookmark save with immediate warm-vault ingestion (#2154).

Two halves share one core:

1. **Bookmark creation** — ``POST {linkding_url}/api/bookmarks/`` on the
   user's self-hosted Linkding service (``Authorization: Token`` header,
   per the Linkding API docs). Credentials resolve from the ``linkding``
   config block (``LINKDING_URL``/``LINKDING_TOKEN`` env vars win).
2. **Immediate ingestion** — when warm readability text is in hand (the
   browser sidecar's active tab, or text the agent already extracted),
   the text is written straight into a vault source note under
   ``agent/pages/sources/`` and indexed into embeddings. No second fetch,
   so paywall/auth-wall scraper failures cannot lose the page.

Tag auto-suggestion reads the existing vault tag taxonomy
(:func:`decafclaw.tags.collect_all_tags`, the same scan ``vault_tags``
reports) and matches title/description/URL tokens against it.
"""

import asyncio
import logging
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from .embeddings import delete_entries, index_entry
from .frontmatter import build_composite_text, parse_frontmatter, serialize_frontmatter
from .skills.vault._events import KIND_CREATE, KIND_UPDATE, publish_vault_changed
from .tags import collect_all_tags

log = logging.getLogger(__name__)

# Cap on auto-suggested tags per save; more than a handful per bookmark is
# noise in both Linkding and the vault.
DEFAULT_TAG_LIMIT = 5

# Minimum token length for taxonomy matching and the stopword list that
# keeps common words from matching topic tags ("the", "and", ...).
_MIN_TOKEN_LEN = 2
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "your",
        "you",
        "how",
        "why",
        "what",
        "when",
        "where",
        "who",
        "which",
        "will",
        "just",
        "about",
        "into",
        "over",
        "after",
        "before",
        "https",
        "http",
        "com",
        "www",
        "org",
        "net",
    }
)

_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*")


class LinkdingError(Exception):
    """Linkding configuration or API failure, surfaced as a tool error."""


def _make_client(timeout: float) -> httpx.AsyncClient:
    """Build the HTTP client. Tests monkeypatch this seam."""
    return httpx.AsyncClient(timeout=timeout)


def credentials(config) -> tuple[str, str]:
    """``(base_url, token)`` from the ``linkding`` config block, stripped."""
    url = str(config.linkding.url or "").strip().rstrip("/")
    token = str(config.linkding.token or "").strip()
    return url, token


def configured(config) -> bool:
    """True when both URL and token are present."""
    url, token = credentials(config)
    return bool(url and token)


def _error_snippet(text: str, limit: int = 200) -> str:
    snippet = " ".join((text or "").split())
    return snippet[:limit]


async def create_bookmark(
    config,
    *,
    url: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    unread: bool = True,
) -> dict[str, Any]:
    """Create the bookmark via the Linkding REST API; returns its JSON body.

    Raises :class:`LinkdingError` when unconfigured or the API fails —
    callers turn that into a ``[error: ...]`` tool result.
    """
    base, token = credentials(config)
    if not base or not token:
        raise LinkdingError(
            "Linkding is not configured: set linkding.url and linkding.token "
            "in config.json, or the LINKDING_URL/LINKDING_TOKEN environment variables"
        )
    payload: dict[str, Any] = {"url": url, "unread": bool(unread)}
    if title:
        payload["title"] = title
    if description:
        payload["description"] = description
    if tags:
        # Linkding's create serializer reads the tag list from "tag_names".
        payload["tag_names"] = list(tags)
    try:
        timeout = float(config.linkding.timeout_sec)
    except (TypeError, ValueError):
        timeout = 10.0
    client = _make_client(timeout)
    try:
        # A present `disable_scraping` query parameter tells Linkding not to
        # fetch the page server-side. The caller supplies the metadata and any
        # warm text, so a second fetch can only reintroduce paywall/auth-wall
        # failures.
        response = await client.post(
            f"{base}/api/bookmarks/",
            params={"disable_scraping": "true"},
            json=payload,
            headers={"Authorization": f"Token {token}"},
        )
    except httpx.HTTPError as exc:
        raise LinkdingError(f"Linkding request failed: {exc}") from exc
    finally:
        await client.aclose()
    if response.status_code >= 400:
        raise LinkdingError(f"Linkding API returned {response.status_code}: {_error_snippet(response.text)}")
    try:
        data = response.json()
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


# -- Tag auto-suggestion ------------------------------------------------------


def _token_set(text: str) -> set[str]:
    """Lowercased word tokens from ``text``, stopwords and short tokens dropped."""
    tokens: set[str] = set()
    for match in _WORD_RE.finditer(text or ""):
        token = match.group(0).lower().strip("-")
        if len(token) >= _MIN_TOKEN_LEN and token not in _STOPWORDS:
            tokens.add(token)
    return tokens


def suggest_tags(config, text: str, limit: int = DEFAULT_TAG_LIMIT) -> list[str]:
    """Tags from the vault taxonomy that match words in ``text``.

    A tag matches when at least one of its words appears among the text
    tokens; multi-word tags rank higher the larger share of their words
    matched. Ties break toward more widely used tags, then alphabetically,
    so results are deterministic. Sync file walk — callers run it in a
    thread.
    """
    taxonomy = collect_all_tags(config)
    tokens = _token_set(text)
    if not taxonomy or not tokens or limit <= 0:
        return []
    scored: list[tuple[float, int, str]] = []
    for norm, info in taxonomy.items():
        words = [w for w in norm.split() if w]
        if not words:
            continue
        matched = sum(1 for w in words if w in tokens)
        if matched == 0:
            continue
        scored.append((matched / len(words), info["count"], str(info["display"])))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [display for _share, _count, display in scored[:limit]]


# -- Warm vault ingestion ------------------------------------------------------


def sources_dir(config) -> Path:
    """``agent/pages/sources/`` — where saved-bookmark notes live."""
    return Path(config.vault_agent_pages_dir) / "sources"


def _slugify(text: str, fallback: str) -> str:
    """ASCII-fold ``text`` into a safe file stem; falls back when empty."""
    folded = unicodedata.normalize("NFKD", text or "")
    ascii_text = folded.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_text).strip("-").lower()
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:80] or fallback).strip("-") or "source"


def _unique_path(directory: Path, stem: str) -> Path:
    candidate = directory / f"{stem}.md"
    suffix = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{suffix}.md"
        suffix += 1
    return candidate


def _read_note(path: Path) -> tuple[dict[str, Any], str]:
    """Parse a source note (sync; call through ``asyncio.to_thread``)."""
    return parse_frontmatter(path.read_text(encoding="utf-8", newline=""))


def _find_note_by_url(directory: Path, url: str) -> Path | None:
    """The existing source note whose frontmatter ``source_url`` matches."""
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.md")):
        try:
            metadata, _body = parse_frontmatter(path.read_text(encoding="utf-8", newline=""))
        except (OSError, UnicodeDecodeError) as exc:
            log.debug("linkding: could not read %s: %s", path, exc)
            continue
        if str(metadata.get("source_url") or "").strip() == url:
            return path
    return None


async def save_source_note(
    config,
    *,
    url: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    content: str = "",
    event_bus=None,
) -> dict[str, Any] | None:
    """Write or update the vault source note for a saved bookmark.

    The warm ``content`` becomes the note body (replacing a prior body on
    re-save of the same URL); an existing note is found by its
    ``source_url`` frontmatter and updated in place. The note is indexed
    into embeddings immediately so it is searchable without waiting for a
    batch pass. Returns ``None`` when there is no content and no prior note
    to update (nothing warm to ingest).
    """
    content = (content or "").strip()
    directory = sources_dir(config)
    existing = await asyncio.to_thread(_find_note_by_url, directory, url)
    if not content and existing is None:
        return None

    if existing is not None:
        path = existing
        try:
            previous_metadata, previous_body = await asyncio.to_thread(_read_note, path)
        except (OSError, UnicodeDecodeError):
            previous_metadata, previous_body = {}, ""
    else:
        path = _unique_path(directory, _slugify(title, _slugify(url.rsplit("/", 1)[-1] or url, "source")))
        previous_metadata, previous_body = {}, ""

    metadata: dict[str, Any] = dict(previous_metadata)
    metadata["title"] = title or url
    metadata["source_url"] = url
    metadata["source"] = "linkding"
    metadata["saved"] = date.today().isoformat()
    if description:
        metadata["summary"] = description
    if tags:
        merged: list[str] = []
        for tag in list(previous_metadata.get("tags") or []) + list(tags):
            tag = str(tag).strip()
            if tag and tag not in merged:
                merged.append(tag)
        if merged:
            metadata["tags"] = merged
    body = content if content else previous_body

    text = serialize_frontmatter(metadata, body)
    await asyncio.to_thread(_write_text, path, text)

    rel_path = str(path.resolve().relative_to(Path(config.vault_root).resolve()))
    await publish_vault_changed(
        event_bus,
        config,
        kind=KIND_CREATE if existing is None else KIND_UPDATE,
        path=rel_path,
    )

    # Index immediately: delete any prior embedding row, then embed the
    # frontmatter-enriched composite (same shape vault_write uses).
    source_type = "page"  # under agent/ — the curated-page tier
    indexed = False
    try:
        await asyncio.to_thread(delete_entries, config, rel_path, source_type=source_type)
        embed_metadata, embed_body = parse_frontmatter(text)
        indexed = await index_entry(
            config,
            rel_path,
            build_composite_text(embed_metadata, embed_body),
            source_type=source_type,
        )
    except Exception as exc:  # noqa: BLE001 — embedding failures must not lose the note
        log.warning("linkding: embedding index failed for %s: %s", rel_path, exc)

    return {
        "path": rel_path,
        "created": existing is None,
        "indexed": bool(indexed),
    }


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


# -- Orchestrator ----------------------------------------------------------------


async def save_bookmark(
    config,
    *,
    url: str,
    title: str = "",
    description: str = "",
    tags: list[str] | None = None,
    unread: bool = True,
    content: str = "",
    event_bus=None,
) -> dict[str, Any]:
    """Save a bookmark end-to-end: Linkding create + warm vault ingestion.

    Shared by the ``linkding_save`` tool and the sidecar's
    ``POST /api/browser/linkding/save`` route. Tag auto-suggestion fills
    ``tags`` from the vault taxonomy when none are given. A vault-note
    failure after a successful bookmark never fails the save — it is
    reported in ``vault_note_error`` instead.
    """
    url = (url or "").strip()
    if not url:
        raise LinkdingError("url is required")

    tag_list = [str(t).strip() for t in (tags or []) if str(t).strip()]
    suggested: list[str] = []
    if not tag_list:
        suggestion_text = " ".join(part for part in (title, description, url) if part)
        suggested = await asyncio.to_thread(suggest_tags, config, suggestion_text)
        tag_list = suggested

    bookmark = await create_bookmark(
        config, url=url, title=title, description=description, tags=tag_list, unread=unread
    )

    note_info: dict[str, Any] | None = None
    note_error = ""
    try:
        note_info = await save_source_note(
            config,
            url=url,
            title=title,
            description=description,
            tags=tag_list,
            content=content,
            event_bus=event_bus,
        )
    except OSError as exc:
        log.warning("linkding: vault source note write failed: %s", exc)
        note_error = str(exc)

    return {
        "bookmark": bookmark,
        "tags": tag_list,
        "suggested_tags": suggested,
        "vault_note": note_info,
        "vault_note_error": note_error,
    }
