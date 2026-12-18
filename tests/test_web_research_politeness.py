"""Tests for web_research per-domain politeness (issue #2620).

Covers robots.txt compliance (parsing + per-origin cached fetching) and the
per-host concurrency limiter. No test sleeps in real time or hits the network:
the robots fetcher and the limiter's sleep are injected.
"""

import asyncio

import pytest

from decafclaw.web_research import HostLimiter, RobotsCache, parse_robots

# -- robots.txt parsing ------------------------------------------------------


def test_parse_none_allows_all():
    assert parse_robots(None).allows("/anything") is True
    assert parse_robots("").allows("/anything") is True


def test_parse_wildcard_disallow():
    rules = parse_robots("User-agent: *\nDisallow: /private\n")
    assert rules.allows("/private") is False
    assert rules.allows("/private/deep/page") is False
    assert rules.allows("/public") is True


def test_empty_disallow_allows_everything():
    rules = parse_robots("User-agent: *\nDisallow:\n")
    assert rules.allows("/secret") is True
    assert rules.allows("/anything") is True


def test_disallow_root_blocks_all():
    rules = parse_robots("User-agent: *\nDisallow: /\n")
    assert rules.allows("/anything") is False
    assert rules.allows("/") is False


def test_specific_user_agent_group():
    text = "User-agent: badbot\nDisallow: /\n\nUser-agent: *\nDisallow: /private\n"
    rules = parse_robots(text)
    assert rules.allows("/anything", user_agent="badbot") is False
    assert rules.allows("/private/x", user_agent="other") is False
    assert rules.allows("/public", user_agent="other") is True


def test_user_agent_prefix_matching():
    rules = parse_robots("User-agent: Googlebot\nDisallow: /\n")
    assert rules.allows("/x", user_agent="Googlebot") is False
    assert rules.allows("/x", user_agent="Googlebot-News") is False  # prefix match
    # A non-matching UA falls through to the wildcard group (none here) -> allow.
    assert rules.allows("/x", user_agent="Otherbot") is True


def test_allow_overrides_disallow_on_longer_match():
    text = "User-agent: *\nDisallow: /private\nAllow: /private/public\n"
    rules = parse_robots(text)
    assert rules.allows("/private/public/page") is True  # longer Allow wins
    assert rules.allows("/private/secret") is False  # only Disallow matches


def test_wildcard_and_end_anchor_patterns():
    rules = parse_robots("User-agent: *\nDisallow: /news/*.html\n")
    assert rules.allows("/news/a.html") is False
    assert rules.allows("/news/a.aspx") is True
    anchored = parse_robots("User-agent: *\nDisallow: /tmp$")
    assert anchored.allows("/tmp") is False
    assert anchored.allows("/tmp/x") is True


def test_comments_ignored():
    rules = parse_robots("User-agent: *\n# a comment\nDisallow: /x # trailing\n")
    assert rules.allows("/x") is False
    assert rules.allows("/y") is True


# -- RobotsCache: per-origin fetch + cache -----------------------------------


async def test_robots_cache_blocks_and_allows():
    async def fetcher(url):
        return "User-agent: *\nDisallow: /secret\n"

    cache = RobotsCache(fetcher=fetcher)
    assert await cache.allowed("https://example.com/secret/page") is False
    assert await cache.allowed("https://example.com/public") is True


async def test_robots_cache_fetches_once_per_origin():
    calls: list[str] = []

    async def fetcher(url):
        calls.append(url)
        return "User-agent: *\nDisallow: /secret\n"

    cache = RobotsCache(fetcher=fetcher)
    await cache.allowed("https://example.com/a")
    await cache.allowed("https://example.com/b")
    await cache.allowed("https://example.com/secret/c")
    assert calls == ["https://example.com/robots.txt"]  # fetched a single time


async def test_robots_cache_distinct_origins_fetch_separately():
    calls: list[str] = []

    async def fetcher(url):
        calls.append(url)
        return "User-agent: *\nDisallow: /secret\n"

    cache = RobotsCache(fetcher=fetcher)
    await cache.allowed("https://example.com/secret")
    await cache.allowed("https://other.com/secret")
    assert sorted(calls) == ["https://example.com/robots.txt", "https://other.com/robots.txt"]


async def test_robots_cache_fetch_failure_fails_open():
    async def fetcher(url):
        raise RuntimeError("network down")

    cache = RobotsCache(fetcher=fetcher)
    # An unfetchable robots.txt must not block fetching (RFC 9309 default).
    assert await cache.allowed("https://example.com/anything") is True


async def test_robots_cache_without_fetcher_allows_all():
    cache = RobotsCache(fetcher=None)
    assert await cache.allowed("https://example.com/anything") is True


async def test_robots_cache_respects_ttl():
    now = [1000.0]
    fetches = []

    async def fetcher(url):
        fetches.append(url)
        return "User-agent: *\nDisallow: /secret\n"

    cache = RobotsCache(fetcher=fetcher, ttl=60, clock=lambda: now[0])
    await cache.allowed("https://example.com/secret")
    assert len(fetches) == 1
    now[0] += 61  # expire the cached rules
    await cache.allowed("https://example.com/secret")
    assert len(fetches) == 2  # re-fetched after TTL


async def test_robots_cache_invalidate():
    fetches = []

    async def fetcher(url):
        fetches.append(url)
        return "User-agent: *\nDisallow: /secret\n"

    cache = RobotsCache(fetcher=fetcher)
    await cache.allowed("https://example.com/secret")
    cache.invalidate("https://example.com")
    await cache.allowed("https://example.com/secret")
    assert len(fetches) == 2


async def test_robots_cache_bad_url_denied():
    cache = RobotsCache(fetcher=None)
    assert await cache.allowed("not a url") is False


# -- HostLimiter: bounded per-host concurrency -------------------------------


async def test_host_limiter_caps_concurrency():
    limiter = HostLimiter(max_per_host=2)
    state = {"inside": 0, "max_seen": 0}
    release = asyncio.Event()
    started = asyncio.Event()

    async def task():
        async with limiter.slot("host-a"):
            state["inside"] += 1
            state["max_seen"] = max(state["max_seen"], state["inside"])
            if state["inside"] >= 2:
                started.set()
            await release.wait()
            state["inside"] -= 1

    tasks = [asyncio.create_task(task()) for _ in range(5)]
    await asyncio.wait_for(started.wait(), timeout=2)
    release.set()
    await asyncio.gather(*tasks)
    assert state["max_seen"] <= 2


async def test_host_limiter_isolates_hosts():
    """Two different hosts each get their own concurrency budget."""
    limiter = HostLimiter(max_per_host=1)
    both_inside = asyncio.Event()
    state = {"a": 0, "b": 0}

    async def hold(host, key):
        async with limiter.slot(host):
            state[key] += 1
            if state["a"] >= 1 and state["b"] >= 1:
                both_inside.set()
            await asyncio.wait_for(both_inside.wait(), timeout=2)

    # If hosts were not isolated, one host's slot would block the other and
    # both_inside would never be set (the wait_for would time out).
    await asyncio.wait_for(asyncio.gather(hold("h1", "a"), hold("h2", "b")), timeout=3)
    assert state == {"a": 1, "b": 1}


async def test_host_limiter_min_interval_spaces_requests():
    slept: list[float] = []

    async def fake_sleep(delay):
        slept.append(delay)

    limiter = HostLimiter(max_per_host=4, min_interval=5.0, sleep=fake_sleep)
    # Two consecutive requests to the same host: the second must request a delay.
    async with limiter.slot("h"):
        pass
    async with limiter.slot("h"):
        pass
    assert slept and all(d > 0 for d in slept)


async def test_host_limiter_min_interval_skipped_when_ttl_not_elapsed():
    slept: list[float] = []

    async def fake_sleep(delay):
        slept.append(delay)

    limiter = HostLimiter(max_per_host=4, min_interval=5.0, sleep=fake_sleep)
    async with limiter.slot("h"):
        pass
    # A request to a *different* host must not be delayed by host h's interval.
    async with limiter.slot("other"):
        pass
    assert slept == []


def test_host_limiter_rejects_bad_max():
    with pytest.raises(ValueError):
        HostLimiter(max_per_host=0)
