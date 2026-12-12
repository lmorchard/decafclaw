---
name: git-essentials
description: Structured read-only Git probes for a workspace checkout. Use when you need situational awareness of repository state — current branch, staged/unstaged/untracked files, pending diffs, or recent commits — without shell `git status`/`git diff`/`git log` confirmation friction or terminal-output parsing.
allowed-tools: git_status, git_diff, git_log
---

# Git Essentials (read-only probes)

Three native tools give you structured Git telemetry from a workspace path
without invoking a shell. They are read-only: no commit, checkout, rebase, or
config writes — mutations belong in the shell where the user can inspect them.

## Available Tools

- `git_status(path=".")`
  Returns structured JSON: `branch`, `clean`, `ahead`/`behind` (null when no
  upstream is configured), and the `staged`, `unstaged`, and `untracked` file
  lists. Answer questions like "is `src/foo.py` dirty?" without parsing
  porcelain output.
- `git_diff(path=".", staged=False, file=None)`
  Returns the unified diff of unstaged (or staged, with `staged=True`)
  changes. Runs with `--no-textconv --no-ext-diff`, so no filter program
  executes. `file` limits the diff to one workspace file.
- `git_log(path=".", limit=5)`
  Returns the most recent commits as records with `hash`, `subject`,
  `author`, and `date` (ISO 8601), newest first.

## Notes

- All tools resolve `path` inside the workspace; a path that escapes the
  workspace returns a labeled error instead of running Git.
- `git status` can run configured hooks (e.g. `core.fsmonitor`) and
  `git diff` can invoke `diff.*.textconv`, which is why the shell tooling
  excludes them; these probes use fixed porcelain/`--no-textconv` invocations
  so a read-only peek never needs interactive confirmation.
- For anything that changes repository state (commit, checkout, rebase,
  config), use the shell tools as usual — these probes deliberately do not
  wrap mutations.