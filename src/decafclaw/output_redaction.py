"""Shared secret scrubber for tool outputs, logs, and spill artifacts (#2444).

Tool *inputs* were already protected (``secret_policy`` guards admin file
reads; the security monitor gates commands), but arbitrary tool *outputs* —
shell stdout/stderr, spill artifacts under ``tool_outputs/``, log text —
could carry leaked credentials into conversation history, archives, and the
model's context. This module holds the one deterministic scrubbing rule
those surfaces share:

- **URL userinfo credentials** — ``scheme://user:pass@host`` connection
  strings lose their userinfo (both halves; usernames are sensitive too).
- **HTTP authorization headers** — ``Authorization: Bearer ...`` /
  ``Authorization: Basic ...`` (any scheme) keep the header name and scheme
  and lose the credential value.
- **Configured secret values** — the runtime's own secrets: credential-shaped
  ``env`` config keys (plus operator-forced keys, minus operator-exempted
  ones — #2607), and every value at a ``secret_policy`` redact path. They are
  matched as whole tokens: a shorter value never matches ordinary words, and
  a longer token that merely starts with a secret value is left alone
  (partial-prefix-safe), so scrubbing cannot mangle normal text.

Like :mod:`decafclaw.secret_policy`, this is *harm reduction, not
watertightness*: a best-effort, deterministic bar that runs wherever a
result is about to become durable (the ``TurnLifecycle.TOOL_RESULT`` hook,
``tool_outputs.capture``) or be shown (the model, the UI).

The module imports only the standard library and :mod:`decafclaw.secret_policy`,
so there is no import cycle with the tool or extension layers.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import secret_policy

log = logging.getLogger(__name__)

# The fixed marker substituted for a redacted secret — the same placeholder
# ``secret_policy`` uses for admin file reads, so one convention covers both.
REDACTED = "<redacted>"

# Configured secret values shorter than this would match ordinary words;
# scrubbing them would mangle output, so they are skipped.
MIN_SECRET_VALUE_LEN = 8

# ---------------------------------------------------------------------------
# High-confidence structural patterns
# ---------------------------------------------------------------------------

# URL userinfo credentials: ``scheme://user:pass@host``. The userinfo is
# replaced wholesale (``scheme://<redacted>@host``), keeping the scheme and
# host so the model still understands the endpoint's shape. The user and
# password charsets exclude path/query characters, so a URL whose "userinfo"
# would actually be a host or query cannot match.
_URL_USERINFO_RE = re.compile(
    r"(?i)([a-z][a-z0-9+.\-]{1,30}://)"  # scheme://
    r"([^\s/:@?\"'<>]{1,256}):"  # user
    r"([^\s/@?\"'<>]{1,256})"  # password
    r"@"
)

# HTTP authorization headers. The header name and an optional scheme word
# (Bearer, Basic, ...) are kept; the credential value is dropped. The value
# must be at least 8 token-shaped characters, so prose like
# "authorization: credentials required" is not mangled.
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization\s*:\s*)"  # header name + colon
    r"(?:([A-Za-z][A-Za-z0-9_\-]{1,20})\s+)?"  # optional scheme (Bearer/Basic/...)
    r"([A-Za-z0-9._~+/=\-]{8,})"  # credential value
)


@lru_cache(maxsize=512)
def _bounded_secret_re(value: str) -> re.Pattern[str] | None:
    """Compile a whole-token matcher for one configured secret value.

    Returns ``None`` for values too short or blank to match safely. The
    lookarounds make the match partial-prefix-safe: ``sk-abc123`` matches in
    ``key=sk-abc123`` but not inside ``sk-abc123456`` (a longer token that
    merely starts with the value), so ordinary text is never mangled.
    """
    if len(value) < MIN_SECRET_VALUE_LEN or not value.strip():
        return None
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(value)}(?![A-Za-z0-9_])")


def _note(categories: list[str], category: str) -> None:
    if category not in categories:
        categories.append(category)


def scrub_text(text: str, secret_values: Sequence[str] = ()) -> tuple[str, list[str]]:
    """Scrub high-confidence secrets from ``text``.

    Returns ``(scrubbed_text, categories)`` where ``categories`` are the
    stable labels of what changed (``url userinfo credentials``,
    ``authorization header``, ``configured secret value``) — empty when
    nothing matched. Deterministic and pure: the same input always produces
    the same output, and scrubbing is idempotent (``<redacted>`` never
    re-matches).
    """
    if not text:
        return text or "", []
    categories: list[str] = []

    def _sub_url(match: re.Match[str]) -> str:
        _note(categories, "url userinfo credentials")
        return match.group(1) + REDACTED + "@"

    scrubbed = _URL_USERINFO_RE.sub(_sub_url, text)

    def _sub_auth(match: re.Match[str]) -> str:
        _note(categories, "authorization header")
        scheme = f"{match.group(2)} " if match.group(2) else ""
        return match.group(1) + scheme + REDACTED

    scrubbed = _AUTH_HEADER_RE.sub(_sub_auth, scrubbed)

    for value in secret_values:
        pattern = _bounded_secret_re(value)
        if pattern is None:
            continue

        def _sub_secret(_match: re.Match[str]) -> str:
            _note(categories, "configured secret value")
            return REDACTED

        scrubbed = pattern.sub(_sub_secret, scrubbed)

    return scrubbed, categories


def scrub_bytes(data: bytes, secret_values: Sequence[str] = ()) -> bytes:
    """Scrub UTF-8 text inside ``data``; binary payloads pass through.

    A decode failure means the bytes are not text a scrubber can protect
    faithfully (replacement characters would corrupt them), so the payload
    is returned unchanged — harm reduction, not a crash.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        log.debug("output redaction: skipping non-UTF-8 payload (%d bytes)", len(data))
        return data
    scrubbed, _ = scrub_text(text, secret_values)
    return scrubbed.encode("utf-8")


def scrub_artifact_file(path: Path | None, secret_values: Sequence[str] = ()) -> None:
    """Rewrite a spill artifact on disk with high-confidence secrets scrubbed (#2444).

    A streamed artifact is written raw while it flows, so a secret could be
    read mid-stream; the writer's close is the bounded point where the whole
    artifact is known, so it is rewritten once here. The read/write is bounded
    by the writer's disk cap, a scrub that changes nothing skips the write
    entirely, and I/O failures are logged and skipped rather than raised — a
    scrub never breaks the artifact it guards.
    """
    if path is None:
        return
    try:
        data = path.read_bytes()
    except OSError as exc:
        log.debug("output redaction: artifact scrub skipped (%s): %s", path, exc)
        return
    scrubbed = scrub_bytes(data, secret_values)
    if scrubbed == data:
        return
    try:
        path.write_bytes(scrubbed)
    except OSError as exc:
        log.warning("output redaction: artifact scrub failed (%s): %s", path, exc)


# ---------------------------------------------------------------------------
# Runtime secret values
# ---------------------------------------------------------------------------

# Key shapes that mark an ``env`` config value as a credential (#2607). The
# env section is a raw ``dict[str, str]`` — the ``secret`` field annotation
# cannot reach per-key entries — so the key name is the only signal available.
# Matching is case-insensitive; operators correct a miss in either direction
# through ``secret_policy.env_secret_keys`` / ``env_non_secret_keys``.
# Kept small and concrete on purpose: over-matching redacts ordinary config
# (the #2607 bug class), and the operator lists cover what this misses.
_ENV_SECRET_KEY_SUFFIXES: tuple[str, ...] = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD")
_ENV_SECRET_KEY_PREFIXES: tuple[str, ...] = ("AUTH",)
_ENV_SECRET_KEY_EXACT: frozenset[str] = frozenset({"KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "APIKEY", "AUTH"})


def is_credential_env_key(key: str) -> bool:
    """True if an ``env`` config key is credential-shaped (suffix, prefix, or exact name)."""
    normalized = key.strip().upper()
    if not normalized:
        return False
    if normalized in _ENV_SECRET_KEY_EXACT:
        return True
    if any(normalized.endswith(suffix) for suffix in _ENV_SECRET_KEY_SUFFIXES):
        return True
    return any(normalized.startswith(prefix) for prefix in _ENV_SECRET_KEY_PREFIXES)


def _operator_key_set(config: Any, attr: str) -> set[str]:
    policy = getattr(config, "secret_policy", None)
    entries = getattr(policy, attr, None) or []
    if isinstance(entries, str):
        entries = [entries]
    return {str(entry).strip().casefold() for entry in entries if str(entry).strip()}


def env_value_is_secret(config: Any, key: str) -> bool:
    """Whether one ``env`` config value should be scrubbed from tool output (#2607).

    The default is the key shape (:func:`is_credential_env_key`); the
    operator's ``secret_policy`` lists correct it in either direction. An
    ``env_non_secret_keys`` exemption wins over an ``env_secret_keys`` force,
    so over-redaction always has a config-only escape hatch.
    """
    normalized = key.strip().casefold()
    if not normalized:
        return False
    if normalized in _operator_key_set(config, "env_non_secret_keys"):
        return False
    if normalized in _operator_key_set(config, "env_secret_keys"):
        return True
    return is_credential_env_key(key)


def _pattern_matches(pattern: str, segments: Sequence[str]) -> bool:
    """True if a dotted pattern (single-``*`` segments) matches the concrete path."""
    pattern_segments = pattern.split(".")
    if len(pattern_segments) != len(segments):
        return False
    return all(pat == "*" or pat == seg for pat, seg in zip(pattern_segments, segments))


def _collect_secret_leaves(
    node: Any, segments: list[str], patterns: Sequence[str], out: set[str], seen: set[int] | None = None
) -> None:
    """Collect every string leaf whose concrete path matches a redact pattern.

    Walks dataclasses by field name, dicts by key, lists by index — the same
    traversal ``secret_policy.redact_json`` uses, but extracting the values
    instead of replacing them. ``seen`` guards against a config graph that
    could revisit a node (one walk per ``runtime_secret_values`` call).
    """
    if isinstance(node, (dict, list)) or (dataclasses.is_dataclass(node) and not isinstance(node, type)):
        if seen is None:
            seen = set()
        marker = id(node)
        if marker in seen:
            return
        seen.add(marker)
    if isinstance(node, dict):
        for key, value in node.items():
            _collect_secret_leaves(value, [*segments, str(key)], patterns, out, seen)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _collect_secret_leaves(value, [*segments, str(index)], patterns, out, seen)
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for field in dataclasses.fields(node):
            _collect_secret_leaves(getattr(node, field.name), [*segments, field.name], patterns, out, seen)
    elif isinstance(node, str):
        if node and any(_pattern_matches(pattern, segments) for pattern in patterns):
            out.add(node)


def runtime_secret_values(config: Any) -> tuple[str, ...]:
    """The concrete secret strings the runtime already holds (#2444, #2607).

    Two sources, both already trusted with these values:

    - credential-shaped ``env`` config keys (``*_KEY``, ``*_TOKEN``,
      ``*_SECRET``, ``*_PASSWORD``, ``AUTH*``, ...), as corrected by the
      operator's ``secret_policy.env_secret_keys`` /
      ``env_non_secret_keys`` lists. Non-credential keys (paths, base URLs,
      feature flags) are ordinary config and are NOT secrets (#2607);
    - every string leaf at a path in ``secret_policy.redaction_patterns`` —
      the ``secret``-annotation-derived set (``providers.*.api_key``,
      ``llm.api_key``, ...), the structural dict-section rules
      (``mcpServers.*.env.*``, ``mcpServers.*.headers.*``, ...), and the
      admin's ``redact_paths`` additions.

    Values shorter than :data:`MIN_SECRET_VALUE_LEN` are dropped: they would
    match ordinary words and mangle output.
    """
    if config is None:
        return ()
    values: set[str] = set()
    env = getattr(config, "env", None)
    if isinstance(env, dict):
        for key, value in env.items():
            if isinstance(value, str) and env_value_is_secret(config, key):
                values.add(value)
    patterns = secret_policy.redaction_patterns(config)
    if patterns:
        # The structural blanket ``env.*`` rule would collect every env value,
        # undoing the per-key decision; the env section is decided by key
        # shape (plus operator corrections) above instead. Admin-added
        # ``redact_paths`` (including any ``env.X`` entry) still passes
        # through the leaf walk unchanged.
        patterns = tuple(
            pattern
            for pattern in patterns
            if not (pattern in secret_policy.STRUCTURAL_REDACT_PATTERNS and pattern.split(".", 1)[0] == "env")
        )
    if patterns:
        _collect_secret_leaves(config, [], patterns, values)
    return tuple(sorted(value for value in values if len(value) >= MIN_SECRET_VALUE_LEN and value.strip()))
