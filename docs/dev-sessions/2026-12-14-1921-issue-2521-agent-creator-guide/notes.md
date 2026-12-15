# issue-2521-specialist-profiles-should-be-shell-free

## Resume here

- Issue: https://github.com/lmorchard/decafclaw/issues/2521 (epic)
- Worktree: /Users/lmorchard/devel/mine/decafclaw/.claude/worktrees/issue-2521-specialist-profiles-should-be-shell-free
- Branch: issue-2521-specialist-profiles-should-be-shell-free
- Base: origin/main at 39211702
- Head: 45da2c92 (plus the notes commit)
- Status: one delivery step complete; epic remains open pending its children.

## What this step delivered

Epic audit first: the policy code (#2523 default deny, `allow-shell`
opt-in, persisted deny list, definitive allowlist) and most conversions
were already merged. The remaining epic-level included change with no
open blocker was item 8 — the authoring guide skill and validator
(child #2526) — so this step implemented it:

- New bundled skill `src/decafclaw/skills/agent-creator/`:
  - `SKILL.md` — the authoring guide: scope test, trust tiers,
    frontmatter contract, definitive declared tools, shell-free default,
    paired-skill pattern, workspace-only source access, safety barrier
    (drafts only), and when to reposition a profile as a skill.
  - `tools.py` — `agent_profile_validate(path=, text=)`: frontmatter
    checks via `agents.validate_agent_md`, discovery cross-reference for
    trust tier, shell-grant/shell-prose advisories (declared tools, not
    the stripped set), workspace-tier conflict, and pinned-skill
    contribution analysis (declared vs blocked-at-spawn). Advisory only;
    never installs or activates.
- Pinned `agent-creator` into `agent-miner` and `agent-reviewer`, and
  declared `agent_profile_validate` in both profiles' `tools`, so miner
  drafts and reviewer diffs are validated against the policy before
  they reach a human.
- `evals/agent-authoring.yaml` — activation case mirroring
  `evals/skill-authoring.yaml`.
- `tests/test_agent_creator_skill.py` — 13 tests: input handling,
  default deny, opt-in, workspace refusal, shell prose, pinned-skill
  blocked contributions, unresolved pins, and a gate that the bundled
  miner/reviewer profiles pin the guide without regaining shell.
- Regenerated `tests/fixtures/prompt_surface/` (catalog entry +42
  tokens; one deferred tool added).
- `docs/agents/profiles.md` links the guide and validator.

No new `discovered_skills` consumer: the tool delegates tier decisions
to `discover_agents` / `resolve_profile_skills`, which already carry
recorded decisions in `tests/test_discovered_skills_consumers.py`.

## Gates

- `make check`: passed (exit 0) — run twice via `ghflow gate`.
- `make test`: passed — 10027 passed, 10 skipped.
- Prompt-cost measurement (issue item 4): the guide adds ~42 tokens of
  catalog description to the stock prompt; its body joins the prompt
  only when pinned/activated (miner, reviewer, interactive authoring).
  Kept compact for that reason.

## Remaining work (not started here)

- #2529 (cad-television) and #2531 (ghflow-burndown): decision pending
  on drop vs interim opt-in — product decision, not implementation.
  Their stale `shell` frontmatter is already neutralized at discovery
  (the captured run logs show the grants stripped).
- #2527 (miner drafts a paired skill with each candidate) builds on
  this guide: the miner body now says to follow `agent-creator` and
  validate drafts; the paired-skill drafting itself is the child's work.
- #2525 (miner reports always-loaded skill pairs and schedule wakeups)
  untouched.
- Evals (`make eval`) not run in this environment — no model endpoint
  budget was authorized; the eval file follows the shipped
  skill-authoring pattern.

## Notes

- The validator's prose/shell advisories are heuristics by design; they
  advise, never block. Cad-television's body reference to `shell` is
  flagged correctly as a pending-conversion signal.
- Inline-text validation uses a scratch file because
  `agents.validate_agent_md` is path-only; the temp file is always
  removed in a `finally`.