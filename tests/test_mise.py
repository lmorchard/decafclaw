"""Tests for the deterministic Mise en Place collector (#2161)."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw import mise
from decafclaw.config import Config
from decafclaw.config_types import AgentConfig, MiseConfig
from decafclaw.improvement_inbox import append_item, new_item
from decafclaw.schedules import write_last_run


@pytest.fixture
def mise_config(tmp_path):
    return Config(
        agent=AgentConfig(data_home=str(tmp_path), id="test-agent", user_id="testuser"),
        mise=MiseConfig(timeout_sec=1.5, repo="owner/repo"),
    )


def _gh_payload(args, *, timeout):
    if args[0] == "issue":
        return (
            [
                {"number": 1, "title": "Needs triage", "url": "u1", "labels": []},
                {"number": 2, "title": "Ready", "url": "u2", "labels": [{"name": "triage:ready"}]},
                {"number": 3, "title": "Blocked", "url": "u3", "labels": [{"name": "triage:blocked"}]},
            ],
            None,
        )
    if args[0] == "pr":
        return (
            [
                {"number": 4, "title": "Reviewed", "url": "p4", "reviewDecision": "APPROVED"},
                {"number": 5, "title": "Unreviewed", "url": "p5", "reviewDecision": ""},
                {"number": 6, "title": "Draft", "url": "p6", "isDraft": True, "reviewDecision": ""},
            ],
            None,
        )
    raise AssertionError(args)


def test_collect_backlog_classifies_triage_labels(mise_config, monkeypatch):
    monkeypatch.setattr(mise, "_run_gh_json", _gh_payload)

    backlog = mise.collect_backlog(mise_config, repo="owner/repo")

    assert backlog.untriaged_issues == 1
    assert backlog.ready_queue_items == 1
    assert backlog.blocked_issues == 1
    assert backlog.unreviewed_prs == 1
    assert backlog.source == "github"
    assert backlog.items["untriaged_issues"][0]["number"] == 1
    assert "1 ready" in backlog.summary


def test_collect_backlog_unavailable_is_a_complete_zero_snapshot(mise_config, monkeypatch):
    monkeypatch.setattr(mise, "_run_gh_json", lambda args, *, timeout: (None, "gh unavailable"))

    backlog = mise.collect_backlog(mise_config, repo="owner/repo")

    assert backlog.untriaged_issues == 0
    assert backlog.source == "unavailable"
    assert backlog.error == "gh unavailable"


def test_collect_mise_has_all_sections_and_is_json_round_trippable(mise_config, monkeypatch):
    monkeypatch.setattr(mise, "_run_gh_json", _gh_payload)
    monkeypatch.setattr(mise, "collect_scavenger", lambda *, now: mise.ScavengerSnapshot())
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    snapshot = mise.collect_mise(mise_config, now=now, timeout=0.2)

    payload = json.loads(snapshot.to_json())
    assert payload["schema_version"] == mise.SCHEMA_VERSION
    assert set(payload) >= {
        "generated_at",
        "backlog",
        "inboxes",
        "vault_cadence",
        "resources",
        "temporal",
        "warnings",
    }
    assert payload["temporal"]["now"] == now.isoformat()
    assert payload["backlog"]["ready_queue_items"] == 1
    assert "Mise en Place" in mise.format_summary(snapshot)


def test_improvement_inbox_counts_only_pending(mise_config):
    append_item(
        mise_config,
        new_item(conversation_id="c", trigger="t", title="one", observed_friction="x", suggested_improvement="y"),
    )
    dismissed = new_item(
        conversation_id="c", trigger="t", title="two", observed_friction="x", suggested_improvement="y"
    )
    dismissed["status"] = "dismissed"
    append_item(mise_config, dismissed)

    inboxes = mise.collect_inboxes(mise_config, now=datetime.now(timezone.utc), timeout=0.1)

    assert inboxes.improvement_inbox_entries == 1
    assert inboxes.unread_email_items == 0


def test_vault_cadence_reports_elapsed_and_unprocessed_journal(mise_config):
    now = datetime.now(timezone.utc)
    write_last_run(mise_config, "dream", (now - timedelta(hours=3)).timestamp())
    journal_dir = mise_config.vault_agent_journal_dir
    journal_dir.mkdir(parents=True, exist_ok=True)
    fresh = journal_dir / "2026-12-08.md"
    fresh.write_text("# journal\n")
    old = journal_dir / "2026-01-01.md"
    old.write_text("# old\n")
    old_ts = (now - timedelta(days=30)).timestamp()
    import os

    os.utime(old, (old_ts, old_ts))

    cadence = mise.collect_vault_cadence(mise_config, now=now)

    assert cadence.dream.elapsed_hours == pytest.approx(3.0, abs=0.01)
    assert cadence.unprocessed_journal_entries == 1


def test_parse_quiet_hours_and_overnight_window():
    assert mise.parse_quiet_hours("22:00-07:00") == (1320, 420)
    assert mise.parse_quiet_hours("nope") is None

    late = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)
    early = datetime(2026, 12, 8, 6, 0, tzinfo=timezone.utc)
    noon = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    assert mise.quiet_hours_active(late, "22:00-07:00")
    assert mise.quiet_hours_active(early, "22:00-07:00")
    assert not mise.quiet_hours_active(noon, "22:00-07:00")


def test_write_mise_json_is_atomic(mise_config, monkeypatch):
    monkeypatch.setattr(mise, "_run_gh_json", lambda args, *, timeout: ([], None))
    snapshot = mise.collect_mise(mise_config, timeout=0.1)

    path = mise.write_mise_json(mise_config, snapshot)

    assert path == mise_config.workspace_path / "mise.json"
    assert json.loads(path.read_text())["schema_version"] == mise.SCHEMA_VERSION
    assert not path.with_suffix(".json.tmp").exists()


def test_cli_json_output(mise_config, monkeypatch, capsys):
    monkeypatch.setattr(mise, "_run_gh_json", lambda args, *, timeout: ([], None))
    monkeypatch.setattr("decafclaw.config.load_config", lambda: mise_config)

    assert mise.main(["--json", "--timeout", "0.1"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["backlog"]["untriaged_issues"] == 0
    artifact = mise_config.workspace_path / "mise.json"
    assert json.loads(artifact.read_text())["schema_version"] == mise.SCHEMA_VERSION


def test_cli_scoped_run_does_not_overwrite_full_artifact(mise_config, monkeypatch, capsys):
    monkeypatch.setattr(mise, "_run_gh_json", lambda args, *, timeout: ([], None))
    monkeypatch.setattr("decafclaw.config.load_config", lambda: mise_config)

    assert mise.main(["--json", "--section", "temporal", "--timeout", "0.1"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"generated_at", "duration_ms", "schema_version", "warnings", "temporal"}
    assert not (mise_config.workspace_path / "mise.json").exists()


def test_scoped_section_skips_other_collectors(mise_config, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("backlog collector should not run for a temporal slice")

    monkeypatch.setattr(mise, "collect_backlog", boom)
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    snapshot = mise.collect_mise(mise_config, now=now, timeout=0.1, sections=["temporal"])

    payload = snapshot.to_dict(["temporal"])
    assert set(payload) == {"generated_at", "duration_ms", "schema_version", "warnings", "temporal"}
    assert payload["temporal"]["now"] == now.isoformat()
    assert mise.collect_section(mise_config, "temporal", now=now, timeout=0.1)["temporal"]["now"] == now.isoformat()


def test_latest_newsletter_points_at_vault_and_extracts_tier1(mise_config):
    newsletter_dir = mise_config.vault_root / "agent" / "journal" / "newsletters"
    newsletter_dir.mkdir(parents=True)
    (newsletter_dir / "2026-12-07.md").write_text(
        "# Morning Briefing\n\n## On the Bench\n- fix the pantry timer\n\n## Personal\n- buy bread\n",
        encoding="utf-8",
    )

    snapshot = mise.collect_latest_newsletter(mise_config, now=datetime.now(timezone.utc))

    assert snapshot.date == "2026-12-07"
    assert snapshot.vault_path == "[[agent/journal/newsletters/2026-12-07.md]]"
    assert snapshot.title == "Morning Briefing"
    assert snapshot.tier1_items == ["fix the pantry timer"]


def test_homelab_vitals_unconfigured_is_calm(mise_config):
    snapshot = mise.collect_homelab_vitals(mise_config, now=datetime.now(timezone.utc))

    assert snapshot.source == "unconfigured"
    assert snapshot.error is None
    assert snapshot.firing_alerts == 0


def test_homelab_vitals_unreachable_source_degrades(mise_config, monkeypatch):
    import httpx

    def unreachable(*args, **kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(mise.httpx, "get", unreachable)
    config = dataclasses.replace(mise_config, mise=MiseConfig(alertmanager_url="http://alertmanager.invalid"))

    snapshot = mise.collect_homelab_vitals(config, now=datetime.now(timezone.utc), timeout=0.1)

    assert snapshot.source == "alertmanager"
    assert snapshot.firing_alerts == 0
    assert snapshot.error is not None and "Alertmanager" in snapshot.error


def test_overnight_faults_degrades_when_scan_fails(mise_config, monkeypatch):
    from decafclaw import scheduled_activity

    def broken(*args, **kwargs):
        raise RuntimeError("journal unreadable")

    monkeypatch.setattr(scheduled_activity, "collect_scheduled_activity", broken)

    snapshot = mise.collect_overnight_faults(mise_config, now=datetime.now(timezone.utc))

    assert snapshot.degraded_runs == 0
    assert snapshot.failed_runs == 0
    assert snapshot.error == "journal unreadable"


def test_briefing_queues_counts_lists_and_overnight_state(mise_config, monkeypatch, tmp_path):
    queue_dir = mise_config.workspace_path / "people-scout"
    queue_dir.mkdir(parents=True)
    (queue_dir / "clarification-queue.json").write_text(json.dumps([{"id": "a"}, {"id": "b"}]))
    (queue_dir / "rhyme-signals.json").write_text(json.dumps({"signals": [{"id": "c"}]}))
    overnight = tmp_path / "latest.json"
    overnight.write_text(json.dumps({"status": "completed"}))
    monkeypatch.setenv("GHFLOW_OVERNIGHT_STATE", str(overnight))

    snapshot = mise.collect_briefing_queues(mise_config, now=datetime.now(timezone.utc))

    assert snapshot.people_scout_clarifications == 2
    assert snapshot.people_scout_rhyme_signals == 1
    assert snapshot.overnight_burndown_status == "completed"


def test_scavenger_capacity_uses_leases(monkeypatch, tmp_path):
    fleet = tmp_path / "fleet.json"
    leases = tmp_path / "leases.json"
    fleet.write_text(json.dumps({"hosts": [{"name": "a"}, {"name": "b"}]}))
    now = datetime.now(timezone.utc)
    leases.write_text(
        json.dumps(
            {
                "env-1": {"host": "a", "expires_at": now.timestamp() + 600},
                "env-2": {"host": "b", "expires_at": now.timestamp() - 600},
            }
        )
    )
    monkeypatch.setenv("SCAVENGER_FLEET_CONFIG", str(fleet))
    monkeypatch.setenv("SCAVENGER_LEASES_FILE", str(leases))

    snapshot = mise.collect_scavenger(now=now)

    assert snapshot.workers_total == 2
    assert snapshot.workers_busy == 1
    assert snapshot.workers_available == 1
    assert snapshot.active_environments == 1
