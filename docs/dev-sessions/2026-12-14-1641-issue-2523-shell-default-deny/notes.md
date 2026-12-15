# issue-2523-shell-default-deny

## Resume here

- Issue: https://github.com/lmorchard/decafclaw/issues/2523
- Worktree: /Users/lmorchard/devel/mine/decafclaw/.claude/worktrees/issue-2523-shell-default-deny
- Branch: issue-2523-shell-default-deny
- Base: origin/main at dadc33c3
- Status: implementation complete, gates green.

## Decisions

- A specialist's `tools` list is the entire surface. No `tools` and no
  `mcp-servers` means no tools at all — not core, not skill-provided, not
  `tool_search`. Skill tools are implementations for declared names only.
- The local shell family (`shell`, `shell_patterns`, `shell_guidance`,
  `shell_background_*`) is denied by default. A profile opts in with
  `allow-shell: true` and names the shell tools in `tools`.
- `allow-shell` is valid only at trusted tiers. Workspace discovery strips it
  and marks `capability_restricted`.
- A trusted profile that lists shell without the opt-in has the grant
  stripped at discovery. The default deny is the second layer.
- The deny list is persisted in `AgentProfileBinding.disallowed_tools` and
  applied on every restored turn. Old sidecars without the field recompute
  the default deny from the bound profile.
- Removed the redundant `disallowed_tools: [shell]` from `agent-miner` and
  `agent-reviewer`; the machinery owns the default.

## Log

- Added `SHELL_TOOL_FAMILY`, `allow_shell` frontmatter (aliases included),
  and `specialist_denied_tools`.
- Delegate setup: empty allowlist for no-tools profiles, default shell deny,
  `ctx.tools.disallowed`, and `disallowed_tools` in the sidecar.
- Session setup: same empty allowlist and deny; persistence and restore.
- Restore path: applies the binding deny and recomputes it for old sidecars.
- Updated docs and tests; added a gate that no bundled profile grants shell
  without the opt-in.
- `make check` pass. `make test`: 10018 passed, 10 skipped.
