# issue-2526-agent-creator

## Decision

Add a bundled `agent-creator` skill: a guide plus `agent_profile_validate`
in its own `tools.py`. It runs in both contexts:

- a general conversation activates it and gets the validator as a skill tool;
- a specialist gets the validator only when its `tools` names it.

Pinned it to `agent-miner` and `agent-reviewer` and added
`agent_profile_validate` to their `tools`, so their drafts and proposals can
validate.

## Contents

Guide sections: specialist vs skill, the two doors, trust tiers, frontmatter,
observed tool selection, paired-skill/determinism rule, shell policy,
workspace-only source access, safety, validation, and starter hypotheses.

Validator checks: frontmatter, required fields, trust-tier conflicts, shell
without `allow-shell`, pinned-skill tools outside `tools`, and prose that tells
the model to run a command. It accepts a path or inline Markdown.

## Cost

The guide is ~1,488 estimated tokens. Pinned to both scanner specialists, it
adds that to their system prompt. Acceptable for their low frequency; if it
grows, keep a short checklist in their bodies and pin the guide only for
interactive authoring.

## Eval finding

`evals/agent-authoring.yaml` fails with `vertex-gemini-flash`:
the model wrote the profile directly (`workspace_write` / `workspace_mkdir`)
instead of activating the guide. Two wording attempts failed. The control
`evals/skill-authoring.yaml` passes 4/4 with the same model, so this is a
guide-trigger weakness, not the eval harness. Recorded as a known gap; a
preempt or system-level authoring hint may be needed.

## Gates

- `make check`: pass.
- `make test`: 10024 passed, 10 skipped.
- Targeted: 80 passed.
- Eval control: `skill-authoring.yaml` 4/4.
- Eval target: `agent-authoring.yaml` 0/1 (trigger gap above).
