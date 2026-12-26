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


@pytest.mark.parametrize("job_name", ["lint-and-test"])
def test_required_check_job_is_bounded(job_name: str):
    """The aggregator is the required status check; it must not be open-ended."""
    job = _jobs().get(job_name)
    assert job is not None, f"{job_name} is missing from ci.yml"
    assert job.get("timeout-minutes"), f"{job_name} has no positive timeout"
