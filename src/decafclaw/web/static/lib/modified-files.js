/**
 * Derive the resources a session modified from its tool results.
 *
 * The server attaches a validated in-session link to the result of every
 * file-writing tool (`ToolResult.links`, #1829) — workspace paths for the
 * workspace write/edit tools, vault pages for the vault write/edit tools.
 * The transcript already keeps those links on completed tool rows, so the
 * client can build this list from the messages it holds — no per-session
 * manifest and no server-side state.
 */

/** @typedef {'workspace' | 'vault'} ModifiedResourceKind */
/** @typedef {'created' | 'modified'} ModifiedFileAction */
/**
 * One modified resource. `path` is the workspace-relative path for
 * `workspace` entries and the vault page name for `vault` entries.
 * @typedef {{kind: ModifiedResourceKind, path: string, action: ModifiedFileAction, timestamp: string}} ModifiedFile
 */

/**
 * Resource-writing tools, keyed by the resource kind they write and the
 * action a row reports. A write is the only tool that may create a resource;
 * the rest update an existing one. The tool's kind also gates its links, so
 * a workspace tool row never contributes a vault page and vice versa.
 * @type {Record<string, {kind: ModifiedResourceKind, action: ModifiedFileAction}>}
 */
const MODIFIED_FILE_TOOLS = {
  workspace_write: { kind: 'workspace', action: 'created' },
  workspace_edit: { kind: 'workspace', action: 'modified' },
  workspace_append: { kind: 'workspace', action: 'modified' },
  workspace_insert: { kind: 'workspace', action: 'modified' },
  workspace_replace_lines: { kind: 'workspace', action: 'modified' },
  vault_write: { kind: 'vault', action: 'created' },
  vault_edit: { kind: 'vault', action: 'modified' },
  vault_append: { kind: 'vault', action: 'modified' },
};

/**
 * The resource a validated link points at, or null when the link does not
 * carry the kind the tool writes (a workspace tool row never contributes a
 * vault page, and vice versa) or lacks a usable path/page.
 * @param {{kind?: string, path?: string, page?: string}} link
 * @param {ModifiedResourceKind} kind
 * @returns {string | null} the workspace path or vault page name
 */
function linkTarget(link, kind) {
  if (!link || link.kind !== kind) return null;
  if (kind === 'workspace' && typeof link.path === 'string' && link.path) return link.path;
  if (kind === 'vault' && typeof link.page === 'string' && link.page) return link.page;
  return null;
}

/**
 * One row per unique resource, carrying the last touch's action and
 * timestamp. Most recently touched resources come first; missing timestamps
 * sort last. The panel groups the flat list by `kind` into its sections.
 * @param {Array<{role?: string, tool?: string, timestamp?: string, links?: Array<{kind?: string, path?: string, page?: string}>}>} messages
 * @returns {ModifiedFile[]}
 */
export function deriveModifiedFiles(messages) {
  /** @type {Map<string, {file: ModifiedFile, order: number}>} */
  const byPath = new Map();
  if (!Array.isArray(messages)) return [];

  messages.forEach((msg, order) => {
    if (msg?.role !== 'tool' || !msg.tool || !Array.isArray(msg.links)) return;
    const spec = MODIFIED_FILE_TOOLS[msg.tool];
    if (!spec) return;
    for (const link of msg.links) {
      const path = linkTarget(link, spec.kind);
      if (!path) continue;
      // A later touch replaces the earlier row: last-touch time and action win.
      // Once a resource has been touched in this session, any further touch
      // is a modification — even another full write — so a rewrite does not
      // relabel the resource as newly created. The kind stays in the key so a
      // workspace path and a vault page of the same name are distinct rows.
      const key = `${spec.kind}:${path}`;
      const previous = byPath.get(key);
      byPath.set(key, {
        file: {
          kind: spec.kind,
          path,
          action: previous ? 'modified' : spec.action,
          timestamp: msg.timestamp || '',
        },
        order,
      });
    }
  });

  return [...byPath.values()]
    .sort((a, b) => {
      const at = Date.parse(a.file.timestamp);
      const bt = Date.parse(b.file.timestamp);
      if (Number.isNaN(at) && Number.isNaN(bt)) return a.order - b.order;
      if (Number.isNaN(at)) return 1;
      if (Number.isNaN(bt)) return -1;
      if (bt !== at) return bt - at;
      return a.order - b.order;
    })
    .map(({ file }) => file);
}
