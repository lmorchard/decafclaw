# Bundled Scavenger Dockerfiles

Standard container recipes bundled with the `scavenger` skill for common compute-intensive workloads.

## Available Recipes

- **`android-builder.Dockerfile`**: Android SDK 35 (`android-35`, `build-tools;35.0.0`), OpenJDK 17, Node.js 22 LTS, and Gradle build toolchain for React Native / Expo Continuous Native Generation (CNG).
- **`node-dev.Dockerfile`**: Node.js 22 LTS Bookworm with standard C/C++ compilation tools (`build-essential`, `python3`, `git`) for compiling native npm modules.
- **`opencode-dev.Dockerfile`**: OpenCode 2.x worker for remote delivery sessions (arrangement B in `SKILL.md` §5). Wires git for unattended work: a `GH_TOKEN` credential helper for pushes, a system-level committer identity, and a system-wide `post-checkout` hook that deepens a shallow (`--depth 1`) clone so `git merge origin/main` and worktree operations succeed (#2113).
- **`rust-builder.Dockerfile`**: Rust stable with `cargo-nextest` and `sccache` for accelerated compilation.
- **`decafclaw-test.Dockerfile`**: Runner for DecafClaw's own `lint-and-test` gate. Carries git, tini (orphan reaping for process-group tests), openssh-client, `make`, Node 22, and a uv-managed CPython whose SQLite handles sqlite-vec's bound-`LIMIT` KNN queries. Both halves of the CI job run here: `make check` and the pytest suite. Intended for hosts too small to run the full corpus locally. Read the file header before editing: every package in it exists because a bare image produced a failure that looked like a code bug.
