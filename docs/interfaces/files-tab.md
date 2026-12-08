# Files Tab

The **Files** tab in the web UI sidebar browses, views, and edits the agent's workspace (`config.workspace_path`) — skill sources, scratch notes, schedule state, logs, and sidecars.

## Capabilities

- Browse folders with breadcrumbs; **Recent** view shows the 50 most recently modified files
- Search file names and paths (case-insensitive substring over the workspace index; contents are not indexed)
- Edit text files in CodeMirror 6 (debounced 800 ms auto-save, `Ctrl/Cmd+S` force-save, optimistic concurrency via `modified` mtime)
- View images inline; download binaries
- Rename/move and delete files (auto-creates destination parents; prunes empty parent folders)
- Show/hide dotfiles (`localStorage`) and pin **Bookmarks** (`data/{agent_id}/bookmarks.json`, shared with Vault via `lib/bookmarks-store.js`)
- Auto-refreshes on `workspace-file-deleted` and on `turn-complete` when the Files tab is active

## Permission model & file kinds

`src/decafclaw/web/workspace_paths.py` enforces five layers in order:
1. **Path escape → 404:** `resolve_contained()` rejects `../` and symlink escapes.
2. **Secret → 403 on content/mutations, lock icon in listings:** basename matches `*.env`, `*credentials*`, `*.key`.
3. **Readonly → 403 on mutations, GET allowed:** `conversations/*.jsonl`, `*.db`, `*.db-wal`, `*.db-shm`, `.last_run`, `.schedule_last_run/*`.
4. **Binary / unknown → 415 on editor JSON / PUT; GET raw allowed:** extensions outside `TEXT_EXTENSIONS` and `IMAGE_EXTENSIONS` are 8 KiB sniffed for NUL / UTF-8.
5. **Text → editable** in CodeMirror 6 (Markdown, Python, JSON, YAML, JS/TS syntax packs + dynamic theme/palette `--cm-*` tokens).

Save conflicts (`409` on mtime drift > 1 ms) trigger a `<file-page>` refetch and editor remount. `<file-editor>` queues at most one in-flight `PUT` at a time.

## REST API

All routes require session cookie auth (`src/decafclaw/web/workspace_routes.py`, used via the generated browser client):

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/workspace?folder={path}` | Folder listing (`{folder, folders, files}`) |
| `GET` | `/api/workspace/recent` | 50 most recent files |
| `GET` | `/api/workspace/search?q=&limit=` | Path-only search (`{results, complete}`) |
| `GET` | `/api/workspace/{path}` | Raw bytes (images inline; others attachment) |
| `GET` | `/api/workspace-file/{path}` | Editor JSON (`{content, modified, readonly}`) |
| `PUT` | `/api/workspace/{path}` | Save text (`{content, modified}`) or rename (`?rename_to=...`) |
| `DELETE` | `/api/workspace/{path}` | Delete file or empty folder |
| `POST` | `/api/workspace` | Create file or folder (`{type, path, content?}`) |
| `GET`/`POST`/`DELETE` | `/api/bookmarks` | List, upsert, or delete bookmarks |

## Key files

- Frontend: `components/files-sidebar.js`, `components/file-page.js`, `components/file-editor.js`, `lib/bookmarks-store.js`, `codemirror-entry.js`
- Backend: `src/decafclaw/web/workspace_routes.py`, `workspace_paths.py`, `bookmarks.py`
- Config: `config.workspace_path` ([Web UI](web-ui.md))
