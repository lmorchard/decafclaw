/**
 * Wiki editor — WYSIWYG markdown editor wrapping Milkdown with auto-save.
 *
 * Properties:
 *   page (String) — page name for API path
 *   content (String) — initial markdown
 *   modified (Number) — file mtime for conflict detection
 *   saveEndpoint (String) — API prefix, default '/api/vault/'. Used by every
 *     request the editor makes — save, force-save, and conflict reload. A host
 *     that sets it must serve GET and PUT at `{saveEndpoint}{page}`; see
 *     docs/interfaces/web-ui.md for the shared request/response contract.
 *
 * Behavior:
 *   Dispatches a 'close' CustomEvent when the public close() method is called.
 *   Note: This component does not render a Done/Close button; closing is controlled
 *   by the host application.
 *
 *   A plain click on a [[wiki-link]] in the editor navigates to the target
 *   page (dispatches 'wiki-navigate'). Alt/Option+click opens a small
 *   popover (portaled to document.body) with a link that navigates to the
 *   target and editable Target and Display fields; Apply commits both via a
 *   ProseMirror transaction, Cancel/Escape/outside-click discard.
 *
 *   A click on a standard markdown link ([text](url)) opens its target in a
 *   new tab (window.open with noopener/noreferrer); ProseMirror's
 *   contenteditable would otherwise swallow the click.
 */

import { LitElement, html, nothing, render } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import {
  Editor, rootCtx, defaultValueCtx, editorViewCtx,
  commonmark, gfm, history, listener, listenerCtx, clipboard,
  callCommand, getMarkdown, replaceAll,
  toggleStrongCommand, toggleEmphasisCommand, toggleStrikethroughCommand,
  toggleInlineCodeCommand, createCodeBlockCommand,
  wrapInBulletListCommand, wrapInOrderedListCommand, wrapInBlockquoteCommand,
  wrapInHeadingCommand, insertHrCommand,
} from '@milkdown/kit';
import { wikiLinkPlugin } from '../lib/milkdown-wiki-link.js';

/**
 * @typedef {Object} ToolbarItem
 * @property {string} label
 * @property {string} title
 * @property {*} cmd
 */

/** @type {Array<ToolbarItem | null>} */
const TOOLBAR = [
  { label: 'B', title: 'Bold', cmd: toggleStrongCommand },
  { label: 'I', title: 'Italic', cmd: toggleEmphasisCommand },
  { label: 'S', title: 'Strikethrough', cmd: toggleStrikethroughCommand },
  null,
  { label: 'H', title: 'Heading', cmd: wrapInHeadingCommand },
  { label: '\u2022', title: 'Bullet List', cmd: wrapInBulletListCommand },
  { label: '1.', title: 'Ordered List', cmd: wrapInOrderedListCommand },
  null,
  { label: '`', title: 'Inline Code', cmd: toggleInlineCodeCommand },
  { label: '```', title: 'Code Block', cmd: createCodeBlockCommand },
  { label: '>', title: 'Blockquote', cmd: wrapInBlockquoteCommand },
  { label: '\u2014', title: 'Horizontal Rule', cmd: insertHrCommand },
];

const STATUS_LABELS = /** @type {Record<string, string>} */ ({
  idle: '',
  editing: 'Editing...',
  saving: 'Saving...',
  saved: 'Saved',
  error: 'Error',
  conflict: 'Conflict',
});

/** @typedef {'/api/vault/'|'/api/config/files/'|'/api/schedules/'|'/api/workspace/'} EditorSaveEndpoint */

/** A page's content and mtime, normalized across endpoints. @typedef {{content: string, modified: number}} SavedContent */

/**
 * One row of {@link SAVE_ENDPOINTS}: how to fetch a page (normalizing the
 * endpoint's differing body/mtime fields into one shape), how to write it, and
 * how to read the new mtime back from a write response. The generated client
 * returns a different response type per endpoint, so `put`/`extractModified`
 * are typed loosely and only the fields we read are touched.
 * @typedef {{
 *   get: (page: string) => Promise<SavedContent>,
 *   put: (page: string, body: {content: string, modified?: number}) => Promise<any>,
 *   extractModified: (data: any) => number,
 * }} EndpointRow */

/**
 * Per-endpoint request table. `#save`, `#forceSave`, and `#reload` dispatch
 * through this instead of branching per endpoint, so adding an endpoint is one
 * row. Keyed by the `saveEndpoint` prefix; unknown prefixes fall back to
 * schedules (see {@link endpointFor}). Exported so tests can register a
 * synthetic endpoint and prove the table scales.
 * @type {Record<string, EndpointRow>}
 */
export const SAVE_ENDPOINTS = {
  '/api/vault/': {
    get: async (/** @type {string} */ page) => {
      const data = await DefaultService.vaultReadApiVaultPageGet(page);
      return { content: data.body, modified: data.modified };
    },
    put: (/** @type {string} */ page, /** @type {{content: string, modified?: number}} */ body) =>
      DefaultService.vaultWriteApiVaultPagePut(page, body),
    extractModified: (/** @type {any} */ data) => data.modified ?? 0,
  },
  '/api/config/files/': {
    get: async (/** @type {string} */ page) => {
      const data = await DefaultService.configReadFileApiConfigFilesPathGet(page);
      return { content: data.content, modified: data.modified ?? 0 };
    },
    put: (/** @type {string} */ page, /** @type {{content: string, modified?: number}} */ body) =>
      DefaultService.configWriteFileApiConfigFilesPathPut(page, body),
    extractModified: (/** @type {any} */ data) => data.modified ?? 0,
  },
  '/api/schedules/': {
    get: async (/** @type {string} */ page) => {
      const data = await DefaultService.schedulesGetApiSchedulesNameGet(page);
      return { content: data.body, modified: data.modified };
    },
    put: (/** @type {string} */ page, /** @type {{content: string, modified?: number}} */ body) =>
      DefaultService.schedulesUpdateApiSchedulesNamePut(page, body),
    extractModified: (/** @type {any} */ data) => data.modified ?? 0,
  },
  '/api/workspace/': {
    get: async (/** @type {string} */ page) => {
      const data = await DefaultService.workspaceReadJsonApiWorkspaceFilePathGet(page);
      return { content: data.content ?? '', modified: data.modified ?? 0 };
    },
    put: (/** @type {string} */ page, /** @type {{content: string, modified?: number}} */ body) =>
      DefaultService.workspaceWriteApiWorkspacePathPut(page, undefined, body),
    extractModified: (/** @type {any} */ data) => data.modified ?? 0,
  },
};

/**
 * Resolve the endpoint table row for `saveEndpoint`. Unknown prefixes fall back
 * to schedules, matching the pre-table `else` branch (only the three known
 * prefixes are ever set by a host).
 * @param {string} saveEndpoint
 */
function endpointFor(saveEndpoint) {
  return SAVE_ENDPOINTS[saveEndpoint] ?? SAVE_ENDPOINTS['/api/schedules/'];
}

// ── Wiki-link edit popover ─────────────────────────────────────────────

/** Popover size assumptions, for viewport clamping (see #openLinkEdit). */
const LINK_EDIT_WIDTH = 380;
const LINK_EDIT_ESTIMATED_HEIGHT = 220;
const LINK_EDIT_GAP = 6;
const LINK_EDIT_MARGIN = 8;

/**
 * Find the contiguous span of inline nodes carrying the wiki_link mark that
 * contains `pos`. A marked run may span several text nodes (nested marks
 * split it), so the span extends across adjacent marked nodes in both
 * directions — transitive, so clicking any run of a multi-run link yields
 * the whole run.
 * @param {any} doc ProseMirror document
 * @param {number} pos position at or inside the marked run
 * @returns {{from: number, to: number} | null}
 */
function findWikiLinkSpan(doc, pos) {
  /** @type {{from: number, to: number}[]} */
  const runs = [];
  doc.descendants((/** @type {any} */ node, /** @type {number} */ nodePos) => {
    if (node.isInline && node.marks.some((/** @type {any} */ m) => m.type.name === 'wiki_link')) {
      runs.push({ from: nodePos, to: nodePos + node.nodeSize });
    }
  });
  let i = -1;
  for (let k = 0; k < runs.length; k++) {
    if (runs[k].from <= pos && pos <= runs[k].to) {
      i = k;
      break;
    }
  }
  if (i < 0) return null;
  let from = runs[i].from;
  let to = runs[i].to;
  for (let k = i + 1; k < runs.length && runs[k].from === to; k++) to = runs[k].to;
  for (let k = i - 1; k >= 0 && runs[k].to === from; k--) from = runs[k].from;
  return { from, to };
}

/**
 * @typedef {Object} LinkEditState
 * @property {number} from — marked span start in the doc
 * @property {number} to — marked span end in the doc
 * @property {number} left — popover fixed x (px)
 * @property {number} top — popover fixed y (px)
 * @property {string} target — Target field value; mutated in place on input
 * @property {string} display — Display field value; mutated in place on input
 * @property {string} initTarget — target when the popover opened
 * @property {string} initDisplay — display text when the popover opened
 */

export class WikiEditor extends LitElement {
  static properties = {
    page: { type: String },
    content: { type: String },
    modified: { type: Number },
    saveEndpoint: { type: String, attribute: 'save-endpoint' },
    /** Extra template content rendered at the right end of the toolbar */
    toolbarExtra: { attribute: false },
    /** Template content rendered at the left of the toolbar (replaces format buttons) */
    toolbarLeft: { attribute: false },
    /** Template content rendered just below the toolbar (e.g. the metadata panel) */
    toolbarPanel: { attribute: false },
    _status: { state: true },
    _error: { state: true },
    /** Wiki-link edit popover model; null when the popover is closed. */
    _linkEdit: { state: true },
  };

  /** @type {import('@milkdown/kit').Editor | null} */
  #editor = null;
  /** @type {ReturnType<typeof setTimeout> | null} */
  #saveTimer = null;
  /**
   * The save loop currently running, or null. While a PUT is open its
   * response still carries the new mtime, so a second PUT sent now would
   * reuse the pre-save `modified` snapshot and earn a spurious 409 (#1767).
   * @type {Promise<void> | null}
   */
  #inFlight = null;
  /** A save was requested while one was already in flight. @type {boolean} */
  #pendingSave = false;
  /** @type {string} */
  #lastSavedContent = '';
  /** @type {string} */
  #currentMarkdown = '';
  /** The <a> element the open popover edits, or null. */
  #linkEditLink = /** @type {HTMLElement | null} */ (null);
  /**
   * Document-level outside-click handler while the popover is open.
   * @type {(e: MouseEvent) => void}
   */
  #onLinkEditDocClick = (/** @type {MouseEvent} */ e) => {
    if (!this._linkEdit) return;
    /** @type {Element | null} */
    const t = /** @type {Element | null} */ (e.target);
    if (t?.closest('.wiki-link-popover')) return;
    // An Alt/Option+click on the very link being edited keeps the popover
    // open — through closest() so nested elements inside the link also
    // count. A plain click closes it; the editor's own handler then
    // navigates.
    if (e.altKey && this.#linkEditLink && t?.closest('a.wiki-link') === this.#linkEditLink) return;
    this.#closeLinkEdit();
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.page = '';
    this.content = '';
    /** @type {number} */ this.modified = 0;
    /** @type {EditorSaveEndpoint} */ this.saveEndpoint = '/api/vault/';
    /** @type {import('lit').TemplateResult|null} Extra content for toolbar right side */
    this.toolbarExtra = null;
    /** @type {import('lit').TemplateResult|null} Content for toolbar left side (replaces format buttons) */
    this.toolbarLeft = null;
    /** @type {import('lit').TemplateResult|null} Content rendered just below the toolbar */
    this.toolbarPanel = null;
    /** @type {'idle'|'editing'|'saving'|'saved'|'error'|'conflict'} */
    this._status = 'idle';
    /** @type {string} */ this._error = '';
    /** @type {LinkEditState | null} */
    this._linkEdit = null;
    /** @type {HTMLElement | null} */
    this._popoverMount = null;
  }

  connectedCallback() {
    super.connectedCallback();
    // Body-level mount so the popover escapes the side panel's overflow and
    // any transformed ancestor (a transform would become the containing
    // block for position:fixed). Mirrors context-inspector.js (#1057).
    if (!this._popoverMount) {
      this._popoverMount = document.createElement('div');
      this._popoverMount.className = 'wiki-link-popover-mount';
      document.body.appendChild(this._popoverMount);
    }
  }

  async firstUpdated() {
    const root = this.querySelector('.milkdown-root');
    if (!root) return;

    this.#editor = await Editor.make()
      .config(ctx => {
        ctx.set(rootCtx, root);
        ctx.set(defaultValueCtx, this.content || '');
        ctx.get(listenerCtx).markdownUpdated((_ctx, md, prev) => {
          if (md !== prev) this.#onContentChange(md);
        });
      })
      .use(commonmark)
      .use(gfm)
      .use(history)
      .use(listener)
      .use(clipboard)
      .use(wikiLinkPlugin)
      .create();

    this.#lastSavedContent = this.content || '';
    this.#currentMarkdown = this.content || '';

    this.addEventListener('keydown', async (/** @type {KeyboardEvent} */ e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 's') {
        e.preventDefault();
        await this.flushSave();
      }
    });

    // A plain click on a wiki link navigates to the target page; Alt/Option+click
    // opens the edit popover. Every current host sits inside #wiki-main, which
    // the document-level .wiki-link interceptor in app.js already skips;
    // preventDefault/stopPropagation keep the editor self-contained so a
    // future host placed outside #wiki-main cannot navigate on plain click
    // or open a new tab.
    root.addEventListener('click', (/** @type {MouseEvent} */ e) => {
      const link = /** @type {HTMLElement | null} */ (/** @type {HTMLElement} */ (e.target).closest('a.wiki-link'));
      if (!link) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.altKey) {
        this.#openLinkEdit(link);
        return;
      }
      this.#closeLinkEdit();
      // A plain [[text]] link carries no data-wiki-page; the target is the
      // text itself.
      const page = link.getAttribute('data-wiki-page') || link.textContent?.trim() || '';
      if (!page) return;
      this.dispatchEvent(new CustomEvent('wiki-navigate', {
        detail: { page },
        bubbles: true,
        composed: true,
      }));
    });

    // A click on a standard markdown link opens its target in a new tab
    // (#2195). ProseMirror's contenteditable swallows anchor activation —
    // without this interception the link is dead — so preventDefault/
    // stopPropagation keep the editor self-contained, mirroring the
    // wiki-link handler above. Wiki links carry no href, so the two
    // selectors never overlap.
    root.addEventListener('click', (/** @type {MouseEvent} */ e) => {
      const link = /** @type {HTMLAnchorElement | null} */ (
        /** @type {HTMLElement} */ (e.target).closest('a[href]:not(.wiki-link)')
      );
      if (!link) return;
      e.preventDefault();
      e.stopPropagation();
      window.open(link.href, '_blank', 'noopener,noreferrer');
    });

    this.querySelector('.milkdown-root')?.addEventListener('focusout', async (/** @type {FocusEvent} */ e) => {
      if (!this.contains(/** @type {Node|null} */(e.relatedTarget))) {
        await this.flushSave();
      }
    });
  }

  async disconnectedCallback() {
    super.disconnectedCallback();
    this.#closeLinkEdit();
    if (this._popoverMount) {
      render(nothing, this._popoverMount);
      this._popoverMount.remove();
      this._popoverMount = null;
    }
    // Await the flush so an in-flight PUT settles before destroy(); destroying
    // mid-save would race the request against a torn-down editor.
    await this.flushSave();
    if (this.#editor) {
      this.#editor.destroy();
      this.#editor = null;
    }
  }

  updated(changed) {
    if (this._popoverMount) {
      render(this._linkEdit ? this.#linkEditPopover() : nothing, this._popoverMount);
    }
    if (changed.has('_linkEdit') && this._linkEdit) {
      // Popover (re)rendered — move focus to the Target field and select
      // its text, so typing replaces it. (select() alone does not focus.)
      /** @type {HTMLInputElement | null} */
      const input = /** @type {HTMLInputElement | null} */ (
        this._popoverMount?.querySelector('input[data-field="target"]')
      );
      input?.focus();
      input?.select();
    }
  }

  /** @param {string} md */
  #onContentChange(md) {
    this.#currentMarkdown = md;
    // The document changed under an open link editor — the captured span is
    // now stale, so drop the edit rather than apply it to a shifted or
    // out-of-bounds range.
    if (this._linkEdit !== null) this.#closeLinkEdit();
    // Don't resume auto-save while in conflict state — user must resolve first
    if (this._status === 'conflict') return;
    this._status = 'editing';
    this.#scheduleSave();
  }

  #scheduleSave() {
    // Don't schedule auto-save while in conflict state
    if (this._status === 'conflict') return;
    if (this.#saveTimer != null) clearTimeout(this.#saveTimer);
    this.#saveTimer = setTimeout(() => this.#save(), 1000);
  }

  async #save() {
    this.#saveTimer = null;
    if (this.#inFlight) {
      this.#pendingSave = true;
      return this.#inFlight;
    }
    const run = this.#runSaveLoop();
    this.#inFlight = run;
    return run;
  }

  /**
   * Serialize saves: at most one PUT is open at a time. A save requested
   * while one is in flight runs after it, so the follow-up PUT carries the
   * mtime the first response returned instead of the stale snapshot.
   */
  async #runSaveLoop() {
    try {
      do {
        this.#pendingSave = false;
        await this.#performSave();
      } while (
        this.#pendingSave
        && this._status !== 'conflict'
        && this._status !== 'error'
      );
    } finally {
      this.#inFlight = null;
    }
  }

  async #performSave() {
    const content = this.#currentMarkdown;
    if (content === this.#lastSavedContent) {
      if (this._status === 'editing') this._status = 'idle';
      return;
    }

    const endpoint = endpointFor(this.saveEndpoint);
    this._status = 'saving';
    try {
      const data = await endpoint.put(this.page, { content, modified: this.modified });
      const newModified = endpoint.extractModified(data);
      this.modified = newModified;
      this.#lastSavedContent = content;
      this._status = 'saved';
      this._error = '';
      this.dispatchEvent(new CustomEvent('saved', {
        detail: { modified: newModified, page: this.page },
        bubbles: true,
        composed: true,
      }));
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        this._status = 'conflict';
        this._error = 'Page was modified externally.';
      } else if (error instanceof ApiError) {
        this._status = 'error';
        this._error = `Save failed (${error.status})`;
      } else {
        this._status = 'error';
        this._error = 'Save failed (network error)';
      }
    }
  }

  /** Flush any pending save immediately. Returns a promise that resolves when done. */
  async flushSave() {
    if (this.#saveTimer != null) {
      clearTimeout(this.#saveTimer);
      this.#saveTimer = null;
    }
    // An in-flight save may already be writing the latest content; wait for
    // it (and any queued follow-up) before deciding whether another is due.
    if (this.#inFlight) await this.#inFlight;
    if (this.#currentMarkdown !== this.#lastSavedContent) {
      await this.#save();
    }
  }

  /**
   * Public: true if the editor holds content the server has not acknowledged
   * yet, or a save/conflict is unresolved. Hosts use this to avoid clobbering
   * local edits when refreshing after an external change.
   */
  hasPendingChanges() {
    if (this.#saveTimer != null || this.#inFlight != null || this.#pendingSave) return true;
    if (this._status === 'saving' || this._status === 'conflict') return true;
    return this.#currentMarkdown !== this.#lastSavedContent;
  }

  /**
   * Public: the current document markdown, including edits the save loop has
   * not acknowledged yet. Hosts use this when handing content back to a raw
   * editor (e.g. file-page switching out of markdown mode, #2699), where the
   * `content` property alone would be the stale fetch-time bytes.
   * @returns {string}
   */
  getContent() {
    return this.#currentMarkdown;
  }

  /**
   * Public: adopt content that changed on disk while the user had no pending
   * edits. Mirrors the conflict Reload path so Milkdown's document and the
   * next save's mtime both move to the server's values.
   * @param {string} content
   * @param {number} modified
   */
  applyExternalContent(content, modified) {
    this.content = content;
    this.modified = modified;
    if (this.#editor) this.#editor.action(replaceAll(content));
    this.#lastSavedContent = content;
    this.#currentMarkdown = content;
    this._status = 'idle';
    this._error = '';
  }

  async #reload() {
    try {
      const endpoint = endpointFor(this.saveEndpoint);
      /** @type {SavedContent} */
      let data;
      try {
        data = await endpoint.get(this.page);
      } catch (e) {
        if (e instanceof ApiError) throw new Error(`HTTP ${e.status}`);
        throw e;
      }
      const { content: newContent, modified: newModified } = data;
      this.content = newContent;
      this.modified = newModified;
      if (this.#editor) {
        this.#editor.action(replaceAll(newContent));
      }
      this.#lastSavedContent = newContent;
      this.#currentMarkdown = newContent;
      this._status = 'saved';
      this._error = '';
      // The host tracks its own mtime for metadata writes; without this its
      // copy stays stale and the next metadata edit 409s spuriously.
      this.dispatchEvent(new CustomEvent('reloaded', {
        detail: { modified: this.modified, page: this.page },
        bubbles: true,
        composed: true,
      }));
    } catch (e) {
      this._error = `Reload failed: ${/** @type {Error} */(e).message}`;
    }
  }

  async #forceSave() {
    // Send with modified=null to skip server-side mtime check
    this._status = 'saving';
    const savedModified = this.modified;
    const content = this.#currentMarkdown;
    const endpoint = endpointFor(this.saveEndpoint);
    try {
      const data = await endpoint.put(this.page, { content });
      this.modified = endpoint.extractModified(data);
      this.#lastSavedContent = content;
      this._status = 'saved';
      this._error = '';
      this.dispatchEvent(new CustomEvent('saved', {
        detail: { modified: this.modified, page: this.page },
        bubbles: true,
        composed: true,
      }));
    } catch (error) {
      // The PUT failed, so the mtime never advanced — restore the pre-save
      // value (a no-op in practice, since `modified` is only reassigned on a
      // successful response).
      this.modified = savedModified;
      this._status = 'error';
      this._error = error instanceof ApiError
        ? `Force save failed (${error.status})`
        : 'Force save failed (network error)';
    }
  }

  /** Flush pending save and dispatch close event. */
  async close() {
    await this.flushSave();
    this.dispatchEvent(new CustomEvent('close', { bubbles: true, composed: true }));
  }

  /**
   * Execute a Milkdown command via callCommand.
   * @param {*} cmd — command slice (e.g. toggleStrongCommand)
   */
  #execCommand(cmd) {
    if (!this.#editor) return;
    this.#editor.action(ctx => {
      callCommand(cmd.key)(ctx);
    });
  }

  // ── Wiki-link edit popover ───────────────────────────────────────────

  /**
   * Fetch the ProseMirror view from the Milkdown editor, or null if the
   * editor is not ready yet.
   * @returns {any | null}
   */
  #getEditorView() {
    if (!this.#editor) return null;
    /** @type {any | null} */
    let view = null;
    this.#editor.action(ctx => {
      view = ctx.get(editorViewCtx);
    });
    return view;
  }

  /**
   * Resolve the clicked link to its marked span and show the popover
   * anchored below the link (flipping above when near the viewport edge).
   * A popover for a different link is already closed by the
   * document-level outside-click handler (capture phase, before this
   * handler runs).
   * @param {HTMLElement} link
   */
  #openLinkEdit(link) {
    // The open popover is for this same link — keep it open.
    if (this._linkEdit && this.#linkEditLink === link) return;
    if (!link.isConnected) return;
    const view = this.#getEditorView();
    if (!view) return;
    let pos;
    try {
      pos = view.posAtDOM(link, 0);
    } catch {
      return;
    }
    const span = findWikiLinkSpan(view.state.doc, pos);
    if (!span) return;
    const display = (link.textContent || '').trim();
    if (!display) return;
    // A plain [[text]] link carries no data-wiki-page; its target is the
    // text itself, which is what the field should show.
    const target = link.getAttribute('data-wiki-page') || display;
    const rect = link.getBoundingClientRect();
    const popoverWidth = Math.min(LINK_EDIT_WIDTH, Math.max(0, window.innerWidth - LINK_EDIT_MARGIN * 2));
    const left = Math.max(LINK_EDIT_MARGIN,
      Math.min(rect.left, window.innerWidth - popoverWidth - LINK_EDIT_MARGIN));
    let top = rect.bottom + LINK_EDIT_GAP;
    if (top + LINK_EDIT_ESTIMATED_HEIGHT > window.innerHeight) {
      top = Math.max(LINK_EDIT_MARGIN, rect.top - LINK_EDIT_ESTIMATED_HEIGHT - LINK_EDIT_GAP);
    }
    this.#linkEditLink = link;
    this._linkEdit = { ...span, left, top, target, display, initTarget: target, initDisplay: display };
    document.addEventListener('click', this.#onLinkEditDocClick, true);
  }

  /**
   * Navigate to the popover's current target page and close the popover.
   * The page comes from the Target field as the user has it, so editing
   * the target and then opening the page goes to the new target. An empty
   * target closes without navigating.
   */
  #navigateLinkEdit() {
    const edit = this._linkEdit;
    if (!edit) return;
    const page = edit.target.trim();
    this.#closeLinkEdit();
    if (!page) return;
    this.dispatchEvent(new CustomEvent('wiki-navigate', {
      detail: { page },
      bubbles: true,
      composed: true,
    }));
  }

  /** Close the popover. Safe to call when closed. */
  #closeLinkEdit() {
    this.#linkEditLink = null;
    this._linkEdit = null;
    document.removeEventListener('click', this.#onLinkEditDocClick, true);
  }

  /** @param {KeyboardEvent} e */
  #onLinkEditKeydown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      this.#closeLinkEdit();
    } else if (e.key === 'Enter' && e.target instanceof HTMLInputElement) {
      e.preventDefault();
      this.#applyLinkEdit();
    }
  }

  /** @param {Event} e */
  #onLinkEditInput(e) {
    const edit = this._linkEdit;
    /** @type {HTMLInputElement | null} */
    const input = /** @type {HTMLInputElement | null} */ (e.target);
    if (!edit || !input) return;
    const field = input.dataset.field;
    if (field === 'target') edit.target = input.value;
    else if (field === 'display') edit.display = input.value;
    // Re-render so the Open button label follows the live Target field.
    // A bare requestUpdate() leaves changed without '_linkEdit', so
    // updated() does not re-focus the field, and the .value bindings
    // re-commit the same value the input already holds.
    this.requestUpdate();
  }

  /**
   * Commit the edit. When the display text is unchanged, swap the
   * wiki_link mark's attrs in place across the span so other marks (bold,
   * italic) on the display text survive; when it changed, the field is
   * plain text, so the run is replaced by plain text carrying only the
   * wiki_link mark. The previous selection is mapped through the
   * transaction, landing the cursor inside the new link text.
   */
  #applyLinkEdit() {
    const edit = this._linkEdit;
    if (!edit) return;
    const view = this.#getEditorView();
    if (!view) return;
    const target = edit.target.trim();
    const display = edit.display.trim();
    // An empty display would leave a zero-length link; refuse to apply.
    if (!display) return;
    const markType = view.state.schema.marks.wiki_link;
    // Omit the target attr when it is empty or redundant, matching the
    // [[text]] form the serializer and input rule produce.
    const attrs = target && target !== display ? { target } : {};
    let tr = view.state.tr;
    if (display === edit.initDisplay) {
      // Display unchanged: update just the wiki mark's attrs in place.
      if (target !== edit.initTarget) {
        tr = tr.removeMark(edit.from, edit.to, markType)
          .addMark(edit.from, edit.to, markType.create(attrs));
      }
    } else {
      // Display edited: replace the whole run (flattening any nested
      // formatting — the fields are plain text by design).
      tr = tr.replaceWith(edit.from, edit.to,
        view.state.schema.text(display, [markType.create(attrs)]));
    }
    if (tr.steps.length) view.dispatch(tr);
    view.focus?.();
    this.#closeLinkEdit();
  }

  /** Popover template, rendered into the body-level mount in updated(). */
  #linkEditPopover() {
    const edit = /** @type {LinkEditState} */ (this._linkEdit);
    return html`
      <div class="wiki-link-popover"
        style="left: ${edit.left}px; top: ${edit.top}px"
        role="dialog"
        aria-label="Edit wiki link"
        @keydown=${(e) => this.#onLinkEditKeydown(e)}>
        <button type="button" class="wiki-link-popover-goto"
          @click=${() => this.#navigateLinkEdit()}>
          Open "${edit.target}"
        </button>
        <label class="wiki-link-popover-field">
          <span>Target</span>
          <input type="text" data-field="target"
            .value=${edit.target}
            @input=${(e) => this.#onLinkEditInput(e)}>
        </label>
        <label class="wiki-link-popover-field">
          <span>Display text</span>
          <input type="text" data-field="display"
            .value=${edit.display}
            @input=${(e) => this.#onLinkEditInput(e)}>
        </label>
        <div class="wiki-link-popover-actions">
          <button type="button" class="secondary"
            @click=${() => this.#closeLinkEdit()}>Cancel</button>
          <button type="button" class="wiki-link-popover-apply"
            @click=${() => this.#applyLinkEdit()}>Apply</button>
        </div>
      </div>
    `;
  }

  render() {
    const statusText = STATUS_LABELS[this._status] || '';

    return html`
      <div class="wiki-editor-container">
        <div class="wiki-editor-toolbar">
          ${this.toolbarLeft
            ? this.toolbarLeft
            : TOOLBAR.map(item =>
                item === null
                  ? html`<span class="wiki-editor-separator"></span>`
                  : html`<button
                      class="wiki-editor-toolbar-btn"
                      title=${item.title}
                      @click=${() => this.#execCommand(item.cmd)}
                    >${item.label}</button>`
              )
          }
          <span class="wiki-editor-spacer"></span>
          <span class="wiki-editor-status ${this._status}">${statusText}</span>
          ${this.toolbarExtra || nothing}
        </div>
        ${this._status === 'conflict'
          ? html`<div class="wiki-editor-conflict">
              <span>Page was modified externally.</span>
              <button @click=${() => this.#reload()}>Reload</button>
              <button @click=${() => this.#forceSave()}>Overwrite</button>
            </div>`
          : this._status === 'error'
            ? html`<div class="wiki-editor-error">${this._error}</div>`
            : nothing
        }
        ${this.toolbarPanel || nothing}
        <div class="milkdown-root"></div>
      </div>
    `;
  }
}

customElements.define('wiki-editor', WikiEditor);
