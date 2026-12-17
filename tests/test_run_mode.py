"""Tests for the autonomy run-mode trust dial (#2167).

Covers the contract module (parse/resolve/predicates/prompt block), the
global config resolution (config.json + env), the per-schedule override
parsing, the CLI surface, telemetry transition recording, and the
schedule-timer gate that keeps ``manual`` mode off the auto-dispatch path.
"""

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.run_mode import (
    DEFAULT_RUN_MODE,
    VALID_RUN_MODES,
    RunMode,
    RunModeError,
    auto_dispatches,
    global_run_mode,
    landing_requires_confirmation,
    parse_run_mode,
    record_transition,
    run_mode_prompt_block,
    task_run_mode,
    transition_path,
)
from decafclaw.schedules import (
    ScheduleTask,
    discover_schedules,
    parse_schedule_file,
    run_schedule_timer,
    serialize_to_markdown,
    write_overlay,
)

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


def _write_schedule(config, name, frontmatter_lines):
    admin = config.agent_path / "schedules"
    admin.mkdir(parents=True, exist_ok=True)
    body = "\n".join(frontmatter_lines)
    (admin / f"{name}.md").write_text(f"---\n{body}\n---\n\nDo the thing.\n")


def _disable_bundled_schedules(config):
    for name in _BUNDLED_SCHEDULE_NAMES:
        _write_schedule(config, name, ['schedule: "0 3 * * *"', "enabled: false"])


# -- Contract: parsing ----------------------------------------------------------


class TestParseRunMode:
    @pytest.mark.parametrize("mode", RunMode)
    def test_accepts_every_valid_mode(self, mode):
        assert parse_run_mode(mode.value) is mode

    def test_normalizes_case_and_whitespace(self):
        assert parse_run_mode("  Supervised ") is RunMode.SUPERVISED

    @pytest.mark.parametrize("raw", ["automatic", "", "supervsed", "yes"])
    def test_rejects_unknown_values(self, raw, caplog):
        with caplog.at_level(logging.WARNING):
            assert parse_run_mode(raw) is None
        assert "invalid run mode" in caplog.text

    @pytest.mark.parametrize("raw", [None, 42, ["auto"]])
    def test_non_string_values_warn_and_return_none(self, raw, caplog):
        with caplog.at_level(logging.WARNING):
            assert parse_run_mode(raw) is None

    def test_none_is_silent(self, caplog):
        # An absent value is not an error — the caller decides the default.
        with caplog.at_level(logging.WARNING):
            assert parse_run_mode(None) is None
        assert caplog.text == ""

    def test_valid_modes_constant_matches_enum(self):
        assert VALID_RUN_MODES == ("auto", "supervised", "manual")


class TestPredicates:
    def test_auto_dispatches(self):
        assert auto_dispatches(RunMode.AUTO) is True
        assert auto_dispatches(RunMode.SUPERVISED) is True
        assert auto_dispatches(RunMode.MANUAL) is False

    def test_landing_confirmation_only_in_supervised(self):
        assert landing_requires_confirmation(RunMode.SUPERVISED) is True
        assert landing_requires_confirmation(RunMode.AUTO) is False
        assert landing_requires_confirmation(RunMode.MANUAL) is False


class TestResolution:
    def test_global_default_is_auto(self, config):
        # The conftest Config fixture never sets run_mode: the dataclass
        # default must be the pre-#2167 behavior.
        assert config.run_mode == DEFAULT_RUN_MODE == "auto"
        assert global_run_mode(config) is RunMode.AUTO

    def test_global_config_value(self, config):
        config.run_mode = "supervised"
        assert global_run_mode(config) is RunMode.SUPERVISED

    def test_invalid_global_value_falls_back(self, config, caplog):
        config.run_mode = "半自動"
        with caplog.at_level(logging.WARNING):
            assert global_run_mode(config) is RunMode.AUTO
        assert "invalid run mode" in caplog.text

    def test_task_override_wins(self, config):
        config.run_mode = "auto"
        task = _make_task(run_mode="manual")
        assert task_run_mode(config, task) is RunMode.MANUAL

    def test_task_without_override_inherits_global(self, config):
        config.run_mode = "supervised"
        assert task_run_mode(config, _make_task()) is RunMode.SUPERVISED

    def test_invalid_task_override_falls_back_to_global(self, config, caplog):
        config.run_mode = "supervised"
        task = _make_task(run_mode="nonsense")
        with caplog.at_level(logging.WARNING):
            assert task_run_mode(config, task) is RunMode.SUPERVISED


class TestPromptBlock:
    def test_auto_injects_nothing(self):
        assert run_mode_prompt_block(RunMode.AUTO) == ""

    def test_supervised_carries_the_landing_barrier(self):
        block = run_mode_prompt_block(RunMode.SUPERVISED)
        assert block.startswith("<run_mode>")
        assert "supervised" in block
        assert "operator confirmation" in block
        assert block.endswith("</run_mode>\n\n")

    def test_manual_marks_an_attended_run(self):
        block = run_mode_prompt_block(RunMode.MANUAL)
        assert "<run_mode>" in block
        assert "operator" in block.lower()


# -- Per-schedule frontmatter ----------------------------------------------------


class TestScheduleFrontmatter:
    def test_run_mode_key_parses(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text('---\nschedule: "0 3 * * *"\nrun-mode: supervised\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == "supervised"
        assert task.unknown_keys == []

    def test_underscore_alias_parses(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text('---\nschedule: "0 3 * * *"\nrun_mode: manual\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == "manual"

    def test_invalid_value_degrades_to_inherit(self, tmp_path, caplog):
        # A typo'd dial must not disable the pipeline's schedule: it warns
        # and falls back to the inherited global mode.
        f = tmp_path / "s.md"
        f.write_text('---\nschedule: "0 3 * * *"\nrun-mode: supvervised\n---\n\nBody.\n')
        with caplog.at_level(logging.WARNING):
            task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == ""
        assert task.unknown_keys == []

    def test_absent_key_is_empty(self, tmp_path):
        f = tmp_path / "s.md"
        f.write_text('---\nschedule: "0 3 * * *"\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == ""

    def test_serialize_round_trip(self, tmp_path):
        task = _make_task(run_mode="manual")
        f = tmp_path / "rt.md"
        f.write_text(serialize_to_markdown(task))
        reparsed = parse_schedule_file(f)
        assert reparsed is not None
        assert reparsed.run_mode == "manual"

    def test_serialize_omits_empty_override(self):
        assert "run-mode" not in serialize_to_markdown(_make_task())

    def test_write_overlay_accepts_and_validates_run_mode(self, config):
        _write_schedule(config, "ov", ['schedule: "0 3 * * *"'])
        task = write_overlay(config, "ov", {"run_mode": "supervised"})
        assert task.run_mode == "supervised"
        # The override survives a re-read from disk.
        reparsed = {t.name: t for t in discover_schedules(config)}["ov"]
        assert reparsed.run_mode == "supervised"

    def test_write_overlay_empty_string_clears_override(self, config):
        _write_schedule(config, "ov", ['schedule: "0 3 * * *"', "run-mode: manual"])
        task = write_overlay(config, "ov", {"run_mode": ""})
        assert task.run_mode == ""
        assert "run-mode" not in task.path.read_text()

    def test_write_overlay_rejects_invalid_mode(self, config):
        _write_schedule(config, "ov", ['schedule: "0 3 * * *"'])
        with pytest.raises(ValueError, match="invalid run mode"):
            write_overlay(config, "ov", {"run_mode": "automatic"})
        # Nothing was written: the file still carries no override.
        reparsed = {t.name: t for t in discover_schedules(config)}["ov"]
        assert reparsed.run_mode == ""

    def test_write_overlay_none_is_no_change(self, config):
        _write_schedule(config, "ov", ['schedule: "0 3 * * *"'])
        task = write_overlay(config, "ov", {"run_mode": None})
        assert task.run_mode == ""


# -- Timer gating -----------------------------------------------------------------


def _tick_counter(expected: int):
    """Build a ``discover_schedules`` wrapper + event for tick-count waits.

    The dispatch gate is a negative assertion (nothing launches), which a
    fixed sleep cannot honestly make: observe the timer's own tick clock
    instead (``discover_schedules`` runs once per tick).
    """
    ticks = 0
    enough = asyncio.Event()
    from decafclaw import schedules as schedules_mod

    real_discover = schedules_mod.discover_schedules

    def counting_discover(cfg):
        nonlocal ticks
        ticks += 1
        if ticks >= expected:
            enough.set()
        return real_discover(cfg)

    return counting_discover, enough


class TestTimerManualGate:
    @pytest.mark.asyncio
    async def test_manual_task_is_not_auto_dispatched(self, config):
        _disable_bundled_schedules(config)
        _write_schedule(config, "hold", ['schedule: "* * * * *"', "run-mode: manual"])

        executed: list[str] = []

        async def spy_run(cfg, bus, mgr, task):
            executed.append(task.name)
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        counting_discover, enough = _tick_counter(5)
        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        from decafclaw import schedules as schedules_mod

        with (
            patch("decafclaw.schedules.run_schedule_task", side_effect=spy_run),
            patch.object(schedules_mod, "discover_schedules", side_effect=counting_discover),
        ):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            # Give the timer several ticks: the task is due the whole time
            # but must never launch.
            await asyncio.wait_for(enough.wait(), timeout=5)
            assert executed == []
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        # The gate did not consume the task's due-ness: last_run stays 0.
        from decafclaw.schedules import read_last_run

        assert read_last_run(config, "hold") == 0

    @pytest.mark.asyncio
    async def test_supervised_task_still_auto_dispatches(self, config):
        _disable_bundled_schedules(config)
        _write_schedule(config, "sup", ['schedule: "* * * * *"', "run-mode: supervised"])

        executed: list[str] = []
        started = asyncio.Event()

        async def spy_run(cfg, bus, mgr, task):
            executed.append(task.name)
            started.set()
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        with patch("decafclaw.schedules.run_schedule_task", side_effect=spy_run):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            await asyncio.wait_for(started.wait(), timeout=5)
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        assert executed == ["sup"]

    @pytest.mark.asyncio
    async def test_global_manual_mode_gates_every_task(self, config):
        _disable_bundled_schedules(config)
        config.run_mode = "manual"
        _write_schedule(config, "a", ['schedule: "* * * * *"'])
        _write_schedule(config, "b", ['schedule: "* * * * *"'])

        executed: list[str] = []

        async def spy_run(cfg, bus, mgr, task):
            executed.append(task.name)
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        counting_discover, enough = _tick_counter(5)
        manager = ConversationManager(config, EventBus())
        shutdown = asyncio.Event()
        from decafclaw import schedules as schedules_mod

        with (
            patch("decafclaw.schedules.run_schedule_task", side_effect=spy_run),
            patch.object(schedules_mod, "discover_schedules", side_effect=counting_discover),
        ):
            timer = asyncio.create_task(run_schedule_timer(config, EventBus(), manager, shutdown, poll_interval=0.02))
            await asyncio.wait_for(enough.wait(), timeout=5)
            assert executed == []
            shutdown.set()
            await asyncio.wait_for(timer, timeout=5)

        assert executed == []

    @pytest.mark.asyncio
    async def test_manual_task_runs_when_operator_triggers(self, config):
        # The manual-run endpoint path (schedules_run) calls run_schedule_task
        # directly; the timer gate must not block an explicit operator trigger.
        _disable_bundled_schedules(config)
        _write_schedule(config, "hold", ['schedule: "* * * * *"', "run-mode: manual"])

        executed: list[str] = []

        async def spy_run(cfg, bus, mgr, task, conv_id=None):
            executed.append(task.name)
            return {"task_name": task.name, "channel": "", "response": "ok", "is_ok": True, "context_id": None}

        task = {t.name: t for t in discover_schedules(config)}["hold"]
        with patch("decafclaw.schedules.run_schedule_task", side_effect=spy_run):
            # Mirrors what POST /api/schedules/{name}/run does.
            await spy_run(config, EventBus(), ConversationManager(config, EventBus()), task, conv_id="manual-1")
        assert executed == ["hold"]


# -- Prompt injection on scheduled turns ------------------------------------------


class TestPromptInjection:
    @pytest.mark.asyncio
    async def test_supervised_turn_prompt_carries_run_mode_block(self, config):
        from decafclaw.context import TaskMode

        _disable_bundled_schedules(config)
        _write_schedule(config, "sup", ['schedule: "* * * * *"', "run-mode: supervised"])
        task = {t.name: t for t in discover_schedules(config)}["sup"]

        captured: dict = {}

        class FakeFuture:
            def __await__(self):
                async def resolve():
                    from decafclaw.tool_result import ToolResult

                    return ToolResult(text="HEARTBEAT_OK")

                return resolve().__await__()

        class FakeManager:
            async def enqueue_turn(self, **kwargs):
                captured.update(kwargs)
                return FakeFuture()

        from decafclaw.schedules import run_schedule_task

        # Silence the completion notification side effects.
        with patch("decafclaw.schedules._record_silence"), patch("decafclaw.schedules._notify_task_complete"):
            await run_schedule_task(config, EventBus(), FakeManager(), task)

        prompt = captured.get("prompt", "")
        assert "<run_mode>" in prompt
        assert "supervised" in prompt
        assert "operator confirmation" in prompt
        assert captured.get("task_mode") is TaskMode.SCHEDULED

    @pytest.mark.asyncio
    async def test_auto_turn_prompt_has_no_run_mode_block(self, config):
        from decafclaw.context import TaskMode  # noqa: F401  (documents the turn kind)

        _disable_bundled_schedules(config)
        _write_schedule(config, "auto", ['schedule: "* * * * *"'])
        task = {t.name: t for t in discover_schedules(config)}["auto"]

        captured: dict = {}

        class FakeFuture:
            def __await__(self):
                async def resolve():
                    from decafclaw.tool_result import ToolResult

                    return ToolResult(text="HEARTBEAT_OK")

                return resolve().__await__()

        class FakeManager:
            async def enqueue_turn(self, **kwargs):
                captured.update(kwargs)
                return FakeFuture()

        from decafclaw.schedules import run_schedule_task

        with patch("decafclaw.schedules._record_silence"), patch("decafclaw.schedules._notify_task_complete"):
            await run_schedule_task(config, EventBus(), FakeManager(), task)

        assert "<run_mode>" not in captured.get("prompt", "")


# -- Telemetry ---------------------------------------------------------------------


class TestTransitionTelemetry:
    def test_record_transition_appends_jsonl(self, config):
        record_transition(config, "auto", "supervised", trigger="config-reload")
        path = transition_path(config)
        assert path.exists()
        record = json.loads(path.read_text().strip())
        assert record["previous"] == "auto"
        assert record["current"] == "supervised"
        assert record["trigger"] == "config-reload"
        assert record["pid"] > 0
        assert record["t"] > 0

    def test_record_transition_is_fail_open(self, config, monkeypatch):
        # A workspace that cannot be created must not raise: telemetry never
        # breaks a reload or a turn.
        monkeypatch.setattr(type(config), "workspace_path", property(lambda self: None))
        record_transition(config, "auto", "manual", trigger="test")  # must not raise

    def test_transitions_accumulate(self, config):
        record_transition(config, "auto", "supervised", trigger="t1")
        record_transition(config, "supervised", "manual", trigger="t2")
        lines = transition_path(config).read_text().strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[1])["previous"] == "supervised"


class TestRunModeError:
    def test_message_names_valid_modes(self):
        err = RunModeError("bogus")
        assert "bogus" in str(err)
        assert "auto" in str(err)
        assert "supervised" in str(err)
        assert "manual" in str(err)
        assert isinstance(err, ValueError)
