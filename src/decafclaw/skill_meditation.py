"""Skill meditation pass (#2170).

Deterministic audit core that closes the loop from accumulated friction
back into skill definitions. Friction reaches the agent through postmortem
pages, journal ``#postmortem`` entries, the improvement inbox, and the shell
scope denial ledger — but the loop into ``SKILL.md`` bodies was manual, so
skills stayed frozen with stale assumptions while later turns repeated the
same mistakes.

The module harvests those friction records, enumerates the REGISTERED
skills (names, tiers, real SKILL.md paths — never hallucinated ones), and
turns reviewed amendments into unified-diff artifacts under
``workspace/skill_meditations/<stamp>/``. It is the supervised meditation
pattern shared with the specialist run reviewer (``agent_review.py``,
#2304): proposals exist for human approval only — this module NEVER mutates
a SKILL.md in place.

Runnable on demand (``!meditate`` / ``/meditate`` via the bundled meditate
skill) and from cron (``python -m decafclaw.skill_meditation --write``).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from pathlib import Path
from typing import Any, Iterable

from .improvement_inbox import read_items
from .shell_scope_rules import scope_ledger_path

log = logging.getLogger(__name__)

#: How far back (in days) the harvesters look for recent friction.
DEFAULT_WINDOW_DAYS = 14

#: Per-source caps so one chatty source cannot flood the digest.
MAX_RECORDS_PER_SOURCE = 20

#: A shell pattern denied at least this many times counts as repeated.
REPEATED_DENIAL_THRESHOLD = 2

#: Denied commands quoted as evidence per repeated pattern.
DENIED_COMMAND_SAMPLES = 3

#: Inbox statuses that still represent actionable friction. ``archived`` and
#: ``dismissed`` are terminal human decisions and stay out of the digest.
ACTIONABLE_INBOX_STATUSES = ("pending", "exported")

#: Artifact directory under the agent-writable workspace.
MEDITATIONS_DIRNAME = "skill_meditations"

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_FRONTMATTER_SUMMARY_RE = re.compile(r"^summary:\s*(.+?)\s*$", re.MULTILINE)


@dataclass
class FrictionRecord:
    """One harvested friction signal, with provenance back to its source."""

    source: str  # "postmortem" | "journal" | "inbox" | "shell_ledger"
    summary: str  # one-line digest for the meditation pass
    detail: str = ""  # body/snippet the agent may need to classify the gap
    locator: str = ""  # file path or record id, so claims stay checkable
    skill_hints: list[str] = field(default_factory=list)  # registered skill names mentioned


# ------------------------------------------------------------------ harvesting


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("skill meditation: cannot read %s: %s", path, exc)
        return None


def _strip_frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return text
    lines = text.splitlines()
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            return "\n".join(lines[idx + 1 :]).strip()
    return text


def _first_meaningful_line(text: str) -> str:
    """First non-heading, non-empty line of the body (after frontmatter)."""
    for line in _strip_frontmatter(text).splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return stripped
    return ""


def harvest_postmortems(
    config: Any, *, days: int = DEFAULT_WINDOW_DAYS, limit: int = MAX_RECORDS_PER_SOURCE, now: datetime | None = None
) -> list[FrictionRecord]:
    """Recent postmortem pages from ``agent/pages/postmortems/`` (by mtime)."""
    directory = Path(config.vault_agent_pages_dir) / "postmortems"
    if not directory.is_dir():
        return []
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    pages: list[tuple[float, Path]] = []
    for path in sorted(directory.glob("*.md")):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if datetime.fromtimestamp(mtime, tz=timezone.utc) < cutoff:
            continue
        pages.append((mtime, path))
    pages.sort(key=lambda pair: pair[0], reverse=True)

    records: list[FrictionRecord] = []
    for _mtime, path in pages[:limit]:
        text = _read_text(path)
        if text is None:
            continue
        summary_match = _FRONTMATTER_SUMMARY_RE.search(_frontmatter_block(text))
        summary = summary_match.group(1).strip() if summary_match else _first_meaningful_line(text)
        records.append(
            FrictionRecord(
                source="postmortem",
                summary=summary or path.stem,
                detail=_strip_frontmatter(text),
                locator=str(path),
            )
        )
    return records


def _frontmatter_block(text: str) -> str:
    if not text.startswith("---"):
        return ""
    lines = text.splitlines()
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            return "\n".join(lines[1:idx])
    return ""


def _journal_entry_has_postmortem_tag(block: str) -> bool:
    """True when a journal entry block carries the ``postmortem`` tag.

    Accepts both shapes ``vault_journal_append`` writes: the
    ``- **tags:**`` bullet and inline ``#postmortem`` tokens (#318).
    """
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("- **tags:**"):
            tags = [tag.strip().lstrip("#").lower() for tag in stripped[len("- **tags:**") :].split(",")]
            if "postmortem" in tags:
                return True
        elif re.search(r"(?<!\S)#postmortem\b", stripped, re.IGNORECASE):
            return True
    return False


def harvest_journal(
    config: Any, *, days: int = DEFAULT_WINDOW_DAYS, limit: int = MAX_RECORDS_PER_SOURCE, now: datetime | None = None
) -> list[FrictionRecord]:
    """Journal entries tagged ``#postmortem`` within the window."""
    journal_dir = Path(config.vault_agent_journal_dir)
    if not journal_dir.is_dir():
        return []
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).date()
    records: list[FrictionRecord] = []
    for path in sorted(journal_dir.rglob("*.md"), reverse=True):
        if len(records) >= limit:
            break
        stem = path.stem
        try:
            file_date = datetime.strptime(stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if file_date < cutoff:
            continue
        text = _read_text(path)
        if text is None:
            continue
        blocks = re.split(r"(?m)^(?=## )", text)
        for block in blocks:
            if not block.startswith("## ") or not _journal_entry_has_postmortem_tag(block):
                continue
            heading = block.splitlines()[0].lstrip("#").strip()
            body = _strip_journal_metadata(block)
            records.append(
                FrictionRecord(
                    source="journal",
                    summary=_first_meaningful_line(body) or heading,
                    detail=body,
                    locator=f"{path} ## {heading}",
                )
            )
            if len(records) >= limit:
                break
    return records


def _strip_journal_metadata(block: str) -> str:
    """Drop the heading and metadata bullets, keep the entry content."""
    lines = block.splitlines()
    kept = [
        line for line in lines[1:] if not line.strip().startswith(("- **tags:**", "- **channel:**", "- **thread:**"))
    ]
    return "\n".join(kept).strip()


def harvest_inbox(config: Any, *, limit: int = MAX_RECORDS_PER_SOURCE) -> list[FrictionRecord]:
    """Actionable (unarchived) improvement-inbox items, newest last in file order."""
    items = read_items(config)
    actionable = [item for item in items if item.get("status") in ACTIONABLE_INBOX_STATUSES]
    records: list[FrictionRecord] = []
    for item in actionable[-limit:]:
        title = str(item.get("title") or "").strip() or str(item.get("id") or "inbox item")
        detail_parts = [
            str(item.get("observed_friction") or "").strip(),
            str(item.get("suggested_improvement") or "").strip(),
        ]
        records.append(
            FrictionRecord(
                source="inbox",
                summary=title,
                detail="\n".join(part for part in detail_parts if part),
                locator=str(item.get("id") or ""),
            )
        )
    return records


def _read_ledger_records(path: Path) -> list[dict[str, Any]]:
    """Tolerant JSONL read: malformed lines are logged and skipped."""
    text = _read_text(path)
    if text is None:
        return []
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            log.warning("skill meditation: skipping malformed shell ledger line in %s", path)
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def harvest_shell_ledger(
    config: Any,
    *,
    threshold: int = REPEATED_DENIAL_THRESHOLD,
    samples: int = DENIED_COMMAND_SAMPLES,
) -> list[FrictionRecord]:
    """Shell scope patterns the human denied repeatedly (missing guidance)."""
    path = scope_ledger_path(config)
    if not path.exists():
        return []  # no human decisions recorded yet — normal, not an error
    denied: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for record in _read_ledger_records(path):
        if record.get("approved") is not False:
            continue
        scope = str(record.get("scope") or "").strip()
        pattern = str(record.get("pattern") or "").strip()
        if not scope or not pattern:
            continue
        denied.setdefault((scope, pattern), []).append(record)

    records: list[FrictionRecord] = []
    repeated = [(key, entries) for key, entries in denied.items() if len(entries) >= threshold]
    repeated.sort(key=lambda pair: (len(pair[1]), pair[0]), reverse=True)
    for (scope, pattern), entries in repeated[:MAX_RECORDS_PER_SOURCE]:
        recent = entries[-samples:]
        commands = "; ".join(
            str(entry.get("command") or "").strip() for entry in recent if str(entry.get("command") or "").strip()
        )
        records.append(
            FrictionRecord(
                source="shell_ledger",
                summary=f"{len(entries)} denials of shell pattern {pattern!r} in scope {scope!r}",
                detail=f"Denied commands (recent): {commands}",
                locator=str(path),
            )
        )
    return records


def harvest(config: Any, *, days: int = DEFAULT_WINDOW_DAYS, now: datetime | None = None) -> list[FrictionRecord]:
    """All friction sources, in harvest order: postmortems, journal, inbox, ledger."""
    records: list[FrictionRecord] = []
    records.extend(harvest_postmortems(config, days=days, now=now))
    records.extend(harvest_journal(config, days=days, now=now))
    records.extend(harvest_inbox(config))
    records.extend(harvest_shell_ledger(config))
    return records


# ------------------------------------------------------- registry and hints


def _skill_md_path(info: Any) -> Path | None:
    """Resolve a SkillInfo to its real SKILL.md path (directory or file form)."""
    location = Path(info.location)
    if location.name == "SKILL.md":
        return location
    candidate = location / "SKILL.md"
    if candidate.exists():
        return candidate
    return None


def registered_skills(config: Any) -> list[dict[str, str]]:
    """Read-only enumeration of registered skills: name, trust tier, SKILL.md path.

    Trust decision recorded in ``tests/test_discovered_skills_consumers.py``:
    this is a read-only enumeration for audit digests. It grants no
    capability — no activation, no tools.py import, no in-place mutation —
    so workspace-tier (agent-writable) entries are safe to list; the
    proposal barrier lives in :func:`propose_amendment`.
    """
    discovered: Iterable[Any] = config.discovered_skills
    seen: dict[str, dict[str, str]] = {}
    for info in discovered:
        name = str(info.name or "").strip()
        if not name or name in seen:
            continue  # discovery already dedupes by priority; defensive second pass
        md_path = _skill_md_path(info)
        seen[name] = {
            "name": name,
            "tier": str(info.trust_tier or ""),
            "path": str(md_path) if md_path else "",
        }
    return sorted(seen.values(), key=lambda entry: entry["name"].lower())


_WORD_BOUNDARY_CACHE: dict[str, re.Pattern[str]] = {}


def _mention_pattern(name: str) -> re.Pattern[str]:
    pattern = _WORD_BOUNDARY_CACHE.get(name)
    if pattern is None:
        pattern = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", re.IGNORECASE)
        _WORD_BOUNDARY_CACHE[name] = pattern
    return pattern


def _mention_hits(text: str, names: list[str]) -> list[str]:
    return [name for name in names if _mention_pattern(name).search(text)]


def hint_records(records: list[FrictionRecord], skills: list[dict[str, str]]) -> list[FrictionRecord]:
    """Annotate records with registered skill names they mention (in place)."""
    names = [entry["name"] for entry in skills]
    for record in records:
        record.skill_hints = _mention_hits(f"{record.summary}\n{record.detail}", names)
    return records


def build_digest_markdown(records: list[FrictionRecord], skills: list[dict[str, str]]) -> str:
    """Human/LLM-readable digest of the harvested friction plus the registry."""
    lines = ["# Skill meditation digest", ""]
    counts: dict[str, int] = {}
    for record in records:
        counts[record.source] = counts.get(record.source, 0) + 1
    for source in ("postmortem", "journal", "inbox", "shell_ledger"):
        lines.append(f"- {source}: {counts.get(source, 0)}")
    lines.append("")
    for source in ("postmortem", "journal", "inbox", "shell_ledger"):
        section = [record for record in records if record.source == source]
        if not section:
            continue
        lines.append(f"## {source}")
        for record in section:
            hint = f" [hints: {', '.join(record.skill_hints)}]" if record.skill_hints else ""
            locator = f" — {record.locator}" if record.locator else ""
            lines.append(f"-{hint} {record.summary}{locator}")
        lines.append("")
    lines.append("## Registered skills")
    for entry in skills:
        path = f": {entry['path']}" if entry["path"] else " (path unresolved)"
        lines.append(f"- {entry['name']} ({entry['tier'] or 'unknown tier'}){path}")
    if not skills:
        lines.append("- (none discovered)")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------- proposal barrier


@dataclass
class Amendment:
    """One proposed, reviewable amendment to a registered SKILL.md."""

    skill: str
    mode: str
    skill_path: Path
    diff: str
    diff_path: Path
    proposed_path: Path


def _resolve_skill_path(config: Any, name: str) -> Path:
    """Map a skill name to its real SKILL.md path, or fail listing the registry.

    Failing this way is the anti-hallucination barrier: a proposal can only
    ever target a path a discovered skill actually names.
    """
    target = (name or "").strip().lower()
    skills = registered_skills(config)
    for entry in skills:
        if entry["name"].lower() == target:
            if not entry["path"]:
                raise ValueError(f"skill {name!r} has no resolvable SKILL.md path")
            return Path(entry["path"])
    available = ", ".join(entry["name"] for entry in skills) or "(none discovered)"
    raise ValueError(f"no registered skill named {name!r}. Registered skills: {available}")


def _normalize_heading(heading: str) -> str:
    return re.sub(r"\s+", " ", heading.lstrip("#").strip()).lower()


def _find_heading(lines: list[str], want: str) -> int | None:
    for idx, line in enumerate(lines):
        match = _HEADING_RE.match(line.rstrip("\n"))
        if match and _normalize_heading(match.group(2)) == want:
            return idx
    return None


def _replace_section(text: str, heading: str, content: str) -> str:
    """Replace one section's body, keeping its heading line and siblings."""
    if not heading or not heading.strip():
        raise ValueError("replace_section mode requires a heading (e.g. '## Rules' or 'Rules')")
    want = _normalize_heading(heading)
    lines = text.splitlines(keepends=True)
    start = _find_heading(lines, want)
    if start is None:
        available = sorted(
            {match.group(2).strip() for line in lines if (match := _HEADING_RE.match(line.rstrip("\n")))}
        )
        raise ValueError(f"no section with heading {heading!r} in SKILL.md; headings present: {available}")
    match = _HEADING_RE.match(lines[start].rstrip("\n"))
    assert match is not None
    level = len(match.group(1))
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        heading_match = _HEADING_RE.match(lines[idx].rstrip("\n"))
        if heading_match and len(heading_match.group(1)) <= level:
            end = idx
            break
    heading_line = lines[start] if lines[start].endswith("\n") else lines[start] + "\n"
    new_lines = [heading_line]
    # Keep a blank line after the heading when the original had one, so the
    # diff stays minimal (and identical-content proposals are detectable).
    if start + 1 < end and lines[start + 1].strip() == "":
        new_lines.append("\n")
    new_lines.append(content.strip("\n") + "\n")
    return "".join(lines[:start] + new_lines + lines[end:])


def _stamp_dir(base: Path, now: datetime | None = None) -> Path:
    """``base/<stamp>/`` with a collision-avoiding suffix (agent_review pattern)."""
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    out_dir = base / stamp
    counter = 2
    while out_dir.exists():
        out_dir = base / f"{stamp}-{counter}"
        counter += 1
    return out_dir


def read_skill_body(config: Any, name: str) -> tuple[Path, str]:
    """Return ``(path, text)`` for a registered skill's SKILL.md.

    The amendment source-data read: the model needs the CURRENT body to draft
    a minimal amendment (especially for ``replace_section``), and bundled
    skill bodies live outside the workspace, where ``workspace_read`` cannot
    reach them. Registry validation is the same anti-hallucination barrier
    :func:`propose_amendment` uses.
    """
    path = _resolve_skill_path(config, name)
    text = _read_text(path)
    if text is None:
        raise ValueError(f"cannot read the SKILL.md at {path}")
    return path, text


def propose_amendment(
    config: Any,
    *,
    skill: str,
    mode: str,
    content: str,
    heading: str = "",
    now: datetime | None = None,
) -> Amendment:
    """Validate an amendment, compute its unified diff, and write the artifacts.

    The only writes are the proposal artifacts under
    ``workspace/skill_meditations/<stamp>/`` — the target SKILL.md is never
    modified. Returns the :class:`Amendment` carrying the diff text and the
    artifact paths; raises ``ValueError`` with operator-actionable messages.
    """
    if not content or not content.strip():
        raise ValueError("content must not be empty — propose the amendment text, not a blank change")
    normalized_mode = (mode or "append").strip().lower()
    if normalized_mode not in ("append", "replace_section"):
        raise ValueError(f"unknown mode {mode!r}; use 'append' or 'replace_section'")

    skill_path = _resolve_skill_path(config, skill)
    original = _read_text(skill_path)
    if original is None:
        raise ValueError(f"cannot read the target SKILL.md at {skill_path}")

    if normalized_mode == "append":
        proposed = original.rstrip("\n") + "\n\n" + content.strip("\n") + "\n"
    else:
        proposed = _replace_section(original, heading, content)

    if proposed == original:
        raise ValueError("proposed content is identical to the current SKILL.md — nothing to propose")

    diff = "".join(
        unified_diff(
            original.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile="a/SKILL.md",
            tofile="b/SKILL.md",
        )
    )

    out_dir = _stamp_dir(Path(config.workspace_path) / MEDITATIONS_DIRNAME, now)
    out_dir.mkdir(parents=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", skill.strip()).strip("-") or "skill"
    diff_path = out_dir / f"{safe_name}.diff"
    proposed_path = out_dir / f"{safe_name}.proposed.md"
    diff_path.write_text(diff, encoding="utf-8")
    proposed_path.write_text(proposed, encoding="utf-8")
    log.info("Wrote skill meditation proposal for %r to %s", skill, out_dir)
    return Amendment(
        skill=skill.strip(),
        mode=normalized_mode,
        skill_path=skill_path,
        diff=diff,
        diff_path=diff_path,
        proposed_path=proposed_path,
    )


def write_digest_artifacts(
    config: Any, records: list[FrictionRecord], skills: list[dict[str, str]], *, now: datetime | None = None
) -> Path:
    """Persist the harvest digest under ``workspace/skill_meditations/<stamp>/``."""
    out_dir = _stamp_dir(Path(config.workspace_path) / MEDITATIONS_DIRNAME, now)
    out_dir.mkdir(parents=True)
    (out_dir / "friction-digest.md").write_text(build_digest_markdown(records, skills), encoding="utf-8")
    payload = {
        "record_count": len(records),
        "records": [
            {
                "source": record.source,
                "summary": record.summary,
                "detail": record.detail,
                "locator": record.locator,
                "skill_hints": record.skill_hints,
            }
            for record in records
        ],
        "skills": skills,
    }
    (out_dir / "friction.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    log.info("Wrote skill meditation digest to %s", out_dir)
    return out_dir


# ---------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m decafclaw.skill_meditation``."""
    parser = argparse.ArgumentParser(
        prog="python -m decafclaw.skill_meditation",
        description=__doc__.splitlines()[0] if __doc__ else None,
    )
    parser.add_argument("--days", type=int, default=DEFAULT_WINDOW_DAYS, help="recency window in days")
    parser.add_argument("--json", action="store_true", help="print machine-readable findings instead of Markdown")
    parser.add_argument(
        "--write",
        action="store_true",
        help="persist digest artifacts under workspace/skill_meditations/<stamp>/",
    )
    args = parser.parse_args(argv)

    from .config import load_config  # deferred: keeps import cheap for tests

    config = load_config()
    records = harvest(config, days=args.days)
    skills = registered_skills(config)
    hint_records(records, skills)

    if args.write:
        out_dir = write_digest_artifacts(config, records, skills)
        print(f"Wrote meditation digest ({len(records)} records) to {out_dir}")
    if args.json:
        print(
            json.dumps(
                {
                    "record_count": len(records),
                    "records": [
                        {
                            "source": record.source,
                            "summary": record.summary,
                            "locator": record.locator,
                            "skill_hints": record.skill_hints,
                        }
                        for record in records
                    ],
                    "skills": skills,
                },
                indent=2,
            )
        )
    else:
        print(build_digest_markdown(records, skills))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
