"""Guardrails and caching for the native ``web_research`` skill (epic #2616).

This package holds the shared, dependency-free building blocks that the
web_research search/extraction/research tools are built on (issues #2617-#2619):

* :mod:`decafclaw.web_research.ssrf` — reject loopback/link-local/RFC1918 and
  other non-public addresses before any outbound request (``assert_url_allowed``,
  ``check_url``, ``guarded_fetch``).
* :mod:`decafclaw.web_research.politeness` — per-origin ``robots.txt``
  compliance (``RobotsCache``) and bounded per-host concurrency (``HostLimiter``).
* :mod:`decafclaw.web_research.cache` — a SQLite-backed TTL cache that never
  stores empty or error responses (``TTLCache``, ``is_cacheable``).
"""

from .cache import TTLCache, default_cache_path, is_cacheable
from .politeness import HostLimiter, RobotsCache, RobotsRules, parse_robots
from .ssrf import SSRFBlockedError, assert_url_allowed, check_url, guarded_fetch, is_blocked_address

__all__ = [
    "SSRFBlockedError",
    "HostLimiter",
    "RobotsCache",
    "RobotsRules",
    "TTLCache",
    "assert_url_allowed",
    "check_url",
    "default_cache_path",
    "guarded_fetch",
    "is_blocked_address",
    "is_cacheable",
    "parse_robots",
]
