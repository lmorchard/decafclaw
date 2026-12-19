"""Integer stage grouping for multi-step schedule pipelines (#2169).

A schedule file can declare ``stages:`` — an ordered list of work-order
steps tagged with an integer ``group``:

```yaml
stages:
  - do: compile-suite
    prompt: Run the heavy test suite.
    with: gemini-flash
    runtime: scavenger
    group: 0
  - do: review-diff
    prompt: Review the merged diff.
    runtime: local
    group: 1
```

The pipeline runner (:func:`run_stage_pipeline`) executes the stages of
each group concurrently — up to the configured concurrency limit — and
advances to group N+1 only when every stage of group N succeeded. Any
stage failure halts the pipeline with failure context; later groups never
start. Groups are plain integers, so a pipeline stays a simple ordered
list: no DAG syntax, no dependency names.

Each stage declares where its work runs:

- ``runtime: local`` — the stage runs as a local scheduled turn (the
  agent loop); ``schedules.run_schedule_task`` builds those turns.
- ``runtime: scavenger`` — the stage is dispatched to the LAN scavenger
  fleet by an executor registered with :func:`register_stage_runtime`
  (the scavenger skill owns the fleet mechanics, exactly as it owns the
  ``scavenger`` capacity probe). A stage whose runtime has no registered
  executor fails with an explicit error — it never silently runs locally.

Stages are stored as canonical dicts (``do``, ``prompt``, ``with``,
``runtime``, ``group``) — the same JSON-native shape the frontmatter,
overlay API, and wire all use, like ``trigger``. Every key read goes
through the ``stage_*`` helpers below so the shape is touched in one
place.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Sequence

log = logging.getLogger(__name__)

#: A canonical stage dict. Keys: ``do`` (str, the skill the stage runs),
#: ``prompt`` (str), ``with`` (str, named model config), ``runtime``
#: (str), ``group`` (int). All five keys are always present after
#: coercion; consumers read them through the ``stage_*`` helpers.
Stage = dict[str, Any]

RUNTIME_LOCAL = "local"
RUNTIME_SCAVENGER = "scavenger"
VALID_STAGE_RUNTIMES = (RUNTIME_LOCAL, RUNTIME_SCAVENGER)

#: Fallback concurrency cap when the configured value is not a usable
#: int (mirrors the timer's ``max_concurrent_tasks`` fallback style).
DEFAULT_STAGE_CONCURRENCY = 2


def _coerce_stage_entry(raw: object) -> Stage:
    """Validate one raw stage entry into canonical form.

    Raises ``ValueError`` with a human-readable reason on rejection —
    callers decide whether to warn-and-skip (:func:`coerce_stage`) or
    fail the patch outright (:func:`validate_stages_patch`).
    """
    if not isinstance(raw, dict):
        raise ValueError(f"stage entry must be a mapping, got {type(raw).__name__}")
    do = str(raw.get("do") or "").strip()
    if not do:
        raise ValueError("stage entry has no 'do' skill name")
    group_raw = raw.get("group", 0)
    if isinstance(group_raw, bool):
        raise ValueError(f"stage 'group' must be an integer, got bool {group_raw!r}")
    try:
        group = int(group_raw)
    except (TypeError, ValueError):
        raise ValueError(f"stage 'group' is not an integer: {group_raw!r}") from None
    runtime_raw = raw.get("runtime")
    runtime = str(runtime_raw).strip().lower() if runtime_raw is not None else ""
    runtime = runtime or RUNTIME_LOCAL
    if runtime not in VALID_STAGE_RUNTIMES:
        raise ValueError(
            f"stage {do!r} has unknown runtime {runtime!r} (expected one of {', '.join(VALID_STAGE_RUNTIMES)})"
        )
    prompt_raw = raw.get("prompt")
    model_raw = raw.get("with", raw.get("model", ""))
    return {
        "do": do,
        "prompt": str(prompt_raw) if prompt_raw is not None else "",
        "with": str(model_raw).strip() if model_raw is not None else "",
        "runtime": runtime,
        "group": group,
    }


def coerce_stage(raw: object, *, context: str) -> Stage | None:
    """Coerce one raw stage entry; returns ``None`` (with a warning) when invalid.

    The frontmatter path fails open per entry — a typo'd stage is
    skipped and reported, it never rejects the whole schedule file.
    """
    try:
        return _coerce_stage_entry(raw)
    except ValueError as e:
        log.warning("%s: %s — skipping stage", context, e)
        return None


def parse_stages(raw: object, *, context: str) -> list[Stage]:
    """Parse a ``stages:`` frontmatter value into canonical stage dicts.

    ``None``/absent yields an empty list (single-turn task). A
    non-list declaration warns and yields an empty list. Individual
    invalid entries are skipped with a warning (:func:`coerce_stage`).
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        log.warning("%s: stages must be a list of stage mappings, got %s — ignoring", context, type(raw).__name__)
        return []
    stages: list[Stage] = []
    for i, entry in enumerate(raw):
        stage = coerce_stage(entry, context=f"{context} stage {i}")
        if stage is not None:
            stages.append(stage)
    return stages


def validate_stages_patch(raw: object, *, name: str) -> list[Stage]:
    """Validate a ``write_overlay`` stages patch (#2169).

    Strict, like the other patch validators: a malformed entry raises
    ``ValueError`` (the route turns that into a 400) instead of silently
    dropping the stage. An empty list clears the stage pipeline.
    """
    if not isinstance(raw, list):
        raise ValueError(f"stages must be a list of stage mappings, got {type(raw).__name__}")
    stages: list[Stage] = []
    for i, entry in enumerate(raw):
        try:
            stages.append(_coerce_stage_entry(entry))
        except ValueError as e:
            raise ValueError(f"stages[{i}]: {e}") from None
    return stages


def stages_to_frontmatter(stages: Sequence[Stage]) -> list[dict]:
    """Render stages for YAML frontmatter, omitting default values.

    ``do`` and ``group`` are always written (the grouping key is the
    point of the schema); ``prompt``, ``with``, and a non-default
    ``runtime`` appear only when set, matching the file's
    "only fields with values" convention. Reparsing restores the full
    canonical form.
    """
    out: list[dict] = []
    for stage in stages:
        entry: dict = {"do": stage_do(stage), "prompt": stage_prompt(stage)}
        if stage_with(stage):
            entry["with"] = stage_with(stage)
        if stage_runtime(stage) != RUNTIME_LOCAL:
            entry["runtime"] = stage_runtime(stage)
        entry["group"] = stage_group(stage)
        out.append(entry)
    return out


# -- Field readers ---------------------------------------------------------------


def stage_do(stage: Stage) -> str:
    return str(stage.get("do") or "")


def stage_prompt(stage: Stage) -> str:
    return str(stage.get("prompt") or "")


def stage_with(stage: Stage) -> str:
    """The stage's ``with:`` model name (empty = inherit the task model)."""
    return str(stage.get("with") or "")


def stage_runtime(stage: Stage) -> str:
    return str(stage.get("runtime") or RUNTIME_LOCAL)


def stage_group(stage: Stage) -> int:
    try:
        return int(stage.get("group", 0))
    except (TypeError, ValueError):
        return 0


def group_stages(stages: Sequence[Stage]) -> list[tuple[int, list[Stage]]]:
    """Group stages by integer ``group``, ascending.

    Declaration order is preserved within each group (dict insertion
    order + a stable sort key). Groups are plain integers, so a pipeline
    is an ordered list — stages sharing group N run concurrently and the
    pipeline advances to group N+1 only after all of group N succeeds.
    """
    grouped: dict[int, list[Stage]] = {}
    for stage in stages:
        grouped.setdefault(stage_group(stage), []).append(stage)
    return sorted(grouped.items(), key=lambda item: item[0])


# -- Runtime executor registry ---------------------------------------------------

#: An executor runs one stage and returns its result text. Raising —
#: including :class:`StageFailure` — marks the stage failed and halts
#: the pipeline after its group.
StageExecutor = Callable[[Stage], Awaitable[str]]

_STAGE_RUNTIMES: dict[str, StageExecutor] = {}


class StageFailure(RuntimeError):
    """A stage cannot run or ended abnormally; halts the pipeline."""


def register_stage_runtime(name: str, executor: StageExecutor) -> None:
    """Register the executor that runs stages with ``runtime: name``.

    The scavenger fleet dispatch belongs to the scavenger skill, which
    registers its executor here at load — the same cross-module
    registration pattern as :func:`decafclaw.mise.register_mise_probe`.
    Core never imports a runtime's implementation.
    """
    _STAGE_RUNTIMES[name.strip().lower()] = executor


def get_stage_runtime(name: str) -> StageExecutor | None:
    """The executor registered for ``name``, or ``None``."""
    return _STAGE_RUNTIMES.get(name.strip().lower())


def reset_stage_runtimes() -> None:
    """Clear the registry (tests)."""
    _STAGE_RUNTIMES.clear()


# -- Pipeline runner ---------------------------------------------------------------


@dataclass
class StageOutcome:
    """One stage's result. ``ok`` False carries ``error`` text."""

    stage: Stage
    ok: bool
    text: str = ""
    error: str = ""


@dataclass
class StagePipelineResult:
    """Aggregate of a :func:`run_stage_pipeline` run.

    ``failure`` is the first failed stage (declaration order within its
    group) and ``halted_group`` its group id; both are ``None`` on
    success. ``outcomes`` holds every stage that ran, in completion
    order per group.
    """

    ok: bool
    outcomes: list[StageOutcome] = field(default_factory=list)
    failure: StageOutcome | None = None
    halted_group: int | None = None


async def run_stage_pipeline(
    stages: Sequence[Stage],
    execute: StageExecutor,
    *,
    concurrency: int = DEFAULT_STAGE_CONCURRENCY,
) -> StagePipelineResult:
    """Run a stage pipeline: groups ascending, stages within a group concurrent.

    - All stages of a group launch concurrently, capped at ``concurrency``
      (clamped to >= 1; an unusable configured value falls back to
      :data:`DEFAULT_STAGE_CONCURRENCY` with a warning).
    - The next group starts only after every stage of the current group
      succeeded. Siblings within a failing group are awaited (the group
      is the atomic unit), but no later group starts.
    - Any stage failure halts the pipeline: the result carries the first
      failure as ``failure``/``halted_group`` context.
    """
    if not stages:
        return StagePipelineResult(ok=True)
    try:
        limit = max(1, int(concurrency))
    except (TypeError, ValueError):
        log.warning("stage concurrency %r is not a usable int; using %d", concurrency, DEFAULT_STAGE_CONCURRENCY)
        limit = DEFAULT_STAGE_CONCURRENCY
    outcomes: list[StageOutcome] = []
    for group_id, group in group_stages(stages):
        semaphore = asyncio.Semaphore(limit)

        async def _one(stage: Stage) -> StageOutcome:
            async with semaphore:
                try:
                    text = await execute(stage)
                except Exception as exc:  # noqa: BLE001 — any executor failure halts the pipeline
                    log.warning("Stage %r (group %d) failed: %s", stage_do(stage), group_id, exc)
                    return StageOutcome(stage=stage, ok=False, error=str(exc) or repr(exc))
                return StageOutcome(stage=stage, ok=True, text=text or "")

        results = list(await asyncio.gather(*(_one(s) for s in group)))
        outcomes.extend(results)
        failed = next((r for r in results if not r.ok), None)
        if failed is not None:
            log.warning("Stage pipeline halted at group %d: stage %r failed", group_id, stage_do(failed.stage))
            return StagePipelineResult(ok=False, outcomes=outcomes, failure=failed, halted_group=group_id)
    return StagePipelineResult(ok=True, outcomes=outcomes)
