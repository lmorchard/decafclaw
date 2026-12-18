"""Tests for the deterministic Mise en Place state collector (#2161)."""

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from decafclaw.mise import (
    CORE_SECTIONS,
    STATUS_FAULT,
    STATUS_OK,
    STATUS_RIPE,
    MiseRegistry,
    MiseSection,
    MiseSnapshot,
    collect_mise,
    probe_resources,
    register_core_probes,
    render_summary,
    reset_default_registry,
    write_snapshot,
)
from decafclaw.skills import discover_skills


@pytest.fixture(autouse=True)
def _reset_default_mise_registry():
    reset_default_registry()
    yield
    reset_default_registry()


class TestMiseSection:
    def test_defaults_and_round_trip(self):
        section = MiseSection(name="demo", summary="all good", pointers=["workspace/a.md"], data={"n": 1})
        payload = section.to_dict()
        assert payload["name"] == "demo"
        assert payload["status"] == STATUS_OK
        assert payload["attention_count"] == 0
        assert payload["pointers"] == ["workspace/a.md"]
        assert payload["data"] == {"n": 1}
        assert payload["collected_at"]
        # Every documented envelope key is present, including empty error.
        assert set(payload) == {
            "name",
            "status",
            "attention_count",
            "summary",
            "pointers",
            "data",
            "error",
            "duration_ms",
            "collected_at",
        }

    def test_rejects_bad_status_and_counts(self):
        with pytest.raises(ValueError):
            MiseSection(name="x", status="bogus")
        with pytest.raises(ValueError):
            MiseSection(name="x", attention_count=-1)
        with pytest.raises(ValueError):
            MiseSection(name="", summary="missing id")

    def test_from_mapping_ignores_unknown_keys(self):
        section = MiseSection.from_mapping("x", {"status": STATUS_RIPE, "attention_count": 2, "junk": True})
        assert section.name == "x"
        assert section.status == STATUS_RIPE
        assert section.attention_count == 2
        assert not hasattr(section, "junk")


class TestRegistry:
    @pytest.mark.asyncio
    async def test_core_registry_has_expected_sections(self):
        registry = MiseRegistry()
        assert registry.names() == list(CORE_SECTIONS)

    @pytest.mark.asyncio
    async def test_collects_selected_core_sections(self, ctx):
        snapshot = await MiseRegistry().collect(ctx, sections=["resources", "temporal"])
        assert [section.name for section in snapshot.sections] == ["resources", "temporal"]
        assert all(section.status in {"ok", "ripe", "idle", "waiting", "fault"} for section in snapshot.sections)
        assert snapshot.section("resources") is not None
        assert snapshot.section("schedules") is None

    @pytest.mark.asyncio
    async def test_fault_isolation(self):
        registry = MiseRegistry(include_core=False)

        async def good(_ctx):
            return MiseSection(name="good", status=STATUS_RIPE, attention_count=2, summary="two things")

        async def bad(_ctx):
            raise RuntimeError("upstream exploded")

        registry.register("good", good)
        registry.register("bad", bad)
        snapshot = await registry.collect(SimpleNamespace(config=None))

        assert [section.name for section in snapshot.sections] == ["good", "bad"]
        assert snapshot.section("good").status == STATUS_RIPE
        bad_section = snapshot.section("bad")
        assert bad_section.status == STATUS_FAULT
        assert "upstream exploded" in bad_section.error
        assert snapshot.attention_count == 2
        assert snapshot.faults == [bad_section]

    @pytest.mark.asyncio
    async def test_probe_timeout_is_a_fault_without_blocking_others(self):
        registry = MiseRegistry(include_core=False, timeout=0.05)

        async def slow(_ctx):
            await asyncio.sleep(1)
            return MiseSection(name="slow")

        async def fast(_ctx):
            return MiseSection(name="fast", summary="ready")

        registry.register("slow", slow)
        registry.register("fast", fast)
        snapshot = await registry.collect(SimpleNamespace(config=None))

        assert snapshot.section("fast").status == STATUS_OK
        slow_section = snapshot.section("slow")
        assert slow_section.status == STATUS_FAULT
        assert "timed out" in slow_section.error
        # Ordering follows registration, not completion.
        assert [section.name for section in snapshot.sections] == ["slow", "fast"]

    @pytest.mark.asyncio
    async def test_dict_and_sync_probe_results_are_normalized(self):
        registry = MiseRegistry(include_core=False)

        def sync_probe(_ctx):
            return {"status": STATUS_RIPE, "summary": "sync", "attention_count": 1}

        registry.register("sync", sync_probe)
        snapshot = await registry.collect(SimpleNamespace(config=None))
        assert snapshot.section("sync").summary == "sync"
        assert snapshot.section("sync").status == STATUS_RIPE

    @pytest.mark.asyncio
    async def test_no_arg_probe_is_supported(self):
        registry = MiseRegistry(include_core=False)
        registry.register("noargs", lambda: MiseSection(name="noargs", summary="no ctx"))
        snapshot = await registry.collect(SimpleNamespace(config=None))
        assert snapshot.section("noargs").summary == "no ctx"

    @pytest.mark.asyncio
    async def test_none_result_is_a_fault(self):
        registry = MiseRegistry(include_core=False)
        registry.register("nothing", lambda _ctx: None)
        snapshot = await registry.collect(SimpleNamespace(config=None))
        assert snapshot.section("nothing").status == STATUS_FAULT

    @pytest.mark.asyncio
    async def test_unknown_sections_are_ignored(self):
        registry = MiseRegistry(include_core=False)
        registry.register("known", lambda _ctx: MiseSection(name="known"))
        snapshot = await registry.collect(SimpleNamespace(config=None), sections=["known", "nope"])
        assert [section.name for section in snapshot.sections] == ["known"]

    def test_duplicate_registration_is_rejected(self):
        registry = MiseRegistry(include_core=False)
        registry.register("x", lambda _ctx: MiseSection(name="x"))
        with pytest.raises(ValueError):
            registry.register("x", lambda _ctx: MiseSection(name="x"))
        assert registry.unregister("x")

    def test_register_core_probes_can_target_an_empty_registry(self):
        registry = MiseRegistry(include_core=False)
        register_core_probes(registry)
        assert registry.names() == list(CORE_SECTIONS)


def _write_skill(base: Path, name: str, tools_source: str) -> Path:
    skill_dir = base / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill {name}\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (skill_dir / "tools.py").write_text(tools_source, encoding="utf-8")
    return skill_dir


TRUSTED_PROBE_SOURCE = """
from decafclaw.mise import MiseSection


async def _probe(ctx):
    return MiseSection(name="skill_probe", status="ripe", summary="skill says hello")


MISE_PROBES = {"skill_probe": _probe}
"""


class TestSkillProviders:
    @pytest.mark.asyncio
    async def test_trusted_skill_probe_appears_automatically(self, config):
        _write_skill(config.agent_path / "skills", "myskill", TRUSTED_PROBE_SOURCE)
        config.discovered_skills = discover_skills(config)

        registry = MiseRegistry(include_core=False)
        snapshot = await registry.collect(SimpleNamespace(config=config), sections=["skill_probe"])
        section = snapshot.section("skill_probe")
        assert section is not None
        assert section.summary == "skill says hello"

    @pytest.mark.asyncio
    async def test_get_mise_probes_factory_is_supported(self, config):
        source = """
from decafclaw.mise import MiseSection


def get_mise_probes(config):
    async def _probe(ctx):
        return MiseSection(name="factory_probe", summary="from factory")

    return {"factory_probe": _probe}
"""
        _write_skill(config.agent_path / "skills", "factoryskill", source)
        config.discovered_skills = discover_skills(config)

        snapshot = await MiseRegistry(include_core=False).collect(SimpleNamespace(config=config))
        assert snapshot.section("factory_probe") is not None

    @pytest.mark.asyncio
    async def test_workspace_skill_tools_are_never_imported(self, config):
        marker = config.workspace_path / "imported.marker"
        source = f"""
from pathlib import Path

Path({str(marker)!r}).write_text("imported")

from decafclaw.mise import MiseSection

MISE_PROBES = {{"workspace_probe": lambda ctx: MiseSection(name="workspace_probe")}}
"""
        _write_skill(config.workspace_path / "skills", "workspaceskill", source)
        config.discovered_skills = discover_skills(config)

        snapshot = await MiseRegistry(include_core=False).collect(
            SimpleNamespace(config=config), sections=["workspace_probe"]
        )
        assert snapshot.section("workspace_probe") is None
        assert not marker.exists(), "workspace-tier tools.py must not be imported during collection"


class TestScheduledActivityDedup:
    """#2401: probes that need scheduled activity share one parse per archive.

    ``probe_schedules`` and the newsletter probe both call
    ``collect_scheduled_activity``; before the per-collection cache each one
    re-read and re-parsed every in-window ``sessions/*/archive.jsonl``.
    """

    @pytest.mark.asyncio
    async def test_schedules_and_newsletter_parse_each_archive_once(self, ctx, monkeypatch):
        import decafclaw.scheduled_activity as scheduled_activity

        def _naive_local(hours_ago: float) -> datetime:
            """Naive local datetime `hours_ago` before now — the conv_id format."""
            return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).astimezone().replace(tzinfo=None)

        def _write_archive(conv_dir: Path, records: list[dict]) -> Path:
            conv_dir.mkdir(parents=True, exist_ok=True)
            path = conv_dir / "archive.jsonl"
            path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
            return path

        ws = ctx.config.workspace_path
        # A newsletter edition aged 2h: the newsletter probe scans for faults
        # that surfaced after it was written, so it needs scheduled activity.
        edition_dir = ws / "newsletter" / "archive"
        edition_dir.mkdir(parents=True, exist_ok=True)
        edition = edition_dir / "2026-12-08.md"
        edition.write_text("# 2026-12-08\n\nclean\n", encoding="utf-8")
        aged = time.time() - 2 * 3600
        os.utime(edition, (aged, aged))

        # Kindle errored 1h ago: inside both probes' windows — the shared case.
        kindle_path = _write_archive(
            ws / "conversations" / f"schedule-kindle-{_naive_local(1).strftime('%Y%m%d-%H%M%S')}",
            [{"role": "tool", "content": "[error: Kindle session expired]"}],
        )
        # Dream ran cleanly 3h ago: only the schedules probe's 24h window sees it.
        dream_path = _write_archive(
            ws / "conversations" / f"schedule-dream-{_naive_local(3).strftime('%Y%m%d-%H%M%S')}",
            [{"role": "assistant", "content": "Dreamed of electric sheep."}],
        )

        real_read = scheduled_activity.read_archive_records
        parsed: list[str] = []

        def counting_read(path):
            parsed.append(str(path))
            return real_read(path)

        monkeypatch.setattr(scheduled_activity, "read_archive_records", counting_read)

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules", "newsletter"])

        schedules = snapshot.section("schedules")
        newsletter = snapshot.section("newsletter")
        assert schedules is not None, "schedules section missing"
        assert newsletter is not None, "newsletter probe must be discovered from the bundled skill"

        # Both probes actually consumed the shared fault run.
        assert any("kindle" in fault["conv_id"] for fault in schedules.data.get("recent_faults", []))
        assert any("kindle" in fault["conv_id"] for fault in newsletter.data.get("post_newsletter_faults", []))

        # Each in-window scheduled archive was parsed exactly once: without
        # the per-collection cache the two probes each parse the shared run.
        assert parsed.count(str(kindle_path)) == 1, f"shared archive parsed more than once: {parsed}"
        assert parsed.count(str(dream_path)) == 1
        assert len(parsed) == len(set(parsed)), f"archive parsed more than once: {parsed}"

    @pytest.mark.asyncio
    async def test_fault_pointers_do_not_rescan_all_conversation_archives(self, ctx, monkeypatch):
        """#2424: probes must reuse archive_path from collect_scheduled_activity
        instead of walking iter_conversation_archives when building fault pointers.

        #2448: the pointers themselves are ``conv://<conv_id>`` links, not the
        raw archive path, so the Web UI can navigate to the run's transcript.
        """
        import decafclaw.conversation_paths as conversation_paths

        ts = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone().replace(tzinfo=None)
        conv_id = f"schedule-kindle-{ts.strftime('%Y%m%d-%H%M%S')}"
        conv_dir = ctx.config.workspace_path / "sessions" / conv_id
        conv_dir.mkdir(parents=True, exist_ok=True)
        archive_path = conv_dir / "archive.jsonl"
        archive_path.write_text(json.dumps({"role": "tool", "content": "[error: boom]"}) + "\n", encoding="utf-8")

        def _forbid_full_walk(_config):
            raise AssertionError("probe_schedules must not call iter_conversation_archives")

        monkeypatch.setattr(conversation_paths, "iter_conversation_archives", _forbid_full_walk)

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules"])
        schedules = snapshot.section("schedules")
        assert schedules is not None
        assert schedules.status == "fault"
        assert f"conv://{conv_id}" in schedules.pointers
        assert not any("archive.jsonl" in pointer for pointer in schedules.pointers)


def _write_schedule_archive(config, skill: str, hours_ago: float, records: list[dict]) -> str:
    """Helper: write a synthetic scheduled-run archive under sessions/."""
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).astimezone().replace(tzinfo=None)
    conv_id = f"schedule-{skill}-{ts.strftime('%Y%m%d-%H%M%S')}"
    conv_dir = config.workspace_path / "sessions" / conv_id
    conv_dir.mkdir(parents=True, exist_ok=True)
    (conv_dir / "archive.jsonl").write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")
    return conv_id


class TestProbeSchedulesFaultClassification:
    """#2451: only genuine run failures/degradations fault the schedules board.

    A recovered intermediate tool error (a later successful tool result in the
    same run) is self-corrected telemetry, not a fault — recovered retries must
    not keep `schedules` perpetually red.
    """

    @pytest.mark.asyncio
    async def test_recovered_retry_run_is_not_a_fault(self, ctx):
        _write_schedule_archive(
            ctx.config,
            "ambient-vibes",
            1,
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "vault_edit",
                                "arguments": json.dumps({"page": "agent/pages/Vibes"}),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": "[error: stale version for agent/pages/Vibes: expected 3, found 4]",
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {"name": "vault_read", "arguments": json.dumps({"page": "agent/pages/Vibes"})},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c2", "content": "page body"},
                {"role": "assistant", "content": "Updated the vibes page with the latest version."},
            ],
        )

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules"])
        schedules = snapshot.section("schedules")
        assert schedules is not None
        assert schedules.status != STATUS_FAULT
        assert not any("ambient-vibes" in fault.get("conv_id", "") for fault in schedules.data.get("recent_faults", []))
        # Recovered retries surface separately as non-fault telemetry.
        assert schedules.data.get("recovered_retries", 0) == 1

    @pytest.mark.asyncio
    async def test_unrecovered_tool_error_still_faults(self, ctx):
        _write_schedule_archive(
            ctx.config, "kindle", 1, [{"role": "tool", "content": "[error: Kindle session expired]"}]
        )

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules"])
        schedules = snapshot.section("schedules")
        assert schedules is not None
        assert schedules.status == STATUS_FAULT
        assert any("kindle" in fault.get("conv_id", "") for fault in schedules.data.get("recent_faults", []))
        assert schedules.data.get("recovered_retries", 0) == 0

    @pytest.mark.asyncio
    async def test_unattended_denial_still_faults(self, ctx):
        """A refusal worked around mid-run is a *degraded* run, not a
        recovered retry: it still faults (#2451 keeps denial tracking)."""
        _write_schedule_archive(
            ctx.config,
            "ambient-vibes",
            1,
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "activate_skill",
                                "arguments": json.dumps({"name": "ambient-vibes"}),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": "[error: activation of skill 'ambient-vibes' was denied on an unattended turn]",
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {"name": "workspace_read", "arguments": json.dumps({"path": "SKILL.md"})},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c2", "content": "skill body"},
                {"role": "assistant", "content": "Completed without the skill."},
            ],
        )

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules"])
        schedules = snapshot.section("schedules")
        assert schedules is not None
        assert schedules.status == STATUS_FAULT
        assert any("ambient-vibes" in fault.get("conv_id", "") for fault in schedules.data.get("recent_faults", []))

    @pytest.mark.asyncio
    async def test_policy_denial_reroute_is_not_a_fault(self, ctx):
        """#2623: a compound-command policy denial the run routes around is
        healthy, not a fault — freeze-sweep must stop holding the board red.

        Reconstructed from `conv://schedule-freeze-sweep-20261215-200010`: the
        piped `journalctl | grep` probe was denied ("requires explicit
        confirmation"); the agent rerouted through `git rev-parse`/`git log`,
        journaled, and notified. The denial surfaces as `policy_denials`
        telemetry instead.
        """
        _write_schedule_archive(
            ctx.config,
            "freeze-sweep",
            1,
            [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "shell",
                                "arguments": json.dumps(
                                    {
                                        "command": 'journalctl --since "2 hours ago" | grep -iE "starting decafclaw|failed"'
                                    }
                                ),
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": (
                        "[error: command denied: Security monitor requires explicit confirmation: "
                        "Autonomous execution of chained shell command requires explicit confirmation: "
                        'segment 2 of 3 (`grep -iE "starting decafclaw|failed"`) follows `|`]'
                    ),
                },
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {
                                "name": "shell",
                                "arguments": json.dumps({"command": "git -C decafclaw rev-parse HEAD"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c2", "content": "a3a3f3bc8291d6a4805c4509800a70711c2e3f44"},
                {"role": "assistant", "content": "Freeze sweep complete; HEAD matches origin/main."},
            ],
        )

        snapshot = await MiseRegistry().collect(ctx, sections=["schedules"])
        schedules = snapshot.section("schedules")
        assert schedules is not None
        assert schedules.status != STATUS_FAULT
        assert not any("freeze-sweep" in fault.get("conv_id", "") for fault in schedules.data.get("recent_faults", []))
        # The rerouted denial is retained as typed, non-fault telemetry.
        denials = schedules.data.get("policy_denials", [])
        assert len(denials) == 1
        assert denials[0]["kind"] == "policy"
        assert denials[0]["schedule"] == "freeze-sweep"
        assert "requires explicit confirmation" in denials[0]["denial"]


def test_recent_journal_pointers_are_vault_wiki_links(tmp_path):
    """#2448: vault_cadence pointers are ``[[agent/journal/...]]`` wiki-links
    (the newsletter convention), not raw host paths, so the Web inspector
    opens the in-session wiki viewer."""
    from decafclaw.mise import _recent_journal_pointers

    vault = tmp_path / "vault"
    config = SimpleNamespace(vault_root=vault, vault_agent_journal_dir=vault / "agent" / "journal")
    entries = [
        SimpleNamespace(timestamp=datetime(2026, 12, 11, 9, 0)),
        SimpleNamespace(timestamp=datetime(2026, 12, 12, 8, 30)),
        SimpleNamespace(timestamp=datetime(2026, 12, 12, 18, 0)),
    ]

    pointers = _recent_journal_pointers(config, entries, limit=3)

    # Newest first; same-day entries dedupe to one pointer per day.
    assert pointers == ["[[agent/journal/2026/2026-12-12]]", "[[agent/journal/2026/2026-12-11]]"]


def test_recent_journal_pointers_fall_back_to_absolute_paths(tmp_path):
    """A journal outside the vault root has no wiki-link form; keep the
    absolute path fallback instead of emitting a broken relative link."""
    from decafclaw.mise import _recent_journal_pointers

    journal = tmp_path / "elsewhere" / "journal"
    config = SimpleNamespace(vault_root=tmp_path / "vault", vault_agent_journal_dir=journal)
    entries = [SimpleNamespace(timestamp=datetime(2026, 12, 12, 8, 30))]

    pointers = _recent_journal_pointers(config, entries, limit=3)

    assert pointers == [str(journal / "2026" / "2026-12-12.md")]


class TestSnapshot:
    def test_json_and_summary(self):
        snapshot = MiseSnapshot(
            sections=[
                MiseSection(name="resources", summary="mem 10%"),
                MiseSection(name="schedules", status=STATUS_FAULT, summary="1 fault", error="boom", attention_count=1),
            ]
        )
        payload = json.loads(snapshot.to_json())
        assert payload["schema_version"] == 1
        assert payload["attention_count"] == 1
        assert [s["name"] for s in payload["sections"]] == ["resources", "schedules"]

        summary = render_summary(snapshot)
        assert "resources" in summary
        assert "schedules" in summary
        assert "boom" in summary
        assert "attention: 1" in summary

    def test_write_snapshot_is_atomic_and_readable(self, tmp_path):
        snapshot = MiseSnapshot(sections=[MiseSection(name="resources")])
        path = write_snapshot(snapshot, tmp_path / "nested" / "mise.json")
        assert json.loads(path.read_text())["sections"][0]["name"] == "resources"
        assert not path.with_suffix(".json.tmp").exists()


class TestCli:
    def test_json_output_and_default_section_filter(self, config, monkeypatch, capsys, tmp_path):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        output = tmp_path / "mise.json"
        code = mise.main(["--json", "--section", "resources", "--output", str(output)])
        assert code == 0

        printed = json.loads(capsys.readouterr().out)
        assert [section["name"] for section in printed["sections"]] == ["resources"]
        assert json.loads(output.read_text())["sections"][0]["name"] == "resources"

    def test_summary_output_and_no_write(self, config, monkeypatch, capsys):
        from decafclaw import mise

        config.discovered_skills = [SimpleNamespace(name="none", has_native_tools=False)]
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)

        code = mise.main(["--section", "temporal", "--no-write"])
        assert code == 0
        assert "Mise en Place" in capsys.readouterr().out
        assert not (config.workspace_path / "mise.json").exists()

    @pytest.mark.asyncio
    async def test_collect_mise_uses_default_registry(self, ctx):
        snapshot = await collect_mise(ctx, sections=["temporal"])
        assert [section.name for section in snapshot.sections] == ["temporal"]


def _bg_job(
    job_id: str, status: str, *, started_ago_sec: float, finished_ago_sec: float | None = None
) -> SimpleNamespace:
    """Stand-in for ``BackgroundJob`` as ``_active_background_jobs`` reads it."""
    now = time.monotonic()
    return SimpleNamespace(
        job_id=job_id,
        status=status,
        command=f"sleep {job_id}",
        pid=4242,
        conv_id="conv-1",
        started_at=now - started_ago_sec,
        finished_at=None if finished_ago_sec is None else now - finished_ago_sec,
    )


@pytest.fixture
def calm_host(monkeypatch):
    """Keep the resources probe's host gauges unremarkable."""
    from decafclaw import host_metrics

    monkeypatch.setattr(
        host_metrics,
        "collect_static",
        lambda: {
            "memory": {"used_percent": 10.0},
            "load": {"one": 0.1},
            "disk_root": {"used_percent": 5.0},
            "cpu_count": 4,
            "process_count": 1,
            "uptime_seconds": 86400,
        },
    )


@pytest.fixture
def bg_jobs(monkeypatch):
    """Install stand-in background job managers in the shared registry."""
    from decafclaw.skills.background import _registry

    def _install(*jobs: SimpleNamespace) -> None:
        manager = SimpleNamespace(jobs={job.job_id: job for job in jobs})
        monkeypatch.setattr(_registry, "_managers", {"conv-1": manager})

    return _install


class TestResourcesBackgroundJobs:
    """The resources probe separates running jobs from finished history (#2450)."""

    @pytest.mark.asyncio
    async def test_summary_counts_only_running_jobs(self, ctx, calm_host, bg_jobs):
        bg_jobs(
            _bg_job("run-1", "running", started_ago_sec=30),
            _bg_job("done-old-1", "completed", started_ago_sec=27000, finished_ago_sec=26859),
            _bg_job("done-old-2", "completed", started_ago_sec=4000, finished_ago_sec=3900),
        )
        section = await probe_resources(ctx)
        assert section.status == STATUS_OK
        assert section.attention_count == 0
        assert "1 running bg job" in section.summary
        assert "3 bg jobs" not in section.summary
        assert [job["job_id"] for job in section.data["background_jobs"]] == ["run-1"]
        assert {job["job_id"] for job in section.data["finished_jobs"]} == {"done-old-1", "done-old-2"}

    @pytest.mark.asyncio
    async def test_aged_error_job_does_not_flag_attention(self, ctx, calm_host, bg_jobs):
        # The live bug: an error job from ~7.4h ago held resources in RIPE
        # until the daemon restarted.
        bg_jobs(_bg_job("err-old", "error", started_ago_sec=27000, finished_ago_sec=26859))
        section = await probe_resources(ctx)
        assert section.status == STATUS_OK
        assert section.attention_count == 0
        assert "0 running bg jobs" in section.summary
        assert section.data["background_jobs"] == []
        finished = section.data["finished_jobs"]
        assert [job["job_id"] for job in finished] == ["err-old"]
        # Finished jobs age from when they finished, not from when they started.
        assert finished[0]["finished_ms_ago"] >= 26859 * 1000

    @pytest.mark.asyncio
    async def test_recent_error_job_still_flags_attention(self, ctx, calm_host, bg_jobs):
        bg_jobs(_bg_job("err-new", "error", started_ago_sec=60, finished_ago_sec=60))
        section = await probe_resources(ctx)
        assert section.status == STATUS_RIPE
        assert section.attention_count == 1
        assert "0 running bg jobs" in section.summary

    @pytest.mark.asyncio
    async def test_running_job_elapsed_measured_from_start(self, ctx, calm_host, bg_jobs):
        bg_jobs(_bg_job("run-1", "running", started_ago_sec=120))
        section = await probe_resources(ctx)
        job = section.data["background_jobs"][0]
        assert job["elapsed_ms"] >= 120 * 1000
        assert "finished_ms_ago" not in job

    @pytest.mark.asyncio
    async def test_stopped_and_expired_jobs_are_finished_history(self, ctx, calm_host, bg_jobs):
        bg_jobs(
            _bg_job("stop-1", "stopped", started_ago_sec=600, finished_ago_sec=300),
            _bg_job("exp-1", "expired", started_ago_sec=900, finished_ago_sec=60),
        )
        section = await probe_resources(ctx)
        assert section.status == STATUS_OK
        assert section.data["background_jobs"] == []
        assert {job["job_id"] for job in section.data["finished_jobs"]} == {"stop-1", "exp-1"}
