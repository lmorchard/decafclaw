/**
 * File page viewer/editor — renders a workspace file as either a text editor
 * (CodeMirror via <file-editor>), the WYSIWYG markdown editor (Milkdown via
 * <wiki-editor> for `.md`/`.markdown` files, #2699), an inline image preview,
 * or a binary download link, depending on `kind` and the editing mode.
 *
 * Mirrors the shape of <wiki-page> so styling is parallel (file-page-toolbar,
 * file-page-body, rename bar, breadcrumbs, close button).
 */

import { LitElement, html, nothing } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { buildNativeWorkspaceUrl } from '../lib/api-client/index.js';
import { isBookmarked, load as loadBookmarks, subscribe as subscribeBookmarks, toggle as toggleBookmark } from '../lib/bookmarks-store.js';
import { showConfirm } from '../lib/confirm.js';
import { showToast } from '../lib/toast.js';
import { responseError } from '../lib/utils.js';
import './file-editor.js';
import './wiki-editor.js';

/**
 * True for markdown file paths (`.md`/`.markdown`) — the files that can be
 * edited in the WYSIWYG markdown editor (#2699). Mirrors the extension
 * detection file-editor.js uses for CodeMirror language selection.
 * @param {string} path
 */
function isMarkdownPath(path) {
  const lower = (path || '').toLowerCase();
  return lower.endsWith('.md') || lower.endsWith('.markdown');
}

/**
 * @param {number} ts — Unix timestamp (seconds)
 * @returns {string}
 */
function formatDate(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

export class FilePage extends LitElement {
  static properties = {
    path: { type: String },
    kind: { type: String },
    readonly: { type: Boolean },
    standalone: { type: Boolean },
    _content: { state: true },
    _modified: { state: true },
    _editing: { state: true },
    _markdownMode: { state: true },
    _loading: { state: true },
    _error: { state: true },
    _renaming: { state: true },
    _renameValue: { state: true },
    _renameError: { state: true },
    _saveStatus: { state: true },
    _saveError: { state: true },
    _conflict: { state: true },
    _bookmarked: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    /** @type {string} */ this.path = '';
    /** @type {string} */ this.kind = 'unknown';
    this.readonly = false;
    this.standalone = false;

    /** @type {string} */ this._content = '';
    /** @type {number} */ this._modified = 0;
    this._editing = true;
    /** Markdown WYSIWYG mode (#2699); only meaningful while `_editing`. */
    this._markdownMode = false;
    this._loading = false;
    /** @type {string} */ this._error = '';

    this._renaming = false;
    /** @type {string} */ this._renameValue = '';
    /** @type {string} */ this._renameError = '';

    /** @type {'' | 'saving' | 'saved' | 'error'} */ this._saveStatus = '';
    /** @type {string} */ this._saveError = '';
    this._conflict = false;
    this._bookmarked = false;
  }

  /** @param {Map<string, any>} changed */
  willUpdate(changed) {
    if (changed.has('path') && this.path) {
      // Reset per-file state
      this._renaming = false;
      this._renameError = '';
      this._saveStatus = '';
      this._saveError = '';
      this._conflict = false;
      this._markdownMode = false;
      this._bookmarked = isBookmarked('files', this.path);
      if (this.kind === 'text') {
        this._editing = !this.readonly;
        this.#fetchFile();
      } else {
        this._editing = false;
        this._loading = false;
        this._content = '';
        this._modified = 0;
        this._error = '';
      }
    } else if (changed.has('kind') || changed.has('readonly')) {
      // Kind/readonly toggled for same path — re-evaluate edit mode
      if (this.kind === 'text' && this.readonly) this._editing = false;
    }
  }

  connectedCallback() {
    super.connectedCallback();
    // Auto-refresh when the agent finishes a turn — it may have edited the
    // file we're viewing. Skip if the user has unsaved edits; the existing
    // conflict flow handles that on next save.
    this._onTurnComplete = async () => {
      if (!this.path) return;
      if (this._renaming) return;
      // Only text files have a #fetchFile-backed editor view to refresh;
      // image/binary bodies are `<img>`/`<a>` pointing at a stable URL, so
      // the user can trigger a reload manually by re-clicking the filename.
      if (this.kind !== 'text') return;
      if (this._editing) {
        /** @type {any} */
        const fileEd = this.querySelector('file-editor');
        if (fileEd && typeof fileEd.hasPendingChanges === 'function'
            && fileEd.hasPendingChanges()) {
          return;
        }
        /** @type {any} */
        const wikiEd = this.querySelector('wiki-editor');
        if (wikiEd && typeof wikiEd.hasPendingChanges === 'function'
            && wikiEd.hasPendingChanges()) {
          return;
        }
      }
      // Capture path/mtime before the await so a mid-probe file switch can't
      // make us compare file A's returned mtime against file B's current one.
      const path = this.path;
      const modified = this._modified;
      let data;
      try {
        data = await DefaultService.workspaceReadJsonApiWorkspaceFilePathGet(path);
      } catch {
        return;
      }
      if (this.path !== path) return; // user switched files during probe
      if (this._loading) return;      // another load is already in flight
      if ((data.modified ?? 0) === modified) return; // unchanged — no flash
      // Reuse the probe's data directly instead of calling #fetchFile again.
      // The probe already returned full content; a second GET would just
      // re-download the same bytes.
      await this.#applyFetchedData(data);
    };
    window.addEventListener('turn-complete', this._onTurnComplete);
    // Bookmark toggle in the toolbar (#1086): shared store.
    this._unsubBookmarks = subscribeBookmarks(snap => {
      if (this.path) this._bookmarked = isBookmarked('files', this.path);
    });
    void loadBookmarks();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this._onTurnComplete) {
      window.removeEventListener('turn-complete', this._onTurnComplete);
    }
    if (this._unsubBookmarks) this._unsubBookmarks();
  }

  /** Public: re-fetch from disk and remount the editor. */
  async reload() {
    // Non-text bodies are `<img>`/`<a>` served from a stable URL; #fetchFile
    // hits the text-only endpoint and 415s, which would show a "not a text
    // file" error. Re-clicking an image/binary is a no-op here — the preview
    // stays as-is.
    if (!this.path || this.kind !== 'text') return;
    await this.#fetchFile();
  }

  /**
   * Apply already-fetched file data and force an editor remount.
   * @param {import('../lib/api-client/index.js').WorkspaceTextResponse} data
   */
  async #applyFetchedData(data) {
    // A mounted WYSIWYG editor adopts external changes in place: its document
    // and the next save's mtime move together without a remount flash (#2699).
    /** @type {import('./wiki-editor.js').WikiEditor | null} */
    const wikiEd = this.querySelector('wiki-editor');
    if (wikiEd && typeof wikiEd.applyExternalContent === 'function') {
      wikiEd.applyExternalContent(data.content ?? '', data.modified ?? 0);
      // Keep our mtime copy in step with the editor's, or the next raw-mode
      // save (and the turn-complete probe) would compare against a stale value.
      this._modified = data.modified ?? 0;
      if (data.readonly === true) this.readonly = true;
      this._conflict = false;
      return;
    }
    this._loading = true;
    this._error = '';
    this._content = '';
    // Give Lit a render tick so the editor unmounts on `_loading=true`
    // before we populate the new content and flip it back.
    await this.updateComplete;
    this._content = data.content ?? '';
    this._modified = data.modified ?? 0;
    if (data.readonly === true) this.readonly = true;
    this._conflict = false;
    this._loading = false;
  }

  async #fetchFile() {
    this._loading = true;
    this._error = '';
    this._content = '';
    try {
      const data = await DefaultService.workspaceReadJsonApiWorkspaceFilePathGet(this.path);
      this._content = data.content ?? '';
      this._modified = data.modified ?? 0;
      // Trust server readonly if it tightens ours
      if (data.readonly === true) this.readonly = true;
      // Clear conflict after successful reload; editor remounts via loading swap.
      this._conflict = false;
    } catch (error) {
      if (error instanceof ApiError) {
        if (error.status === 403) this._error = `File "${this.path}" is not readable.`;
        else if (error.status === 404) this._error = `File "${this.path}" not found.`;
        else if (error.status === 415) this._error = `File "${this.path}" is not a text file.`;
        else this._error = `Error loading file (${error.status}).`;
      } else {
        this._error = 'Failed to load file.';
      }
    } finally {
      this._loading = false;
    }
  }

  _close() {
    this.dispatchEvent(new CustomEvent('file-close', {
      detail: { path: this.path },
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {string} folderPath */
  #navigateFolder(folderPath) {
    this.dispatchEvent(new CustomEvent('file-navigate-folder', {
      detail: { folder: folderPath },
      bubbles: true,
      composed: true,
    }));
  }

  // ── Save status from <file-editor> ─────────────────────────────────────
  #onSaving() {
    this._saveStatus = 'saving';
    this._saveError = '';
  }

  /** @param {CustomEvent} e */
  #onSaved(e) {
    this._saveStatus = 'saved';
    this._saveError = '';
    if (e.detail && typeof e.detail.modified === 'number') {
      this._modified = e.detail.modified;
    }
  }

  /**
   * The WYSIWYG editor's conflict Reload refetched the file, so its mtime is
   * fresh and ours is stale — the next save would 409 for no reason (#2699).
   * @param {CustomEvent} e
   */
  #onReloaded(e) {
    if (e.detail && typeof e.detail.modified === 'number') {
      this._modified = e.detail.modified;
    }
  }

  /** @param {CustomEvent} _e */
  #onConflict(_e) {
    this._saveStatus = 'error';
    this._saveError = 'File changed on disk.';
    this._conflict = true;
  }

  /** @param {CustomEvent} e */
  #onEditorError(e) {
    this._saveStatus = 'error';
    const d = e.detail || {};
    this._saveError = d.message ? `Save failed: ${d.message}` : `Save failed (${d.status ?? ''}).`;
  }

  async #reloadFromDisk() {
    await this.#fetchFile();
  }

  // ── Rename ─────────────────────────────────────────────────────────────
  #startRename() {
    this._renaming = true;
    this._renameValue = this.path;
    this._renameError = '';
  }

  #cancelRename() {
    this._renaming = false;
    this._renameError = '';
  }

  /** @param {KeyboardEvent} e */
  #handleRenameKey(e) {
    if (e.key === 'Enter') {
      e.preventDefault();
      void this.#submitRename();
    } else if (e.key === 'Escape') {
      this.#cancelRename();
    }
  }

  async #submitRename() {
    const newPath = this._renameValue.trim();
    if (!newPath || newPath === this.path) {
      this.#cancelRename();
      return;
    }
    try {
      // Flush the mounted editor before moving the file, whichever editor is
      // active (raw or WYSIWYG markdown, #2699).
      /** @type {import('./file-editor.js').FileEditor | import('./wiki-editor.js').WikiEditor | null} */
      const editor = this.querySelector('file-editor') ?? this.querySelector('wiki-editor');
      if (editor && typeof editor.flushSave === 'function') {
        await editor.flushSave();
      }
      await DefaultService.workspaceWriteApiWorkspacePathPut(
        this.path,
        newPath,
      );
      this._renaming = false;
      this._renameError = '';
      // `renamedFrom` lets app.js close the tab on the old path instead of
      // leaving a stale tab behind (#2514).
      this.dispatchEvent(new CustomEvent('file-open', {
        detail: { path: newPath, renamedFrom: this.path },
        bubbles: true,
        composed: true,
      }));
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        this._renameError = 'A file already exists at that path.';
        return;
      }
      if (error instanceof ApiError) {
        /** @type {unknown} */
        const body = error.body;
        this._renameError = responseError(body) || `Rename failed (${error.status})`;
        return;
      }
      this._renameError = 'Rename failed.';
    }
  }

  // ── Delete ─────────────────────────────────────────────────────────────
  async #deleteFile() {
    if (!(await showConfirm(`Delete "${this.path}"?`))) return;
    try {
      await DefaultService.workspaceDeleteApiWorkspacePathDelete(this.path, true);
      window.dispatchEvent(new CustomEvent('workspace-file-deleted', {
        detail: { path: this.path },
      }));
      this._close();
    } catch (error) {
      if (error instanceof ApiError) {
        /** @type {unknown} */
        const body = error.body;
        showToast(responseError(body) || `Delete failed (${error.status})`);
      } else {
        showToast('Delete failed.');
      }
    }
  }

  async #toggleMode() {
    if (this.kind !== 'text' || this.readonly) return;
    if (this._editing && this._markdownMode) {
      // Carry the WYSIWYG text into `_content` before the editor unmounts,
      // so view mode (and the next edit mount) shows what the user typed
      // instead of the fetch-time bytes (#2699).
      /** @type {import('./wiki-editor.js').WikiEditor | null} */
      const editor = this.querySelector('wiki-editor');
      if (editor) {
        await editor.flushSave();
        this._content = editor.getContent();
        this._modified = editor.modified;
      }
    }
    this._editing = !this._editing;
  }

  /**
   * Swap between the raw CodeMirror editor and the WYSIWYG markdown editor
   * for `.md`/`.markdown` workspace files (#2699). Both editors debounce
   * saves — and file-editor drops its debounce timer on unmount — so the
   * outgoing editor is always flushed first and its latest text is carried
   * into the incoming one. Entering markdown mode from view mode also
   * enters edit mode.
   */
  async #toggleMarkdownMode() {
    if (this.kind !== 'text' || this.readonly) return;
    if (this._markdownMode) {
      /** @type {import('./wiki-editor.js').WikiEditor | null} */
      const editor = this.querySelector('wiki-editor');
      if (editor) {
        await editor.flushSave();
        this._content = editor.getContent();
        this._modified = editor.modified;
      }
      this._markdownMode = false;
    } else {
      /** @type {import('./file-editor.js').FileEditor | null} */
      const editor = this.querySelector('file-editor');
      if (editor) {
        await editor.flushSave();
        // Hand the live document to the WYSIWYG editor; `_content` alone is
        // the fetch-time bytes and would drop pending edits (#2699).
        this._content = editor.getContent();
      }
      this._editing = true;
      this._markdownMode = true;
    }
  }

  // ── Render helpers ─────────────────────────────────────────────────────
  #renderBreadcrumbs() {
    const parts = this.path.split('/');
    const fileName = parts[parts.length - 1];
    const folderParts = parts.slice(0, -1);

    if (this._renaming) {
      return html`
        <div class="file-rename-bar">
          <input
            class="file-rename-input"
            aria-label="New file path"
            .value=${this._renameValue}
            @input=${(/** @type {InputEvent} */ e) => { this._renameValue = /** @type {HTMLInputElement} */ (e.target).value; }}
            @keydown=${(/** @type {KeyboardEvent} */ e) => this.#handleRenameKey(e)}
          />
          <button class="file-rename-ok" @click=${() => this.#submitRename()} title="Confirm rename" aria-label="Confirm rename">✓</button>
          <button class="file-rename-cancel" @click=${() => this.#cancelRename()} title="Cancel rename" aria-label="Cancel rename">✗</button>
          ${this._renameError ? html`<span class="file-rename-error">${this._renameError}</span>` : nothing}
        </div>
      `;
    }

    return html`
      <span class="file-page-breadcrumbs">
        ${folderParts.map((seg, i) => {
          const folderPath = folderParts.slice(0, i + 1).join('/');
          return html`
            <button type="button" class="file-bc-segment" @click=${() => this.#navigateFolder(folderPath)}>${seg}</button>
            <span class="file-bc-sep">/</span>
          `;
        })}
        <span class="file-bc-page">${fileName}</span>
        <button class="file-rename-btn dc-icon-btn" @click=${() => this.#startRename()} title="Rename / move file" aria-label="Rename / move file">\u{270e}</button>
      </span>
    `;
  }

  // ── Bookmark toggle (#1086) ───────────────────────────────────────────
  async #toggleFileBookmark() {
    if (!this.path) return;
    const label = this.path.split('/').pop();
    try {
      await toggleBookmark('files', this.path, 'file', label);
    } catch (error) {
      if (error instanceof ApiError) {
        console.debug('file-page: bookmark toggle failed', error.status);
      } else {
        console.debug('file-page: bookmark toggle failed', error);
      }
    }
  }

  #renderBookmarkBtn() {
    const title = this._bookmarked ? 'Remove bookmark' : 'Bookmark this file';
    return html`
      <button class="file-bookmark-btn dc-icon-btn ${this._bookmarked ? 'active' : ''}"
        @click=${() => void this.#toggleFileBookmark()} title=${title} aria-label=${title}>
        ${this._bookmarked ? '★' : '☆'}
      </button>
    `;
  }

  #renderRightButtons() {
    const canToggle = this.kind === 'text' && !this.readonly;
    const modeIcon = this._editing ? '\u{1f441}' : '\u{270e}';
    const modeTitle = this._editing ? 'Switch to view mode' : 'Switch to edit mode';
    const toggleBtn = canToggle
      ? html`<button class="file-edit-btn dc-icon-btn" @click=${() => this.#toggleMode()} title=${modeTitle} aria-label=${modeTitle}>${modeIcon}</button>`
      : nothing;

    // Markdown WYSIWYG toggle (#2699): only for editable markdown files.
    const canMarkdown = canToggle && isMarkdownPath(this.path);
    const mdActive = this._markdownMode && this._editing;
    const mdTitle = mdActive ? 'Switch to plain text editor' : 'Switch to markdown editor';
    const markdownBtn = canMarkdown
      ? html`<button class="file-md-toggle-btn dc-icon-btn ${mdActive ? 'active' : ''}"
          @click=${() => void this.#toggleMarkdownMode()} title=${mdTitle} aria-label=${mdTitle}>M\u2193</button>`
      : nothing;

    const canDelete = !this.readonly;
    const deleteBtn = canDelete
      ? html`<button class="file-delete-btn dc-icon-btn" @click=${() => this.#deleteFile()} title="Delete file" aria-label="Delete file">\u{1F5D1}</button>`
      : nothing;

    const closeBtn = this.standalone
      ? nothing
      : html`<button class="file-close-btn dc-icon-btn" @click=${() => this._close()} title="Close file pane" aria-label="Close file pane">&times;</button>`;

    return html`${toggleBtn}${markdownBtn}${deleteBtn}${this.#renderBookmarkBtn()}${closeBtn}`;
  }

  #renderSaveStatus() {
    if (!this._saveStatus) return nothing;
    const text = this._saveStatus === 'saving'
      ? 'Saving…'
      : this._saveStatus === 'saved'
        ? 'Saved'
        : this._saveError || 'Save failed';
    const cls = `file-editor-status ${this._saveStatus}`;
    return html`<span class=${cls}>${text}</span>`;
  }

  #renderConflictBanner() {
    if (!this._conflict) return nothing;
    return html`
      <div class="file-editor-conflict">
        <span>File changed on disk.</span>
        <button @click=${() => this.#reloadFromDisk()}>Reload</button>
      </div>
    `;
  }

  #renderTextBody() {
    if (this._editing) {
      return html`
        <file-editor
          path=${this.path}
          .content=${this._content}
          .modified=${this._modified}
          kind=${this.kind}
          ?readonly=${this.readonly}
          @saving=${() => this.#onSaving()}
          @saved=${(/** @type {CustomEvent} */ e) => this.#onSaved(e)}
          @conflict=${(/** @type {CustomEvent} */ e) => this.#onConflict(e)}
          @error=${(/** @type {CustomEvent} */ e) => this.#onEditorError(e)}
        ></file-editor>
      `;
    }
    return html`<pre class="file-page-body">${this._content}</pre>`;
  }

  #renderImageBody() {
    const src = buildNativeWorkspaceUrl(this.path);
    return html`
      <div class="file-page-body file-page-image">
        <img src=${src} alt=${this.path} />
      </div>
    `;
  }

  #renderBinaryBody() {
    const href = buildNativeWorkspaceUrl(this.path);
    const parts = this.path.split('/');
    const fileName = parts[parts.length - 1];
    const kindLabel = this.kind === 'binary' ? 'Binary file' : 'Unknown file type';
    return html`
      <div class="file-page-body file-page-download">
        <p><strong>${fileName}</strong></p>
        <p class="file-page-meta">${kindLabel}</p>
        <p><a class="file-download-link" href=${href} download>Download</a></p>
      </div>
    `;
  }

  render() {
    if (this._loading) {
      return html`<div class="file-page-loading">Loading…</div>`;
    }
    if (this._error) {
      return html`
        <div class="file-page">
          <div class="file-page-toolbar">
            ${this.#renderBreadcrumbs()}
            <span class="file-editor-spacer"></span>
            ${this.#renderRightButtons()}
          </div>
          <div class="file-page-error">${this._error}</div>
        </div>
      `;
    }
    if (!this.path) return nothing;

    // Markdown WYSIWYG mode (#2699): <wiki-editor> owns the toolbar row, so
    // the page renders one toolbar — breadcrumbs on the left (toolbarLeft),
    // the file buttons on the right (toolbarExtra) — not two stacked ones.
    if (this._markdownMode && this._editing) {
      return html`
        <div class="file-page">
          <wiki-editor
            .page=${this.path}
            .content=${this._content}
            .modified=${this._modified}
            save-endpoint="/api/workspace/"
            .toolbarLeft=${this.#renderBreadcrumbs()}
            .toolbarExtra=${this.#renderRightButtons()}
            @saved=${(/** @type {CustomEvent} */ e) => this.#onSaved(e)}
            @reloaded=${(/** @type {CustomEvent} */ e) => this.#onReloaded(e)}
          ></wiki-editor>
        </div>
      `;
    }

    const body = this.kind === 'text'
      ? this.#renderTextBody()
      : this.kind === 'image'
        ? this.#renderImageBody()
        : this.#renderBinaryBody();

    // For text-edit mode, the CodeMirror view is self-contained; still wrap in toolbar.
    return html`
      <div class="file-page">
        <div class="file-page-toolbar">
          ${this.#renderBreadcrumbs()}
          <span class="file-editor-spacer"></span>
          ${this.#renderSaveStatus()}
          ${this._modified ? html`<span class="file-page-date">${formatDate(this._modified)}</span>` : nothing}
          ${this.#renderRightButtons()}
        </div>
        ${this.#renderConflictBanner()}
        ${body}
      </div>
    `;
  }
}

customElements.define('file-page', FilePage);
