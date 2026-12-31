"""Guards on the CI workflow's timeout bounds.

A stuck job in `.github/workflows/ci.yml` holds a required check open for
GitHub's six-hour default. The failure is not a wrong result, it is no
result: `pending` never clears, so `main` cannot merge and no run can start
from it. Observed on 2026-12-25 when `pytest-shard-2` sat at `pending` for
28 minutes on a merge commit whose tree had already passed the same suite in
2m43s (#2824, #2830).

Two independent bounds close that hole:

* a per-job `timeout-minutes`, so a wedged runner is cut off at a length the
  maintainer chose rather than the platform default;
* a per-test `timeout`, so a single hanging test reports its own name instead
  of silently consuming the whole job budget.

These tests pin both, so a workflow edit cannot remove the protection without
a red test. They read the files from disk rather than shelling out to `gh`,
because the point is to catch the edit before it is ever pushed.
"""

import pathlib
import tomllib

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# GitHub's own ceiling for a job. A job with no `timeout-minutes` inherits it,
# which is what makes a hung job hold a required check for six hours.
GITHUB_DEFAULT_MINUTES = 360


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict:
    jobs = _workflow().get("jobs")
    assert isinstance(jobs, dict) and jobs, "ci.yml declares no jobs"
    return jobs


def test_every_job_declares_a_timeout():
    missing = [name for name, job in _jobs().items() if "timeout-minutes" not in job]
    assert not missing, (
        "these jobs have no timeout-minutes and would inherit GitHub's "
        f"{GITHUB_DEFAULT_MINUTES}-minute default: {missing}"
    )


def test_every_job_timeout_is_bounded():
    """A timeout must be a positive integer well below the platform default."""
    offenders = []
    for name, job in _jobs().items():
        value = job.get("timeout-minutes")
        if not isinstance(value, int) or isinstance(value, bool):
            offenders.append((name, value, "not an integer"))
        elif value <= 0:
            offenders.append((name, value, "not positive"))
        elif value >= GITHUB_DEFAULT_MINUTES:
            offenders.append((name, value, f"at or above the {GITHUB_DEFAULT_MINUTES}-minute default"))
    assert not offenders, f"unbounded job timeouts: {offenders}"


def test_pytest_has_a_per_test_timeout():
    """A hanging test must fail by name, not stall the job until its cap."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    timeout = project.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("timeout")
    assert timeout is not None, (
        "pyproject.toml has no [tool.pytest.ini_options] timeout; a hung test "
        "would consume the whole job budget instead of naming itself"
    )
    assert isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0, (
        f"pytest timeout must be a positive integer number of seconds, got {timeout!r}"
    )


def test_pytest_dumps_stacks_before_the_test_timeout():
    """A hang must leave a traceback in the log, not just a timeout.

    pytest-timeout cannot interrupt a wait that ignores task cancellation, so
    the failing test on 2026-12-27 produced no stack at all. faulthandler's
    timer is independent of the test's own execution, so its dump is the only
    artefact that survives a stuck shard.
    """
    ini = tomllib.loads(PYPROJECT.read_text(encoding="utf-8")).get("tool", {}).get("pytest", {}).get("ini_options", {})
    dump = ini.get("faulthandler_timeout")
    assert dump is not None, (
        "pyproject.toml has no faulthandler_timeout; a hang that pytest-timeout "
        "cannot interrupt would leave no traceback in the job log"
    )
    assert isinstance(dump, int) and not isinstance(dump, bool) and dump > 0, (
        f"faulthandler_timeout must be a positive integer of seconds, got {dump!r}"
    )
    assert dump < ini["timeout"], (
        f"faulthandler_timeout ({dump}s) must fire before timeout ({ini['timeout']}s), or the dump never lands"
    )


@pytest.mark.parametrize("job_name", ["pytest-shard-1", "pytest-shard-2", "pytest-shard-3"])
def test_ci_fails_a_shard_when_a_test_hangs(job_name: str):
    """A hung test must fail its shard quickly, not merely be recorded.

    The dump alone leaves the shard waiting for pytest-timeout, which cannot
    interrupt an uninterruptible wait; exit-on-timeout ends the process at
    faulthandler_timeout instead. It is enabled in CI only, because real
    integration runs locally can legitimately outlast the diagnostic bound.
    """
    job = _jobs().get(job_name)
    assert job is not None, f"{job_name} is missing from ci.yml"
    commands = [step.get("run", "") for step in job.get("steps", [])]
    test_steps = [c for c in commands if "pytest" in c]
    assert test_steps, f"{job_name} runs no pytest step"
    assert any("faulthandler_exit_on_timeout=true" in c for c in test_steps), (
        f"{job_name} does not pass faulthandler_exit_on_timeout=true, so a hang "
        "holds the required check until the job timeout instead of exiting at "
        "faulthandler_timeout"
    )


@pytest.mark.parametrize("job_name", ["lint-and-test"])
def test_required_check_job_is_bounded(job_name: str):
    """The aggregator is the required status check; it must not be open-ended."""
    job = _jobs().get(job_name)
    assert job is not None, f"{job_name} is missing from ci.yml"
    assert job.get("timeout-minutes"), f"{job_name} has no positive timeout"


# --- Hang-dump wiring (#2824) ------------------------------------------------
#
# The bounds above stop a hang from holding a check open; they do not explain
# it. A hung job publishes no log while it runs, and a cancelled job's log
# comes back empty, so the only surviving evidence is a file the job uploads
# with `if: always()`. These tests pin that wiring, because losing it silently
# returns us to eight attempts with nothing to read.

SHARDS = ("pytest-shard-1", "pytest-shard-2", "pytest-shard-3")


def test_shards_arm_the_hang_watchdog():
    missing = [name for name in SHARDS if "CI_HANG_DUMP" not in (_jobs()[name].get("env") or {})]
    assert not missing, f"shards with no CI_HANG_DUMP, so no dump is written: {missing}"


def test_job_env_uses_no_runner_context():
    """`runner.*` is unavailable at job-level `env`.

    Using it there does not fail the step, it invalidates the whole workflow
    file: GitHub reports a run with zero jobs and no log, so the first symptom
    is every check silently missing.
    """
    offenders = []
    for name, job in _jobs().items():
        for key, value in (job.get("env") or {}).items():
            if isinstance(value, str) and "runner." in value:
                offenders.append(f"{name}.{key}={value}")
    assert not offenders, f"job-level env referencing runner.*: {offenders}"


def test_shards_upload_the_dump_even_when_cancelled():
    offenders = []
    for name in SHARDS:
        steps = _jobs()[name].get("steps") or []
        uploads = [
            step
            for step in steps
            if "upload-artifact" in str(step.get("uses", "")) and "hang" in str(step.get("with", {}))
        ]
        if not uploads:
            offenders.append(f"{name}: no hang-dump upload step")
            continue
        if uploads[-1].get("if") != "always()":
            offenders.append(f"{name}: upload runs only on success, so a cancelled shard uploads nothing")
    assert not offenders, offenders


def test_shard_upload_names_are_unique():
    """upload-artifact v4 fails the run when two jobs use one artifact name."""
    names = []
    for name in SHARDS:
        for step in _jobs()[name].get("steps") or []:
            if "hang" in str(step.get("with", {})):
                names.append(step["with"].get("name"))
    assert len(names) == len(set(names)), f"duplicate artifact names: {names}"


def test_ci_does_not_arm_pytests_stderr_timer():
    """Only one faulthandler timer can be armed, so CI must pick the file one."""
    for name in SHARDS:
        step = _jobs()[name]["steps"][-2]
        command = str(step.get("run", ""))
        assert "faulthandler_timeout=0" in command, (
            f"{name} would leave pytest's stderr timer armed, which displaces the "
            "file watchdog because faulthandler supports one timer per process"
        )
