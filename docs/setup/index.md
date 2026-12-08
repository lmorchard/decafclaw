# Setup & Operations

- [Installation & Setup](installation.md) — prerequisites, `uv sync`, `.env` quickstart, running locally
- [Configuration Reference](config.md) — layered config resolution, CLI (`decafclaw config`), all `config.json` groups, hot-reload, secrets
- [LLM Providers](providers.md) — Vertex AI (Gemini), OpenAI Responses, OpenAI Chat Completions, OpenAI-compatible endpoints, tool schema adaptation
- [Model Selection](model-selection.md) — named `model_configs`, provider discovery, model pickers, resolution ladders, context-window resolution
- [Deployment](deployment.md) — systemd user service, `/update`, external `deploy_runner.py`, backups, stop budget, subagent & shell resource limits
- [Data Layout](data-layout.md) — `data/{agent_id}/` layout, session-scoped sidecars, secret files, admin vs. workspace trust boundary
- [Dependency Install Policy](dependency-install-policy.md) — exact-pinned npm dependencies and `--ignore-scripts` supply-chain guardrails
- [Remote Scavenger Orchestration](scavenger-orchestration.md) — local `ghflow` orchestrator driving remote containerized OpenCode workers
