# issue-2522-scan-tools

## Resume here

- Issue: https://github.com/lmorchard/decafclaw/issues/2522
- Worktree: /Users/lmorchard/devel/mine/decafclaw/.claude/worktrees/issue-2522-scan-tools
- Branch: issue-2522-scan-tools
- Base: origin/main at 30cc5a93923a34b88ba920e23b92da9af1e89b7f
- Status: implementation complete, gates green.

## Decisions

- The declared `tools` list is the definitive allowlist. A pinned skill supplies
  implementations for declared names; it cannot add a name.
- `agent-miner` and `agent-reviewer` pin the bundled `agent-audit` skill and
  declare only their own scan tool. Neither declares `shell`; both deny it.
- `agent-audit` owns both deterministic scans so a general conversation can
  use either tool too.

## Log

- Baseline `make test`: 9997 passed, 10 skipped.
- Added `src/decafclaw/skills/agent-audit/` with `agent_miner_scan` and
  `agent_review_scan`; both call the existing miner/reviewer functions and
  write artifacts under the workspace.
- Rewrote the miner and reviewer profiles: scan tool + workspace reads, pinned
  skill, no shell, `disallowed_tools: [shell]`.
- Added `skill_tool_names` (`tools/native_tools.py`) and
  `resolve_profile_tool_names` (`agents/__init__.py`). Delegate and session
  scoping now resolve declared core + pinned-skill names and block undeclared
  contributions.
- Added coverage for the scan tools, profile frontmatter, declared-tool
  resolution, delegate scoping, and session binding.
- Regenerated `tests/fixtures/prompt_surface/` (catalog entry + two deferred
  tools).
- `make check`: pass. `make test`: 10008 passed, 10 skipped.
