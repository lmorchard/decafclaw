"""Capacity-aware schedule dispatch tests (#2164).

Covers the three dispatch rules of the schedule timer: the global
concurrency cap, heavy-task serialization, and ``requires-capacity``
gates evaluated against the Mise en Place board — plus the frontmatter
parsing, serialization, and overlay plumbing those rules depend on.
"""

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.mise import (
    MiseSection,
    MiseSnapshot,
    register_mise_probe,
    reset_default_registry,
)
from decafclaw.schedules import (
    ScheduleTask,
    _capacity_deferral,
    discover_schedules,
    parse_schedule_file,
    run_schedule_timer,
    serialize_to_markdown,
    write_overlay,
)

#: Bundled skills ship SCHEDULE.md sidecars that a fresh test config
#: discovers as "never run → due". They would consume concurrency-cap
#: slots and pollute exact launch assertions, so timer tests disable
#: them through admin overlays.
_BUNDLED_SCHEDULE_NAMES = ("dream", "garden", "newsletter")


def _make_task(**overrides) -> ScheduleTask:
    defaults = dict(
        name="t",
        schedule="* * * * *",
        body="do the thing",
        source="admin",
        path=Path("/fake/SCHEDULE.md"),
    )
    defaults.update(overrides)
    return ScheduleTask(**defaults)


def _snapshot_with(section: MiseSection | None) -> MiseSnapshot:
    return MiseSnapshot(sections=[section] if section is not None else [])


def _write_schedule(config, name, frontmatter_lines):
    admin = config.agent_path / "schedules"
    admin.mkdir(parents=True, exist_ok=True)
    body = "\n".join(frontmatter_lines)
    (admin / f"{name}.md").write_text(f"---\n{body}\n---\n\nDo the thing.\n")


def _disable_bundled_schedules(config):
    for name in _BUNDLED_SCHEDULE_NAMES:
        _write_schedule(config, name, ['schedule: "0 3 * * *"', "enabled: false"])


# -- Parsing -------------------------------------------------------------------


class TestCapacityFrontmatterParsing:
    def test_heavy_and_requires_capacity_parse(self, tmp_path):
        f = tmp_path / "gated.md"
        f.write_text('---\nschedule: "0 3 * * *"\nheavy: true\nrequires-capacity: scavenger\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.heavy is True
        assert task.requires_capacity == "scavenger"
        # Both keys are recognized, not diagnostic noise.
        assert task.unknown_keys == []

    def test_defaults_are_off(self, tmp_path):
        f = tmp_path / "plain.md"
        f.write_text('---\nschedule: "0 3 * * *"\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.heavy is False
        assert task.requires_capacity == ""

    def test_heavy_string_coercion(self, tmp_path):
        f = tmp_path / "stringy.md"
        f.write_text('---\nschedule: "0 3 * * *"\nheavy: "false"\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.heavy is False

    def test_requires_capacity_underscore_alias(self, tmp_path):
        f = tmp_path / "alias.md"
        f.write_text('---\nschedule: "0 3 * * *"\nrequires_capacity: scavenger\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.requires_capacity == "scavenger"


# -- Serialization and overlay -------------------------------------------------


class TestCapacitySerialization:
    def test_round_trip_preserves_capacity_fields(self, tmp_path):
        task = _make_task(heavy=True, requires_capacity="scavenger")
        text = serialize_to_markdown(task)
        assert "heavy: true" in text
        assert "requires-capacity: scavenger" in text

        path = tmp_path / "round-trip.md"
        path.write_text(text)
        reparsed = parse_schedule_file(path)
        assert reparsed is not None
        assert reparsed.heavy is True
        assert reparsed.requires_capacity == "scavenger"

    def test_serialize_omits_default_capacity_fields(self):
        task = _make_task()
        text = serialize_to_markdown(task)
        assert "heavy" not in text
        assert "requires-capacity" not in text

    def test_write_overlay_accepts_capacity_patch_keys(self, config):
        admin = config.agent_path / "schedules"
        admin.mkdir(parents=True)
        (admin / "gated.md").write_text('---\nschedule: "0 3 * * *"\n---\n\nBody.\n')

        updated = write_overlay(config, "gated", {"heavy": True, "requires_capacity": "scavenger"})
        assert updated.heavy is True
        assert updated.requires_capacity == "scavenger"

        tasks = {t.name: t for t in discover_schedules(config)}
        assert tasks["gated"].heavy is True
        assert tasks["gated"].requires_capacity == "scavenger"

    def test_overlay_round_trip_via_file(self, config):
        admin = config.agent_path / "schedules"
        admin.mkdir(parents=True)
        (admin / "gated.md").write_text('---\nschedule: "0 3 * * *"\n---\n\nBody.\n')
        write_overlay(config, "gated", {"heavy": True, "requires_capacity": "demo"})
        on_disk = (admin / "gated.md").read_text()
        assert "heavy: true" in on_disk
        assert "requires-capacity: demo" in on_disk


# -- Decision function ---------------------------------------------------------


class TestCapacityDeferral:
    def test_concurrency_cap_defers(self):
        reason = _capacity_deferral(_make_task(), active_count=2, max_concurrent=2, heavy_locked=False, snapshot=None)
        assert reason is not None
        assert "concurrency cap" in reason

    def test_under_cap_allows(self):
        reason = _capacity_deferral(_make_task(), active_count=1, max_concurrent=2, heavy_locked=False, snapshot=None)
        assert reason is None

    def test_heavy_defers_while_lock_held(self):
        reason = _capacity_deferral(
            _make_task(heavy=True), active_count=0, max_concurrent=2, heavy_locked=True, snapshot=None
        )
        assert reason is not None
        assert "heavy" in reason

    def test_heavy_runs_when_lock_free(self):
        reason = _capacity_deferral(
            _make_task(heavy=True), active_count=0, max_concurrent=2, heavy_locked=False, snapshot=None
        )
        assert reason is None

    def test_light_task_unaffected_by_heavy_lock(self):
        reason = _capacity_deferral(_make_task(), active_count=0, max_concurrent=2, heavy_locked=True, snapshot=None)
        assert reason is None

    def test_requires_capacity_defers_without_snapshot(self):
        reason = _capacity_deferral(
            _make_task(requires_capacity="scavenger"),
            active_count=0,
            max_concurrent=2,
            heavy_locked=False,
            snapshot=None,
        )
        assert reason is not None
        assert "unavailable" in reason

    def test_requires_capacity_defers_on_missing_section(self):
        snapshot = _snapshot_with(MiseSection(name="other", status="ok"))
        reason = _capacity_deferral(
            _make_task(requires_capacity="scavenger"),
            active_count=0,
            max_concurrent=2,
            heavy_locked=False,
            snapshot=snapshot,
        )
        assert reason is not None
        assert "unavailable" in reason

    @pytest.mark.parametrize("status", ["waiting", "idle", "fault"])
    def test_requires_capacity_defers_on_unready_status(self, status):
        snapshot = _snapshot_with(MiseSection(name="scavenger", status=status, summary="no capacity"))
        reason = _capacity_deferral(
            _make_task(requires_capacity="scavenger"),
            active_count=0,
            max_concurrent=2,
            heavy_locked=False,
            snapshot=snapshot,
        )
        assert reason is not None
        assert status in reason

    @pytest.mark.parametrize("status", ["ok", "ripe"])
    def test_requires_capacity_allows_on_ready_status(self, status):
        snapshot = _snapshot_with(MiseSection(name="scavenger", status=status, summary="capacity"))
        reason = _capacity_deferral(
            _make_task(requires_capacity="scavenger"),
            active_count=0,
            max_concurrent=2,
            heavy_locked=False,
            snapshot=snapshot,
        )
        assert reason is None

    def test_task_without_capacity_requirement_needs_no_snapshot(self):
        reason = _capacity_deferral(_make_task(), active_count=0, max_concurrent=2, heavy_locked=False, snapshot=None)
        assert reason is None


# -- Timer integration ---------------------------------------------------------


class TestTimerConcurrencyCap:
    @pytest.mark.asyncio
    async def test_overflow_defers_until_a_slot_frees(self, config):
        _disable_bundled_schedules(config)
        config.schedules.max_concurrent_tasks = 1
        for name in ("alpha", "beta", "gamma"):
            _write_schedule(config, name, ['schedule: "* * * * *"'])

        executed: list[str] = []
        first_started = asyncio.Event()
        release = asyncio.Event()
        all_done = asyncio.Event()

        async def gated_run(cfg, bus, mgr, task):
            executed.append(task.name)
            if task.name == "alpha":
                first_started.set()
            await release.wait()
            if len(executed) >= 3:
                all_done.set()
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with patch("decafclaw.schedules.run_schedule_task", side_effect=gated_run):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            await asyncio.wait_for(first_started.wait(), timeout=5)
            # alpha holds the only slot; beta/gamma must still be deferred.
            assert executed == ["alpha"]
            release.set()
            await asyncio.wait_for(all_done.wait(), timeout=5)
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        assert sorted(executed) == ["alpha", "beta", "gamma"]

    @pytest.mark.asyncio
    async def test_cap_of_two_lets_two_run_at_once(self, config):
        _disable_bundled_schedules(config)
        config.schedules.max_concurrent_tasks = 2
        for name in ("one", "two", "three"):
            _write_schedule(config, name, ['schedule: "* * * * *"'])

        executed: list[str] = []
        two_started = asyncio.Event()
        release = asyncio.Event()
        all_done = asyncio.Event()

        async def gated_run(cfg, bus, mgr, task):
            executed.append(task.name)
            if len(executed) >= 2:
                two_started.set()
            await release.wait()
            if len(executed) >= 3:
                all_done.set()
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with patch("decafclaw.schedules.run_schedule_task", side_effect=gated_run):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            # With two slots free, two of the three due tasks launch on the
            # first tick; the third stays deferred while both hold slots.
            await asyncio.wait_for(two_started.wait(), timeout=5)
            assert len(executed) == 2
            release.set()
            await asyncio.wait_for(all_done.wait(), timeout=5)
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        assert sorted(executed) == ["one", "three", "two"]


class TestTimerHeavySerialization:
    @pytest.mark.asyncio
    async def test_heavy_tasks_never_overlap(self, config):
        _disable_bundled_schedules(config)
        _write_schedule(config, "a-heavy", ['schedule: "* * * * *"', "heavy: true"])
        _write_schedule(config, "b-heavy", ['schedule: "* * * * *"', "heavy: true"])

        executed: list[str] = []
        completed: list[str] = []
        running = 0
        peak = 0
        first_started = asyncio.Event()
        both_done = asyncio.Event()
        release = asyncio.Event()

        async def gated_run(cfg, bus, mgr, task):
            nonlocal running, peak
            executed.append(task.name)
            running += 1
            peak = max(peak, running)
            if len(executed) == 1:
                first_started.set()
            try:
                await release.wait()
            finally:
                running -= 1
                completed.append(task.name)
            if len(completed) >= 2:
                both_done.set()
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with patch("decafclaw.schedules.run_schedule_task", side_effect=gated_run):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            await asyncio.wait_for(first_started.wait(), timeout=5)
            # The first heavy task holds the serialization lock for its whole
            # run; releasing it lets the second start only after the first
            # finished.
            release.set()
            await asyncio.wait_for(both_done.wait(), timeout=5)
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        assert sorted(executed) == ["a-heavy", "b-heavy"]
        assert peak == 1, f"heavy tasks overlapped: peak concurrency was {peak}"


class TestTimerCapacityGates:
    @pytest.fixture(autouse=True)
    def _fresh_registry(self):
        reset_default_registry()
        yield
        reset_default_registry()

    @pytest.mark.asyncio
    async def test_defers_until_section_reports_capacity(self, config):
        _disable_bundled_schedules(config)
        state = {"status": "waiting"}
        calls = 0
        enough_calls = asyncio.Event()
        gated_ran = asyncio.Event()

        def probe():
            nonlocal calls
            calls += 1
            if calls >= 3:
                enough_calls.set()
            return MiseSection(name="demo-cap", status=state["status"], summary=state["status"])

        register_mise_probe("demo-cap", probe)
        _write_schedule(config, "gated", ['schedule: "* * * * *"', "requires-capacity: demo-cap"])

        executed: list[str] = []

        async def gated_run(cfg, bus, mgr, task):
            executed.append(task.name)
            gated_ran.set()
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with patch("decafclaw.schedules.run_schedule_task", side_effect=gated_run):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            # The gate is consulted on every tick while the section says
            # waiting — and the task never launches.
            await asyncio.wait_for(enough_calls.wait(), timeout=5)
            assert executed == []
            state["status"] = "ok"
            await asyncio.wait_for(gated_ran.wait(), timeout=5)
            assert executed == ["gated"]
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

    @pytest.mark.asyncio
    async def test_missing_section_defers(self, config):
        _disable_bundled_schedules(config)
        # No probe registered for demo-cap: the section can never appear,
        # so the task must stay deferred instead of launching blind.
        _write_schedule(config, "gated", ['schedule: "* * * * *"', "requires-capacity: demo-cap"])

        executed: list[str] = []
        ticks = 0
        enough_ticks = asyncio.Event()
        original_discover = discover_schedules

        def counting_discover(cfg):
            nonlocal ticks
            tasks = original_discover(cfg)
            ticks += 1
            if ticks >= 3:
                enough_ticks.set()
            return tasks

        async def gated_run(cfg, bus, mgr, task):
            executed.append(task.name)
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with (
            patch("decafclaw.schedules.run_schedule_task", side_effect=gated_run),
            patch("decafclaw.schedules.discover_schedules", side_effect=counting_discover),
        ):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            # Several ticks passed with the task due; if the gate failed
            # open it would have launched on the first one.
            await asyncio.wait_for(enough_ticks.wait(), timeout=5)
            assert executed == []
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)
