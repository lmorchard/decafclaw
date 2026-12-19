"""Per-pipeline and per-skill run-mode overrides (#2654).

Covers the schedule-side surface of the trust dial: ``run-mode`` frontmatter
parsing and round-trip, overlay set/clear through ``write_overlay``, and the
effective mode reaching the scheduled turn's prompt and metadata. The
resolution contract itself lives in ``tests/test_run_mode.py``.
"""

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.events import EventBus
from decafclaw.schedules import (
    ScheduleTask,
    discover_schedules,
    parse_schedule_file,
    run_schedule_task,
    serialize_to_markdown,
    write_overlay,
)
from decafclaw.skills import SkillInfo


class TestRunModeFrontmatter:
    def test_run_mode_parsed(self, tmp_path):
        f = tmp_path / "guarded.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun-mode: manual\n---\nProduce for review.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == "manual"

    def test_underscore_alias_accepted(self, tmp_path):
        f = tmp_path / "alias.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun_mode: supervised\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == "supervised"

    def test_value_normalized(self, tmp_path):
        f = tmp_path / "mixed.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun-mode: '  Supervised '\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == "supervised"

    def test_absent_key_is_empty_inherit(self, tmp_path):
        f = tmp_path / "plain.md"
        f.write_text("---\nschedule: '0 9 * * *'\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert task.run_mode == ""

    def test_invalid_value_warns_but_file_stays_accepted(self, tmp_path, caplog):
        f = tmp_path / "typo.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun-mode: bogus\n---\nBody.\n")
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            task = parse_schedule_file(f)
        assert task is not None, "an invalid run-mode must not reject the file"
        assert task.run_mode == "", "an invalid run-mode inherits instead of blocking the schedule"
        assert any("bogus" in rec.getMessage() for rec in caplog.records)

    def test_run_mode_is_a_known_key(self, tmp_path):
        f = tmp_path / "known.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun-mode: manual\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert "run-mode" not in task.unknown_keys

    def test_round_trips_through_serialize(self, tmp_path):
        f = tmp_path / "rt.md"
        f.write_text("---\nschedule: '0 9 * * *'\nrun-mode: manual\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        # Re-parse the serialized form to prove the wire key survives.
        out = tmp_path / "serialized.md"
        out.write_text(serialize_to_markdown(task))
        assert "run-mode: manual" in out.read_text()
        again = parse_schedule_file(out)
        assert again is not None
        assert again.run_mode == "manual"

    def test_serialize_omits_run_mode_when_inheriting(self, tmp_path):
        f = tmp_path / "inherit.md"
        f.write_text("---\nschedule: '0 9 * * *'\n---\nBody.\n")
        task = parse_schedule_file(f)
        assert task is not None
        assert "run-mode" not in serialize_to_markdown(task)


class TestRunModeOverlay:
    def _seed(self, config, frontmatter="schedule: '0 3 * * *'"):
        path = config.workspace_path / "schedules" / "runmode-probe.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}\n---\n\nBody.\n")
        return path

    def _task(self, config):
        return {t.name: t for t in discover_schedules(config)}["runmode-probe"]

    def test_write_overlay_sets_run_mode(self, config):
        self._seed(config)
        task = write_overlay(config, "runmode-probe", {"run_mode": "manual"})
        assert task.run_mode == "manual"
        content = (config.workspace_path / "schedules" / "runmode-probe.md").read_text()
        assert "run-mode: manual" in content

    def test_write_overlay_empty_string_clears_override(self, config):
        self._seed(config, frontmatter="schedule: '0 3 * * *'\nrun-mode: manual")
        assert self._task(config).run_mode == "manual"
        task = write_overlay(config, "runmode-probe", {"run_mode": ""})
        assert task.run_mode == ""
        content = (config.workspace_path / "schedules" / "runmode-probe.md").read_text()
        assert "run-mode" not in content

    def test_write_overlay_invalid_run_mode_rejected(self, config):
        self._seed(config)
        with pytest.raises(ValueError, match="invalid run_mode"):
            write_overlay(config, "runmode-probe", {"run_mode": "bogus"})
        # The rejection must not have written anything.
        assert "run-mode" not in (config.workspace_path / "schedules" / "runmode-probe.md").read_text()

    def test_write_overlay_null_run_mode_is_no_op(self, config):
        self._seed(config, frontmatter="schedule: '0 3 * * *'\nrun-mode: manual")
        task = write_overlay(config, "runmode-probe", {"run_mode": None})
        assert task.run_mode == "manual"

    def test_write_overlay_normalizes_case(self, config):
        self._seed(config)
        task = write_overlay(config, "runmode-probe", {"run_mode": "  MANUAL "})
        assert task.run_mode == "manual"


class TestRunScheduleTaskMode:
    """The effective mode rides the scheduled turn: prompt block + metadata."""

    async def _capture_turn(self, config, task):
        """Run the task, returning (prompt, turn_metadata) the agent received."""
        from decafclaw.conversation_manager import ConversationManager

        manager = ConversationManager(config, EventBus())
        seen = {}

        async def fake_run(ctx, user_message, history, **kwargs):
            from decafclaw.media import ToolResult

            seen["prompt"] = user_message
            seen["metadata"] = dict(ctx.turn_metadata)
            return ToolResult(text="Done.")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run), patch("decafclaw.notifications.notify"):
            await run_schedule_task(config, EventBus(), manager, task)
        return seen.get("prompt", ""), seen.get("metadata", {})

    @pytest.mark.asyncio
    async def test_pipeline_run_mode_override_reaches_prompt_and_metadata(self, config):
        task = ScheduleTask(
            name="guarded",
            schedule="* * * * *",
            body="Do the thing.",
            source="admin",
            path=Path("/fake"),
            run_mode="manual",
        )
        prompt, metadata = await self._capture_turn(config, task)
        assert "<run_mode>manual</run_mode>" in prompt
        assert metadata.get("run_mode") == "manual"

    @pytest.mark.asyncio
    async def test_skill_run_mode_override_reaches_prompt_and_metadata(self, config):
        config.discovered_skills = [
            SkillInfo(name="strict-skill", description="d", location=Path("/fake"), run_mode="supervised")
        ]
        task = ScheduleTask(
            name="skill-driven",
            schedule="* * * * *",
            body="Do the thing.",
            source="admin",
            path=Path("/fake"),
            required_skills=["strict-skill"],
        )
        prompt, metadata = await self._capture_turn(config, task)
        assert "<run_mode>supervised</run_mode>" in prompt
        assert metadata.get("run_mode") == "supervised"

    @pytest.mark.asyncio
    async def test_pipeline_override_wins_over_skill_override(self, config):
        config.discovered_skills = [
            SkillInfo(name="strict-skill", description="d", location=Path("/fake"), run_mode="manual")
        ]
        task = ScheduleTask(
            name="pipeline-wins",
            schedule="* * * * *",
            body="Do the thing.",
            source="admin",
            path=Path("/fake"),
            required_skills=["strict-skill"],
            run_mode="supervised",
        )
        prompt, metadata = await self._capture_turn(config, task)
        assert "<run_mode>supervised</run_mode>" in prompt
        assert metadata.get("run_mode") == "supervised"

    @pytest.mark.asyncio
    async def test_global_run_mode_reaches_prompt_and_metadata(self, config):
        config.run_mode = "supervised"
        task = ScheduleTask(
            name="global-dial",
            schedule="* * * * *",
            body="Do the thing.",
            source="admin",
            path=Path("/fake"),
        )
        prompt, metadata = await self._capture_turn(config, task)
        assert "<run_mode>supervised</run_mode>" in prompt
        assert metadata.get("run_mode") == "supervised"

    @pytest.mark.asyncio
    async def test_auto_mode_is_silent_in_prompt(self, config):
        task = ScheduleTask(
            name="silent",
            schedule="* * * * *",
            body="Do the thing.",
            source="admin",
            path=Path("/fake"),
        )
        prompt, metadata = await self._capture_turn(config, task)
        assert "<run_mode>" not in prompt
        assert metadata.get("run_mode") == "auto"
