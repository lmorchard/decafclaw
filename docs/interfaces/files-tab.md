# Files Tab

The Files tab in the Web UI sidebar lets users browse, preview, edit, upload, and download files inside `workspace/`.

## How it works

The Files tab talks to the `/api/workspace/*` REST endpoints backed by `web/workspace_routes.py`: browsing, preview, editing, upload, and download all stay inside the workspace trust boundary. Folders are metadata only — archives stay in place — and mutations reuse the same auth and secret protections as the rest of the API.

## Routes (`web/workspace_routes.py`)

- `GET /api/workspace/tree`: directory tree under `workspace/`
- `GET /api/workspace/file?path=...`: read file content or binary download
- `PUT /api/workspace/file`: save text file edits
- `POST /api/workspace/upload`: multipart file upload
- `DELETE /api/workspace/file?path=...`: delete a workspace file

All paths are resolved against `config.workspace_path` and reject traversal outside the workspace.

## Configuration

No bespoke config; the tab rides the `http` group's auth and origin settings — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [File Attachments](../tools/file-attachments.md)
- Tests: [`tests/test_workspace_tools.py`](../../tests/test_workspace_tools.py), [`tests/test_workspace_dirs.py`](../../tests/test_workspace_dirs.py)
