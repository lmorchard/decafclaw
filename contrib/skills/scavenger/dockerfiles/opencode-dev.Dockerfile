FROM node:22-bookworm-slim

# Avoid interactive prompts during apt installs
ENV DEBIAN_FRONTEND=noninteractive

# Install essential dev tools, runtimes, build utilities, and gh CLI
#
# openssh-client and procps are load-bearing for unattended worker sessions:
#
# - ssh: the scavenger fleet is driven over SSH. Without a client, a worker
#   cannot reach the fleet at all, and five scavenger tests skip rather than
#   run. More importantly, a worker asked to verify host-level behavior has no
#   way to do it and will substitute a plausible inference for a measurement
#   (see #1787 / PR #1996, where the worker "fixed" a Podman incompatibility
#   that does not exist because it could not run `podman` or reach a host).
# - procps (ps/pgrep/pkill): a worker that backgrounds a process has no way to
#   confirm it is alive or to stop it. `kill` on a shell PID does not reach the
#   child, so verifying death matters as much as sending the signal.
#
# Container engines (podman/docker) are deliberately NOT installed: running a
# container engine inside the worker container is not sound. Host-level checks
# belong to `scavenger_exec_native`, which the controller runs, not a worker.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    curl \
    git \
    gnupg \
    jq \
    make \
    openssh-client \
    procps \
    python3 \
    python3-pip \
    python3-venv \
    ripgrep \
    tar \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# Install official GitHub CLI (gh)
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Install Astral uv for blazing fast Python project management
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="/usr/local/bin" sh

# Install OpenCode 2.x.
#
# The package was renamed: `opencode-ai` is the legacy 1.x line and stops at
# 1.19.6, while `@opencode/cli` carries 2.x. The runner probes the installed
# major and only passes `--standalone` to 2.x, so a 1.x image yields working but
# slower shared-server runs; pinning here keeps the image on the line ghflow
# targets and makes an upgrade a deliberate edit rather than a silent drift.
#
# The version is pinned on purpose. Installing unpinned is what let this image
# sit on 1.19.6 while the runner expected 2.x.
ARG OPENCODE_VERSION=2.4.2
RUN npm install -g @opencode/cli@${OPENCODE_VERSION}

# Fail the build if the installed major is not 2.x. A recipe that silently
# produces the wrong major is the failure this guard exists to prevent.
RUN test "$(opencode --version | sed 's/^[^0-9]*//' | cut -d. -f1)" = "2" \
    || { echo "Expected OpenCode 2.x, got: $(opencode --version)"; exit 1; }

# Provider configuration for the homelab model gateway. The API key is resolved
# from OPENAI_API_KEY at runtime, so no credential is baked into the image.
# Supply the key through scavenger_env_create(env_vars={...}) or --env.
#
# Both provider blocks are connection-configurable by environment, so a worker
# reaches whichever endpoint its deployment runs without patching this file or
# the container. The `otari` block reads OPENAI_BASE_URL; the `portia-llamacpp`
# block reads PORTIA_BASE_URL and PORTIA_API_KEY. A provider name is deployment
# state (ghflow #317/#319): the baked default once named `portia-ollama` at an
# Ollama port with Ollama-style ids, while the host actually serves llama.cpp on
# :1235 with owner-namespaced ids — a stale default no run could use, which is
# why operators were hand-patching opencode.json inside the container. The model
# ids below are the ones this deployment's llama.cpp server serves; the endpoint
# that serves them comes from the environment.
#
# Written with printf, not a `cat <<'JSON'` heredoc: podman's builder (buildah
# 1.33 on the fleet) reads the heredoc body as Dockerfile instructions and fails
# with `Unknown instruction: "{"`. printf with one quoted line per row is
# portable across docker and podman.
RUN mkdir -p /root/.config/opencode && printf '%s\n' \
  '{' \
  '  "$schema": "https://opencode.ai/config.json",' \
  '  "provider": {' \
  '    "otari": {' \
  '      "npm": "@ai-sdk/openai-compatible",' \
  '      "name": "Otari Homelab Gateway",' \
  '      "options": { "baseURL": "{env:OPENAI_BASE_URL}", "apiKey": "{env:OPENAI_API_KEY}" },' \
  '      "models": {' \
  '        "deepseek-v4.1-flash-1017": { "name": "DeepSeek V4.1 Flash 1017", "id": "deepseek/deepseek-v4.1-flash-1017" },' \
  '        "deepseek-v4.1-flash-1017-flex": { "name": "DeepSeek V4.1 Flash 1017 Flex", "id": "deepseek/deepseek-v4.1-flash-1017-flex" },' \
  '        "deepseek-v4-pro": { "name": "DeepSeek V4 Pro", "id": "deepseek/deepseek-v4-pro" },' \
  '        "gemini-3.8-flash": { "name": "Gemini 3.8 Flash", "id": "google/gemini-3.8-flash" }' \
  '      }' \
  '    },' \
  '    "portia-llamacpp": {' \
  '      "npm": "@ai-sdk/openai-compatible",' \
  '      "name": "Portia llama.cpp Local",' \
  '      "options": { "baseURL": "{env:PORTIA_BASE_URL}", "apiKey": "{env:PORTIA_API_KEY}" },' \
  '      "models": {' \
  '        "qwen/qwen4-35b-a3b-256k": { "name": "Qwen4 35B A3B (256k)", "id": "qwen/qwen4-35b-a3b-256k" },' \
  '        "qwen/qwen3.5-35b-a3b": { "name": "Qwen3.5 35B A3B", "id": "qwen/qwen3.5-35b-a3b" }' \
  '      }' \
  '    }' \
  '  }' \
  '}' \
  > /root/.config/opencode/opencode.json

# Set up working directory
WORKDIR /workspace

# Wire git to the identity token that scavenger injects as GH_TOKEN.
#
# Without this, a worker can commit but cannot push: `git push` fails with
# "could not read Username for 'https://github.com'". GH_TOKEN arrives in the
# environment, but git has no credential helper that reads it, so the push step
# of any delivery dies at the last moment -- after the gate has passed and the
# commit exists. Observed on the ghflow#293 delivery (PR #294), 2026-11-28.
#
# The helper is a shell function resolved at push time, so no credential is
# baked into the image. GH_USERNAME defaults to the machine account that the
# ghflow identity configuration uses; override per environment if needed.
RUN git config --system credential.helper \
    '!f() { echo "username=${GH_USERNAME:-MokaGnome}"; echo "password=${GH_TOKEN}"; }; f'

# Give git a committer identity at the system level.
#
# The credential helper above lets a worker push, but a commit still needs an
# author and committer. Without these, the first `git commit` dies with
# "fatal: unable to auto-detect email address (got 'root@...')" -- after the
# gate has already passed, so the delivery is lost at the last step. Observed
# on the ghflow-worker delivery that produced this issue (#2113).
#
# --system, not --global, so it applies to any user the run drops to. The name
# follows GH_USERNAME (the machine account ghflow commits as) with a default,
# and the email matches the identity seeded via ~/.config/ghflow/identity.json
# (see contrib/skills/scavenger/SKILL.md §5). Override per environment with
# `-e GH_USERNAME=...`.
RUN git config --system user.name "${GH_USERNAME:-MokaGnome}" \
    && git config --system user.email "me+mokagnome@lmorchard.com" \
    && git config --system init.defaultBranch main

# Keep checkouts whole enough for delivery.
#
# Scavenger clones are routinely shallow (a `git clone --depth 1` against a
# large repo is the fast path), and ghflow's `worktree ensure` then cannot
# compute a merge-base or merge origin/main: `git merge origin/main` aborts
# with "fatal: refusing to merge unrelated histories", ref fetches fail with
# "fatal: Not a valid object name origin/<branch>", and worktree creation
# dies. The operator's only escape is a manual `git fetch --deepen`.
#
# A shallow clone stays shallow until something deepens it: a plain
# `git fetch` in a shallow repo does NOT unshallow. Seed `post-checkout` via
# `init.templateDir` (rather than `core.hooksPath`, which shadows repo-local
# `.git/hooks` and breaks projects/tests with their own hooks) so every new
# clone deepens itself automatically while preserving repo-local hooks.
#
# `--unshallow` fails on an already-complete repo, so the hook guards on
# `rev-parse --is-shallow-repository` and stays a no-op on a full checkout.
# It swallows failures on purpose: an offline clone must still produce a
# usable (if shallow) checkout rather than aborting the clone.
RUN mkdir -p /usr/local/share/git-templates/hooks \
    && printf '%s\n' \
        '#!/bin/sh' \
        '# Deepen a shallow checkout on creation; no-op for a complete repo.' \
        'if [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" = "true" ]; then' \
        '    git fetch --unshallow --tags --quiet >/dev/null 2>&1 || true' \
        'fi' \
        'exit 0' \
        > /usr/local/share/git-templates/hooks/post-checkout \
    && chmod 0755 /usr/local/share/git-templates/hooks/post-checkout \
    && git config --system init.templateDir /usr/local/share/git-templates \
    && git config --system fetch.prune true \
    && git config --system safe.directory '*'

# Default command keeps the container alive for scavenger execs
CMD ["sleep", "infinity"]
