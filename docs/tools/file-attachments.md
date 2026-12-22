# File Attachments and Rich Media

DecafClaw handles user uploads, tool-produced media (`ToolResult.media`), MCP images and audio, workspace file sharing, inline documents, and outbound image budgets across Mattermost and the Web UI.

## How it works

Uploads, `ToolResult.media`, MCP images/audio, and workspace files all flow through `MediaHandler` into per-conversation attachment storage, served back over the HTTP API. Outbound multimodal requests are clamped by `apply_image_budget` (oldest images evicted first), and `file_share` references are exposed as `workspace://` handles.

## `ToolResult` media and `MediaHandler`

Tools attach binary data (`{"type": "file", "filename": ..., "data": bytes, "content_type": ...}`) or URL references (`{"type": "url", "url": ..., "alt": ...}`) on `ToolResult.media`.

`process_tool_media` dispatches by transport (`MediaHandler` in `src/decafclaw/media.py`):
- **Mattermost (`MattermostMediaHandler`)**: uploads bytes via `/api/v4/files` and attaches file IDs (supports Slack-style attachment cards via `format_attachment_card`).
- **Web UI (`LocalFileMediaHandler`)**: saves bytes into `{conv_dir}/uploads/` (`attachments.py`) and attaches `media_items` descriptors (`{type: "image"|"audio"|"video"|"file", filename, content_type, path, size}`) served via `/api/workspace/...`. SVG files are treated as downloads rather than inline images.

MCP tool results containing image or audio payloads decode base64 into `ToolResult.media` using the server's MIME type.

## `file_share` and `workspace://` references

- **`file_share(path, message?)`**: shares a workspace file (`max_file_share_bytes`, default 25 MB). Mattermost uploads the file. The Web UI emits a `media_items` descriptor pointing at the workspace file (inline preview or download link).
- **`` `![alt](workspace://path)` ``**: Mattermost extracts and uploads referenced workspace images before posting. The Web UI renders in-session links.

## Web UI uploads and tools

Drag-and-drop or file-picker uploads POST multipart files to `POST /api/upload/{conv_id}` and store them in `workspace/sessions/{session_id}/{conv_id}/uploads/`. The agent inspects conversation attachments with `list_attachments` and `get_attachment`.

Uploads are validated server-side with magic bytes (#137): `save_attachment` — the shared chokepoint for web uploads, Mattermost ingest, and tool media — sniffs the file's first bytes (`sniff_image_mime` in `attachments.py`: PNG, JPEG, GIF, WebP, HEIC/HEIF). A real image is stored with the sniffed type whatever the client claimed; an `image/*` claim the magic bytes do not confirm is downgraded to `application/octet-stream` (uploads are never rejected on mismatch). `resolve_attachments` re-checks stored archives at read time, so pre-fix entries with bogus image claims degrade to text placeholders instead of being embedded.

## Inline documents and per-provider capabilities

`resolve_attachments` inlines confirmed images (`image/*` -> `image_url`) and verified documents (`INLINE_DOCUMENT_MIME_TYPES` in `attachments.py`: `application/pdf`, `text/plain`, `text/markdown`, `text/csv`, `text/html` -> `file_data`) as base64 data parts. Image embedding is bounded by `http.max_image_embed_bytes` (5 MiB default). An image over the cap is downscaled with Pillow (`image_downscale.py`) into a copy that fits — longest edge at most `http.image_embed_max_dimension` (2048 px default), shrinking in 0.75× steps down to 512 px when the encode still exceeds the byte cap — and cached under `<conversation_dir>/embed_cache/` so the resize happens once per source/settings key (#1011). EXIF orientation is applied before resizing, no EXIF data (including GPS location) is written into the copy, any ICC profile is kept, and transparency survives by encoding as PNG. The stored original is never modified, and a text notice naming the original and new dimensions tells the model fine detail may be missing. If no copy fits, the image still becomes the #137 `[file: … is too large to embed …]` placeholder (fail-open). Attachments that will only become a text placeholder are never read or base64-encoded (#137). Unsupported formats degrade to `[file: name (mime)]` (`llm/inline_documents.py`) based on each provider's `Provider.inline_document_mime_types`:

| Provider | Supported inline document types | Wire format |
|---|---|---|
| `vertex` | `application/pdf`, `text/plain`, `text/markdown`, `text/csv`, `text/html` | `inlineData` |
| `openai-responses` | `application/pdf` | `input_file` |
| `openai`, `openai-compat` | none (all degrade to text placeholder) | — |

## Image and payload budget

Outbound multimodal requests are clamped by `apply_image_budget` (`image_budget.py`) for count and serialized byte limits. It evicts the oldest images first and inserts `[image omitted: provider payload limit (filename)]` notices. Tool-result images also get a rolling retention (`image_budget.tool_result_max_images`, default 2): only the newest screenshots stay in active context, older frames become `[image omitted: tool-result retention (filename)]`. See [Context Composer](../architecture/context-composer.md#image--payload-budget).

`resolve_tool_media` (`attachments.py`) forwards tool-result images to vision-capable models (#2694): the archived tool message keeps its text plus the `media` render descriptor, and prompt assembly rebuilds ephemeral `image_url` parts from the descriptor's workspace file (magic-byte confirmed, downscaled by the same `http.max_image_embed_bytes` cap). Providers receive them as Vertex `inlineData` beside `functionResponse`, OpenAI Responses `input_image` inside `function_call_output`, or a transient user image message after the tool batch on openai-compat. Mattermost-uploaded tool media is not written to the workspace, so it has no image to forward. Side questions forward tool-result images the same way (#2742): their snapshot keeps tool rows in the `tool` role through resolution and the rolling retention, then converts them back to user rows before the provider call.

## Limits and storage

- `file_share` ceiling: `max_file_share_bytes` (25 MB default). HTTP uploads: `http.max_upload_bytes` (100 MB default). Image embedding into the LLM prompt: `http.max_image_embed_bytes` (5 MiB default, #137); over-cap images are downscaled to fit, bounded by `http.image_embed_max_dimension` (2048 px default, #1011).
- Mattermost post limits: 100 MB per file, 10 files per post (overflow splits), 7680x4320 max image dimensions.
- Saved tool media files live under `{conv_dir}/uploads/` (or `workspace/media/` when saved explicitly by tools).

## Configuration

Image and payload budgets live under the `image_budget` group — see [Configuration — compaction, cleanup, image_budget, notes](../setup/config.md#compaction-cleanup-image_budget-notes).

## See also

- [Context Composer](../architecture/context-composer.md)
- [Web UI](../interfaces/web-ui.md)
- Tests: [`tests/test_attachments.py`](../../tests/test_attachments.py), [`tests/test_attachment_tools.py`](../../tests/test_attachment_tools.py), [`tests/test_tool_media_rendering.py`](../../tests/test_tool_media_rendering.py), [`tests/test_tool_result_images.py`](../../tests/test_tool_result_images.py)
