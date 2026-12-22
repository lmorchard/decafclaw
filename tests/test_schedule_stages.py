"""Integer stage grouping for multi-step schedule pipelines (#2169).

Covers the three acceptance criteria:

1. A pipeline is expressed as an ordered list of stages with integer
   ``group`` tags (frontmatter parsing, overlay patching, round-trips).
2. Stages with the same group run concurrently up to the configured
   concurrency limit (pipeline runner semantics).
3. Scavenger-offloaded and local stages compose in one pipeline (runtime
   executor registry routing; an unregistered runtime fails explicitly
   instead of running locally).
"""

import asyncio
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw.events import EventBus
from decafclaw.media import TerminationReason, ToolResult
from decafclaw.schedule_stages import (
    RUNTIME_LOCAL,
    RUNTIME_SCAVENGER,
    StageFailure,
    StageOutcome,
    get_stage_runtime,
    group_stages,
    parse_stages,
    register_stage_runtime,
    reset_stage_runtimes,
    run_stage_pipeline,
    stage_do,
    stage_group,
    stage_runtime,
    stage_with,
)
from decafclaw.schedules import (
    ScheduleTask,
    discover_schedules,
    parse_schedule_file,
    run_schedule_task,
    serialize_to_markdown,
    write_overlay,
)


def _stage(do: str, *, prompt: str = "", with_model: str = "", runtime: str = RUNTIME_LOCAL, group: int = 0) -> dict:
    """A canonical stage dict; ``with_model`` maps to the ``with`` key."""
    return {"do": do, "prompt": prompt, "with": with_model, "runtime": runtime, "group": group}


# -- Frontmatter parsing ---------------------------------------------------------


class TestStagesFrontmatterParsing:
    def test_stages_parse_into_canonical_form(self, tmp_path):
        f = tmp_path / "pipeline.md"
        f.write_text(
            "---\n"
            'schedule: "0 3 * * *"\n'
            "stages:\n"
            "  - do: compile-suite\n"
            "    prompt: Run the heavy test suite.\n"
            "    with: gemini-flash\n"
            "    runtime: scavenger\n"
            "    group: 0\n"
            "  - do: review-diff\n"
            "    group: 1\n"
            "---\n\nPipeline body.\n"
        )
        task = parse_schedule_file(f)
        assert task is not None
        assert len(task.stages) == 2
        first, second = task.stages
        assert first == {
            "do": "compile-suite",
            "prompt": "Run the heavy test suite.",
            "with": "gemini-flash",
            "runtime": "scavenger",
            "group": 0,
        }
        # Defaults fill in: empty prompt/model, local runtime; the
        # declared group survives.
        assert second == {"do": "review-diff", "prompt": "", "with": "", "runtime": "local", "group": 1}
        assert task.unknown_keys == []

    def test_absent_stages_is_empty_list(self, tmp_path):
        f = tmp_path / "plain.md"
        f.write_text('---\nschedule: "0 3 * * *"\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert task.stages == []

    def test_invalid_entries_are_skipped_with_warning(self, tmp_path, caplog):
        f = tmp_path / "bad.md"
        f.write_text(
            "---\n"
            'schedule: "0 3 * * *"\n'
            "stages:\n"
            "  - do: good-one\n"
            "  - prompt: no do key\n"
            "  - do: bad-group\n"
            "    group: not-an-int\n"
            "  - do: bad-runtime\n"
            "    runtime: quantum\n"
            "  - just-a-string\n"
            "---\n\nBody.\n"
        )
        with caplog.at_level(logging.WARNING, logger="decafclaw.schedule_stages"):
            task = parse_schedule_file(f)
        assert task is not None, "invalid stage entries must not reject the file"
        assert [stage_do(s) for s in task.stages] == ["good-one"]
        assert len(caplog.records) == 4

    def test_non_list_stages_warns_and_is_ignored(self, tmp_path, caplog):
        f = tmp_path / "scalar.md"
        f.write_text('---\nschedule: "0 3 * * *"\nstages: compile-everything\n---\n\nBody.\n')
        with caplog.at_level(logging.WARNING, logger="decafclaw.schedule_stages"):
            task = parse_schedule_file(f)
        assert task is not None
        assert task.stages == []
        assert any("stages must be a list" in rec.getMessage() for rec in caplog.records)

    def test_group_string_coerces(self, tmp_path):
        f = tmp_path / "stringy.md"
        f.write_text('---\nschedule: "0 3 * * *"\nstages:\n  - do: s\n    group: "2"\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert stage_group(task.stages[0]) == 2

    def test_model_alias_accepted(self, tmp_path):
        f = tmp_path / "alias.md"
        f.write_text('---\nschedule: "0 3 * * *"\nstages:\n  - do: s\n    model: gemini-flash\n---\n\nBody.\n')
        task = parse_schedule_file(f)
        assert task is not None
        assert stage_with(task.stages[0]) == "gemini-flash"

    def test_stages_round_trip_through_serialize(self, tmp_path):
        task = ScheduleTask(
            name="rt",
            schedule="* * * * *",
            body="Body.",
            source="admin",
            path=Path("/fake"),
            stages=[
                _stage(
                    "compile-suite", prompt="Run tests.", with_model="gemini-flash", runtime=RUNTIME_SCAVENGER, group=1
                )
            ],
        )
        text = serialize_to_markdown(task)
        out = tmp_path / "serialized.md"
        out.write_text(text)
        again = parse_schedule_file(out)
        assert again is not None
        assert again.stages == [
            {
                "do": "compile-suite",
                "prompt": "Run tests.",
                "with": "gemini-flash",
                "runtime": "scavenger",
                "group": 1,
            }
        ]

    def test_serialize_omits_stages_when_empty(self):
        task = ScheduleTask(name="plain", schedule="* * * * *", body="B", source="admin", path=Path("/fake"))
        assert "stages" not in serialize_to_markdown(task)


# -- Overlay patching -------------------------------------------------------------


class TestStagesOverlay:
    def _seed(self, config, frontmatter='schedule: "0 3 * * *"'):
        path = config.workspace_path / "schedules" / "stage-probe.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{frontmatter}\n---\n\nBody.\n")
        return path

    def _task(self, config):
        return {t.name: t for t in discover_schedules(config)}["stage-probe"]

    def test_write_overlay_sets_stages(self, config):
        self._seed(config)
        task = write_overlay(config, "stage-probe", {"stages": [_stage("build", group=0), _stage("review", group=1)]})
        assert [stage_do(s) for s in task.stages] == ["build", "review"]
        content = (config.workspace_path / "schedules" / "stage-probe.md").read_text()
        assert "stages:" in content
        assert "do: build" in content

    def test_write_overlay_empty_list_clears_pipeline(self, config):
        self._seed(config, frontmatter='schedule: "0 3 * * *"\nstages:\n  - do: build\n    group: 0')
        assert self._task(config).stages != []
        task = write_overlay(config, "stage-probe", {"stages": []})
        assert task.stages == []
        assert "stages" not in (config.workspace_path / "schedules" / "stage-probe.md").read_text()

    def test_write_overlay_null_stages_is_no_op(self, config):
        self._seed(config, frontmatter='schedule: "0 3 * * *"\nstages:\n  - do: build\n    group: 0')
        task = write_overlay(config, "stage-probe", {"stages": None})
        assert [stage_do(s) for s in task.stages] == ["build"]

    def test_write_overlay_invalid_entry_rejected(self, config):
        self._seed(config)
        with pytest.raises(ValueError, match=r"stages\[0\]"):
            write_overlay(config, "stage-probe", {"stages": [{"do": "", "group": 0}]})
        # The rejection must not have written anything.
        assert "stages" not in (config.workspace_path / "schedules" / "stage-probe.md").read_text()

    def test_write_overlay_non_list_rejected(self, config):
        self._seed(config)
        with pytest.raises(ValueError, match="stages must be a list"):
            write_overlay(config, "stage-probe", {"stages": "build"})


# -- Grouping ---------------------------------------------------------------------


class TestGroupStages:
    def test_groups_ascending_and_order_preserved_within_group(self):
        stages = [
            _stage("c", group=1),
            _stage("a", group=0),
            _stage("b", group=0),
            _stage("d", group=-1),
        ]
        grouped = group_stages(stages)
        assert [gid for gid, _ in grouped] == [-1, 0, 1]
        assert [stage_do(s) for s in grouped[1][1]] == ["a", "b"]


# -- Pipeline runner ----------------------------------------------------------------


class TestRunStagePipeline:
    async def test_empty_pipeline_is_ok(self):
        result = await run_stage_pipeline([], lambda stage: _never())
        assert result.ok is True
        assert result.outcomes == []

    async def test_groups_run_in_ascending_order(self):
        events: list[str] = []

        async def execute(stage):
            events.append(f"start:{stage_do(stage)}")
            events.append(f"end:{stage_do(stage)}")
            return "done"

        stages = [_stage("second-group", group=1), _stage("first-a", group=0), _stage("first-b", group=0)]
        result = await run_stage_pipeline(stages, execute, concurrency=2)
        assert result.ok is True
        # Every group-0 stage finishes before the group-1 stage starts.
        assert events.index("end:first-a") < events.index("start:second-group")
        assert events.index("end:first-b") < events.index("start:second-group")

    async def test_stages_in_a_group_run_concurrently(self):
        """Two stages of group 0 must overlap: both reach a barrier before
        either may finish. Sequential execution would hang the barrier and
        fail the wait_for — the assertion fails when concurrency is disabled."""
        both_in = asyncio.Event()

        async def execute(stage):
            both_in.set()
            await asyncio.wait_for(both_in.wait(), timeout=5.0)
            return "done"

        stages = [_stage("a", group=0), _stage("b", group=0)]
        result = await asyncio.wait_for(run_stage_pipeline(stages, execute, concurrency=2), timeout=10.0)
        assert result.ok is True
        assert len(result.outcomes) == 2

    async def test_concurrency_cap_is_respected(self):
        in_flight = 0
        max_in_flight = 0
        two_started = asyncio.Event()
        release = asyncio.Event()

        async def execute(stage):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight >= 2:
                two_started.set()
            await release.wait()
            in_flight -= 1
            return "done"

        stages = [_stage(f"s{i}", group=0) for i in range(4)]
        task = asyncio.create_task(run_stage_pipeline(stages, execute, concurrency=2))
        await asyncio.wait_for(two_started.wait(), timeout=5.0)
        # Exactly the cap ran; the remaining two are queued on the semaphore.
        assert max_in_flight == 2
        assert not task.done()
        release.set()
        result = await asyncio.wait_for(task, timeout=5.0)
        assert result.ok is True
        assert len(result.outcomes) == 4
        assert max_in_flight <= 2, "the semaphore cap was exceeded"

    async def test_zero_concurrency_clamps_to_one(self):
        in_flight = 0
        max_in_flight = 0
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def execute(stage):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            first_entered.set()
            await release_first.wait()
            in_flight -= 1
            return "done"

        stages = [_stage("a", group=0), _stage("b", group=0)]
        task = asyncio.create_task(run_stage_pipeline(stages, execute, concurrency=0))
        await asyncio.wait_for(first_entered.wait(), timeout=5.0)
        assert max_in_flight == 1
        assert not task.done(), "the second stage must wait for the first"
        release_first.set()
        result = await asyncio.wait_for(task, timeout=5.0)
        assert result.ok is True

    async def test_unusable_concurrency_falls_back_with_warning(self, caplog):
        async def execute(stage):
            return "done"

        with caplog.at_level(logging.WARNING, logger="decafclaw.schedule_stages"):
            result = await run_stage_pipeline([_stage("a")], execute, concurrency="bogus")
        assert result.ok is True
        assert any("not a usable int" in rec.getMessage() for rec in caplog.records)

    async def test_failure_halts_later_groups_with_context(self):
        ran: list[str] = []

        async def execute(stage):
            ran.append(stage_do(stage))
            if stage_do(stage) == "boom":
                raise StageFailure("compile exploded")
            return "done"

        stages = [
            _stage("ok-one", group=0),
            _stage("boom", group=0),
            _stage("never-runs", group=1),
        ]
        result = await run_stage_pipeline(stages, execute, concurrency=2)
        assert result.ok is False
        assert result.halted_group == 0
        assert result.failure is not None
        assert stage_do(result.failure.stage) == "boom"
        assert "compile exploded" in result.failure.error
        assert "never-runs" not in ran, "a failed group must not advance the pipeline"

    async def test_all_groups_succeed_reports_every_outcome(self):
        async def execute(stage):
            return f"result:{stage_do(stage)}"

        stages = [_stage("a", group=0), _stage("b", group=0), _stage("c", group=1)]
        result = await run_stage_pipeline(stages, execute, concurrency=2)
        assert result.ok is True
        assert result.failure is None
        assert [o.text for o in result.outcomes] == ["result:a", "result:b", "result:c"]

    async def test_executor_exception_type_is_wrapped_as_failure(self):
        async def execute(stage):
            raise RuntimeError("network down")

        result = await run_stage_pipeline([_stage("a")], execute)
        assert result.ok is False
        assert result.failure is not None
        assert "network down" in result.failure.error

    async def test_negative_groups_order_before_zero(self):
        order: list[str] = []

        async def execute(stage):
            order.append(stage_do(stage))
            return "done"

        stages = [_stage("zero", group=0), _stage("negative", group=-1)]
        result = await run_stage_pipeline(stages, execute, concurrency=1)
        assert result.ok is True
        assert order == ["negative", "zero"]


# -- Runtime executor registry ------------------------------------------------------


class TestStageRuntimeRegistry:
    def setup_method(self):
        reset_stage_runtimes()

    def teardown_method(self):
        reset_stage_runtimes()

    async def test_registered_executor_runs_stage(self):
        seen: list[str] = []

        async def scavenger_execute(stage):
            seen.append(stage_do(stage))
            return f"fleet ran {stage_do(stage)}"

        register_stage_runtime(RUNTIME_SCAVENGER, scavenger_execute)
        assert get_stage_runtime(RUNTIME_SCAVENGER) is scavenger_execute
        result = await run_stage_pipeline([_stage("compile", runtime=RUNTIME_SCAVENGER)], scavenger_execute)
        assert result.ok is True
        assert seen == ["compile"]

    def test_unregistered_runtime_has_no_executor(self):
        assert get_stage_runtime(RUNTIME_SCAVENGER) is None

    def test_registration_is_case_insensitive_and_overwrites(self):
        async def one(stage):
            return "one"

        async def two(stage):
            return "two"

        register_stage_runtime("Scavenger", one)
        register_stage_runtime("scavenger", two)
        assert get_stage_runtime(RUNTIME_SCAVENGER) is two


# -- run_schedule_task integration --------------------------------------------------


class TestStagePipelineRunScheduleTask:
    """The scheduled-run path turns each stage into its own turn."""

    async def _run(self, config, task, turn_hook=None):
        from decafclaw.conversation_manager import ConversationManager

        manager = ConversationManager(config, EventBus())
        seen: list[dict] = []

        async def fake_run(ctx, user_message, history, **kwargs):
            entry = {"prompt": user_message, "model": ctx.active_model, "metadata": dict(ctx.turn_metadata)}
            seen.append(entry)
            if turn_hook is not None:
                outcome = turn_hook(entry)
                if outcome is not None:
                    return outcome
            return ToolResult(text="Stage done.")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run), patch("decafclaw.notifications.notify"):
            result = await run_schedule_task(config, EventBus(), manager, task)
        return result, seen

    def _task(self, **overrides) -> ScheduleTask:
        defaults = dict(
            name="staged",
            schedule="* * * * *",
            body="Fallback body.",
            source="admin",
            path=Path("/fake"),
        )
        defaults.update(overrides)
        return ScheduleTask(**defaults)

    async def test_local_stages_each_get_a_turn(self, config):
        task = self._task(
            stages=[
                _stage("build", prompt="Build it.", with_model="gemini-flash", group=0),
                _stage("review", prompt="Review it.", group=1),
            ]
        )
        result, seen = await self._run(config, task)
        assert result["is_ok"] is True
        assert len(seen) == 2
        prompts = [entry["prompt"] for entry in seen]
        assert any("Build it." in p for p in prompts)
        assert any("Review it." in p for p in prompts)
        # The `with:` model applies to its stage turn only.
        models = sorted(entry["model"] for entry in seen)
        assert models == ["", "gemini-flash"]
        # Stage identity rides the turn metadata.
        metas = [entry["metadata"] for entry in seen]
        assert any(m.get("stage_do") == "build" and m.get("stage_group") == 0 for m in metas)
        assert any(m.get("stage_do") == "review" and m.get("stage_group") == 1 for m in metas)
        assert "[stage build] Stage done." in result["response"]

    async def test_turn_failure_halts_pipeline_with_context(self, config):
        def fail_second(entry):
            if entry["metadata"].get("stage_do") == "boom":
                return ToolResult(text="it broke", termination_reason=TerminationReason.ERROR)
            return None

        task = self._task(
            stages=[
                _stage("boom", group=0),
                _stage("after", group=1),
            ]
        )
        result, seen = await self._run(config, task, turn_hook=fail_second)
        assert result["is_ok"] is False
        assert "[error:" in result["response"]
        assert "boom" in result["response"]
        assert "halted" in result["response"]
        assert len(seen) == 1, "the later group must not run after a failure"

    async def test_scavenger_stage_without_executor_fails_explicitly(self, config):
        reset_stage_runtimes()
        task = self._task(stages=[_stage("compile", runtime=RUNTIME_SCAVENGER, group=0)])
        result, seen = await self._run(config, task)
        assert result["is_ok"] is False
        assert "no stage runtime executor registered" in result["response"]
        assert seen == [], "an unregistered runtime must never fall back to local execution"

    async def test_scavenger_stage_uses_registered_executor(self, config):
        reset_stage_runtimes()
        seen_stages: list[str] = []

        async def scavenger_execute(stage):
            seen_stages.append(stage_do(stage))
            return "fleet output"

        register_stage_runtime(RUNTIME_SCAVENGER, scavenger_execute)
        try:
            task = self._task(
                stages=[
                    _stage("compile", runtime=RUNTIME_SCAVENGER, group=0),
                    _stage("review", runtime=RUNTIME_LOCAL, group=1),
                ]
            )
            result, local_seen = await self._run(config, task)
            assert result["is_ok"] is True
            assert seen_stages == ["compile"], "scavenger stages route to the registered executor"
            assert len(local_seen) == 1, "local stages still run as turns"
            assert "[stage compile] fleet output" in result["response"]
            assert "[stage review] Stage done." in result["response"]
        finally:
            reset_stage_runtimes()

    async def test_stage_prompt_falls_back_to_task_body(self, config):
        task = self._task(stages=[_stage("only", prompt="", group=0)])
        result, seen = await self._run(config, task)
        assert result["is_ok"] is True
        assert "Fallback body." in seen[0]["prompt"]


async def _never() -> str:  # pragma: no cover - helper that must never run
    raise AssertionError("executor should not have been called")


# -- Config wiring -------------------------------------------------------------------


class TestStageConcurrencyConfig:
    def test_default_is_two(self):
        from decafclaw.config_types import SchedulesConfig

        assert SchedulesConfig().stage_concurrency == 2

    def test_env_var_resolves(self, monkeypatch):
        from decafclaw.config import load_sub_config
        from decafclaw.config_types import SchedulesConfig

        monkeypatch.setenv("SCHEDULES_STAGE_CONCURRENCY", "5")
        cfg = load_sub_config(SchedulesConfig, {}, "SCHEDULES", env_aliases={"enabled": "SCHEDULES_ENABLED"})
        assert cfg.stage_concurrency == 5
