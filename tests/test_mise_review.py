"""Tests for the deterministic morning mise review (#2652).

Covers the acceptance criteria of issue #2652:

- ``decafclaw mise review`` runs offline, writes ``latest.json`` plus a dated
  copy, and exits non-zero on its own failure.
- The 2026-12-17 fixture (7 attention items, 0 real actions) classifies zero
  ACT/STAGE/ESCALATE and SUPPRESSes all seven with recorded reasons.
- Suppression lifecycle: a second run re-reports nothing; a changed evidence
  field lifts exactly that suppression; an expired window lifts too.
- The newsletter digest tool emits the exact unavailable line for a missing,
  stale, or corrupt digest — never a count.
- A failed review raises one ``action_needed``-priority status, not daily
  repeats.
- ACT items reach only allowlisted actions: no ACT path calls ``shell()``,
  and ACT-filed issues carry the duplicate marker.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from decafclaw import mise_review
from decafclaw.mise import STATUS_FAULT, STATUS_IDLE, STATUS_OK, STATUS_RIPE, MiseSection, MiseSnapshot
from decafclaw.skills.newsletter.tools import TOOL_DEFINITIONS, TOOLS, newsletter_mise_digest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat()


def _tier1(text: str, heading: str = "On the Bench") -> dict:
    return {"section": heading, "item": text}


def _newsletter_section(tier1_items: list[dict], *, attention: int | None = None) -> MiseSection:
    return MiseSection(
        name="newsletter",
        status=STATUS_RIPE if tier1_items else STATUS_OK,
        attention_count=len(tier1_items) if attention is None else attention,
        summary=f"{len(tier1_items)} Tier-1 item(s)",
        data={"tier1_items": tier1_items, "post_newsletter_faults": []},
    )


def _calm_snapshot(*extra: MiseSection) -> MiseSnapshot:
    """A snapshot whose only attention comes from the sections passed in."""
    sections = [
        MiseSection(name="resources", status=STATUS_OK),
        MiseSection(name="temporal", status=STATUS_OK),
        MiseSection(name="vault_cadence", status=STATUS_OK),
        MiseSection(name="schedules", status=STATUS_OK),
        MiseSection(name="events", status=STATUS_IDLE),
        MiseSection(name="backlog", status=STATUS_IDLE),
    ]
    sections.extend(extra)
    return MiseSnapshot(sections=sections)


def _incident_2026_12_17() -> MiseSnapshot:
    """The 2026-12-17 case: 7 attention items, 0 real actions.

    Three schedule faults were fixed at source (#2623) so the schedules
    section no longer reports them; the newsletter probe (#2322) still counts
    the edition's Tier-1 bullets — the three faults themselves plus their
    double-counted echoes, and one YouTube OAuth item that was true when the
    edition composed and false by the morning it surfaced. Nothing else on
    the board corroborates any of them.
    """
    tier1 = [
        _tier1("Kindle sync failed: OAuth token expired — re-authenticate on the homelab browser"),
        _tier1("Blog bundle build failed: missing dependency in the content repo"),
        _tier1("Weather station poll failed: connection refused after 3 retries"),
        _tier1("Kindle sync needs re-authentication after the OAuth token expiry"),
        _tier1("Blog build needs a dependency fix before it can run"),
        _tier1("Weather poll unreachable — station offline"),
        _tier1("YouTube OAuth expired; transcripts stale until re-auth", heading="Needs review"),
    ]
    return _calm_snapshot(_newsletter_section(tier1))


@pytest.fixture
def review_dir(config) -> Path:
    return Path(config.workspace_path) / "mise-review"


def _load_ledger(config) -> dict:
    return json.loads(mise_review.ledger_path(config).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


class TestExtraction:
    def test_tier1_items_become_items(self):
        snapshot = _calm_snapshot(
            _newsletter_section([_tier1("YouTube OAuth expired; transcripts stale until re-auth")])
        )
        items = mise_review.extract_attention_items(snapshot)
        assert len(items) == 1
        assert items[0].section == "newsletter"
        assert items[0].evidence["kind"] == "tier1"
        assert "YouTube" in items[0].summary

    def test_schedule_faults_job_errors_and_events_extract(self):
        schedules = MiseSection(
            name="schedules",
            status=STATUS_FAULT,
            attention_count=1,
            summary="1 fault run",
            data={"recent_faults": [{"skill_name": "kindle", "conv_id": "conv-9", "errors": ["OAuth token expired"]}]},
        )
        resources = MiseSection(
            name="resources",
            status=STATUS_RIPE,
            attention_count=1,
            summary="job error",
            data={
                "finished_jobs": [
                    {"job_id": "job-1", "status": "error", "command": "make backup", "finished_ms_ago": 60_000}
                ]
            },
        )
        events = MiseSection(
            name="events",
            status=STATUS_RIPE,
            attention_count=1,
            summary="1 needs attention",
            data={"recent_events": [{"event_id": "evt_1", "event_type": "ci.failed"}]},
        )
        items = mise_review.extract_attention_items(_calm_snapshot(schedules, resources, events))
        kinds = sorted(item.evidence["kind"] for item in items)
        assert kinds == ["attention_event", "job_error", "schedule_fault"]

    def test_faulted_probe_with_zero_attention_still_extracts(self):
        faulted = MiseSection(name="weird_probe", status=STATUS_FAULT, summary="probe failed", error="boom")
        items = mise_review.extract_attention_items(_calm_snapshot(faulted))
        assert len(items) == 1
        assert items[0].section == "weird_probe"
        assert items[0].evidence["kind"] == "probe_fault"

    def test_tracked_sections_are_not_triaged(self):
        backlog = MiseSection(
            name="backlog",
            status=STATUS_RIPE,
            attention_count=3,
            summary="3 open items",
            data={"backlog": [{"title": "a"}, {"title": "b"}, {"title": "c"}]},
        )
        cadence = MiseSection(name="vault_cadence", status=STATUS_RIPE, attention_count=2, summary="dream stale")
        items = mise_review.extract_attention_items(_calm_snapshot(backlog, cadence))
        assert items == []

    def test_stale_error_jobs_outside_attention_window_are_skipped(self):
        resources = MiseSection(
            name="resources",
            status=STATUS_RIPE,
            attention_count=1,
            summary="job error",
            data={
                "finished_jobs": [
                    {"job_id": "old", "status": "error", "command": "x", "finished_ms_ago": 10 * 3600 * 1000}
                ]
            },
        )
        items = mise_review.extract_attention_items(_calm_snapshot(resources))
        assert items == []


# ---------------------------------------------------------------------------
# Corroboration (re-validation)
# ---------------------------------------------------------------------------


class TestCorroboration:
    def test_condition_still_reported_elsewhere_corroborates(self):
        other = MiseSection(
            name="youtube_ingest",
            status=STATUS_RIPE,
            attention_count=1,
            summary="YouTube OAuth token expired",
            data={},
        )
        snapshot = _calm_snapshot(
            _newsletter_section([_tier1("YouTube OAuth expired; transcripts stale until re-auth")]),
            other,
        )
        item = mise_review.extract_attention_items(snapshot)[0]
        assert item.evidence["kind"] == "tier1"
        assert mise_review.snapshot_corroborates(item, snapshot) is True

    def test_condition_gone_from_every_other_section_does_not_corroborate(self):
        item = mise_review.extract_attention_items(_incident_2026_12_17())[0]
        snapshot = _incident_2026_12_17()
        assert mise_review.snapshot_corroborates(item, snapshot) is False

    def test_newsletter_edition_echoes_cannot_corroborate_each_other(self):
        # The double-counted echoes live in the same newsletter section; an
        # edition echo must never corroborate another edition echo.
        snapshot = _incident_2026_12_17()
        for item in mise_review.extract_attention_items(snapshot):
            assert mise_review.snapshot_corroborates(item, snapshot) is False

    def test_non_tier1_items_are_not_staleness_candidates(self):
        schedules = MiseSection(
            name="schedules",
            status=STATUS_FAULT,
            attention_count=1,
            summary="1 fault run",
            data={"recent_faults": [{"skill_name": "kindle", "conv_id": "c1", "errors": ["boom"]}]},
        )
        snapshot = _calm_snapshot(schedules)
        item = mise_review.extract_attention_items(snapshot)[0]
        assert mise_review.is_staleness_candidate(item) is False
        # Live sections corroborate themselves by construction.
        assert mise_review.snapshot_corroborates(item, snapshot) is True


# ---------------------------------------------------------------------------
# The 2026-12-17 fixture: all seven suppressed, nothing else
# ---------------------------------------------------------------------------


class TestIncidentFixture:
    @pytest.mark.asyncio
    async def test_all_seven_suppressed_with_reasons(self, config, review_dir):
        outcome = await mise_review.run_review(config, snapshot=_incident_2026_12_17())
        assert outcome.exit_code == 0
        counts = outcome.counts()
        assert counts == {"act": 0, "stage": 0, "escalate": 0, "suppress": 7}

        entries = _load_ledger(config)["entries"]
        assert len(entries) == 7
        for entry in entries.values():
            assert entry["evidence_hash"]
            assert "revalidation" in entry["reason"]
            assert entry["suppressed_at"]
            assert entry["suppressed_by"] == "mise-review"
            until = datetime.fromisoformat(entry["suppressed_until"])
            at = datetime.fromisoformat(entry["suppressed_at"])
            assert until - at == timedelta(days=30)

        # Digest contract: latest + dated copy, both readable.
        latest = json.loads((review_dir / "latest.json").read_text(encoding="utf-8"))
        assert latest["generated_at"]
        assert latest["snapshot_generated_at"]
        assert latest["ledger_version"] == 1
        assert len(latest["bins"]["suppress"]) == 7
        dated = review_dir / f"{datetime.now(timezone.utc):%Y-%m-%d}.json"
        assert dated.exists()
        assert json.loads(dated.read_text(encoding="utf-8"))["bins"]["suppress"]

        # One audit line per decision.
        audit_lines = (review_dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(audit_lines) == 7
        assert all(json.loads(line)["decision"] == "suppress" for line in audit_lines)

    @pytest.mark.asyncio
    async def test_no_llm_or_network_surface_in_review(self, config):
        # The review is pure Python: it needs no LLM client, no network, and
        # completes a full run against a fixture snapshot.
        outcome = await mise_review.run_review(config, snapshot=_incident_2026_12_17())
        assert outcome.exit_code == 0


# ---------------------------------------------------------------------------
# Ledger lifecycle
# ---------------------------------------------------------------------------


class TestLedgerLifecycle:
    @pytest.mark.asyncio
    async def test_second_run_re_reports_nothing(self, config, review_dir):
        snapshot = _incident_2026_12_17()
        first = await mise_review.run_review(config, snapshot=snapshot)
        assert first.counts()["suppress"] == 7

        second = await mise_review.run_review(config, snapshot=snapshot)
        assert second.counts() == {"act": 0, "stage": 0, "escalate": 0, "suppress": 0}
        assert second.suppressed_active == 7
        latest = json.loads((review_dir / "latest.json").read_text(encoding="utf-8"))
        assert latest["bins"]["suppress"] == []

    @pytest.mark.asyncio
    async def test_changed_evidence_lifts_exactly_that_suppression(self, config, review_dir):
        snapshot = _incident_2026_12_17()
        await mise_review.run_review(config, snapshot=snapshot)

        # Change one item's evidence: its recomputed hash no longer matches.
        changed = _incident_2026_12_17()
        changed.section("newsletter").data["tier1_items"][0]["item"] = (
            "Kindle sync failed: OAuth token revoked by user — needs new credentials"
        )
        outcome = await mise_review.run_review(config, snapshot=changed)
        assert outcome.suppressed_active == 6, "only the changed item's suppression lifted"
        assert outcome.counts()["suppress"] == 1
        suppressed_keys = {entry.item_key for entry in outcome.bins["suppress"]}
        changed_key = mise_review.item_key_for_text(changed.section("newsletter").data["tier1_items"][0]["item"])
        assert changed_key in suppressed_keys

        # The re-validated item carries a fresh entry under its new key/hash;
        # the other six keep their original entries untouched.
        entries = json.loads(mise_review.ledger_path(config).read_text(encoding="utf-8"))["entries"]
        ledger_key = f"newsletter:{changed_key}"
        assert ledger_key in entries
        new_entry = entries[ledger_key]
        assert new_entry["evidence_hash"] == mise_review.item_evidence_hash(
            {"kind": "tier1", "text": changed.section("newsletter").data["tier1_items"][0]["item"]}
        )
        assert len(entries) == 8  # six untouched + the stale-key original + the fresh entry

    @pytest.mark.asyncio
    async def test_expired_window_lifts(self, config, review_dir):
        snapshot = _incident_2026_12_17()
        await mise_review.run_review(config, snapshot=snapshot)

        # Expire every entry.
        path = mise_review.ledger_path(config)
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data["entries"].values():
            entry["suppressed_until"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        path.write_text(json.dumps(data), encoding="utf-8")

        outcome = await mise_review.run_review(config, snapshot=snapshot)
        # The expired entries lifted: the items were re-validated, not skipped.
        assert outcome.suppressed_active == 0
        assert outcome.counts()["suppress"] == 7

        # Fresh suppression windows were recorded.
        entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
        now = datetime.now(timezone.utc)
        for entry in entries.values():
            assert datetime.fromisoformat(entry["suppressed_at"]) > now - timedelta(minutes=5)

    @pytest.mark.asyncio
    async def test_unreadable_ledger_starts_empty_with_warning(self, config, review_dir, caplog):
        path = mise_review.ledger_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        with caplog.at_level("WARNING"):
            outcome = await mise_review.run_review(config, snapshot=_incident_2026_12_17())
        assert outcome.exit_code == 0
        assert outcome.counts()["suppress"] == 7
        assert any("ledger" in record.message.lower() for record in caplog.records)


# ---------------------------------------------------------------------------
# ACT authority
# ---------------------------------------------------------------------------


class TestActAuthority:
    @pytest.fixture
    def probe_fault_snapshot(self):
        faulted = MiseSection(name="weather_probe", status=STATUS_FAULT, summary="probe failed", error="boom")
        return _calm_snapshot(faulted)

    @pytest.mark.asyncio
    async def test_no_act_path_reaches_shell(self, config, monkeypatch, probe_fault_snapshot):
        # The proof: the shell tool is poisoned; a full review run with the
        # default actor must still complete, filing via subprocess gh only.
        from decafclaw.tools import shell_tools

        async def poisoned_shell(*args, **kwargs):
            raise AssertionError("ACT path reached shell()")

        monkeypatch.setattr(shell_tools, "tool_shell", poisoned_shell)
        monkeypatch.setattr(shell_tools, "shell", poisoned_shell, raising=False)

        gh_calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            gh_calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="https://github.example/repo/issues/1\n", stderr="")

        monkeypatch.setattr(mise_review.subprocess, "run", fake_run)
        # A configured repo so the issue-filing action is exercised.
        config.mise.issue_repo = "lmorchard/decafclaw"

        outcome = await mise_review.run_review(config, snapshot=probe_fault_snapshot)
        assert outcome.counts()["act"] == 1
        assert gh_calls, "ACT should file an issue through gh"
        assert gh_calls[0][:3] == ["gh", "issue", "create"]
        title = gh_calls[0][gh_calls[0].index("--title") + 1]
        assert mise_review.ACT_ISSUE_MARKER in title

        # The filed issue is recorded so the next run does not duplicate it.
        acted = json.loads((mise_review.review_dir(config) / "acted.json").read_text(encoding="utf-8"))
        assert acted["acted"]

    @pytest.mark.asyncio
    async def test_act_failure_rebins_stage_with_failure_attached(self, config, monkeypatch, probe_fault_snapshot):
        def failing_run(cmd, **kwargs):
            raise OSError("gh not installed")

        monkeypatch.setattr(mise_review.subprocess, "run", failing_run)
        config.mise.issue_repo = "lmorchard/decafclaw"

        outcome = await mise_review.run_review(config, snapshot=probe_fault_snapshot)
        assert outcome.counts()["act"] == 0
        assert outcome.counts()["stage"] == 1
        stage = outcome.bins["stage"][0]
        assert "gh not installed" in stage.reason
        assert "gh not installed" in stage.evidence["act_failure"]

    @pytest.mark.asyncio
    async def test_already_filed_issue_is_not_refiled(self, config, monkeypatch, probe_fault_snapshot):
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="https://github.example/repo/issues/1\n", stderr="")

        monkeypatch.setattr(mise_review.subprocess, "run", fake_run)
        config.mise.issue_repo = "lmorchard/decafclaw"

        first = await mise_review.run_review(config, snapshot=probe_fault_snapshot)
        assert first.counts()["act"] == 1
        assert len(calls) == 1

        second = await mise_review.run_review(config, snapshot=probe_fault_snapshot)
        assert second.counts()["act"] == 1
        assert len(calls) == 1, "ACT-filed issues carry the duplicate marker; no second filing"
        assert "already" in second.bins["act"][0].reason.lower()

    @pytest.mark.asyncio
    async def test_no_act_dry_run_has_no_side_effects(self, config, monkeypatch, probe_fault_snapshot):
        def exploding_run(cmd, **kwargs):
            raise AssertionError("dry run must not execute ACT actions")

        monkeypatch.setattr(mise_review.subprocess, "run", exploding_run)
        config.mise.issue_repo = "lmorchard/decafclaw"

        outcome = await mise_review.run_review(config, snapshot=probe_fault_snapshot, act_enabled=False)
        assert outcome.counts()["act"] == 1
        assert "dry-run" in outcome.bins["act"][0].reason.lower()
        assert not (mise_review.review_dir(config) / "acted.json").exists()

    def test_act_allowlist_is_explicit(self):
        assert set(mise_review.ACT_ACTIONS) == {"read", "workspace_write", "file_issue", "notify"}
        assert "shell" not in mise_review.ACT_ACTIONS


# ---------------------------------------------------------------------------
# Failure behaviour
# ---------------------------------------------------------------------------


class TestFailureBehaviour:
    def test_failed_review_raises_one_action_needed_status(self, config, monkeypatch):
        from decafclaw.notifications import read_inbox

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        async def broken(ctx, sections=None):
            raise RuntimeError("collector exploded")

        monkeypatch.setattr(mise_review, "collect_snapshot", broken)

        code = mise_review.review_main(None)
        assert code == 1
        inbox, _ = read_inbox(config)
        high = [record for record in inbox if record.priority == "high"]
        assert len(high) == 1
        assert "collector exploded" in high[0].body

        # A second failure inside the window does not repeat the alert.
        code = mise_review.review_main(None)
        assert code == 1
        inbox, _ = read_inbox(config)
        assert len([record for record in inbox if record.priority == "high"]) == 1

    @pytest.mark.asyncio
    async def test_clean_run_raises_no_notification(self, config):
        from decafclaw.notifications import read_inbox

        outcome = await mise_review.run_review(config, snapshot=_incident_2026_12_17())
        assert outcome.exit_code == 0
        inbox, _ = read_inbox(config)
        assert inbox == []


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestCli:
    def test_review_subcommand_writes_digest(self, config, monkeypatch, review_dir):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        async def fake_collect(ctx, sections=None):
            return _incident_2026_12_17()

        monkeypatch.setattr(mise_review, "collect_snapshot", fake_collect)

        code = mise.main(["review"])
        assert code == 0
        latest = json.loads((review_dir / "latest.json").read_text(encoding="utf-8"))
        assert len(latest["bins"]["suppress"]) == 7

    def test_review_preserves_existing_collect_flags(self, config, monkeypatch, capsys, tmp_path):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        output = tmp_path / "mise.json"
        code = mise.main(["--json", "--section", "resources", "--output", str(output)])
        assert code == 0
        printed = json.loads(capsys.readouterr().out)
        assert [section["name"] for section in printed["sections"]] == ["resources"]

    def test_unsuppress_clears_entry(self, config, monkeypatch, review_dir):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        async def fake_collect(ctx, sections=None):
            return _incident_2026_12_17()

        monkeypatch.setattr(mise_review, "collect_snapshot", fake_collect)
        assert mise.main(["review"]) == 0

        snapshot = _incident_2026_12_17()
        first_item = snapshot.section("newsletter").data["tier1_items"][0]["item"]
        key = f"newsletter:{mise_review.item_key_for_text(first_item)}"
        assert mise.main(["review", "--unsuppress", key]) == 0
        assert key not in json.loads(mise_review.ledger_path(config).read_text(encoding="utf-8"))["entries"]

        # The cleared item is re-validated on the next run: it is suppressed
        # again (one fresh entry); the other six stay skipped by the ledger.
        import asyncio

        outcome = asyncio.run(mise_review.run_review(config, snapshot=snapshot))
        assert outcome.counts()["suppress"] == 1
        assert outcome.suppressed_active == 6

    def test_unsuppress_missing_entry_exits_nonzero(self, config, monkeypatch):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        assert mise.main(["review", "--unsuppress", "newsletter:nope"]) == 1


# ---------------------------------------------------------------------------
# Newsletter digest tool
# ---------------------------------------------------------------------------


def _write_digest(config, payload: dict) -> None:
    path = mise_review.digest_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestNewsletterDigestTool:
    @pytest.mark.asyncio
    async def test_missing_digest_emits_the_exact_unavailable_line(self, ctx):
        result = await newsletter_mise_digest(ctx)
        assert result.text == "mise review unavailable (no digest found); Tier 1 shown untriaged"
        assert result.data["available"] is False
        # Never a count: the unavailable response carries no bins.
        assert "bins" not in result.data

    @pytest.mark.asyncio
    async def test_stale_digest_falls_back(self, ctx, config):
        _write_digest(
            config,
            {
                "generated_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
                "snapshot_generated_at": None,
                "ledger_version": 1,
                "bins": {"act": [], "stage": [], "escalate": [], "suppress": []},
            },
        )
        result = await newsletter_mise_digest(ctx)
        assert result.text.startswith("mise review unavailable (")
        assert "; Tier 1 shown untriaged" in result.text
        assert "stale" in result.text
        assert result.data["available"] is False

    @pytest.mark.asyncio
    async def test_corrupt_digest_falls_back(self, ctx, config):
        path = mise_review.digest_path(config)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        result = await newsletter_mise_digest(ctx)
        assert result.text == "mise review unavailable (digest unreadable); Tier 1 shown untriaged"
        assert result.data["available"] is False

    @pytest.mark.asyncio
    async def test_fresh_digest_returns_bins(self, ctx, config):
        _write_digest(
            config,
            {
                "generated_at": _iso(),
                "snapshot_generated_at": _iso(),
                "ledger_version": 1,
                "bins": {
                    "act": [],
                    "stage": [
                        {
                            "section": "schedules",
                            "item_key": "kindle",
                            "summary": "restart container",
                            "evidence": {"check": "docker restart kindle"},
                            "reason": "state-changing",
                        }
                    ],
                    "escalate": [],
                    "suppress": [],
                },
            },
        )
        result = await newsletter_mise_digest(ctx)
        assert result.data["available"] is True
        assert len(result.data["bins"]["stage"]) == 1
        assert result.data["counts"]["stage"] == 1

    def test_tool_is_registered_read_only(self):
        assert "newsletter_mise_digest" in TOOLS
        definition = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == "newsletter_mise_digest")
        assert definition["writes"] is False


# ---------------------------------------------------------------------------
# Skill wiring
# ---------------------------------------------------------------------------


class TestSkillWiring:
    def test_skill_md_allows_digest_tool(self):
        from pathlib import Path

        skill_dir = Path(mise_review.__file__).parent / "skills" / "newsletter"
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        front = text.split("---")[1]
        assert "newsletter_mise_digest" in front
        assert "Tier 1 shown untriaged" in text

    def test_schedule_md_declares_pre_script(self):
        from pathlib import Path

        skill_dir = Path(mise_review.__file__).parent / "skills" / "newsletter"
        text = (skill_dir / "SCHEDULE.md").read_text(encoding="utf-8")
        front = text.split("---")[1]
        assert "newsletter_mise_digest" in front
        assert "pre_script: mise_review.py" in front
