# issue-2533-unused-shell-grants

## Decision

Keep both profiles as narrow specialists.

- `publishing`: blog/prose editing from the vault and blog workspace. Its work
  uses workspace, vault, web, and HTTP tools, plus the blog-writing skill
  bundle. No local command execution.
- `research-ingest`: web research and ingestion into the vault. Its work uses
  tabstack, web, vault, and workspace tools plus the ingestion skills. No
  local command execution.

Neither body describes a shell step, and neither has a predictable command
that should become a paired tool.

## Changes

- Removed `shell` from both profiles.
- Updated the bundled-profile table and the profile tests.
- Did not add `disallowed_tools: [shell]`; #2523's default deny supersedes it.

## Gates

- `make check`: pass.
- `make test`: 10018 passed, 10 skipped.
