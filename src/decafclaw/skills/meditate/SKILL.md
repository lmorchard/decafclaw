---
name: meditate
description: Supervised skill meditation pass — harvest recent friction (postmortems, improvement inbox, shell denial ledger), cross-reference it against registered SKILL.md definitions, and propose surgical amendments as reviewable diffs. Never overwrites a skill without operator review.
user-invocable: true
context: inline
---

# Skill meditation pass

Close the loop from accumulated friction back into skill definitions. Friction
records (postmortems, journal `#postmortem` entries, improvement-inbox items,
shell denial ledger) describe mistakes the agent already paid for; a SKILL.md
amendment turns one payment into permanent guidance. This pass is a
reflection ritual, not a task to resume.

If `$ARGUMENTS` is set, treat it as the focus (a skill name, a friction
topic, or a time window) and steer the pass accordingly.

## The ritual

1. **Harvest.** Run `meditation_scan`. It digests recent friction records and
   lists every registered skill with its real SKILL.md path. If the digest is
   empty, say so and stop — do not invent amendments without friction behind
   them.
2. **Cross-reference.** Map each high-signal friction point to the skill whose
   instructions caused or could have prevented it. The digest's name-mention
   hints are deterministic aids, not decisions: use judgment, merge related
   records, and leave records that implicate no skill unmapped (mention them
   in your summary instead of forcing an amendment).
3. **Classify the gap.** For each mapping, decide which it is: missing
   procedural guidance, ambiguity in existing text, or an absent negative
   constraint. The fix must name its category — a gap you cannot classify is
   not ready to amend.
4. **Draft surgically.** Read the target's current body with
   `meditation_read_skill` first — bundled skills live outside the workspace,
   where `workspace_read` cannot reach them, and a surgical amendment needs
   the existing text. One idea per amendment. Prefer `append` for a new
   rule; use `replace_section` (with `heading`) to tighten existing text.
   Concise, no fluff, explicit reasoning, Strunk-style brevity — the
   amendment should read like it belonged all along.
5. **Propose.** Call `meditation_propose` once per amendment. It validates
   the skill name against the registry (unknown names are rejected, never
   guessed), writes the unified diff and proposed body under
   `workspace/skill_meditations/<stamp>/`, and returns the diff.
6. **Present and stop.** Show every diff to the operator with a one-line
   rationale each, then end the turn.

## Safety barrier

- NEVER edit a SKILL.md in place, and never apply a diff you proposed.
  Amendments exist for operator approval only.
- After approval, the operator applies workspace-skill diffs themselves, or a
  PR carries amendments to bundled/contrib skills. Offer to help prepare the
  PR, but the merge decision is theirs.
- A proposal that would delete working guidance or empty a section is a
  signal to re-draft, not to ship.