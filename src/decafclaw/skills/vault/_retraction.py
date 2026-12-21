"""Claim-level retraction ("forget") records for the vault (#2663).

A *retraction* is a durable, human-readable record that a previously
consolidated claim, preference, or fact was withdrawn. Records are
append-only JSONL under the agent's vault folder
(``agent/retractions.jsonl``), so they survive dream consolidation and
compaction without mutating the append-only archives (``archive.jsonl``,
journal entries) or user-owned notes.

Two consumers act on retractions:

- ``dream`` consults the active record set during consolidation and must
  not re-introduce a retracted claim from historical journal/conversation
  hits (see ``skills/dream/SKILL.md``).
- Page-level suppression is separate: a page whose frontmatter carries
  ``retracted: true`` is excluded from proactive retrieval injection by
  ``extensions/vault_retrieval.py``.

The file is deliberately plain JSONL: a human can read, edit, or delete
lines in Obsidian or any text editor to curate what has been forgotten.
"""

import json
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

RETRACTIONS_FILENAME = "retractions.jsonl"


def retractions_path(config) -> Path:
    """Path of the append-only retraction record file under ``agent/``."""
    return config.vault_agent_dir / RETRACTIONS_FILENAME


def record_retraction(
    config,
    claim: str,
    *,
    page: str = "",
    superseded_by: str = "",
    source_ref: str = "",
    reason: str = "",
    now: datetime | None = None,
) -> dict:
    """Append one retraction record to ``agent/retractions.jsonl``.

    Returns the stored record. Only non-empty optional fields are written,
    so a minimal record is exactly ``{"claim": ..., "retracted_at": ...}``.
    """
    record: dict = {
        "claim": claim.strip(),
        "retracted_at": (now or datetime.now()).isoformat(timespec="seconds"),
    }
    for key, value in (
        ("page", page),
        ("superseded_by", superseded_by),
        ("source_ref", source_ref),
        ("reason", reason),
    ):
        stripped = value.strip() if isinstance(value, str) else ""
        if stripped:
            record[key] = stripped

    path = retractions_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def load_retractions(config) -> list[dict]:
    """Read all well-formed retraction records, oldest first.

    Fail-open per line: malformed JSON, non-object lines, and records
    without a ``claim`` are skipped with a warning instead of aborting the
    whole read — a hand-edited file must never break consolidation.
    """
    path = retractions_path(config)
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        log.warning("Could not read retraction record %s", path, exc_info=True)
        return []
    records: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            log.warning("Skipping malformed retraction line %d in %s", lineno, path)
            continue
        if isinstance(obj, dict) and str(obj.get("claim", "")).strip():
            records.append(obj)
        else:
            log.warning("Skipping retraction line %d in %s (no claim)", lineno, path)
    return records


def format_retractions(records: list[dict]) -> str:
    """Render retraction records as a compact list for the model."""
    if not records:
        return "No retractions recorded."
    lines = []
    for r in records:
        extras = []
        for key, label in (
            ("page", "page"),
            ("superseded_by", "superseded by"),
            ("source_ref", "source"),
            ("reason", "reason"),
        ):
            value = r.get(key)
            if value:
                extras.append(f"{label}: {value}")
        suffix = f" ({'; '.join(extras)})" if extras else ""
        lines.append(f'- {r.get("retracted_at", "?")}: "{r.get("claim", "")}"{suffix}')
    return "\n".join(lines)
