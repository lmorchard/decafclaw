# issue-2532-homelab-shell-optin

## Decision

Keep `homelab-ops` as a specialist. Its job is SSH fleet operations; remote
execution is the job and stays on `ssh_exec` / `ssh_background_*`.

Local `shell` is a genuine open-ended exception: host-local diagnostics (disk,
service, package state) are not predictable enough to reduce to a typed check
today, and no such tools exist in the homelab skills. The profile therefore
sets `allow-shell: true` with a body rule that confines it to this host and
forbids using it to reach fleet hosts.

## Changes

- Added `allow-shell: true`.
- Added the body rule limiting local shell to open-ended host diagnostics.
- Updated the profile test and the bundled-profile table.

## Gates

- `make check`: pass.
- `make test`: 10017 passed, 10 skipped; 1 unrelated local failure
  (`test_history_jsonl_is_not_gitignored` — this clone's `.git/info/exclude`
  ignores `evals/history.jsonl`).
