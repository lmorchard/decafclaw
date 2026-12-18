"""Per-domain politeness: robots.txt compliance and bounded concurrency.

Two cooperating pieces, both used by the ``web_research`` fetch/search tools
(issue #2620, epic #2616):

* :class:`RobotsCache` — fetches and caches ``robots.txt`` per origin and
  answers whether a user agent may fetch a path. A missing/unfetchable
  ``robots.txt`` is treated as "allow all" (the RFC 9309 default).
* :class:`HostLimiter` — bounds how many requests may be in flight per host
  and optionally spaces consecutive requests to the same host apart.

Both are dependency-free and injectable (``fetcher``, ``sleep``, ``clock``) so
tests never touch the network or sleep in real time.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import ClassVar
from urllib.parse import urlsplit

# A fetcher returns the robots.txt body for a URL, or None when it is absent
# or could not be retrieved (404, network error) — both mean "allow all".
RobotsFetcher = Callable[[str], Awaitable[str | None]]

_USERAGENT_SEP = "|"


class _Rule:
    __slots__ = ("kind", "pattern")

    def __init__(self, kind: str, pattern: str) -> None:
        self.kind = kind  # "disallow" | "allow"
        self.pattern = pattern

    def matches(self, path: str) -> bool:
        return _pattern_matches(self.pattern, path)


class RobotsRules:
    """Parsed robots.txt rules for one origin.

    Built by :func:`parse_robots`; :meth:`allows` decides whether a user agent
    may fetch a path using the standard "longest matching rule wins, Allow ties
    break ties" algorithm.
    """

    def __init__(self, groups: dict[str, list[_Rule]] | None = None) -> None:
        # group key: normalized user-agent token ("*" for the wildcard group)
        self._groups: dict[str, list[_Rule]] = groups or {}

    @classmethod
    def allow_all(cls) -> "RobotsRules":
        return cls()

    def allows(self, path: str, user_agent: str = "*") -> bool:
        rules = self._rules_for(user_agent)
        if not rules:
            return True
        best: _Rule | None = None
        for rule in rules:
            if not rule.matches(path):
                continue
            if best is None or len(rule.pattern) > len(best.pattern):
                best = rule
            elif len(rule.pattern) == len(best.pattern) and rule.kind == "allow":
                best = rule
        if best is None:
            return True
        return best.kind == "allow"

    def _rules_for(self, user_agent: str) -> list[_Rule]:
        ua = (user_agent or "*").strip().lower()
        # Prefer the most specific (longest) matching user-agent token.
        best_token: str | None = None
        best_rules: list[_Rule] = []
        for token, rules in self._groups.items():
            if _user_agent_matches(token, ua):
                if best_token is None or len(token) > len(best_token):
                    best_token = token
                    best_rules = rules
        return best_rules


def _user_agent_matches(token: str, ua: str) -> bool:
    """Google's user-agent matching: ``*`` or the UA begins with the token."""
    if token == "*":
        return True
    return ua.startswith(token)


def _pattern_matches(pattern: str, path: str) -> bool:
    """Match a robots.txt path pattern (supports ``*`` and trailing ``$``).

    Uses RFC 9309 prefix semantics: without wildcards or an end-anchor the
    pattern matches when ``path`` starts with it. ``*`` matches any run of
    characters; a trailing ``$`` anchors the end of the path.
    """
    if not pattern:
        return False
    if pattern == "/":
        return path.startswith("/")
    if "*" not in pattern and not pattern.endswith("$"):
        return path.startswith(pattern)
    end_anchor = pattern.endswith("$")
    body = pattern[:-1] if end_anchor else pattern
    regex = ".*".join(re.escape(seg) for seg in body.split("*"))
    if end_anchor:
        return re.fullmatch(regex, path) is not None
    # Prefix semantics: the translated pattern must match from the start, with
    # any trailing path content allowed.
    return re.match(regex + ".*", path) is not None


def parse_robots(text: str | None) -> RobotsRules:
    """Parse a robots.txt body into :class:`RobotsRules`.

    ``None``/empty text yields an allow-all rule set. Recognized fields:
    ``User-agent``, ``Disallow`` (empty value = allow all), ``Allow``.
    ``#`` begins a comment. Consecutive ``User-agent`` lines form one group;
    groups with the same token set are merged.
    """
    if not text:
        return RobotsRules.allow_all()

    groups: dict[str, list[_Rule]] = {}
    current_tokens: list[str] = []
    current_key: str | None = None
    last_field: str | None = None

    def set_group(tokens: list[str]) -> str:
        key = _USERAGENT_SEP.join(sorted(tokens)) or "*"
        groups.setdefault(key, [])
        return key

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, _, value = line.partition(":")
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            token = (value or "*").lower()  # robots UA matching is case-insensitive
            if last_field == "user-agent":
                current_tokens.append(token)  # continuation of this group
            else:
                current_tokens = [token]  # a new group begins
            current_key = set_group(current_tokens)
            last_field = "user-agent"
        elif field in ("disallow", "allow"):
            if current_key is None:
                current_tokens = ["*"]  # rule with no preceding User-agent group
                current_key = set_group(current_tokens)
            if value:  # an empty Disallow/Allow value adds no rule
                groups[current_key].append(_Rule(field, value))
            last_field = field

    return RobotsRules(groups)


class RobotsCache:
    """Caches parsed robots.txt per origin and answers allow/deny queries.

    ``fetcher`` is an async callable ``(robots_url) -> str | None``. When it is
    ``None`` (or the fetch fails), the origin is treated as allow-all. Parsed
    rules are cached for ``ttl`` seconds per origin, fetched at most once at a
    time per origin (an :class:`asyncio.Lock` guards the fetch).
    """

    _ALLOW_ALL: ClassVar[RobotsRules] = RobotsRules.allow_all()

    def __init__(
        self,
        *,
        fetcher: RobotsFetcher | None = None,
        ttl: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetcher = fetcher
        self._ttl = ttl
        self._clock = clock
        self._cache: dict[str, tuple[float, RobotsRules]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def allowed(self, url: str, *, user_agent: str = "*") -> bool:
        """True when ``user_agent`` may fetch ``url`` per its origin's robots.txt."""
        origin = _origin(url)
        if origin is None:
            return False
        rules = await self._rules_for(origin)
        path = _path(url)
        return rules.allows(path, user_agent)

    async def _rules_for(self, origin: str) -> RobotsRules:
        entry = self._cache.get(origin)
        now = self._clock()
        if entry is not None and now - entry[0] < self._ttl:
            return entry[1]
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            entry = self._cache.get(origin)
            now = self._clock()
            if entry is not None and now - entry[0] < self._ttl:
                return entry[1]
            rules = self._ALLOW_ALL
            if self._fetcher is not None:
                try:
                    text = await self._fetcher(f"{origin}/robots.txt")
                except Exception:  # fail open: an unfetchable robots.txt allows all
                    text = None
                rules = parse_robots(text)
            self._cache[origin] = (self._clock(), rules)
            return rules

    def invalidate(self, origin: str | None = None) -> None:
        """Drop cached rules (all origins, or just ``origin``)."""
        if origin is None:
            self._cache.clear()
        else:
            self._cache.pop(origin, None)


class HostLimiter:
    """Bounds concurrent requests per host and optionally spaces them out.

    ``max_per_host`` caps in-flight requests to a single host via a per-host
    :class:`asyncio.Semaphore`. ``min_interval`` (seconds) enforces a minimum
    gap between consecutive requests to the same host using an injectable
    ``sleep`` so tests need not wait in real time.
    """

    def __init__(
        self,
        *,
        max_per_host: int = 2,
        min_interval: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_per_host < 1:
            raise ValueError("max_per_host must be >= 1")
        self._max_per_host = max_per_host
        self._min_interval = min_interval
        self._sleep = sleep
        self._semas: dict[str, asyncio.Semaphore] = {}
        self._interval_locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    def _semaphore(self, host: str) -> asyncio.Semaphore:
        sem = self._semas.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self._max_per_host)
            self._semas[host] = sem
        return sem

    def slot(self, host: str) -> "_HostSlot":
        """Return an async context manager that reserves a per-host request slot."""
        return _HostSlot(self, host)

    async def _acquire(self, host: str) -> None:
        sem = self._semaphore(host)
        await sem.acquire()
        if self._min_interval > 0:
            lock = self._interval_locks.get(host)
            if lock is None:
                lock = asyncio.Lock()
                self._interval_locks[host] = lock
            async with lock:
                now = time.monotonic()
                last = self._last.get(host)
                if last is not None:
                    wait = self._min_interval - (now - last)
                    if wait > 0:
                        await self._sleep(wait)
                self._last[host] = time.monotonic()

    def _release(self, host: str) -> None:
        self._semaphore(host).release()


class _HostSlot:
    """Async context manager returned by :meth:`HostLimiter.slot`."""

    __slots__ = ("_limiter", "_host", "_acquired")

    def __init__(self, limiter: HostLimiter, host: str) -> None:
        self._limiter = limiter
        self._host = host
        self._acquired = False

    async def __aenter__(self) -> None:
        await self._limiter._acquire(self._host)
        self._acquired = True

    async def __aexit__(self, *exc_info: object) -> bool:
        if self._acquired:
            self._limiter._release(self._host)
            self._acquired = False
        return False


def _origin(url: str) -> str | None:
    """``scheme://host[:port]`` for ``url``, or None when unparseable."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname
    if parsed.port:
        return f"{parsed.scheme}://{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}"


def _path(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "/"
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return path
