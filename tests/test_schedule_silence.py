"""Silence detection and dead-man monitoring for scheduled tasks (#958).

A scheduled task can fail silently: it keeps firing and answering
HEARTBEAT_OK while producing nothing meaningful. These tests cover the
per-task thresholds (``deadman`` duration, ``quiet-streak`` count), the
persisted silence state, the stall alert emitted through the notification
inbox, and the health-view reporting.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.schedule_silence import (
    SilenceState,
    evaluate_stall,
    read_silence_state,
    record_run,
    write_silence_state,
)
from decafclaw.schedules import (
    ScheduleTask,
    parse_schedule_file,
    run_schedule_task,
    serialize_to_markdown,
    write_overlay,
)


def _write_schedule(tmp_path: Path, name: str, frontmatter: str, body: str = "Do the thing.\n") -> Path:
    f = tmp_path / f"{name}.md"
    f.write_text(f"---\n{frontmatter}\n---\n\n{body}")
    return f


# -- Frontmatter parsing -------------------------------------------------------


class TestParseSilenceFrontmatter:
    def test_parses_deadman_and_quiet_streak(self, tmp_path):
        f = _write_schedule(tmp_path, "newsletter", 'schedule: "0 9 * * *"\ndeadman: "48h"\nquiet-streak: 14')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.deadman == "48h"
        assert task.quiet_streak == 14

    def test_underscore_alias_accepted(self, tmp_path):
        f = _write_schedule(tmp_path, "t", 'schedule: "0 9 * * *"\nquiet_streak: 3')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.quiet_streak == 3

    def test_invalid_deadman_disables_monitoring(self, tmp_path, caplog):
        f = _write_schedule(tmp_path, "t", 'schedule: "0 9 * * *"\ndeadman: "banana"')
        with caplog.at_level("WARNING"):
            task = parse_schedule_file(f)
        assert task is not None
        assert task.deadman == ""
        assert "deadman" in caplog.text

    def test_invalid_quiet_streak_disables_monitoring(self, tmp_path, caplog):
        f = _write_schedule(tmp_path, "t", 'schedule: "0 9 * * *"\nquiet-streak: "lots"')
        with caplog.at_level("WARNING"):
            task = parse_schedule_file(f)
        assert task is not None
        assert task.quiet_streak == 0
        assert "quiet-streak" in caplog.text

    def test_negative_quiet_streak_clamps_to_zero(self, tmp_path):
        f = _write_schedule(tmp_path, "t", 'schedule: "0 9 * * *"\nquiet-streak: -5')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.quiet_streak == 0

    def test_absent_keys_default_to_off(self, tmp_path):
        f = _write_schedule(tmp_path, "t", 'schedule: "0 9 * * *"')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.deadman == ""
        assert task.quiet_streak == 0

    def test_serialize_roundtrip_preserves_silence_keys(self, tmp_path):
        task = ScheduleTask(
            name="newsletter",
            schedule="0 9 * * *",
            body="B.",
            source="admin",
            path=tmp_path / "newsletter.md",
            deadman="48h",
            quiet_streak=14,
        )
        f = tmp_path / "newsletter.md"
        f.write_text(serialize_to_markdown(task))
        parsed = parse_schedule_file(f)
        assert parsed is not None
        assert parsed.deadman == "48h"
        assert parsed.quiet_streak == 14


class TestOverlayPatch:
    def test_patch_silence_keys(self, config):
        ws = config.workspace_path / "schedules"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "t.md").write_text('---\nschedule: "0 9 * * *"\n---\n\nB.\n')
        updated = write_overlay(config, "t", {"deadman": "2d", "quiet_streak": 5})
        assert updated.deadman == "2d"
        assert updated.quiet_streak == 5
        # Persisted: re-discovery sees the patched values
        from decafclaw.schedules import discover_schedules

        redisc = {t.name: t for t in discover_schedules(config)}
        assert redisc["t"].deadman == "2d"
        assert redisc["t"].quiet_streak == 5

    def test_patch_rejects_bad_deadman(self, config):
        ws = config.workspace_path / "schedules"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "t.md").write_text('---\nschedule: "0 9 * * *"\n---\n\nB.\n')
        with pytest.raises(ValueError):
            write_overlay(config, "t", {"deadman": "banana"})

    def test_patch_rejects_bad_quiet_streak(self, config):
        ws = config.workspace_path / "schedules"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "t.md").write_text('---\nschedule: "0 9 * * *"\n---\n\nB.\n')
        with pytest.raises(ValueError):
            write_overlay(config, "t", {"quiet_streak": "abc"})
        with pytest.raises(ValueError):
            write_overlay(config, "t", {"quiet_streak": -1})


# -- Stall decisions ------------------------------------------------------------


class TestEvaluateStall:
    def test_no_thresholds_never_stalls(self):
        state = SilenceState(first_seen_at=0.0, consecutive_quiet=50, last_quiet_at=1000.0)
        assert evaluate_stall(state, now=5000.0) == ()

    def test_streak_fires_only_on_multiples(self):
        state = SilenceState(first_seen_at=1000.0, consecutive_quiet=3, last_quiet_at=3000.0)
        reasons = evaluate_stall(state, quiet_streak=3, now=3000.0)
        assert len(reasons) == 1
        assert "3 consecutive quiet cycles" in reasons[0]
        # One past the threshold: no alert
        state.consecutive_quiet = 4
        assert evaluate_stall(state, quiet_streak=3, now=3000.0) == ()
        # Double the threshold: alert again
        state.consecutive_quiet = 6
        assert len(evaluate_stall(state, quiet_streak=3, now=3000.0)) == 1

    def test_deadman_fires_past_threshold(self):
        state = SilenceState(first_seen_at=1000.0, last_quiet_at=1000.0)
        assert evaluate_stall(state, deadman_sec=3600, now=1000.0 + 3599) == ()
        reasons = evaluate_stall(state, deadman_sec=3600, now=1000.0 + 3600)
        assert len(reasons) == 1
        assert "deadman threshold" in reasons[0]

    def test_deadman_realerts_only_after_interval(self):
        state = SilenceState(first_seen_at=1000.0, last_quiet_at=1000.0, last_stall_alert_at=4600.0)
        # First alert was at 4600; 4600+3600-1 is too early, 4600+3600 fires again
        assert evaluate_stall(state, deadman_sec=3600, now=4600.0 + 3599) == ()
        assert len(evaluate_stall(state, deadman_sec=3600, now=4600.0 + 3600)) == 1

    def test_deadman_baseline_prefers_last_productive(self):
        # Productive at 5000; never quiet since — baseline is the productive run
        state = SilenceState(first_seen_at=1000.0, last_productive_at=5000.0)
        assert evaluate_stall(state, deadman_sec=3600, now=5000.0 + 3599) == ()
        assert len(evaluate_stall(state, deadman_sec=3600, now=5000.0 + 3600)) == 1


class TestRecordRun:
    def test_quiet_run_increments_streak(self, config):
        alert = record_run(config, "t", ok=True, now=1000.0)
        assert alert is None
        state = read_silence_state(config, "t")
        assert state.consecutive_quiet == 1
        assert state.last_quiet_at == 1000.0
        assert state.first_seen_at == 1000.0

    def test_productive_run_resets_streak(self, config):
        record_run(config, "t", ok=True, now=1000.0)
        record_run(config, "t", ok=True, now=1001.0)
        record_run(config, "t", ok=False, now=1002.0)
        state = read_silence_state(config, "t")
        assert state.consecutive_quiet == 0
        assert state.last_productive_at == 1002.0
        assert state.productive_runs == 1
        assert state.quiet_runs == 2

    def test_state_persists_across_reads(self, config):
        record_run(config, "t", ok=True, now=1000.0)
        # A fresh read (simulating a restart) sees the same state
        state = read_silence_state(config, "t")
        assert state.consecutive_quiet == 1
        assert (config.workspace_path / ".schedule_silence" / "t.json").exists()

    def test_corrupt_state_falls_back_to_defaults(self, config):
        path = config.workspace_path / ".schedule_silence" / "t.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        state = read_silence_state(config, "t")
        assert state.consecutive_quiet == 0

    def test_streak_alert_fires_at_threshold(self, config):
        for i in range(2):
            assert record_run(config, "t", ok=True, quiet_streak=3, now=1000.0 + i) is None
        alert = record_run(config, "t", ok=True, quiet_streak=3, now=1003.0)
        assert alert is not None
        assert alert.task_name == "t"
        assert any("consecutive quiet cycles" in r for r in alert.reasons)

    def test_streak_alert_repeats_on_multiples(self, config):
        alerts = [record_run(config, "t", ok=True, quiet_streak=3, now=1000.0 + i) is not None for i in range(6)]
        assert alerts == [False, False, True, False, False, True]

    def test_deadman_alert_fires_after_threshold(self, config):
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0) is None
        alert = record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0 + 7200)
        assert alert is not None
        assert any("deadman" in r for r in alert.reasons)

    def test_deadman_no_realert_within_interval(self, config):
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0) is None
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0 + 3600) is not None
        # 1 hour later: still inside the re-alert interval
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0 + 7200 - 1) is None
        # A full deadman after the last alert: alert again
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0 + 7200 + 3600) is not None

    def test_productive_run_moves_deadman_baseline(self, config):
        record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0)
        record_run(config, "t", ok=False, now=1000.0 + 7200)  # productive: resets baseline
        # The next quiet run is only 30 minutes past the productive
        # baseline — inside the threshold, so not stalled.
        assert record_run(config, "t", ok=True, deadman_sec=3600, now=1000.0 + 7200 + 1800) is None

    def test_no_declaration_never_alerts(self, config):
        for i in range(10):
            assert record_run(config, "t", ok=True, now=1000.0 + i) is None
        assert read_silence_state(config, "t").consecutive_quiet == 10


# -- run_schedule_task integration ----------------------------------------------


def _make_task(**overrides) -> ScheduleTask:
    kwargs = dict(
        name="newsletter",
        schedule="* * * * *",
        body="Do the thing.",
        source="admin",
        path=Path("/fake"),
    )
    kwargs.update(overrides)
    return ScheduleTask(**kwargs)


def _fake_turn(text: str):
    async def fake_run(ctx, user_message, history, **kwargs):
        from decafclaw.media import ToolResult

        return ToolResult(text=text)

    return fake_run


def _recording_notify():
    """An async notifications.notify stand-in that records calls."""
    calls: list[dict] = []

    async def fake_notify(config, event_bus=None, *, category, title, body="", priority="normal", **kwargs):
        calls.append({"category": category, "title": title, "body": body, "priority": priority})

    return calls, fake_notify


class TestRunScheduleTaskSilence:
    @pytest.mark.asyncio
    async def test_quiet_cycles_emit_stall_alert_at_threshold(self, config):
        from decafclaw.conversation_manager import ConversationManager
        from decafclaw.events import EventBus

        manager = ConversationManager(config, EventBus())
        task = _make_task(quiet_streak=2)
        calls, fake_notify = _recording_notify()

        with (
            patch("decafclaw.agent.run_agent_turn", side_effect=_fake_turn("HEARTBEAT_OK — nothing to report.")),
            patch("decafclaw.notifications.notify", side_effect=fake_notify),
        ):
            await run_schedule_task(config, EventBus(), manager, task)
            assert not any(c["title"].startswith("Scheduled task stalled") for c in calls)
            await run_schedule_task(config, EventBus(), manager, task)

        stalls = [c for c in calls if c["title"] == "Scheduled task stalled: newsletter"]
        assert len(stalls) == 1
        assert stalls[0]["priority"] == "high"
        assert stalls[0]["category"] == "schedule"
        assert "consecutive quiet cycles" in stalls[0]["body"]

    @pytest.mark.asyncio
    async def test_deadman_alert_from_real_run(self, config):
        from decafclaw.conversation_manager import ConversationManager
        from decafclaw.events import EventBus

        manager = ConversationManager(config, EventBus())
        task = _make_task(deadman="1h")
        calls, fake_notify = _recording_notify()

        with (
            patch("decafclaw.agent.run_agent_turn", side_effect=_fake_turn("HEARTBEAT_OK")),
            patch("decafclaw.notifications.notify", side_effect=fake_notify),
        ):
            # First run: baseline set now, no alert
            await run_schedule_task(config, EventBus(), manager, task)
            assert not any(c["title"].startswith("Scheduled task stalled") for c in calls)
            # Rewind the recorded baseline so the next run is past the deadman
            state = read_silence_state(config, "newsletter")
            state.first_seen_at -= 7200
            write_silence_state(config, "newsletter", state)
            await run_schedule_task(config, EventBus(), manager, task)

        stalls = [c for c in calls if c["title"] == "Scheduled task stalled: newsletter"]
        assert len(stalls) == 1
        assert "deadman" in stalls[0]["body"]

    @pytest.mark.asyncio
    async def test_error_run_resets_streak_and_alerts_loudly(self, config):
        from decafclaw.conversation_manager import ConversationManager
        from decafclaw.events import EventBus

        manager = ConversationManager(config, EventBus())
        task = _make_task(quiet_streak=2)

        async def failing_run(ctx, user_message, history, **kwargs):
            raise RuntimeError("upstream exploded")

        calls, fake_notify = _recording_notify()
        with (
            patch("decafclaw.agent.run_agent_turn", side_effect=failing_run),
            patch("decafclaw.notifications.notify", side_effect=fake_notify),
        ):
            await run_schedule_task(config, EventBus(), manager, task)

        assert read_silence_state(config, "newsletter").consecutive_quiet == 0
        # The error itself alerts (existing #952 behavior), but not a stall alert
        assert any(c["title"] == "Scheduled task alert: newsletter" for c in calls)
        assert not any(c["title"].startswith("Scheduled task stalled") for c in calls)

    @pytest.mark.asyncio
    async def test_silence_tracking_failure_does_not_break_run(self, config):
        from decafclaw.conversation_manager import ConversationManager
        from decafclaw.events import EventBus

        manager = ConversationManager(config, EventBus())
        task = _make_task(quiet_streak=1)
        calls, fake_notify = _recording_notify()

        with (
            patch("decafclaw.schedule_silence.record_run", side_effect=OSError("disk on fire")),
            patch("decafclaw.agent.run_agent_turn", side_effect=_fake_turn("HEARTBEAT_OK")),
            patch("decafclaw.notifications.notify", side_effect=fake_notify),
        ):
            result = await run_schedule_task(config, EventBus(), manager, task)

        assert result["response"] == "HEARTBEAT_OK"


# -- Health view ------------------------------------------------------------------


class TestHealthScheduleSilence:
    def _seed_stalled_task(self, config):
        ws = config.workspace_path / "schedules"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "newsletter.md").write_text('---\nschedule: "0 9 * * *"\nquiet-streak: 2\ndeadman: "48h"\n---\n\nB.\n')
        record_run(config, "newsletter", ok=True, now=1000.0)
        record_run(config, "newsletter", ok=True, now=2000.0)

    def test_get_schedule_data_reports_silence(self, config):
        from decafclaw.tools.health import get_schedule_data

        self._seed_stalled_task(config)
        data = get_schedule_data(config)
        entry = next(t for t in data["tasks"] if t["name"] == "newsletter")
        assert entry["consecutive_quiet"] == 2
        assert entry["quiet_streak"] == 2
        assert entry["deadman"] == "48h"
        assert entry["stalled"] is True
        assert entry["last_productive_run"] is None
        assert data["stalled"] == 1

    def test_get_schedule_data_healthy_task_not_stalled(self, config):
        from decafclaw.tools.health import get_schedule_data

        ws = config.workspace_path / "schedules"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "ok.md").write_text('---\nschedule: "0 9 * * *"\nquiet-streak: 5\n---\n\nB.\n')
        record_run(config, "ok", ok=True, now=1000.0)
        data = get_schedule_data(config)
        entry = next(t for t in data["tasks"] if t["name"] == "ok")
        assert entry["consecutive_quiet"] == 1
        assert entry["stalled"] is False
        assert data["stalled"] == 0

    def test_schedule_section_marks_stalled(self, config):
        from decafclaw.tools.health import _schedule_section

        self._seed_stalled_task(config)
        lines = _schedule_section(config)
        assert any("Stalled:" in line for line in lines)
        assert any("STALLED" in line for line in lines)
        assert any("quiet streak: 2" in line for line in lines)
