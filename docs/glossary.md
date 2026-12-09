# Glossary

DecafClaw's documentation uses a few terms with precise meanings. The most important distinction is between the **harness** you run and the **agent** configured inside it.

| Term | Meaning | Example in this stack |
|---|---|---|
| **Model** | The underlying LLM weights or API endpoint. | `gemini-4-hydrogen`, `gemma-4-12b-qat`, `qwen4-35b-a3b` |
| **Harness** | The runtime around the model: tool loop, context composer, hooks, permissions, vault, MCP, and compaction. | **DecafClaw** |
| **Primary Agent** | The full-harness generalist configured under `data/{agent_id}/` (`AGENT.md`, `USER.md`, `CUSTOM.md`, vault memory, orchestrator tools). | **MokaGnome** |
| **Specialist** | A stripped-context, narrow-tool agent profile defined in `agents/<name>.md` (mode `subagent`, `session`, or `all`). | `homelab-triage`, `television-crafter`, `decafclaw-dev` |
| **Subagent** | A child conversation (`{parent}--child-{hex}`) spawned via `delegate_task`. | An ephemeral or consultative child turn |
| **Skill** | A modular capability package (`SKILL.md`, optionally `tools.py`) discovered at a trust tier and activated on demand. | `vault`, `dream`, `garden` |
| **Schedule** | A cron-triggered task that starts a fresh turn in its own conversation. | A weekday-morning vault summary |
| **Session** | A live conversation instance running an agent or specialist. | `web-*`, `schedule-*`, `{parent}--child-*` |

## Model vs. harness

The **model** is the LLM itself. The **harness** is everything DecafClaw adds around that model: prompt composition, the tool loop, confirmations and permissions, memory retrieval, MCP connections, schedules, and the clients that deliver messages. When docs say "DecafClaw", they mean the harness unless the context is specifically about a configured agent.

## Primary agent vs. specialist vs. subagent

The **primary agent** is the generalist identity configured for an instance under `data/{agent_id}/`. It runs the full harness with a persona (`USER.md`), instance-specific instructions (`CUSTOM.md`), vault memory, and orchestration tools. This is the "you" a user normally talks to.

A **specialist** is an agent profile for narrower work. It runs inside the same harness but starts with stripped context and a focused tool set, trading general-purpose awareness for lower per-turn cost and more reliable focus. Agent profiles are being introduced by the agent-profiles epic ([#2298](https://github.com/lmorchard/decafclaw/issues/2298)); the existing `delegate_task` child turns are the current way to get a similar narrow-context worker.

A **subagent** is the runtime shape of delegated work: a child conversation spawned for one task, usually by `delegate_task`. It is distinct from a specialist profile — a subagent is a child turn, while a specialist is a reusable profile that can be run as either a subagent or a direct session.

## Skill vs. schedule vs. session

A **skill** packages instructions and optional tools that the agent activates when needed. A **schedule** is a cron task that creates a fresh session on a timetable. A **session** is the live conversation that executes an agent or specialist turn; conversation archives preserve its history on disk.

## See also

- [Architecture Overview](architecture/overview.md)
- [Skills Overview](skills/overview.md)
- [Scheduled Tasks](behavior/schedules.md)
- [Sub-Agent Delegation](behavior/delegation.md)
