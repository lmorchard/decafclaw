# Files Tab

The Files tab in the Web UI sidebar lets users browse, preview, edit, and download files inside `workspace/`.

## How it works

The Files tab talks to the `/api/workspace*` REST endpoints backed by `web/workspace_routes.py`: browsing, preview, editing, and download all stay inside the workspace trust boundary. Folders are metadata only — archives stay in place — and mutations reuse the same auth and secret protections as the rest of the API.

## Routes (`web/workspace_routes.py`)

- `GET /api/workspace`: folder listing under `workspace/` (subfolders + files)
- `POST /api/workspace`: create a new file or folder
- `GET /api/workspace/recent`: recently touched files
- `GET /api/workspace/search`: search the workspace
- `GET /api/workspace-file/{path}`: read text file content as JSON (`{content, modified, readonly}`) — the editor's read endpoint
- `GET /api/workspace/{path}`: serve file bytes (preview/download)
- `PUT /api/workspace/{path}`: save text file edits (`{content, modified}`; optional `rename_to` query renames/moves)
- `DELETE /api/workspace/{path}`: delete a workspace file

All paths are resolved against `config.workspace_path` and reject traversal outside the workspace.

## Editing modes

Text files open in an editor with debounced auto-save and mtime conflict detection. Two editors are available:

- **Raw text** (`<file-editor>`, CodeMirror 6) — the default for every text file, with per-extension syntax highlighting (`.md`, `.py`, `.json`, `.yaml`, JS/TS).
- **Markdown WYSIWYG** (`<wiki-editor>`, Milkdown) — the same rich editor Vault pages use, offered as a toolbar toggle (M↓) for `.md`/`.markdown` files. It saves through the same `PUT /api/workspace/{path}` endpoint via the editor's `SAVE_ENDPOINTS` table (`/api/workspace/` row). Switching between the two editors flushes the outgoing editor's pending save first and carries its live text into the incoming one, so no edit is lost on the swap. Note that Milkdown re-serializes markdown on save (#667), so the first save of a hand-authored file may normalize formatting.

The eye/pencil toolbar button still toggles between edit mode and a raw `<pre>` view; the markdown toggle is independent of it.

## Configuration

No bespoke config; the tab rides the `http` group's auth and origin settings — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [File Attachments](../tools/file-attachments.md)
- Tests: [`tests/test_workspace_tools.py`](../../tests/test_workspace_tools.py), [`tests/test_workspace_dirs.py`](../../tests/test_workspace_dirs.py)
