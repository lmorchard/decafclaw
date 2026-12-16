"""Rotating file logging with a secret-redacting formatter (#451).

The agent runs with a single console stream (``_setup_logging`` in
``__init__.py``, driven by ``LOG_LEVEL``). This module adds three rotating
file handlers on the root logger, mirroring hermes-agent's three-handler
setup:

- ``logs/agent.log`` — INFO and above, every logger.
- ``logs/errors.log`` — WARNING and above, triage-only.
- ``logs/mattermost.log`` — only ``decafclaw.mattermost*`` loggers, via a
  logger-name filter.

All file handlers share a :class:`RedactingFormatter` that pattern-matches
known secret shapes (Bearer tokens, Slack tokens, JWTs, and long values
assigned near ``token``/``key``/``secret`` keywords) and replaces them with
``[REDACTED]`` before anything reaches disk. Extra patterns can be supplied
through ``config.logging.redact_extra_patterns``.

``logging.dir`` resolves relative to the agent data directory
(``data/{agent_id}/``) unless it is an absolute path. The console handler
keeps its existing level: the root logger level is only raised (never
lowered past the console's) so INFO records reach ``agent.log`` even when
``LOG_LEVEL=WARNING``.
"""

import logging
import re
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Config

REDACTED = "[REDACTED]"

# Ordered (pattern, replacement) pairs applied to every formatted record.
# Deliberately fail-safe: over-redaction is preferable to a leaked secret.
DEFAULT_REDACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Authorization headers: "Bearer eyJ..." / "Bearer sk-..."
    (re.compile(r"Bearer\s+[A-Za-z0-9_.\-]+"), f"Bearer {REDACTED}"),
    # Slack token shapes: xoxb-…, xoxp-…, xoxa-…, xoxr-…, xoxs-…
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]+"), REDACTED),
    # JWT-shaped: three dot-separated base64url segments of realistic length.
    # The length floor plus lookarounds keep dotted module paths
    # (logging.handlers.RotatingFileHandler) out of the match.
    (
        re.compile(
            r"(?<![A-Za-z0-9_.\-])[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}(?![A-Za-z0-9_.\-])"
        ),
        REDACTED,
    ),
    # Long values assigned near a secret keyword: api_key=…, "token": "…",
    # secret: … — keyword shapes like access_token/csrf_token/api-key are
    # covered (the prefix class includes _ and - so they reach the keyword).
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_-]*(?:token|secret|key|auth)[A-Za-z0-9_-]*)"
            r'(["\']?\s*[:=]\s*["\']?)([A-Za-z0-9_./+=@:-]{40,})'
        ),
        r"\1\2" + REDACTED,
    ),
]

# Marker attribute identifying handlers this module attached to the root
# logger, so repeated setup calls replace instead of stacking duplicates.
_FILE_HANDLER_ATTR = "_decafclaw_file_handler"


class RedactingFormatter(logging.Formatter):
    """Formatter that scrubs known secret shapes from formatted output.

    ``extra_patterns`` accepts additional regular expressions (as strings or
    compiled patterns); each match is replaced with ``[REDACTED]``.
    """

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        extra_patterns: Sequence[re.Pattern[str] | str] | None = None,
    ):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._patterns: list[tuple[re.Pattern[str], str]] = list(DEFAULT_REDACTION_PATTERNS)
        for pattern in extra_patterns or []:
            compiled = pattern if isinstance(pattern, re.Pattern) else re.compile(pattern)
            self._patterns.append((compiled, REDACTED))

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for pattern, replacement in self._patterns:
            text = pattern.sub(replacement, text)
        return text


class LoggerNamePrefixFilter(logging.Filter):
    """Keeps only records whose logger name starts with one of the prefixes."""

    def __init__(self, prefixes: tuple[str, ...] | list[str]):
        super().__init__()
        self._prefixes = tuple(prefixes)

    def filter(self, record: logging.LogRecord) -> bool:
        return any(record.name.startswith(prefix) for prefix in self._prefixes)


def _pin_console_levels(root: logging.Logger) -> int:
    """Pin existing console handlers to their current effective level.

    ``basicConfig`` leaves console handlers at NOTSET, so they inherit the
    root level. Raising the root level (so INFO records reach ``agent.log``)
    would otherwise change what the console prints; pinning first keeps the
    console behavior of ``make dev`` untouched. Returns the console level.
    """
    console_level = root.level if root.level != logging.NOTSET else logging.WARNING
    for handler in root.handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and not isinstance(handler, logging.FileHandler)
            and not getattr(handler, _FILE_HANDLER_ATTR, False)
            and handler.level == logging.NOTSET
        ):
            handler.setLevel(console_level)
    return console_level


def setup_file_logging(config: "Config") -> None:
    """Attach the rotating, redacting file handlers to the root logger (#451).

    Idempotent: handlers attached by a previous call are closed and replaced,
    so a config reload with a new ``logging.dir`` does not stack duplicates.
    """
    log_cfg = config.logging
    directory = Path(log_cfg.dir)
    if not directory.is_absolute():
        directory = config.agent_path / directory
    directory.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    _pin_console_levels(root)

    for handler in list(root.handlers):
        if getattr(handler, _FILE_HANDLER_ATTR, False):
            root.removeHandler(handler)
            handler.close()

    formatter = RedactingFormatter(
        fmt="%(asctime)s %(name)s %(levelname)s: %(message)s",
        extra_patterns=log_cfg.redact_extra_patterns,
    )

    def add(filename: str, level: int, filters: list[logging.Filter] | None = None) -> None:
        handler = RotatingFileHandler(
            directory / filename,
            maxBytes=log_cfg.rotate_bytes,
            backupCount=log_cfg.backup_count,
            encoding="utf-8",
        )
        handler.setLevel(level)
        handler.setFormatter(formatter)
        for filter_ in filters or []:
            handler.addFilter(filter_)
        setattr(handler, _FILE_HANDLER_ATTR, True)
        root.addHandler(handler)

    add("agent.log", logging.INFO)
    add("errors.log", logging.WARNING)
    add(
        "mattermost.log",
        logging.INFO,
        filters=[LoggerNamePrefixFilter(("decafclaw.mattermost",))],
    )

    # INFO records must reach agent.log even when the console was configured
    # at WARNING; never lower a level that is already more verbose.
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
