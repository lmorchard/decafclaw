---
schedule: "0 5 * * 0"
heavy: true
allowed-tools: shell(make eval*), shell(git *), shell(gh pr *), shell(gh auth status*)
---

Weekly eval run: execute the full suite and publish the new summary line via
PR. The destination of record is `evals/history.jsonl` — one append-only
summary line per run, committed to git so pass-rate trends survive fresh
clones. The per-run detail bundles in `evals/results/` stay gitignored;
never commit them. Delivery is a PR, never a direct commit to main: the
history line stays reviewable because a human approves it.

## Procedure

1. Sync with `git fetch origin` and branch from `origin/main`
   (worktree per repo convention; a fresh worktree needs `uv sync` and the
   `.env` copy before evals can run — this host holds the credentials).
2. Run the full suite: `make eval`. A nonzero exit on case failures is
   expected — the history line is appended either way. Capture the summary
   from the run output (passed/total, duration, tokens).
3. Confirm `evals/history.jsonl` gained exactly one line. If it did not, do
   not open an empty PR: report the failure (credentials, model endpoint, or
   harness crash) and stop.
4. Commit only `evals/history.jsonl` on branch `eval/weekly-YYYY-MM-DD`.
   Never stage anything else — `evals/results/` is gitignored and stray
   edits belong in no eval PR.
5. Push the branch and open a PR whose body summarizes the run: date, model,
   passed/total, notable failures, and the trend against the previous record
   (`make eval-history`).
6. Stop. Do not merge the PR and do not push to main; merging is a human
   decision.

The `shell(...)` patterns above are the pre-approval grant for this
unattended turn; tighten or widen them in the installed copy if your trust
boundary differs.