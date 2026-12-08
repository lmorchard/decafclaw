# Files Tab

The Files tab in the Web UI sidebar lets users browse, preview, edit, upload, and download files inside `workspace/`.

## Routes (`web/workspace_routes.py`)

- `GET /api/workspace/tree`: directory tree under `workspace/`
- `GET /api/workspace/file?path=...`: read file content or binary download
- `PUT /api/workspace/file`: save text file edits
- `POST /api/workspace/upload`: multipart file upload
- `DELETE /api/workspace/file?path=...`: delete a workspace file

All paths are resolved against `config.workspace_path` and reject traversal outside the workspace.
