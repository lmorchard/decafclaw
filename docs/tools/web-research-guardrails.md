# Web Research Guardrails: SSRF, Politeness, and Caching

The native `web_research` skill (epic [#2616]) performs web search and page
extraction. Issue [#2620] adds the shared guardrail and caching layer its
search/extraction/research tools are built on. The code lives in the
`decafclaw.web_research` package (`src/decafclaw/web_research/`) and is
dependency-free and injectable so it is fully testable without a network.

[#2616]: https://github.com/lmorchard/decafclaw/issues/2616
[#2620]: https://github.com/lmorchard/decafclaw/issues/2620

## How it works

### SSRF protection (`ssrf.py`)

Blocks fetches that would target non-public addresses **before any outbound
request** is made.

- `assert_url_allowed(url, *, allowlist=(), resolver=None)` raises
  `SSRFBlockedError` unless the URL is safe to fetch. `check_url(...)` is the
  non-raising `bool` companion.
- `guarded_fetch(url, fetch, *, allowlist=(), resolver=None, **kwargs)` applies
  the guard and only then `await fetch(url, **kwargs)`, so a blocked URL never
  reaches the network.

Blocked by default: loopback (`127.0.0.0/8`, `::1`), link-local
(`169.254.0.0/16` — which includes the cloud-metadata endpoint
`169.254.169.254`), RFC1918 private ranges (`10/8`, `172.16/12`, `192.168/16`),
IPv6 ULA (`fc00::/7`), multicast, reserved, unspecified, and CGNAT
(`100.64/10`). The comprehensive `is_global`/`is_private` checks back these up,
and IPv4-mapped IPv6 addresses (`::ffff:127.0.0.1`) are unwrapped before the
check. Hostnames are resolved (via an injectable resolver; the default uses
`socket.getaddrinfo`) and **every** resolved address must be globally
routable. Resolution failure fails closed.

`allowlist` accepts hostnames (exact, case-insensitive) and IP/CIDR literals to
opt specific trusted targets back in.

### Politeness (`politeness.py`)

- `RobotsCache(fetcher=..., ttl=..., clock=...)` fetches `robots.txt` per origin
  (at most one fetch at a time per origin, guarded by an `asyncio.Lock`) and
  caches parsed rules for `ttl` seconds. `await cache.allowed(url,
  user_agent=...)` answers allow/deny using RFC 9309 semantics: longest matching
  rule wins, `Allow` breaks ties, `*` and trailing `$` wildcards are supported,
  and an empty `Disallow:` allows everything. A missing or unfetchable
  `robots.txt` fails open (allows all). The `fetcher` is an async
  `(robots_url) -> str | None` callable, so tests inject canned bodies.
- `HostLimiter(max_per_host=2, min_interval=0.0, sleep=asyncio.sleep)` bounds
  in-flight requests per host with a per-host `asyncio.Semaphore` and optionally
  spaces consecutive requests to the same host apart. Use
  `async with limiter.slot(host):` around a request. The `sleep` callable is
  injectable so tests need not wait in real time.

### TTL cache (`cache.py`)

`TTLCache(db_path, *, default_ttl=3600.0, clock=time.time)` is a SQLite-backed
cache (crash-recoverable, safe across tasks/threads via SQLite locking).

- `set(key, value, *, ttl=None)` returns `False` and writes **nothing** when
  `is_cacheable(value)` rejects the value: `None`, blank/whitespace strings,
  the `[error: ...]` tool-error convention, or mappings with a truthy `error`
  key. Valid results are stored and `get(key)` serves them within the TTL.
- `make_key(*parts)` builds a deterministic key; pass the backend and mode
  (e.g. `make_key("searxng", "snippet", query)`) so a snippet-only result never
  collides with a full-page extraction of the same query.
- `purge_expired()`, `delete(key)`, and `clear()` assist maintenance.
  `default_cache_path(agent_dir)` computes the conventional file location.

## Configuration

Every knob has a working default, and each constructor takes its dependency as
an argument so a caller can substitute it.

- `TTLCache(db_path, *, default_ttl=3600.0, clock=time.time)`: cache location and
  lifetime. The conventional location comes from `default_cache_path(agent_dir)`.
- `RobotsCache(fetcher=..., ttl=..., clock=...)`: how long parsed `robots.txt`
  rules stay cached per origin.
- `HostLimiter(max_per_host=2, min_interval=0.0, sleep=asyncio.sleep)`: concurrent
  requests per host and the minimum spacing between them.
- `assert_url_allowed(url, *, allowlist=(), resolver=None)`: `allowlist` admits
  otherwise blocked hosts, and `resolver` replaces DNS for tests.

## Relationship to the skill

These modules are the foundation; the `web_research` skill's search providers
(#2617), extraction (#2618), and research pipeline (#2619) import them, and
#2621 wires the skill into ingestion/writing skills and agents. The guard is
applied at the fetch boundary, so no outbound request can target a private
address regardless of which tool initiates it.

## See also

- #2616 the `web_research` epic.
- #2617 search providers, #2618 extraction, and #2619 the research pipeline,
  which import these modules.
- #2621, which wires the skill into ingestion, writing skills, and agents.