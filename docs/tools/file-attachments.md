# File Attachments & Rich Media

DecafClaw handles user uploads, tool-produced media (`ToolResult.media`), MCP images/audio, workspace file sharing, inline documents, and outbound image/payload budgets across Mattermost and the Web UI.

## ToolResult media & MediaHandler

Tools attach binary data (`{"type": "file", "filename": ..., "data": bytes, "content_type": ...}`) or URL references (`{"type": "url", "url": ..., "alt": ...}`) on `ToolResult.media`.

`process_tool_media` dispatches by transport (`MediaHandler` in `src/decafclaw/media.py`):
- **Mattermost (`MattermostMediaHandler`):** uploads bytes via `/api/v4/files` and attaches file IDs (supports Slack-style attachment cards via `format_attachment_card`).
- **Web UI (`LocalFileMediaHandler`):** saves bytes into `{conv_dir}/uploads/` (`attachments.py`) and attaches `media_items` descriptors (`{type: "image"|"audio"|"video"|"file", filename, content_type, path, size}`) served via `/api/workspace/...` (SVG is treated as a download rather than inline image).

MCP tool results containing image/audio payloads decode base64 into `ToolResult.media` honoring the server's MIME type.

## `file_share` & `workspace://` refs

- **`file_share(path, message?)`:** shares a workspace file (`max_file_share_bytes`, default 25 MB). Mattermost uploads it; Web UI emits a `media_items` descriptor pointing at the workspace file (inline image/audio/video preview or download link).
- **`![alt](workspace://path)`:** Mattermost extracts and uploads referenced workspace images before posting; Web UI renders in-session links.

## Web UI uploads & tools

Drag-and-drop or file-picker uploads POST multipart files to `POST /api/upload/{conv_id}`, storing them in `workspace/sessions/{session_id}/{conv_id}/uploads/`. The agent inspects conversation attachments with `list_attachments` and `get_attachment`.

## Inline documents & per-provider capabilities

`resolve_attachments` inlines images (`image/*` → `image_url`) and verified documents (`INLINE_DOCUMENT_MIME_TYPES` in `attachments.py`: `application/pdf`, `text/plain`, `text/markdown`, `text/csv`, `text/html` → `file_data`) as base64 data parts. Unsupported formats degrade to `[file: name (mime)]` (`llm/inline_documents.py`) based on each provider's `Provider.inline_document_mime_types`:

| Provider | Supported inline document types | Wire format |
|---|---|---|
| `vertex` | `application/pdf`, `text/plain`, `text/markdown`, `text/csv`, `text/html` | `inlineData` |
| `openai-responses` | `application/pdf` | `input_file` |
| `openai`, `openai-compat` | none (all degrade to text placeholder) | — |

## Image / payload budget

Outbound multimodal requests are clamped by `apply_image_budget` (`image_budget.py`) for count and serialized byte limits, evicting oldest images first with `[image omitted: provider image limit (filename)]` notices. See [Context Composer — Image / payload budget](../architecture/context-composer.md#image--payload-budget).

## Limits & storage

- `file_share` ceiling: `max_file_share_bytes` (25 MB default); HTTP uploads: `http.max_upload_bytes` (100 MB default)
- Mattermost post limits: 100 MB per file, 10 files per post (overflow splits), 7680×4320 max image dimensions
- Saved tool media files live under `{conv_dir}/uploads/` (or `workspace/media/` when saved explicitly by tools).
