# issue-2528-browser-qa-shell

## Decision

Keep `browser-qa` as a narrow specialist. Its job is one sentence: drive the
Playwright MCP against a web UI and report pass/fail with evidence.

The tool set is Playwright MCP plus `workspace_read`/`workspace_write` for
findings. It has no local shell and no remote command execution: `ssh_exec`
is command execution with a different transport, and the profile's job does
not need it. If a check needs host access, the specialist reports the missing
typed tool instead of widening the surface.

## Changes

- Removed `shell`, `shell_background_start`, and `shell_background_status`.
- Removed `ssh_exec`, `ssh_copy`, `workspace_edit`, and `wait`; the profile
  keeps only the tools its job needs.
- Added a working rule that the specialist has no local or remote command
  execution.
- Updated the bundled-profile table and the profile test.
- Did not add `disallowed_tools: [shell]`; #2523's default deny supersedes it.

## Gates

- `make check`: pass.
- `make test`: 10018 passed, 10 skipped (one xdist-only flake in
  `test_stock_surface_render_is_deterministic`; passed 5/5 standalone and on
  the full rerun).
