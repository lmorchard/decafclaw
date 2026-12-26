"""Guards on .github/workflows/ci.yml and the pytest defaults it relies on.

Both CI hang defences are declarative, so nothing fails when one is dropped:
a new job without `timeout-minutes` inherits GitHub's 6-hour default, and
removing `--timeout` from pytest's `addopts` puts every test back on that
same limit. Either regression is invisible until a hang holds a required
check for hours (#2824: `pytest-shard-2` sat 28 minutes on 2026-12-25 while
its siblings finished in ~2).

These pin the invariants, not the values: a job's limit may move as the suite
grows, but it must exist and stay well under the platform default.
"""

import pathlib
import tomllib

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# GitHub's default job limit, in minutes. A job that does not set its own
# `timeout-minutes` gets this, which is the failure #2824 describes.
GITHUB_DEFAULT_JOB_MINUTES = 360


def _jobs() -> dict[str, object]:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, f"{WORKFLOW} declares no jobs"
    return jobs


def test_every_ci_job_sets_a_timeout():
    jobs = _jobs()
    missing = []
    for name, job in jobs.items():
        assert isinstance(job, dict), f"job {name} is not a mapping"
        minutes = job.get("timeout-minutes")
        if not isinstance(minutes, int) or minutes <= 0:
            missing.append(f"{name}={minutes!r}")
            continue
        assert minutes < GITHUB_DEFAULT_JOB_MINUTES, (
            f"job {name} sets timeout-minutes={minutes}, which is no tighter than "
            f"the platform default of {GITHUB_DEFAULT_JOB_MINUTES}"
        )
    assert not missing, (
        "these CI jobs set no positive timeout-minutes, so a hang would hold them "
        f"for {GITHUB_DEFAULT_JOB_MINUTES} minutes: " + ", ".join(sorted(missing))
    )


def test_pytest_defaults_bound_each_test():
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    addopts = config["tool"]["pytest"]["ini_options"].get("addopts", "")
    assert isinstance(addopts, str) and addopts, "pytest ini_options declares no addopts"

    tokens = addopts.split()
    timeouts = [t for t in tokens if t.startswith("--timeout=")]
    assert timeouts, (
        "pytest addopts carries no --timeout=, so a hung test runs until the CI job "
        f"timeout instead of being named at once\naddopts={addopts!r}"
    )
    value = float(timeouts[-1].split("=", 1)[1])
    assert value > 0, f"pytest --timeout={value} disables the per-test bound entirely"

    methods = [t for t in tokens if t.startswith("--timeout-method=")]
    assert methods, f"--timeout is set without --timeout-method, so the method follows a platform default: {addopts!r}"
    method = methods[-1].split("=", 1)[1]
    assert method in {"signal", "thread"}, f"unexpected --timeout-method={method!r}"
