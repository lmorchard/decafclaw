# Testing and Evals

- [Testing](testing.md): unstubbed-LLM and OTel guards, `ScriptedProvider`, `AgentHarness`, `@pytest.mark.scripted_provider`, and deterministic operation-count performance contracts (`tests/perf_contracts.py`).
- [Ephemeral Test Instance](ephemeral-instance.md): throwaway server and `decafclaw-client` headless end-to-end runner (`make ephemeral-test`).
- [Eval Loop](eval-loop.md): YAML behavioral evals, `setup.*` and `expect` formats, axis scorecard, `eval-inventory`, the weekly scheduled run and its committed `history.jsonl`, and `make eval-tools`.
- [Suggested-Prompt Survey](suggested-prompt-survey.md): archive-replay measurement harness and production corpus findings.
