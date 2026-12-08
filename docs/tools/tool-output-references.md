# Tool Output References

Saved truncated tool outputs receive a stable `tool_output://{conv_id}/{filename}` handle so the model can page through them with `tool_output_read` even after truncation, context cleanup, compaction, or reload. See [the dev-session spec](../dev-sessions/2026-11-13-1430-issue-1128-stable-read-references/spec.md).

## Handle & States

Files live under `{conv_dir}/tool_outputs/` (`{tool_call_id}.txt`, or `{tool_call_id}.stdout.txt` / `.stderr.txt` for streamed shell output) with a `{filename}.meta.json` sidecar tracking capture state:

| State | Meaning |
|---|---|
| `complete` | Full body captured (also the fallback for legacy files without `.meta.json`) |
| `capped` | Truncated at disk cap (`max_tool_output_disk_bytes`) |
| `failed` | Persistence error recorded at capture |
| `missing` | Valid handle, file deleted or never materialized |
| `denied` | Handle belongs to another conversation (or malformed path/`..`) |

## Reading & Deletion

`tool_output_read(handle, offset?, limit?)` returns UTF-8-boundary-aligned pages plus `next_offset`, `total_bytes`, and `stored_bytes` in `ToolResult.data`. Truncation notes in tool/shell outputs include the `tool_output://` handle.

`tool_outputs.delete()` removes an artifact + metadata; deleting a conversation removes its entire `tool_outputs/` directory.

## Implementation

- `src/decafclaw/tool_outputs.py` — handle parse/format, capture, paged read, delete
- `src/decafclaw/tools/tool_output_tools.py` — `tool_output_read` tool
- `src/decafclaw/tool_execution.py` & `tools/shell_tools.py` — capture on truncation
