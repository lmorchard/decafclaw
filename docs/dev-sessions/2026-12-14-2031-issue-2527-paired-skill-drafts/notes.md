# issue-2527-paired-skill-drafts

## Resume here

- Issue: https://github.com/lmorchard/decafclaw/issues/2527
- Worktree: /Users/lmorchard/devel/mine/decafclaw/.claude/worktrees/issue-2527-paired-skill-drafts
- Branch: issue-2527-paired-skill-drafts
- Base: origin/main at b24227012af91e545a1b69bec076fff273db091f
- Next action: read the issue and start.

## Log

## Decision

Every candidate now lands as an installable bundle:

```
drafts/<name>/
  README.md
  agents/<name>.md
  skills/<name>-workflow/SKILL.md   # only with command evidence
  skills/<name>-workflow/tools.py
```

The paired skill exists only when the observed sessions used a shell-family
tool — the one signal that a deterministic step escaped into a command. The
profile never declares that tool; it pins the skill and declares the stub.
Without command evidence, every observed step already has a tool, so the
bundle ships a profile and the README says why.

## Verification

- `make check`: pass.
- `tests/test_agent_miner.py`: 31 passed.
- Full suite: 10027 passed, 10 skipped, plus one `tests/test_ssh_tools.py`
  background-job flake per run (different test each time; all 26 pass
  serially). Unrelated to this change; hosted CI is authoritative.
