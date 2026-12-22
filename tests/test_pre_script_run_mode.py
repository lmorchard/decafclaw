"""DECAFCLAW_RUN_MODE emission to pre_script children (#2655).

A schedule's pre_script runs as a child process with an explicit
allowlisted environment. The task's effective run mode — resolved through
the same contract the scheduled turn uses (#2654) — must reach that child
as ``DECAFCLAW_RUN_MODE`` so a pipeline it launches inherits the operator's
trust dial instead of re-deriving (or spoofing) it.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.events import EventBus
from decafclaw.schedules import ScheduleTask, run_schedule_task


class TestPreScriptRunModeEnv:
    @staticmethod
    def _write_script(config, rel: str, source: str):
        path = config.agent_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    async def _capture_prompt(self, config, task):
        """Run the task, returning the prompt the agent actually received."""
        from decafclaw.conversation_manager import ConversationManager

        manager = ConversationManager(config, EventBus())
        seen = {}

        async def fake_run(ctx, user_message, history, **kwargs):
            from decafclaw.media import ToolResult

            seen["prompt"] = user_message
            return ToolResult(text="Done.")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run), patch("decafclaw.notifications.notify"):
            await run_schedule_task(config, EventBus(), manager, task)
        return seen.get("prompt", "")

    @staticmethod
    def _run_mode_script_output(config):
        """A pre_script that reports the run mode its child env carries."""
        return "import os\nprint('RUN_MODE=' + os.environ.get('DECAFCLAW_RUN_MODE', '<unset>'))\n"

    @staticmethod
    def _pre_script_block(prompt):
        return prompt.split("<pre_script_output>")[1].split("</pre_script_output>")[0]

    def _modecheck_task(self, **kwargs):
        return ScheduleTask(
            name="modecheck",
            schedule="* * * * *",
            body="Carry on.",
            source="admin",
            path=Path("/fake"),
            pre_script="scripts/runmode.py",
            **kwargs,
        )

    @pytest.mark.asyncio
    async def test_pre_script_receives_task_run_mode_override(self, config):
        """A schedule's `run-mode:` frontmatter reaches the pre_script child (#2655).

        Assert inside the <pre_script_output> block: the prompt also carries a
        <run_mode> block for the same value, so a bare `in prompt` check would
        pass even when the child never saw the variable.
        """
        self._write_script(config, "scripts/runmode.py", self._run_mode_script_output(config))
        prompt = await self._capture_prompt(config, self._modecheck_task(run_mode="supervised"))
        assert "RUN_MODE=supervised" in self._pre_script_block(prompt)

    @pytest.mark.asyncio
    async def test_pre_script_run_mode_follows_global_when_no_override(self, config):
        """No pipeline or skill override: the child sees config.run_mode (#2655)."""
        self._write_script(config, "scripts/runmode.py", self._run_mode_script_output(config))
        prompt = await self._capture_prompt(config, self._modecheck_task())
        assert "RUN_MODE=auto" in self._pre_script_block(prompt), "default must be auto"
        config.run_mode = "supervised"
        prompt = await self._capture_prompt(config, self._modecheck_task())
        assert "RUN_MODE=supervised" in self._pre_script_block(prompt), "global override must be honored"

    @pytest.mark.asyncio
    async def test_pre_script_run_mode_most_restrictive_skill_wins(self, config):
        """A required skill's stricter override beats the task/global auto (#2655)."""
        from decafclaw.skills import SkillInfo

        config.discovered_skills = [
            SkillInfo(name="strict-skill", description="d", location=Path("/fake"), run_mode="manual")
        ]
        self._write_script(config, "scripts/runmode.py", self._run_mode_script_output(config))
        prompt = await self._capture_prompt(config, self._modecheck_task(required_skills=["strict-skill"]))
        assert "RUN_MODE=manual" in self._pre_script_block(prompt)

    @pytest.mark.asyncio
    async def test_pre_script_run_mode_not_spoofed_by_ambient_env(self, config, monkeypatch):
        """An ambient DECAFCLAW_RUN_MODE must not leak as the child's value (#2655).

        The variable is derived per task, so it is deliberately NOT in
        _PRE_SCRIPT_ENV_PASSTHROUGH: whatever the daemon exported cannot
        override the task-resolved mode the child receives.
        """
        monkeypatch.setenv("DECAFCLAW_RUN_MODE", "manual")
        self._write_script(config, "scripts/runmode.py", self._run_mode_script_output(config))
        prompt = await self._capture_prompt(config, self._modecheck_task())
        assert "RUN_MODE=auto" in self._pre_script_block(prompt)
