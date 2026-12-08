# Dependency Install Policy

Supply-chain policy for the three npm projects in this repo: `src/decafclaw/web/static/` (web UI vendor bundle), `tui/` (terminal UI), and `contrib/android/` (Expo/React Native voice client). Python dependencies (`uv`) are outside this scope.

## Pinning rule

- Direct dependencies in every `package.json` must be **exact-pinned** (`^` and `~` ranges are forbidden; `file:`, `git+`, and `npm:` aliases are permitted).
- `scripts/check_npm_policy.py` enforces this via `make check-npm-policy` (part of `make check`).
- `.npmrc` sets `save-exact=true` in each project.

## Lifecycle-script policy

Every npm install in `Makefile` (`install`, `install-js`, `install-tui`, `vendor`) passes `--ignore-scripts`.

Packages that genuinely require install/build scripts must be listed in the adjacent `.npm-script-allowlist` with an explanatory comment; `make check-npm-policy` fails if an allowlist entry does not match a package with `hasInstallScript` in `package-lock.json`. All allowlists are currently empty (`esbuild` resolves its platform binary via optional deps; `fsevents` ships a prebuilt binary).

`tests/test_npm_policy.py` verifies both the Makefile `--ignore-scripts` flags and the rejection/allowlist behavior.

## Updating a dependency

1. Edit the exact version in `package.json`.
2. Regenerate the lockfile through the policy path: `make vendor` for `web/static` (rebuilds committed bundle), or `npm install --ignore-scripts` in `tui/` or `contrib/android/`.
3. Commit `package.json`, `package-lock.json`, and any updated vendor bundle.
4. Run `make check` and the JS/TUI test targets.
