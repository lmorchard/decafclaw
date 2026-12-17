# Tool Output References

Large tool outputs are truncated in-context and saved to disk under a `tool_output://<id>` handle. The LLM can inspect slices or search the full output on demand without blowing the context window.

## How it works

When a tool result exceeds the in-context budget, the full output is saved to disk and the model sees a `tool_output://<id>` handle plus a truncated preview. On demand the model fetches slices or searches the stored text, so large outputs never blow the context window.

## Configuration

No bespoke config; see the [Configuration Reference](../setup/config.md).

## See also

- [Tool Reference](reference.md)
- [Shell](shell.md)
- Tests: [`tests/test_tool_output_store.py`](../../tests/test_tool_output_store.py), [`tests/test_tool_outputs.py`](../../tests/test_tool_outputs.py)
