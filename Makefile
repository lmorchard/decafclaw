# Run the agent (server process root; headless duties if no inbound transport is configured)
run:
	uv run decafclaw

# Run with auto-restart on source changes. Custom filter also triggers on
# widget.json / widget.js edits under src/decafclaw/web/static/widgets/
# so bundled widget iteration doesn't require a manual restart. The agent's
# data dir is watched too, but only its config.json / mcp_servers.json pass
# the filter (#149): a restart-required config change makes the in-process
# watcher stop the server, and this is what restarts it. Safe config changes
# pass through so the watcher can apply them in place. The dir is resolved
# from DATA_HOME/AGENT_ID (via .env) since it may live outside this checkout.
dev:
	agent_dir=$$(uv run --extra dev python -m decafclaw._dev_watch_dir); \
	uv run --extra dev watchfiles --filter decafclaw._dev_filter.DevFilter --sigint-timeout 10 --sigkill-timeout 15 "decafclaw.main" src/ "$$agent_dir"

# Run with debug logging
debug:
	LOG_LEVEL=DEBUG uv run decafclaw

# Run with a specific model
run-pro:
	LLM_MODEL=gemini-4-argon uv run decafclaw

# Run the app from a *worktree* with no external side effects (#1096):
# refuses to run from the main clone, seeds the worktree's gitignored
# data-dev/ dir with a copy of the main clone's data/{agent}/config.json and
# data/{agent}/web_tokens.json (each seeded created-if-missing), then runs
# `uv run decafclaw` with DATA_HOME pointed at it, Mattermost/email/DMs/
# and the web UI on the worktree's HTTP_PORT (from the
# worktree's .env, default 18880).
run-dev:
	uv run python scripts/run_dev.py

# Stop a worktree dev server via its PIDfile (no port scan) (#1208):
# reads the PID the run-dev launcher wrote to data-dev/.pid and SIGTERMs
# exactly that process. Missing file or dead PID -> clear no-op message.
stop-dev:
	uv run python scripts/stop_dev.py

# Lint with ruff
lint:
	uv run ruff check src/ tests/ scripts/ contrib/

# Type check with pyright
typecheck:
	uv run pyright

# Install all dependencies (Python + JS)
#
# `--ignore-scripts` is the repo's lifecycle-script policy (#930): no dependency
# install/build script runs unless the package is named in the project's
# `.npm-script-allowlist`, in which case `npm rebuild` runs exactly those.
# See docs/setup/dependency-install-policy.md.
install:
	uv sync
	$(MAKE) install-hooks
	cd src/decafclaw/web/static && \
	  allow=$$(grep -vE '^[[:space:]]*(#|$)' .npm-script-allowlist 2>/dev/null | tr '\n' ' ') && \
	  npm install --ignore-scripts && \
	  if [ -n "$$allow" ]; then npm rebuild $$allow; fi

# Point git at the repo's hooks so `.githooks/pre-commit` (main-clone guard,
# #2246) is active. Run once per clone; `make install` does it too.
#
# `core.hooksPath` lives in the shared `.git/config`, so this applies to linked
# worktrees as well — which is what we want: the guard must be active in both
# places, refusing in the main clone and allowing in a worktree.
install-hooks:
	git config core.hooksPath .githooks
	@echo "git hooks installed (core.hooksPath=.githooks)"

# Install JS dependencies in static/ for a *check*. Uses `npm ci`, which installs
# strictly from the lockfile and cannot write it — `npm install` can and does.
#
# `check` / `check-js` / `test-js` all depend on this, so a rewrite here rides
# into whatever branch happens to be checked out; it swept into an unrelated PR
# once and nearly a second time (#706). Deliberate dependency changes go through
# `make vendor`, which is allowed to write.
#
# Why `npm ci` rather than the guard alone (#716): npm 11 prunes nested optional
# `@esbuild/*` platform entries that npm 10 records, so on any machine whose npm
# is newer than CI's (node 22 per .nvmrc / ci.yml) `npm install` rewrote the
# lockfile deterministically and the guard failed *every* run — leaving `make
# check` unpassable locally while CI stayed green. `npm ci` removes the mutation
# instead of detecting it, and is stricter: it fails outright when package.json
# and package-lock.json disagree, which is the drift #706 was about.
#
# The guard stays as a regression detector. Under `npm ci` it should never fire.
#
# `--ignore-scripts` per the lifecycle-script policy (#930); allowlisted
# packages get their scripts via `npm rebuild` (see `install` above).
install-js:
	@cd src/decafclaw/web/static && \
	  allow=$$(grep -vE '^[[:space:]]*(#|$)' .npm-script-allowlist 2>/dev/null | tr '\n' ' ') && \
	  before=$$(git hash-object package-lock.json) && \
	  npm ci --ignore-scripts && \
	  if [ -n "$$allow" ]; then npm rebuild $$allow; fi && \
	  after=$$(git hash-object package-lock.json) && \
	  if [ "$$before" != "$$after" ]; then \
	    echo ""; \
	    echo "ERROR: npm ci rewrote package-lock.json during a check."; \
	    echo "  This should be impossible — npm ci does not write the lockfile."; \
	    echo "  Intentional dependency change?  run 'make vendor' and commit the lockfile."; \
	    echo "  (make vendor installs with --ignore-scripts; see docs/setup/dependency-install-policy.md.)"; \
	    echo "  Otherwise restore it:  git checkout -- src/decafclaw/web/static/package-lock.json"; \
	    echo "  Background: #706 (silent rewrites have ridden into unrelated PRs), #716."; \
	    echo ""; \
	    exit 1; \
	  fi

# Regenerate backend types and browser output, gate generated drift, then type
# check frontend callers. The diff step mirrors check-message-types: after
# regeneration, any hand edit to a generated file (or stale committed output)
# fails the gate instead of being silently reverted.
check-js: gen-api-client
	git diff --exit-code -- openapi.json openapi.yaml src/decafclaw/web/static/lib/api-client/ || { echo "Generated OpenAPI/client files are stale: run 'make gen' and commit the generated files."; exit 1; }
	cd src/decafclaw/web/static && npx tsc --noEmit

# Test JS with vitest
test-js: install-js
	cd src/decafclaw/web/static && npx vitest run

# Install TUI deps. Same `npm ci` rationale as install-js above (#706/#716):
# npm ci cannot rewrite the lockfile, and fails outright when package.json and
# package-lock.json disagree. The guard stays as a regression detector.
# `--ignore-scripts` per the lifecycle-script policy (#930), same as install-js.
install-tui:
	@cd tui && \
	  allow=$$(grep -vE '^[[:space:]]*(#|$)' .npm-script-allowlist 2>/dev/null | tr '\n' ' ') && \
	  before=$$(git hash-object package-lock.json) && \
	  npm ci --ignore-scripts && \
	  if [ -n "$$allow" ]; then npm rebuild $$allow; fi && \
	  after=$$(git hash-object package-lock.json) && \
	  if [ "$$before" != "$$after" ]; then \
	    echo ""; \
	    echo "ERROR: npm ci rewrote tui/package-lock.json during a check."; \
	    echo "  This should be impossible — npm ci does not write the lockfile."; \
	    echo "  Intentional dependency change?  run 'npm install --ignore-scripts' in tui/ and commit the lockfile."; \
	    echo "  Otherwise restore it:  git checkout -- tui/package-lock.json"; \
	    echo "  Background: #706 (silent rewrites have ridden into unrelated PRs), #716."; \
	    echo ""; \
	    exit 1; \
	  fi

# Type check the TUI (mirrors check-js)
check-tui: install-tui
	cd tui && npx tsc --noEmit

# Test the TUI with vitest (mirrors test-js)
test-tui: install-tui
	cd tui && npx vitest run

# Lint + type check (Python + JS)
# Composed from the individual targets rather than repeating their commands.
# `check` used to carry its own `ruff check src/ tests/` line, so widening the
# `lint` target did not widen what CI actually gates — the same duplication
# that let check-message-types and check-js run nowhere before #854.
check: install-js check-npm-policy check-message-types check-skill-annotations check-async-blocking check-code-health check-doc-drift fmt-check lint typecheck check-js check-browser-assets

# Regenerate every committed generated output. Run this before committing code
# that changes wire types or the HTTP API; `make check` verifies the committed
# state and fails on drift.
.PHONY: gen
gen: gen-message-types gen-api-client

# Regenerate the WebSocket message-type enum/JS/docs from the manifest
gen-message-types:
	uv run python scripts/gen_message_types.py

# Verify generated WebSocket message-type files are in sync with the manifest
check-message-types:
	uv run python scripts/gen_message_types.py
	git diff --exit-code -- src/decafclaw/web/message_types.py src/decafclaw/web/static/lib/message-types.js docs/interfaces/websocket-messages.md tui/src/types.generated.ts || { echo "Generated message types are stale: run 'make gen' and commit the generated files."; exit 1; }

# Verify the npm dependency policy (#930): direct dependencies exact-pinned
# (no ^/~ ranges) in both package.json files, and every .npm-script-allowlist
# entry still matches an install-script package in the adjacent lockfile.
# Composed into `check` below so CI gates it through the make target — CI
# never carries its own copy of this command.
check-npm-policy:
	uv run python scripts/check_npm_policy.py

# Verify no bundled skill tools.py uses `from __future__ import annotations`
# (#1302): the skill loader execs tools.py in a module that can leave
# sys.modules, and postponed dataclass annotations then crash loading.
# Composed into `check` below so CI gates it through the make target — CI
# never carries its own copy of this command.
check-skill-annotations:
	uv run python scripts/check_skill_annotations.py

# Fail when an `async def` in the daemon's Python modules (core, web, tools,
# extensions, skills, and contrib skills) can reach a blocking call, directly
# or through helpers. Such a call never yields, so the whole asyncio loop
# stalls — HTTP, scheduler, and shutdown all go dark. That is issue
# #2216; #2328 widened the scan beyond skill tools. Composed into `check` below
# so CI gates it.
check-async-blocking:
	uv run python scripts/check_async_blocking.py

# Fail when a Python file grows past the size/complexity ratchet (#2442):
# new files must stay under the line/complexity caps, and legacy oversized
# files recorded in scripts/code_health_baseline.json may shrink but never
# grow. Composed into `check` below so CI gates it.
check-code-health:
	uv run python scripts/check_code_health.py

# Fail when documentation drifts from the surfaces it describes (#2346):
# broken relative markdown links, doc paths cited in code comments that no
# longer exist, or Config fields / bundled skills / make targets missing from
# their reference pages. Composed into `check` below so CI gates it.
check-doc-drift:
	uv run pytest tests/test_doc_drift.py -q

# Auto-fix lint issues
lint-fix:
	uv run ruff check --fix src/ tests/ scripts/ contrib/

# Format with ruff
fmt:
	uv run ruff format src/ tests/ scripts/ contrib/

# Verify formatting without writing (part of `check`, so CI gates it). Fix with `make fmt`.
fmt-check:
	uv run ruff format --check src/ tests/ scripts/ contrib/

# Run tests (pytest, excludes integration tests by default — see pyproject.toml addopts).
# Includes contrib/skills/ so contrib-skill tests don't bit-rot.
test:
	uv run pytest tests/ contrib/skills/

# The non-browser half of CI's `lint-and-test` job. `check` deliberately does
# not run the suite (it is lint/type/artifact verification), so a policy or
# guard test that only fails on the full corpus — test_discovered_skills_consumers,
# tier-trust, module-graph — was invisible locally until CI. Run this before
# pushing. Excludes browser and integration, matching CI exactly.
check-tests:
	uv run pytest -m "not integration and not browser" tests/ contrib/skills/

# Run the Playwright browser tests only (separate CI job; local runs need
# `uv run playwright install chromium`). The explicit marker expression
# overrides the default from addopts, so integration stays excluded here.
test-browser:
	uv run pytest tests/ contrib/skills/ -m "browser and not integration"

# Run integration tests only (requires provider credentials).
# Override the default `-m "not integration"` from addopts, and disable
# xdist so parallel workers don't hammer the real APIs concurrently.
test-integration:
	uv run pytest tests/ contrib/skills/ -v -m integration -n 0

# Run all tests including integration. Matches parallel + default policy,
# but opts back in to integration by OR-ing the markers.
test-all:
	uv run pytest tests/ contrib/skills/ -m "integration or not integration"

# Run contrib-skill tests in isolation (subset of `make test`).
test-contrib:
	uv run pytest contrib/skills/ -v

# Ephemeral scripted end-to-end test (#957): starts a throwaway decafclaw
# server from this checkout (temp DATA_HOME, free port, scripted provider),
# runs a scripted tool round-trip through decafclaw-client, prints the JSON
# summary, and tears down process + temp dir. No credentials, no network,
# no Mattermost, no schedules; the live daemon's data is untouched.
# See docs/testing/ephemeral-instance.md.
ephemeral-test:
	uv run python scripts/ephemeral_instance.py \
		--responses tests/fixtures/ephemeral/tool-roundtrip.responses.json \
		--prompt "Write the exact text hello to the file notes.txt in the workspace."

# Rebuild production embedding index
reindex:
	uv run decafclaw-reindex

# Drop stale rows from the embedding index (missing source files + legacy types). #305
prune-embeddings:
	uv run decafclaw-prune-embeddings

# One-time backfill of frontmatter (summary/keywords/tags/importance) on
# existing vault pages that predate frontmatter generation. Safe to re-run
# (already-complete pages are skipped). Follow with `make reindex`. #197
backfill-frontmatter:
	uv run decafclaw-backfill-frontmatter

# Migrate wiki/memories to unified vault structure
migrate-vault:
	uv run python scripts/migrate_to_vault.py

# Dry-run vault migration (show what would change)
migrate-vault-dry:
	uv run python scripts/migrate_to_vault.py --dry-run

# Migrate flat conversation sidecars into per-conversation dirs
migrate-sidecars:
	uv run python scripts/migrate_sidecars_to_dirs.py

# Ranked tool-usage report from workspace/tool_usage.jsonl (#310)
tool-usage-report:
	uv run python -m decafclaw.tool_telemetry

# Specialist run review: scan profiled runs, emit reviewable summaries +
# proposed agents/<name>.md diffs under workspace/agent_reviews/ (#2304)
agent-review:
	uv run python -m decafclaw.agent_review --write

# Read-only audit of conversation history + tool usage for specialist
# agent-profile candidates (#2303)
audit-conversation-history:
	uv run python scripts/audit_conversation_history.py

# Periodic conversation miner: rolling-window scan for net-new specialist
# candidates; writes provisional drafts under workspace/agent_candidates/
# (#2305). Add --notify for the inbox summary.
agent-miner:
	uv run python -m decafclaw.agent_miner --write

# Reflection cost/effectiveness stats from workspace/reflection/metrics.jsonl (#409).
# Opt-in inspection (#2581): the sidecar is only written when reflection.enabled
# is true, so this reads the metrics of opt-in judge runs only.
reflection-stats:
	uv run python -m decafclaw.reflection_metrics

# Retrieval telemetry report from workspace/telemetry/retrieval.jsonl (#197)
retrieval-report:
	uv run python -m decafclaw.retrieval_telemetry

# Dry-run sidecar migration (show what would change)
migrate-sidecars-dry:
	uv run python scripts/migrate_sidecars_to_dirs.py --dry-run

# Migrate conversation dirs into the session-scoped layout (#1112)
migrate-sessions:
	uv run python scripts/migrate_sessions.py

# Dry-run session migration (show what would change)
migrate-sessions-dry:
	uv run python scripts/migrate_sessions.py --dry-run

# Migrate literal secrets in agent config.json to ${VAR} refs backed by the
# external .env store (issue #1032). Idempotent — safe to re-run.
migrate-secrets:
	uv run python scripts/migrate_secrets.py

# Dry-run secret migration (show what would change)
migrate-secrets-dry:
	uv run python scripts/migrate_secrets.py --dry-run

# Report git worktrees/branches whose work already landed (no changes made)
prune-worktrees-dry:
	uv run python scripts/prune_agent_worktrees.py

# Remove landed worktrees and delete their branches
prune-worktrees:
	uv run python scripts/prune_agent_worktrees.py --apply

# Build web UI vendor bundle (npm + esbuild)
# Run after changing JS dependencies in src/decafclaw/web/static/package.json
# Requires Node.js. Output is committed to git, so only needed for dev.
# `--ignore-scripts` per the lifecycle-script policy (#930), same as `install`.
vendor:
	cd src/decafclaw/web/static && \
	  allow=$$(grep -vE '^[[:space:]]*(#|$)' .npm-script-allowlist 2>/dev/null | tr '\n' ' ') && \
	  npm install --ignore-scripts && \
	  if [ -n "$$allow" ]; then npm rebuild $$allow; fi && \
	  npm run build

# Show resolved config
config:
	uv run decafclaw config show

# Run all evals against the default model
eval:
	uv run python -m decafclaw.eval evals/

# Repeat the suite N times under one fixed config and report per-case flip
# rates — the noise floor a config sweep must exceed to count as signal (#650)
REPEAT ?= 3
eval-repeat:
	uv run python -m decafclaw.eval --repeat $(REPEAT) evals/

# Run the full suite once per model and write a combined report (#350):
# evals/results/{timestamp}-matrix/{model}/... plus matrix.md / matrix.json.
# Example: make eval-matrix MATRIX_MODELS=gemini-3-flash,gemini-3-pro
eval-matrix:
	uv run python -m decafclaw.eval --models $(MATRIX_MODELS) evals/

# Run the tool-choice disambiguation eval against the default model
eval-tools:
	uv run python -m decafclaw.eval.tool_choice evals/tool_choice/

# Print the eval-run trend table from evals/history.jsonl
eval-history:
	uv run python -m decafclaw.eval --history

# Print the generated inventory of eval suites (read-only; never a gate)
eval-inventory:
	uv run python -m decafclaw.eval --inventory evals/

# Machine-readable inventory for a later dashboard
eval-inventory-json:
	uv run python -m decafclaw.eval --inventory --json evals/

# Rebuild eval embedding fixtures (run when changing embedding models)
build-eval-fixtures:
	uv run python scripts/build-eval-fixtures.py

# Regenerate current backend types and the browser-loadable client bundle.
.PHONY: gen-api-client
gen-api-client: install-js
	uv run python scripts/gen_api_client.py

# Keep runtime module resolution in the normal gate, after producing assets.
.PHONY: check-browser-assets
check-browser-assets: gen-api-client
	uv run pytest tests/test_web_static_module_graph.py -n 0 -q
