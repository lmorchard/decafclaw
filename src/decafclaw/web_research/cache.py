"""A lightweight TTL cache for web_research search results and extractions.

Backed by SQLite (the same crash-recoverable, human-readable storage the
project uses for embeddings), so a restart never loses cache entries and
concurrent readers/writers are safe via SQLite's own locking.

Two invariants the issue (#2620) calls out are enforced here:

* **Never cache empty or error responses.** :func:`is_cacheable` rejects
  ``None``, blank strings, the project's ``[error: ...]`` tool-error convention,
  and dicts carrying a truthy ``error`` key; :meth:`TTLCache.set` refuses to
  write anything :func:`is_cacheable` rejects.
* **Keys are namespaced by backend/mode** via :meth:`TTLCache.make_key`, so a
  snippet-only search result never collides with a full-page extraction of the
  same query.
"""

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..media import ToolResult

# Separator for cache-key components; unlikely to appear in queries/URLs.
_KEY_SEP = "\x1f"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_research_cache (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_web_research_cache_expiry ON web_research_cache (expires_at);
"""


def is_cacheable(value: Any) -> bool:
    """True when ``value`` is a non-empty, non-error response worth caching.

    Rejects ``None``, blank/whitespace-only strings, strings using the
    ``[error: ...]`` convention, and mappings with a truthy ``error`` key.
    Everything else (including structured search/extraction payloads) is
    cacheable.
    """
    if value is None:
        return False
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return False
        return not stripped.startswith("[error:")
    if isinstance(value, ToolResult):
        # A ToolResult is cacheable only when its text is a real body.
        return is_cacheable(value.text)
    if isinstance(value, dict):
        if value.get("error"):
            return False
        # Otherwise require at least one non-empty value.
        return any(is_cacheable(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(is_cacheable(v) for v in value)
    return True


def default_cache_path(agent_dir: Path | str) -> Path:
    """Where the cache SQLite file lives for an agent directory."""
    return Path(agent_dir) / "web_research_cache.sqlite3"


class TTLCache:
    """A SQLite-backed cache with per-entry TTL expiry.

    ``clock`` is injectable so tests can expire entries without waiting. Each
    operation opens its own short-lived connection, which keeps the cache safe
    across threads/tasks and crash-recoverable.
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_ttl: float = 3600.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_path = Path(db_path)
        self._default_ttl = default_ttl
        self._clock = clock
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.executescript(_SCHEMA)
        return conn

    @staticmethod
    def make_key(*parts: str) -> str:
        """Deterministic key from ordered parts (e.g. backend, mode, query).

        Including the backend and mode in the parts keeps a snippet-only result
        from colliding with a full-page extraction of the same query.
        """
        joined = _KEY_SEP.join(parts)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()

    def get(self, key: str) -> str | None:
        """Return the cached value for ``key`` when present and unexpired."""
        now = self._clock()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM web_research_cache WHERE key = ? AND expires_at > ?",
                (key, now),
            ).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: Any, *, ttl: float | None = None) -> bool:
        """Store ``value`` under ``key``. Returns False (and writes nothing)
        when :func:`is_cacheable` rejects the value."""
        if not is_cacheable(value):
            return False
        if not isinstance(value, str):
            value = json.dumps(value, default=str)
        ttl = self._default_ttl if ttl is None else ttl
        now = self._clock()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO web_research_cache (key, value, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (key, value, now, now + ttl),
            )
        return True

    def delete(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM web_research_cache WHERE key = ?", (key,))

    def purge_expired(self) -> int:
        """Remove expired entries; returns how many were deleted."""
        now = self._clock()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM web_research_cache WHERE expires_at <= ?", (now,))
            return cur.rowcount if cur.rowcount is not None else 0

    def clear(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM web_research_cache")
