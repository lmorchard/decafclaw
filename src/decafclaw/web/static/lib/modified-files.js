/**
 * Derive the files a session modified from its tool results.
 *
 * The server attaches a validated workspace link to the result of every
 * file-writing tool (`ToolResult.links`, #1829). The transcript already keeps
 * those links on completed tool rows, so the client can build this list from
 * the messages it holds — no per-session manifest and no server-side state.
 */

/** @typedef {'created' | 'modified'} ModifiedFileAction */
/** @typedef {{path: string, action: ModifiedFileAction, timestamp: string}} ModifiedFile */

/**
 * File-writing tools, keyed by the action a row reports. A write is the only
 * tool that may create a file; the rest update an existing file.
 * @type {Record<string, ModifiedFileAction>}
 */
const MODIFIED_FILE_TOOLS = {
  workspace_write: 'created',
  workspace_edit: 'modified',
  workspace_append: 'modified',
  workspace_insert: 'modified',
  workspace_replace_lines: 'modified',
};

/**
 * One row per unique path, carrying the last touch's action and timestamp.
 * Most recently touched files come first; missing timestamps sort last.
 * @param {Array<{role?: string, tool?: string, timestamp?: string, links?: Array<{kind?: string, path?: string}>}>} messages
 * @returns {ModifiedFile[]}
 */
export function deriveModifiedFiles(messages) {
  /** @type {Map<string, {file: ModifiedFile, order: number}>} */
  const byPath = new Map();
  if (!Array.isArray(messages)) return [];

  messages.forEach((msg, order) => {
    if (msg?.role !== 'tool' || !msg.tool || !Array.isArray(msg.links)) return;
    const action = MODIFIED_FILE_TOOLS[msg.tool];
    if (!action) return;
    for (const link of msg.links) {
      if (link?.kind !== 'workspace' || typeof link.path !== 'string' || !link.path) continue;
      // A later touch replaces the earlier row: last-touch time and action win.
      // Once a path has been touched in this session, any further touch is a
      // modification — even another full `workspace_write` — so a rewrite does
      // not relabel the file as newly created.
      const previous = byPath.get(link.path);
      byPath.set(link.path, {
        file: {
          path: link.path,
          action: previous ? 'modified' : action,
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
