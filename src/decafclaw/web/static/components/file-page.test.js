import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EditorView } from 'codemirror';
import { listenerCtx } from '@milkdown/kit';

// Milkdown needs a real contenteditable surface and contributes nothing to the
// fetch paths under test. Override only `Editor` with a recording stub — the
// rest of the kit stays real (same harness as wiki-editor.test.js). The stub
// stores the config callback so a test can drive content changes through it.
vi.mock('@milkdown/kit', async (importOriginal) => {
  const actual = /** @type {object} */ (await importOriginal());
  /** @type {{actions: unknown[], configCb?: Function, destroyCalls: number}[]} */
  const editors = [];
  const make = () => {
    const editor = {
      /** @type {unknown[]} */ actions: [],
      /** @param {unknown} fn */ action: (fn) => editor.actions.push(fn),
      /** @type {number} */ destroyCalls: 0,
      destroy: () => { editor.destroyCalls++; },
    };
    /** @type {Record<string, Function>} */
    const chainable = {
      config: (cb) => { editor.configCb = cb; return chainable; },
      use: () => chainable,
      create: async () => { editors.push(editor); return editor; },
    };
    return chainable;
  };
  return { ...actual, Editor: { make }, __editors: editors };
});

// Registers the <file-page> custom element (side effect); file-page.js pulls
// in <file-editor> and <wiki-editor> the same way.
await import('./file-page.js');

/** Editors built by the stub above, in mount order. */
const { __editors: editors } = /** @type {any} */ (await import('@milkdown/kit'));

/** Server state the fetch mock serves for `GET /api/workspace-file/*`. */
let serverFile;
/** Recorded workspace PUTs as `{url, body}`. */
let puts;
/** Recorded workspace-file GET URLs. */
let gets;
/** Response the mock returns for workspace PUTs. */
let putResponse;

const jsonResponse = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'Content-Type': 'application/json' },
});

beforeEach(() => {
  editors.length = 0;
  puts = [];
  gets = [];
  serverFile = { content: '# Hello', modified: 10, readonly: false };
  putResponse = { ok: true, modified: 11 };
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    const u = String(url);
    const method = /** @type {RequestInit | undefined} */ (init)?.method ?? 'GET';
    if (u.startsWith('/api/workspace-file/')) {
      gets.push(u);
      return jsonResponse({ ...serverFile });
    }
    if (method === 'PUT' && u.startsWith('/api/workspace/')) {
      puts.push({ url: u, body: JSON.parse(/** @type {string} */ (init?.body) ?? '{}') });
      return jsonResponse({ ...putResponse });
    }
    // Bookmarks and anything else fail open in the app; 404 keeps the mock
    // honest about which URLs a flow actually touches.
    return jsonResponse({ error: 'not found' }, 404);
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
  localStorage.clear();
});

/**
 * Mount a `file-page` and, for text kinds, wait until its initial fetch has
 * landed (`_content` adopted).
 * @param {{path: string, kind?: string, readonly?: boolean}} opts
 * @returns {Promise<any>}
 */
async function mountFilePage(opts) {
  const el = /** @type {any} */ (document.createElement('file-page'));
  el.path = opts.path;
  el.kind = opts.kind ?? 'text';
  el.readonly = opts.readonly ?? false;
  document.body.append(el);
  if ((opts.kind ?? 'text') === 'text') {
    await vi.waitFor(() => expect(el._content).toBe(serverFile.content));
  }
  return el;
}

/** @param {any} el */
function clickMarkdownToggle(el) {
  const btn = el.querySelector('.file-md-toggle-btn');
  if (!btn) throw new Error('markdown toggle button not rendered');
  /** @type {HTMLButtonElement} */ (btn).click();
}

/**
 * Mount a `file-page` already in WYSIWYG markdown mode (#2699).
 * @param {{path: string}} opts
 * @returns {Promise<any>}
 */
async function mountInMarkdownMode(opts) {
  const el = await mountFilePage(opts);
  clickMarkdownToggle(el);
  await vi.waitFor(() => expect(el._markdownMode).toBe(true));
  await vi.waitFor(() => expect(editors).toHaveLength(1));
  return el;
}

/**
 * Drive a content change through the WYSIWYG editor's markdownUpdated
 * listener — the same path Milkdown uses when the user types. The stubbed
 * Editor never invokes its config callback, so call it here with a fake ctx.
 * @param {any} editor stub editor from the mock above
 * @param {string} md new markdown
 */
function typeInto(editor, md) {
  /** @type {((ctx: unknown, next: string, prev: string) => void) | null} */
  let handler = null;
  editor.configCb({
    set: () => {},
    get: (key) => key === listenerCtx ? { markdownUpdated: cb => { handler = cb; } } : {},
  });
  if (!handler) throw new Error('markdownUpdated not registered');
  handler(null, md, '');
}

/**
 * The CodeMirror document text of a mounted <file-editor>.
 * @param {any} el file-page element
 * @returns {string}
 */
function rawEditorDoc(el) {
  const fileEd = el.querySelector('file-editor');
  if (!fileEd) throw new Error('file-editor not mounted');
  const mount = fileEd.querySelector('.cm-editor');
  if (!(mount instanceof HTMLElement)) throw new Error('CodeMirror did not mount');
  return EditorView.findFromDOM(mount).state.doc.toString();
}

describe('file-page markdown toggle visibility', () => {
  it('shows the toggle for .md files', async () => {
    const el = await mountFilePage({ path: 'note.md' });
    expect(el.querySelector('.file-md-toggle-btn')).toBeTruthy();
  });

  it('shows the toggle for .markdown files', async () => {
    const el = await mountFilePage({ path: 'docs/readme.markdown' });
    expect(el.querySelector('.file-md-toggle-btn')).toBeTruthy();
  });

  it('hides the toggle for plain text files', async () => {
    const el = await mountFilePage({ path: 'notes.txt' });
    expect(el.querySelector('.file-md-toggle-btn')).toBe(null);
  });

  it('hides the toggle for readonly files', async () => {
    serverFile.readonly = true;
    const el = await mountFilePage({ path: 'note.md', readonly: true });
    expect(el.querySelector('.file-md-toggle-btn')).toBe(null);
  });

  it('hides the toggle for binary files', async () => {
    const el = await mountFilePage({ path: 'image.png', kind: 'binary' });
    expect(el.querySelector('.file-md-toggle-btn')).toBe(null);
  });
});

describe('file-page markdown mode switching', () => {
  it('mounts <wiki-editor> on the workspace endpoint when activated', async () => {
    const el = await mountInMarkdownMode({ path: 'note.md' });
    const wikiEd = el.querySelector('wiki-editor');
    expect(wikiEd).toBeTruthy();
    expect(wikiEd.page).toBe('note.md');
    expect(wikiEd.content).toBe('# Hello');
    expect(wikiEd.modified).toBe(10);
    expect(wikiEd.saveEndpoint).toBe('/api/workspace/');
    // One toolbar, not two: the page toolbar is gone; breadcrumbs and the
    // file buttons ride inside the editor's own toolbar.
    expect(el.querySelector('.file-page-toolbar')).toBe(null);
    expect(wikiEd.querySelector('.file-bc-page')?.textContent).toBe('note.md');
    expect(wikiEd.querySelector('.file-md-toggle-btn')?.classList.contains('active')).toBe(true);
    expect(el.querySelector('file-editor')).toBe(null);
  });

  it('enters edit mode when the markdown toggle is used from view mode', async () => {
    const el = await mountFilePage({ path: 'note.md' });
    el.querySelector('.file-edit-btn').click();
    await vi.waitFor(() => expect(el._editing).toBe(false));
    clickMarkdownToggle(el);
    await vi.waitFor(() => expect(el._markdownMode).toBe(true));
    await vi.waitFor(() => expect(editors).toHaveLength(1));
    expect(el._editing).toBe(true);
    expect(el.querySelector('wiki-editor')).toBeTruthy();
  });

  it('flushes a pending raw edit and hands its text to the markdown editor', async () => {
    const el = await mountFilePage({ path: 'note.md' });
    const fileEd = el.querySelector('file-editor');
    const mount = fileEd.querySelector('.cm-editor');
    expect(mount).toBeInstanceOf(HTMLElement);
    // Insert through CodeMirror: the 800 ms debounce has not fired, so the
    // toggle must flush the edit before unmounting the editor.
    EditorView.findFromDOM(/** @type {HTMLElement} */ (mount))
      .dispatch({ changes: { from: 0, insert: 'X' } });
    clickMarkdownToggle(el);
    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].url).toBe('/api/workspace/note.md');
    expect(puts[0].body).toEqual({ content: 'X# Hello', modified: 10 });
    await vi.waitFor(() => expect(editors).toHaveLength(1));
    expect(el.querySelector('wiki-editor').content).toBe('X# Hello');
  });

  it('flushes a pending WYSIWYG edit and hands its text back to the raw editor', async () => {
    const el = await mountInMarkdownMode({ path: 'note.md' });
    typeInto(editors[0], '# Edited in WYSIWYG');
    clickMarkdownToggle(el);
    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].url).toBe('/api/workspace/note.md');
    expect(puts[0].body).toEqual({ content: '# Edited in WYSIWYG', modified: 10 });
    await vi.waitFor(() => {
      const fileEd = el.querySelector('file-editor');
      expect(fileEd?.querySelector('.cm-editor')).toBeTruthy();
    });
    // The raw editor shows the edited text, not the stale fetch-time bytes.
    expect(rawEditorDoc(el)).toBe('# Edited in WYSIWYG');
    expect(el.querySelector('wiki-editor')).toBe(null);
  });

  it('view mode shows the latest WYSIWYG text', async () => {
    const el = await mountInMarkdownMode({ path: 'note.md' });
    typeInto(editors[0], '# Typed text');
    el.querySelector('.file-edit-btn').click();
    await vi.waitFor(() => expect(el._editing).toBe(false));
    // Leaving edit mode flushed the debounce and carried the text into
    // `_content`, so the view shows what the user typed.
    expect(puts).toHaveLength(1);
    expect(puts[0].body.content).toBe('# Typed text');
    expect(el.querySelector('pre.file-page-body')?.textContent).toBe('# Typed text');
  });
});

describe('file-page markdown mode saving', () => {
  it('PUTs to the encoded workspace route and adopts the new mtime', async () => {
    const el = await mountInMarkdownMode({ path: 'my notes/todo list.md' });
    typeInto(editors[0], '# Edited');
    await el.querySelector('wiki-editor').flushSave();
    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].url).toBe('/api/workspace/my%20notes/todo%20list.md');
    expect(puts[0].body).toEqual({ content: '# Edited', modified: 10 });
    // The saved event carries the server mtime back into the page's copy.
    await vi.waitFor(() => expect(el._modified).toBe(11));
  });
});

describe('file-page turn-complete refresh', () => {
  it('adopts external content in place for a mounted <wiki-editor>', async () => {
    const el = await mountInMarkdownMode({ path: 'note.md' });
    const wikiEd = el.querySelector('wiki-editor');
    const spy = vi.spyOn(wikiEd, 'applyExternalContent');
    serverFile = { content: '# Server edit', modified: 20, readonly: false };
    window.dispatchEvent(new CustomEvent('turn-complete'));
    await vi.waitFor(() => expect(spy).toHaveBeenCalledWith('# Server edit', 20));
    expect(el._modified).toBe(20);
    expect(wikiEd.modified).toBe(20);
  });

  it('skips the refresh while the WYSIWYG editor has pending changes', async () => {
    const el = await mountInMarkdownMode({ path: 'note.md' });
    const wikiEd = el.querySelector('wiki-editor');
    const spy = vi.spyOn(wikiEd, 'applyExternalContent');
    typeInto(editors[0], '# Local edit');
    serverFile = { content: '# Server edit', modified: 20, readonly: false };
    window.dispatchEvent(new CustomEvent('turn-complete'));
    // Let any queued fetch continuations run before asserting absence.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(spy).not.toHaveBeenCalled();
    expect(wikiEd.hasPendingChanges()).toBe(true);
    expect(gets).toHaveLength(1); // only the initial mount fetch
  });
});
