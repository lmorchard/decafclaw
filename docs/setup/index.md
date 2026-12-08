# Setup and Operations

- [Installation and Setup](installation.md): prerequisites, `uv sync`, `.env` quickstart, and local run commands.
- [Configuration Reference](config.md): layered configuration resolution, CLI (`decafclaw config`), all `config.json` groups, hot-reload, and secret references.
- [LLM Providers](providers.md): Vertex AI (Gemini), OpenAI Responses, OpenAI Chat Completions, OpenAI-compatible endpoints, and tool schema adaptation.
- [Model Selection](model-selection.md): named `model_configs`, provider discovery, model pickers, resolution ladders, and context-window resolution.
- [Deployment](deployment.md): systemd user service, `/update`, external `deploy_runner.py`, backups, stop budget, and subagent and shell resource limits.
- [Data Layout](data-layout.md): `data/{agent_id}/` layout, session-scoped sidecars, secret files, and the admin versus workspace trust boundary.
- [Dependency Install Policy](dependency-install-policy.md): exact-pinned npm dependencies and `--ignore-scripts` supply-chain guardrails.
- [Remote Scavenger Orchestration](scavenger-orchestration.md): local `ghflow` orchestrator that drives remote containerized OpenCode workers.
