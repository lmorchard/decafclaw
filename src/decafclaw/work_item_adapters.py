"""Standard work-item adapters for DecafClaw's native sources (#2168).

Three bundled commands implement the :mod:`decafclaw.work_items` contract:

- ``decafclaw-work-item-ghflow`` — GitHub Issues via the ghflow CLI (or a
  bare ``gh`` fallback). ``sync`` prints one NDJSON line per open issue;
  ``done <id>`` closes the issue.
- ``decafclaw-work-item-inbox`` — the improvement inbox
  (``workspace/improvement_inbox.jsonl``). ``sync`` prints pending records;
  ``done <id>`` archives the record.
- ``decafclaw-work-item-journal`` — daily-note action items (unchecked
  ``- [ ]`` lines in the current journal). ``sync`` prints them with
  content-derived ids; ``done <id>`` ticks the matching box.

Each command's ``main`` doubles as the testable entry point; the console
scripts are thin wrappers. Register them in ``config.json`` under
``work_items.adapters`` to feed the ``backlog`` mise section — see
:mod:`decafclaw.work_items` and ``docs/behavior/work-items.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from .work_items import WorkItem, WorkItemError

GITHUB_SOURCE = "github"
INBOX_SOURCE = "improvement_inbox"
JOURNAL_SOURCE = "journal"

#: Inner timeout for the GitHub CLI call. Must stay below the collector's
#: per-adapter ``sync_timeout_sec`` so the outer command never hangs.
GITHUB_TIMEOUT_SEC = 3.0

#: Journal checkbox lines: ``- [ ] text`` with any indentation.
_CHECKBOX_RE = re.compile(r"^(\s*)-\s*\[ \]\s+(.+?)\s*$")


# ---------------------------------------------------------------------------
# ghflow (GitHub Issues) adapter
# ---------------------------------------------------------------------------


def resolve_github_cli(*, ghflow_cli: str | None = None) -> list[str] | None:
    """Locate a GitHub CLI: prefer ghflow (agent identity), fall back to gh.

    Returns the base argv for invoking ``gh`` — ``[ghflow, "exec", "--", "gh"]``
    when ghflow is available (``GHFLOW_CLI`` env or ``PATH``), ``[gh]`` alone
    otherwise, or ``None`` when neither exists.
    """
    ghflow = ghflow_cli or os.getenv("GHFLOW_CLI") or shutil.which("ghflow")
    if ghflow:
        return [ghflow, "exec", "--", "gh"]
    gh = shutil.which("gh")
    return [gh] if gh else None


def _github_base(cli: list[str] | None) -> list[str]:
    base = cli if cli is not None else resolve_github_cli()
    if base is None:
        raise WorkItemError("no GitHub CLI available: set GHFLOW_CLI or install gh")
    return base


def _run_github(argv: list[str], *, timeout: float = GITHUB_TIMEOUT_SEC) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        raise WorkItemError(f"github command not found: {argv[0]}") from None
    except subprocess.TimeoutExpired:
        raise WorkItemError(f"github command timed out after {timeout:g}s") from None
    except OSError as exc:
        raise WorkItemError(f"cannot run github command: {exc}") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        suffix = f": {detail[:200]}" if detail else ""
        raise WorkItemError(f"github command exited {proc.returncode}{suffix}")
    return proc.stdout


def sync_github_issues(
    *,
    repo: str,
    state: str = "open",
    limit: int = 50,
    cli: list[str] | None = None,
    timeout: float = GITHUB_TIMEOUT_SEC,
) -> list[WorkItem]:
    """List issues from ``repo`` and normalize them to the work-item schema."""
    if not repo.strip():
        raise WorkItemError("github adapter needs a repo: pass --repo OWNER/NAME or set DECAFCLAW_GH_REPO")
    base = _github_base(cli)
    argv = [
        *base,
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        state,
        "--limit",
        str(limit),
        "--json",
        "number,title,labels,state,url",
    ]
    stdout = _run_github(argv, timeout=timeout)
    try:
        records = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise WorkItemError(f"github issue list returned invalid JSON: {exc}") from None
    if not isinstance(records, list):
        raise WorkItemError("github issue list returned a JSON value that is not a list")
    items: list[WorkItem] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        number = record.get("number")
        if number is None:
            continue
        try:
            items.append(
                WorkItem(
                    id=str(number),
                    title=str(record.get("title") or ""),
                    source=GITHUB_SOURCE,
                    status="open" if str(record.get("state", "")).upper() == "OPEN" else "closed",
                    url=str(record.get("url") or ""),
                    tags=[
                        str(label.get("name"))
                        for label in record.get("labels") or []
                        if isinstance(label, dict) and label.get("name")
                    ],
                )
            )
        except ValueError as exc:
            raise WorkItemError(f"github issue #{number} does not fit the work item schema: {exc}") from None
    return items


def done_github_issue(
    *, repo: str, item_id: str, cli: list[str] | None = None, timeout: float = GITHUB_TIMEOUT_SEC
) -> str:
    """Close the issue named ``item_id`` (number, with or without ``#``)."""
    if not repo.strip():
        raise WorkItemError("github adapter needs a repo: pass --repo OWNER/NAME or set DECAFCLAW_GH_REPO")
    number = str(item_id).strip().lstrip("#")
    if not number.isdigit():
        raise WorkItemError(f"github issue id must be a number, got {item_id!r}")
    base = _github_base(cli)
    argv = [
        *base,
        "issue",
        "close",
        number,
        "--repo",
        repo,
        "--comment",
        "Closed via DecafClaw work-item adapter (#2168)",
    ]
    return _run_github(argv, timeout=timeout)


def _github_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw-work-item-ghflow",
        description="Work-item adapter for GitHub Issues: sync prints NDJSON, done <id> closes an issue.",
    )
    parser.add_argument(
        "--repo",
        default=os.getenv("DECAFCLAW_GH_REPO", ""),
        help="OWNER/NAME of the issues repo (default: $DECAFCLAW_GH_REPO).",
    )
    parser.add_argument("--state", default="open", help="Issue state to sync (default: open).")
    parser.add_argument("--limit", type=int, default=50, help="Maximum issues to sync (default: 50).")
    parser.add_argument("--timeout", type=float, default=GITHUB_TIMEOUT_SEC, help="Per-command timeout in seconds.")
    parser.add_argument(
        "--cli",
        default="",
        help="Override the GitHub CLI command (argv string); defaults to ghflow/gh resolution.",
    )
    parser.add_argument("command", nargs="?", default="sync", choices=["sync", "done"], help="sync (default) or done.")
    parser.add_argument("item_id", nargs="?", default=None, help="Issue number for the done command.")
    return parser


def ghflow_main(argv: list[str] | None = None) -> int:
    """Console-script entry: ``decafclaw-work-item-ghflow [sync|done ID]``."""
    args = _github_parser().parse_args(argv)
    cli = shlex.split(args.cli) if args.cli.strip() else None
    try:
        if args.command == "done":
            if not args.item_id:
                raise WorkItemError("done requires an issue id: decafclaw-work-item-ghflow done <number>")
            output = done_github_issue(repo=args.repo, item_id=args.item_id, cli=cli, timeout=args.timeout)
            if output.strip():
                print(output.rstrip("\n"))
        else:
            for item in sync_github_issues(
                repo=args.repo, state=args.state, limit=args.limit, cli=cli, timeout=args.timeout
            ):
                print(json.dumps(item.to_dict(), ensure_ascii=False))
    except WorkItemError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# improvement inbox adapter
# ---------------------------------------------------------------------------


def sync_inbox(config: Any) -> list[WorkItem]:
    """Normalize pending improvement-inbox records to work items."""
    from .improvement_inbox import read_items

    items: list[WorkItem] = []
    for record in read_items(config):
        if not isinstance(record, dict) or record.get("status") != "pending":
            continue
        item_id = record.get("id")
        title = record.get("title")
        if not item_id or not title:
            continue
        subsystem = str(record.get("subsystem") or "")
        items.append(
            WorkItem(
                id=str(item_id),
                title=str(title),
                source=INBOX_SOURCE,
                status="open",
                priority=str(record.get("severity") or ""),
                tags=[subsystem] if subsystem and subsystem != "unknown" else [],
            )
        )
    return items


def done_inbox(config: Any, item_id: str) -> list[str]:
    """Archive the inbox record ``item_id``; return the ids changed."""
    from .improvement_inbox import update_status

    changed = update_status(config, [item_id], "archived", reason="completed via work-item adapter")
    if not changed:
        raise WorkItemError(f"no improvement inbox item with id {item_id!r}")
    return changed


def _inbox_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw-work-item-inbox",
        description="Work-item adapter for the improvement inbox: sync prints NDJSON, done <id> archives a record.",
    )
    parser.add_argument("command", nargs="?", default="sync", choices=["sync", "done"], help="sync (default) or done.")
    parser.add_argument("item_id", nargs="?", default=None, help="Inbox record id for the done command.")
    return parser


def inbox_main(argv: list[str] | None = None, *, config: Any = None) -> int:
    """Console-script entry: ``decafclaw-work-item-inbox [sync|done ID]``."""
    args = _inbox_parser().parse_args(argv)
    if config is None:
        from .config import load_config

        config = load_config()
    try:
        if args.command == "done":
            if not args.item_id:
                raise WorkItemError("done requires an item id: decafclaw-work-item-inbox done <imp_...>")
            done_inbox(config, args.item_id)
        else:
            for item in sync_inbox(config):
                print(json.dumps(item.to_dict(), ensure_ascii=False))
    except WorkItemError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# daily-note (journal) adapter
# ---------------------------------------------------------------------------


def journal_file_path(config: Any, day: date) -> Path:
    """The vault journal file for ``day`` (``journal/YYYY/YYYY-MM-DD.md``)."""
    journal_dir = config.vault_agent_journal_dir
    return Path(journal_dir) / str(day.year) / f"{day:%Y-%m-%d}.md"


def journal_item_id(day: date, text: str) -> str:
    """Stable content-derived id for a journal checkbox line."""
    digest = hashlib.sha1(f"{day.isoformat()}|{text.strip()}".encode("utf-8")).hexdigest()[:10]
    return f"jrnl_{digest}"


def _read_journal_lines(config: Any, day: date) -> list[str] | None:
    path = journal_file_path(config, day)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkItemError(f"cannot read journal file {path}: {exc}") from None
    return text.splitlines()


def _write_journal_lines(path: Path, lines: list[str]) -> None:
    """Replace the journal file atomically through a temp sibling + rename."""
    fd, tmp_name = tempfile.mkstemp(prefix=".journal.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line)
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def sync_journal(config: Any, *, day: date | None = None) -> list[WorkItem]:
    """Unchecked ``- [ ]`` action items in ``day``'s journal (default: today)."""
    day = day or date.today()
    lines = _read_journal_lines(config, day)
    if lines is None:
        return []
    items: list[WorkItem] = []
    for line in lines:
        match = _CHECKBOX_RE.match(line)
        if not match:
            continue
        text = match.group(2)
        items.append(
            WorkItem(
                id=journal_item_id(day, text),
                title=text,
                source=JOURNAL_SOURCE,
                status="open",
                tags=["daily-note"],
            )
        )
    return items


def done_journal(config: Any, item_id: str, *, day: date | None = None) -> bool:
    """Tick the journal checkbox whose content matches ``item_id``."""
    day = day or date.today()
    path = journal_file_path(config, day)
    lines = _read_journal_lines(config, day)
    if lines is None:
        raise WorkItemError(f"no journal file for {day} at {path}")
    out: list[str] = []
    found = False
    for line in lines:
        match = _CHECKBOX_RE.match(line)
        if not found and match and journal_item_id(day, match.group(2)) == item_id:
            out.append(line.replace("[ ]", "[x]", 1))
            found = True
            continue
        out.append(line)
    if not found:
        raise WorkItemError(f"no unchecked journal item with id {item_id!r} on {day}")
    _write_journal_lines(path, out)
    return True


def _journal_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw-work-item-journal",
        description="Work-item adapter for daily notes: sync prints NDJSON for unchecked journal items, done <id> ticks one.",
    )
    parser.add_argument("--date", default="", help="Journal day as YYYY-MM-DD (default: today).")
    parser.add_argument("command", nargs="?", default="sync", choices=["sync", "done"], help="sync (default) or done.")
    parser.add_argument("item_id", nargs="?", default=None, help="Item id for the done command.")
    return parser


def journal_main(argv: list[str] | None = None, *, config: Any = None) -> int:
    """Console-script entry: ``decafclaw-work-item-journal [--date D] [sync|done ID]``."""
    args = _journal_parser().parse_args(argv)
    if config is None:
        from .config import load_config

        config = load_config()
    try:
        day = date.fromisoformat(args.date) if args.date.strip() else date.today()
    except ValueError:
        print(f"error: --date must be YYYY-MM-DD, got {args.date!r}", file=sys.stderr)
        return 2
    try:
        if args.command == "done":
            if not args.item_id:
                raise WorkItemError("done requires an item id: decafclaw-work-item-journal done <jrnl_...>")
            done_journal(config, args.item_id, day=day)
        else:
            for item in sync_journal(config, day=day):
                print(json.dumps(item.to_dict(), ensure_ascii=False))
    except WorkItemError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0
