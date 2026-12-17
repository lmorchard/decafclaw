# Dependency Install Policy

This supply-chain policy applies to the three npm projects in this repository: `src/decafclaw/web/static/` (Web UI vendor bundle), `tui/` (terminal UI), and `contrib/android/` (Expo and React Native voice client). Python dependencies (`uv`) are outside this scope.

## How it works

npm installs in this repo always run with `--ignore-scripts`, so no dependency lifecycle script executes unless its package is allowlisted and rebuilt explicitly via `npm rebuild`. Direct dependencies are exact-pinned, and `make check-npm-policy` fails on drift from the policy.

## Pinning rule

- Direct dependencies in every `package.json` must be exact-pinned (`^` and `~` ranges are forbidden; `file:`, `git+`, and `npm:` aliases are permitted).
- `scripts/check_npm_policy.py` enforces this rule via `make check-npm-policy` (part of `make check`).
- `.npmrc` sets `save-exact=true` in each project.

## Lifecycle-script policy

Every npm install in `Makefile` (`install`, `install-js`, `install-tui`, `vendor`) passes `--ignore-scripts`.

If a package requires install or build scripts, list it in the adjacent `.npm-script-allowlist` with a comment explaining why. `make check-npm-policy` fails if an allowlist entry does not match a package with `hasInstallScript` in `package-lock.json`. All allowlists are currently empty (`esbuild` resolves its platform binary through optional dependencies, and `fsevents` ships a prebuilt binary).

`tests/test_npm_policy.py` tests both the `Makefile` `--ignore-scripts` flags and the rejection and allowlist behavior.

## Updating a dependency

1. Edit the exact version in `package.json`.
2. Regenerate the lockfile through the policy path: run `make vendor` for `web/static` (which rebuilds the committed bundle), or run `npm install --ignore-scripts` in `tui/` or `contrib/android/`.
3. Commit `package.json`, `package-lock.json`, and any updated vendor bundle.
4. Run `make check` and the JS and TUI test targets.

## Configuration

The policy is enforced by Makefile targets, not runtime configuration — see `make check-npm-policy` and the [Configuration Reference](config.md).

## See also

- [Installation](installation.md)
- [Web UI](../interfaces/web-ui.md)
