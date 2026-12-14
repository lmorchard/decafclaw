"""Guard the eval-history publication layout (#2014).

``evals/history.jsonl`` is the published pass-rate trend record: the runner
appends one summary line per run and the file is committed to git, so trends
survive fresh clones and can be reviewed in a PR. An unrelated commit
(``babfb7e7``) once added the file to ``.gitignore``, making history
per-machine — every inventory ``Last run``/``Pass rate`` column showed ``—``
and nothing noticed, because nothing in CI read the file. These tests pin
both halves of the layout so the contradiction cannot return silently, and
pin the committed weekly-run schedule template so it stays parseable.
"""

import pathlib
import subprocess
from datetime import datetime

from croniter import croniter

from decafclaw.schedules import parse_schedule_file

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _git_check_ignore(path: str) -> int:
    """Exit code of ``git check-ignore`` for ``path`` (0 = ignored)."""
    result = subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode


def test_history_jsonl_is_not_gitignored():
    """The summary JSONL must stay committable — that is the whole design.

    If this fails, ``.gitignore`` has swallowed ``evals/history.jsonl`` again
    and history goes back to being per-machine (#2014).
    """
    assert _git_check_ignore("evals/history.jsonl") != 0, (
        "evals/history.jsonl is gitignored — the committed-design "
        "contradiction is back (#2014). Remove the .gitignore line; only "
        "evals/results/ stays ignored."
    )


def test_eval_results_dir_stays_ignored():
    """The fix must not sweep the per-run detail bundles into tracking."""
    assert _git_check_ignore("evals/results/") == 0, (
        "evals/results/ must stay gitignored — only the one-line summary is published (#2014)."
    )


def test_weekly_eval_schedule_template_parses():
    """The committed schedule template must stay a valid, weekly schedule."""
    task = parse_schedule_file(REPO_ROOT / "evals" / "schedules" / "weekly-eval-run.md")
    assert task is not None, "evals/schedules/weekly-eval-run.md must parse as a schedule file"
    assert task.unknown_keys == [], f"typo'd frontmatter keys: {task.unknown_keys}"
    assert croniter.is_valid(task.schedule), f"schedule must be a valid cron expression, got {task.schedule!r}"
    fires = croniter(task.schedule, datetime(2026, 1, 5, 0, 0))
    first, second = fires.get_next(datetime), fires.get_next(datetime)
    assert (second - first).total_seconds() == 7 * 24 * 3600, (
        f"expected a weekly cadence, got fires {first} -> {second}"
    )
