# issue-2529-drop-cad-profile

## Decision

Drop the `cad-television` starter. Its CAD/build123d skills live in an
external repository, and the profile can no longer run builds without shell.
The general conversation serves the work with the CAD skills and shell; this
is the "reposition as a skill / drop" outcome the epic allows.

No typed CAD tools were added here: the run/render tools belong in the CAD
skill repository, not DecafClaw.

## Changes

- Deleted `src/decafclaw/agents/cad-television.md`.
- Removed it from the bundled-profile table, the fixed-toolbox guidance, and
  the profile tests.
- Regenerated the prompt-surface fixtures.
- Documented the drop and where the CAD skills live.

## Gates

- `make check`: pass.
- `make test`: 10014 passed, 10 skipped.
