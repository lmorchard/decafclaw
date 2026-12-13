"""Standard work-item adapter tests (#2168).

Three bundled adapters implement the contract for the house's native
sources: GitHub Issues (via the ghflow/gh CLI), the improvement inbox
(``workspace/improvement_inbox.jsonl``), and daily-note action items
(``- [ ]`` lines in the current journal).
"""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

from decafclaw.improvement_inbox import append_item, new_item, read_items
from decafclaw.work_item_adapters import (
    GITHUB_SOURCE,
    INBOX_SOURCE,
    JOURNAL_SOURCE,
    done_github_issue,
    done_inbox,
    done_journal,
    ghflow_main,
    inbox_main,
    journal_item_id,
    journal_main,
    resolve_github_cli,
    sync_github_issues,
    sync_inbox,
    sync_journal,
)
from decafclaw.work_items import WorkItemError


def write_exe(tmp_path: Path, name: str, body: str) -> list[str]:
    script = tmp_path / name
    script.write_text(f"import sys\n{body}\n", encoding="utf-8")
    return [sys.executable, str(script)]


# ---------------------------------------------------------------------------
# ghflow (GitHub Issues) adapter
# ---------------------------------------------------------------------------


class TestResolveGithubCli:
    def test_prefers_ghflow_cli_env(self, monkeypatch):
        monkeypatch.setenv("GHFLOW_CLI", "/opt/ghflow/bin/ghflow")
        monkeypatch.setenv("PATH", "")
        assert resolve_github_cli() == ["/opt/ghflow/bin/ghflow", "exec", "--", "gh"]

    def test_falls_back_to_ghflow_on_path(self, monkeypatch, tmp_path):
        fake = tmp_path / "ghflow"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        monkeypatch.delenv("GHFLOW_CLI", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert resolve_github_cli() == [str(fake), "exec", "--", "gh"]

    def test_falls_back_to_bare_gh(self, monkeypatch, tmp_path):
        fake = tmp_path / "gh"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        monkeypatch.delenv("GHFLOW_CLI", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert resolve_github_cli() == [str(fake)]

    def test_returns_none_when_no_cli_exists(self, monkeypatch):
        monkeypatch.delenv("GHFLOW_CLI", raising=False)
        monkeypatch.setenv("PATH", "/nonexistent-dir-xyz")
        assert resolve_github_cli() is None


class TestGithubAdapter:
    GH_JSON = json.dumps(
        [
            {
                "number": 2168,
                "title": "Normalized work item adapter",
                "labels": [{"name": "enhancement"}, {"name": "core"}],
                "state": "OPEN",
                "url": "https://github.com/lmorchard/decafclaw/issues/2168",
            },
            {
                "number": 100,
                "title": "Old thing",
                "labels": [],
                "state": "OPEN",
                "url": "https://github.com/lmorchard/decafclaw/issues/100",
            },
        ]
    )

    def test_sync_maps_gh_issue_list_json(self, tmp_path):
        argv = write_exe(tmp_path, "gh.py", f"print({self.GH_JSON!r})")
        items = sync_github_issues(repo="lmorchard/decafclaw", cli=argv)
        assert [item.id for item in items] == ["2168", "100"]
        assert items[0].source == GITHUB_SOURCE
        assert items[0].status == "open"
        assert items[0].url == "https://github.com/lmorchard/decafclaw/issues/2168"
        assert items[0].tags == ["enhancement", "core"]
        assert items[1].tags == []

    def test_sync_passes_repo_state_and_limit(self, tmp_path):
        log = tmp_path / "argv.log"
        argv = write_exe(
            tmp_path,
            "gh.py",
            f"open({str(log)!r}, 'w').write(' '.join(sys.argv[1:]))\nprint('[]')",
        )
        sync_github_issues(repo="o/r", state="closed", limit=7, cli=argv)
        args = log.read_text()
        assert "--repo" in args and "o/r" in args
        assert "--state" in args and "closed" in args
        assert "--limit" in args and "7" in args

    def test_sync_without_any_cli_raises(self, monkeypatch):
        monkeypatch.delenv("GHFLOW_CLI", raising=False)
        monkeypatch.setenv("PATH", "/nonexistent-dir-xyz")
        with pytest.raises(WorkItemError):
            sync_github_issues(repo="o/r")

    def test_done_closes_issue_with_stripped_id(self, tmp_path):
        log = tmp_path / "argv.log"
        argv = write_exe(tmp_path, "gh.py", f"open({str(log)!r}, 'w').write(' '.join(sys.argv[1:]))")
        done_github_issue(repo="lmorchard/decafclaw", item_id="#2168", cli=argv)
        args = log.read_text()
        assert "issue close" in args or "close" in args
        assert "2168" in args
        assert "--repo" in args and "lmorchard/decafclaw" in args

    def test_done_rejects_non_numeric_id(self):
        with pytest.raises(WorkItemError):
            done_github_issue(repo="o/r", item_id="not-a-number", cli=["true"])


def test_ghflow_main_sync_prints_ndjson(tmp_path, capsys):
    argv = write_exe(tmp_path, "gh.py", 'print(\'[{"number": 1, "title": "t"}]\')')
    code = ghflow_main(["--repo", "o/r", "--cli", " ".join(argv)])
    assert code == 0
    line = capsys.readouterr().out.strip()
    record = json.loads(line)
    assert record["id"] == "1"
    assert record["source"] == GITHUB_SOURCE


def test_ghflow_main_done_returns_zero(tmp_path):
    log = tmp_path / "argv.log"
    argv = write_exe(tmp_path, "gh.py", f"open({str(log)!r}, 'w').write('closed')")
    code = ghflow_main(["--repo", "o/r", "--cli", " ".join(argv), "done", "42"])
    assert code == 0
    assert log.read_text() == "closed"


# ---------------------------------------------------------------------------
# improvement inbox adapter
# ---------------------------------------------------------------------------


def inbox_record(**overrides) -> dict:
    record = new_item(
        conversation_id="conv-1",
        trigger="test",
        title="Friction in schedules",
        observed_friction="observed",
        suggested_improvement="improve it",
        subsystem="schedules",
        severity="high",
    )
    record.update(overrides)
    return record


class TestInboxAdapter:
    def test_sync_maps_pending_items(self, config):
        append_item(config, inbox_record())
        items = sync_inbox(config)
        assert len(items) == 1
        item = items[0]
        assert item.id == read_items(config)[0]["id"]
        assert item.title == "Friction in schedules"
        assert item.source == INBOX_SOURCE
        assert item.status == "open"
        assert item.priority == "high"
        assert item.tags == ["schedules"]

    def test_sync_skips_non_pending_items(self, config):
        append_item(config, inbox_record(status="dismissed"))
        append_item(config, inbox_record(status="archived"))
        assert sync_inbox(config) == []

    def test_sync_missing_file_returns_empty(self, config):
        assert sync_inbox(config) == []

    def test_done_archives_the_item(self, config):
        append_item(config, inbox_record())
        item_id = read_items(config)[0]["id"]
        changed = done_inbox(config, item_id)
        assert changed == [item_id]
        record = read_items(config)[0]
        assert record["status"] == "archived"
        assert record["status_updated_at"]

    def test_done_unknown_id_raises(self, config):
        with pytest.raises(WorkItemError):
            done_inbox(config, "imp_nope")

    def test_inbox_main_sync_prints_ndjson(self, config, capsys):
        append_item(config, inbox_record())
        code = inbox_main([], config=config)
        assert code == 0
        record = json.loads(capsys.readouterr().out.strip())
        assert record["source"] == INBOX_SOURCE
        assert record["status"] == "open"

    def test_inbox_main_done_archives(self, config, capsys):
        append_item(config, inbox_record())
        item_id = read_items(config)[0]["id"]
        code = inbox_main(["done", item_id], config=config)
        assert code == 0
        assert read_items(config)[0]["status"] == "archived"

    def test_inbox_main_done_unknown_returns_one(self, config, capsys):
        code = inbox_main(["done", "imp_nope"], config=config)
        assert code == 1


# ---------------------------------------------------------------------------
# daily-note (journal) adapter
# ---------------------------------------------------------------------------

JOURNAL_BODY = """## 2026-12-12 09:00

- [ ] Buy oat milk
- [x] Already done thing
- [ ] Ship the adapter

random prose, not a task
"""


class TestJournalAdapter:
    def _write_journal(self, config, body: str = JOURNAL_BODY, day: date | None = None) -> Path:
        day = day or date.today()
        path = config.vault_agent_journal_dir / str(day.year) / f"{day:%Y-%m-%d}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def test_sync_extracts_unchecked_items(self, config):
        self._write_journal(config)
        items = sync_journal(config)
        assert [item.title for item in items] == ["Buy oat milk", "Ship the adapter"]
        assert all(item.source == JOURNAL_SOURCE for item in items)
        assert all(item.status == "open" for item in items)

    def test_sync_missing_file_returns_empty(self, config):
        assert sync_journal(config) == []

    def test_ids_are_stable_and_text_dependent(self, config):
        self._write_journal(config)
        day = date.today()
        first = sync_journal(config)
        assert journal_item_id(day, "Buy oat milk") == first[0].id
        assert first[0].id != first[1].id
        # Rerun: ids are content-derived, not line-number derived.
        again = sync_journal(config)
        assert [item.id for item in again] == [item.id for item in first]

    def test_done_checks_the_box_preserving_other_lines(self, config):
        path = self._write_journal(config)
        items = sync_journal(config)
        assert done_journal(config, items[0].id) is True
        text = path.read_text(encoding="utf-8")
        assert "- [x] Buy oat milk" in text
        assert "- [ ] Ship the adapter" in text
        assert "## 2026-12-12 09:00" in text
        assert "random prose, not a task" in text

    def test_done_unknown_id_raises(self, config):
        self._write_journal(config)
        with pytest.raises(WorkItemError):
            done_journal(config, "jrnl_nope")

    def test_done_missing_file_raises(self, config):
        with pytest.raises(WorkItemError):
            done_journal(config, "jrnl_nope")

    def test_done_accepts_explicit_day(self, config):
        day = date(2026, 12, 12)
        self._write_journal(config, day=day)
        items = sync_journal(config, day=day)
        assert done_journal(config, items[1].id, day=day) is True
        text = (config.vault_agent_journal_dir / "2026" / "2026-12-12.md").read_text(encoding="utf-8")
        assert "- [x] Ship the adapter" in text
        assert "- [ ] Buy oat milk" in text

    def test_journal_main_sync_prints_ndjson(self, config, capsys):
        self._write_journal(config)
        code = journal_main([], config=config)
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
        assert [line["title"] for line in lines] == ["Buy oat milk", "Ship the adapter"]

    def test_journal_main_done_checks_the_box(self, config):
        self._write_journal(config)
        items = sync_journal(config)
        code = journal_main(["done", items[0].id], config=config)
        assert code == 0

    def test_journal_main_done_unknown_returns_one(self, config, capsys):
        self._write_journal(config)
        code = journal_main(["done", "jrnl_nope"], config=config)
        assert code == 1
