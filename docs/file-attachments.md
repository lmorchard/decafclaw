# File Attachments & Rich Media

DecafClaw handles files, images, and rich media across all transports — uploaded by the user (web UI, Mattermost) or produced by tools (MCP images/audio, workspace file refs, `file_share`).

## How it works

### ToolResult

Tool execution returns a `ToolResult` containing text (for LLM history) and optional media attachments:

```python
@dataclass
class ToolResult:
    text: str                    # Goes into conversation history
    media: list[dict] = []       # Files to upload/attach
    media_items: list[dict] = [] # Serializable render descriptors (in-place channels)
```

Media items can be:
- **File data**: `{"type": "file", "filename": "chart.png", "data": bytes, "content_type": "image/png"}`
- **URL reference**: `{"type": "url", "url": "https://...", "alt": "description"}`

`process_tool_media` handles `media` per tool call. Uploading channels
(Mattermost) get opaque file ids. Channels that render in place (web, terminal)
save the bytes into the conversation's `uploads/` directory and record a
descriptor on `media_items`:

```python
{"type": "image" | "audio" | "video" | "file", "filename": str,
 "content_type": str, "path": str, "size": int}
```

`path` is workspace-relative, so the web client can resolve it through
`/api/workspace/...`. `type` is `image` for inline-safe image types (SVG is
served as a download), `audio` and `video` for embeddable media, and `file` for
everything else. Raw `media` bytes never travel on a transport payload.

If the save fails, the failure is appended to the tool result text as
`[error: could not share <filename>: ...]` instead of being silently dropped.

### MediaHandler

A thin abstraction for channel-specific media operations:

| Method | Mattermost | Terminal |
|--------|-----------|---------|
| `upload_file` | POST /api/v4/files | Save to workspace/media/ |
| `send_with_media` | Post with file_ids | N/A |
| `format_image_url` | Markdown syntax | Markdown syntax |
| `format_attachment_card` | Slack-style card | Text representation |

## MCP Image/Audio

When MCP tools return image or audio content, the binary data is decoded from base64 and attached as media. In Mattermost, images appear as thumbnails in the message; audio files appear as downloads.

The content type from the MCP server is honored (e.g., `image/jpeg`, `audio/mp3`), with fallbacks to `image/png` and `audio/wav`.

## file_share Tool

The agent can share workspace files as attachments:

```
file_share(path="report.json", message="Here's the analysis")
```

- Reads from workspace (sandboxed, same as workspace_read)
- Content type guessed from file extension
- In Mattermost: uploaded and attached to the message (the bytes are kept only
  for uploading channels)
- In the web UI: a `media_items` descriptor points at the original workspace
  file. Images, audio, and video embed inline; every item has a view link that
  opens the Files-tab editor and a download link through `/api/workspace/...`;
  other files render as a labelled download row with filename and size (#2044,
  #1813)
- In terminal: prints the file path
- Refuses files larger than `max_file_share_bytes` (top-level Config, default
  25 MB) with an explicit error instead of an unbounded read

## Workspace Image References

The agent can reference workspace images in its response using markdown syntax:

```markdown
Here's the chart: ![chart](workspace://charts/daily.png)
```

Before posting to Mattermost:
1. `workspace://` references are detected and stripped from the text
2. Referenced files are read from workspace and uploaded
3. Files are attached to the message as thumbnails

Public URLs (`![alt](https://...)`) are left as-is — Mattermost renders them inline natively.

## Message Attachment Cards

For structured rich responses with images from public URLs, Mattermost supports Slack-style attachment cards:

```json
{
  "props": {
    "attachments": [{
      "title": "Weather Report",
      "text": "Current conditions",
      "image_url": "https://example.com/weather-map.png",
      "thumb_url": "https://example.com/weather-icon.png"
    }]
  }
}
```

The `MediaHandler.format_attachment_card` method builds these structures.

## Web UI uploads

The web UI supports drag-and-drop file uploads in the chat input. Files are sent to `POST /api/upload/{conv_id}` and stored in `data/{agent_id}/workspace/conversations/{conv_id}/uploads/` — see `attachments.py`. Uploaded files appear inline as message attachments, and tools like `list_attachments` and `get_attachment` let the agent read them.

Supported content types include images (shown inline), documents, and arbitrary binaries (linked for download).

## Inline documents and per-provider capabilities (#2255, #2259)

When a conversation turn is assembled for an LLM call, `resolve_attachments`
inlines two kinds of attachment payloads as base64 data in the request body:

- **Images** (`image/*`) become `image_url` parts.
- **Verified documents** become `file_data` parts — mime type, data URI, and
  filename — instead of the old text placeholder.

The document candidate set is `decafclaw.attachments.INLINE_DOCUMENT_MIME_TYPES`
and is deliberately narrow: `application/pdf` (a one-page PDF round-tripped
through Gemini returned its printed text verbatim, #2255) plus the `text/*`
formats verified readable the same way — `text/plain`, `text/markdown`,
`text/csv`, `text/html` (#2259). Extending it requires evidence a model reads
the format; `application/json`, OOXML (`docx`/`xlsx`/`pptx`), and
`audio/*`/`video/*` are explicitly out. Everything else still resolves to the
`[file: name (mime)]` text placeholder.

The candidate set is only the pool — each provider declares the subset it can
actually represent via `Provider.inline_document_mime_types`
(`decafclaw.llm.types`), and request translation degrades `file_data` parts
outside that subset to the same text placeholder rather than sending a payload
type the endpoint may reject with HTTP 400:

| Provider | Declared inline document MIME types | Wire form |
| -------- | ----------------------------------- | --------- |
| Vertex (`vertex`) | every verified format | `inlineData` |
| OpenAI Responses (`openai-responses`) | `application/pdf` | `input_file` |
| OpenAI / OpenAI-compatible (`openai`, `openai-compat`) | none — all documents degrade | n/a (no representation for `file_data` on chat-completions endpoints) |

The text/* formats are verified on Vertex `inlineData` only, so they degrade
on the OpenAI-family providers until verified there. The shared degradation
lives in `decafclaw.llm.inline_documents` and preserves list identity when
nothing degrades, keeping the prompt-cache prefix intact.

Inline payloads (images and documents alike) count toward the outbound
request budget — see the image budget section below.

## Image budget on the outbound request (#1143)

When a turn's history is assembled for an LLM call, `resolve_attachments` inlines every image as a base64 data-URL. Many individually-small images can still collectively exceed a provider's image-count or request-body limit, so `apply_image_budget` (see [context-composer.md#image--payload-budget-1143](context-composer.md)) clamps them before submission: a provider-aware count clamp, then a byte clamp that protects the most recent images and evicts older ones oldest-first. Evicted images become readable omission notices (`[image omitted: provider image limit (filename)]`); the stored files and archive entries are never modified. Models with `supports_vision: false` get every image turned into a notice.

## debug_context attachments

The `debug_context` tool uploads the full JSON context and system prompt as file attachments in Mattermost, making it easy to inspect the full LLM context without reading workspace files.

## Limits

- Max `file_share` size: `max_file_share_bytes` (default 25 MB)
- Max file size: 100MB (Mattermost default, configurable by admin)
- Max files per post: 10 (overflow automatically splits into continuation posts)
- Max image dimensions: 7680x4320

## Media storage

Media files are saved to `workspace/media/` and paths are surfaced in tool results:

```
Here's the analysis
[file saved: media/chart.png]
[file saved: media/report.json]
```
