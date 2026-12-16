/**
 * Wiki page viewer/editor — fetches a wiki page and shows it in either
 * read-only (markdown) or edit (Milkdown WYSIWYG) mode.
 *
 * Mode preference is persisted in localStorage. Defaults to edit mode.
 * Dispatches 'wiki-navigate' events when [[wiki-links]] are clicked (panel mode),
 * and 'wiki-page-resolved' when the server resolves the requested page to a
 * different canonical path (#949).
 */

import { LitElement, html, nothing } from 'lit';
import { unsafeHTML } from 'lit/directives/unsafe-html.js';
import { renderMarkdown } from '../lib/markdown.js';
import { encodePagePath, responseError } from '../lib/utils.js';
import { WikiWriteMutex } from '../lib/wiki-page-write-mutex.js';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { isBookmarked, load as loadBookmarks, subscribe as subscribeBookmarks, toggle as toggleBookmark } from '../lib/bookmarks-store.js';
import { showConfirm } from '../lib/confirm.js';
import { showToast } from '../lib/toast.js';
import './wiki-editor.js';
import { hasMetadata } from './wiki-metadata.js';

const EDIT_MODE_KEY = 'wiki-edit-mode';
const META_EXPANDED_KEY = 'wiki-metadata-expanded';

/**
 * An explicit destination for a metadata PUT, used when it must not be read
 * off `this` — i.e. when flushing a pending edit for the page we're leaving.
 * @typedef {{page: string, modified: number}} MetaTarget
 */

/**
 * @param {number} ts — Unix timestamp (seconds)
 * @returns {string}
 */
function formatDate(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

export class WikiPage extends LitElement {
  static properties = {
    page: { type: String },
    standalone: { type: Boolean },
    _body: { state: true },
    _frontmatter: { state: true },
    _frontmatterRaw: { state: true },
    _frontmatterError: { state: true },
    _metaError: { state: true },
    _orphanMetaError: { state: true },
    _loaded: { state: true },
    _title: { state: true },
    _modified: { state: true },
    _loading: { state: true },
    _error: { state: true },
    _bookmarked: { state: true },
    _editing: { state: true },
    _metaExpanded: { state: true },
    _renaming: { state: true },
    _renameValue: { state: true },
    _renameError: { state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.page = '';
    this.standalone = false;
    /** @type {string} */ this._body = '';
    /** @type {import('../lib/api-client/index.js').VaultPageResponse['frontmatter']} */ this._frontmatter = {};
    /** @type {string} */ this._frontmatterRaw = '';
    /** @type {string} */ this._frontmatterError = '';
    /**
     * Set when a metadata write (typed patch or raw replace) fails. Passed
     * straight through to <wiki-metadata> for display.
     * @type {{status: 'conflict'|'error', message: string} | null}
     */
    this._metaError = null;
    /**
     * Set when a metadata write aimed at a page we have already navigated
     * away from fails. Deliberately *not* `_metaError`: that state drives
     * Reload/Overwrite/Retry buttons which all act on the page currently on
     * screen, so reusing it would re-misdeliver the departed page's fields.
     * Survives navigation and `_fetchPage()` so the failure can't vanish.
     * @type {string}
     */
    this._orphanMetaError = '';
    this._loaded = false;
    /** @type {string} */ this._title = '';
    /** @type {number} */ this._modified = 0;
    this._loading = false;
    /** @type {string} */ this._error = '';
    /** @type {boolean} */ this._bookmarked = false;
    // Default to edit mode, persisted in localStorage
    this._editing = localStorage.getItem(EDIT_MODE_KEY) !== 'false';
    // Metadata disclosure lives in the toolbar; its state persists too.
    this._metaExpanded = localStorage.getItem(META_EXPANDED_KEY) === 'true';
    this._renaming = false;
    /** @type {string} */ this._renameValue = '';
    /** @type {string} */ this._renameError = '';
    this.#mutex = new WikiWriteMutex(this.#apiPut.bind(this));
  }

  /** @type {ReturnType<typeof setTimeout> | null} */
  #metaTimer = null;
  /** @type {WikiWriteMutex} */
  #mutex;
  /**
   * Monotonic token for `vault_changed` probes. Overlapping events (or a
   * navigation reload) must not let an older GET response overwrite newer
   * content.
   */
  #vaultProbeSeq = 0;

  connectedCallback() {
    super.connectedCallback();
    // Bookmark toggle in the toolbar (#1086): shared store.
    this._unsubBookmarks = subscribeBookmarks(snap => {
      if (this.page) this._bookmarked = isBookmarked('vault', this.page);
    });
    // Agent/tool writes publish `vault_changed`; refresh the open page when
    // the user has no local edits to lose (#1769).
    this._onVaultChanged = (/** @type {Event} */ e) => {
      void this.#handleVaultChanged(/** @type {CustomEvent} */ (e).detail);
    };
    window.addEventListener('vault-changed', this._onVaultChanged);
    void loadBookmarks();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    if (this._unsubBookmarks) this._unsubBookmarks();
    window.removeEventListener('vault-changed', this._onVaultChanged);
  }

  /** @param {Map<string, unknown>} changed */
  willUpdate(changed) {
    if (!changed.has('page')) return;
    // Lit has already assigned the NEW page to `this.page` by the time
    // willUpdate runs, so anything that must reach the page we're *leaving*
    // has to be told which page that is. `this._modified` is still the old
    // page's mtime here, so it travels with it.
    const previousPage = changed.get('page');
    const prev = typeof previousPage === 'string' ? previousPage : '';
    if (this._editing && prev) {
      void this.#flushMetadata({ page: prev, modified: this._modified });
      // <wiki-editor> needs no target: it holds its own `page` property, and
      // Lit has not re-rendered it yet, so its save still aims at `prev`.
      /** @type {import('./wiki-editor.js').WikiEditor|null} */
      const editor = this.querySelector('wiki-editor');
      if (editor) editor.flushSave();
    }
    // `page` going empty is the wiki pane closing (app.js). Flushing above
    // rather than bailing early is the point: the debounce timer would
    // otherwise fire 600ms later and PUT to whatever page opens next.
    if (this.page) this._fetchPage();
    if (this.page) this._bookmarked = isBookmarked('vault', this.page);
  }

  /** @param {CustomEvent} e */
  _onMetadataChange(e) {
    if (!this.#mutex.queueFields(e.detail.fields)) return;
    if (this.#metaTimer != null) clearTimeout(this.#metaTimer);
    this.#metaTimer = setTimeout(() => { this.#flushMetadata(); }, 600);
  }

  #toggleMeta() {
    this._metaExpanded = !this._metaExpanded;
    localStorage.setItem(META_EXPANDED_KEY, String(this._metaExpanded));
  }

  /** Disclosure control for the metadata panel; sits at the start of the toolbar row. */
  #renderMetaToggle() {
    if (!hasMetadata(this._frontmatter, this._frontmatterError, !this._editing)) return nothing;
    const label = this._metaExpanded ? 'Collapse metadata' : 'Expand metadata';
    return html`
      <button
        type="button"
        class="wiki-md-toggle"
        aria-expanded=${this._metaExpanded ? 'true' : 'false'}
        title=${label}
        aria-label=${label}
        @click=${() => this.#toggleMeta()}
      >${this._metaExpanded ? '▾' : '▸'}</button>
    `;
  }

  /**
   * Send any debounced typed patch now. Resolves when the write completes.
   * @param {import('../lib/wiki-page-write-mutex.js').MetaTarget} [target] Page to write to, when it is no longer the
   *   one `this.page` names — i.e. we're navigating away from it.
   */
  async #flushMetadata(target) {
    if (this.#metaTimer != null) {
      clearTimeout(this.#metaTimer);
      this.#metaTimer = null;
    }
    await this.#mutex.flush(this.page, this._modified, target);
    this._syncMutexState();
  }

  /** @param {CustomEvent} e */
  async _onMetadataRawSave(e) {
    const res = await this.#mutex.saveRaw(e.detail.raw, this.page, this._modified);
    if (res?.ok) {
      /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
      const metadata = this.querySelector('wiki-metadata');
      metadata?.closeRaw();
    } else if (res?.error && res.error !== 'Metadata was modified externally.' && res.error !== 'Resolve the pending metadata conflict above before saving raw YAML.') {
      // Malformed YAML etc. — keep the raw editor's existing inline error.
      /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
      const metadata = this.querySelector('wiki-metadata');
      metadata?.setRawError(res.error);
    } else if (res?.error === 'Resolve the pending metadata conflict above before saving raw YAML.') {
      /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
      const metadata = this.querySelector('wiki-metadata');
      metadata?.setRawError(res.error);
    }
    this._syncMutexState();
  }

  /** Refetch the page from the server, discarding any pending local metadata edit. */
  async _onMetadataReload() {
    this.#mutex.reload();
    this._syncMutexState();
    /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
    const metadata = this.querySelector('wiki-metadata');
    metadata?.closeRaw();
    await this._fetchPage();
  }

  /** Resend the last failed write, skipping the server's mtime check. */
  async _onMetadataOverwrite() {
    const wasRaw = this.#mutex.lastMetaAttempt?.kind === 'raw';
    await this.#mutex.overwrite(this.page, this._modified);
    if (wasRaw && !this.#mutex.metaError) {
      /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
      const metadata = this.querySelector('wiki-metadata');
      metadata?.closeRaw();
    }
    this._syncMutexState();
  }

  /** Retry the last failed write with the normal (checked) path. */
  async _onMetadataRetry() {
    await this.#mutex.retry(this.page, this._modified);
    this._syncMutexState();
  }

  _syncMutexState() {
    this._metaError = this.#mutex.metaError;
    this._orphanMetaError = this.#mutex.orphanMetaError;
  }

  /**
   * @param {Parameters<typeof DefaultService.vaultWriteApiVaultPagePut>[1]} body
   * @param {string} page
   * @param {number} modified
   * @returns {Promise<{ok: true, status: number, error: '', data?: import('../lib/api-client/index.js').VaultWriteResponse} | {ok: false, status: number, error: string}>}
   */
  async #apiPut(body, page, modified) {
    try {
      const data = await DefaultService.vaultWriteApiVaultPagePut(page, body);
      
      // Adopt the response into our own state only while we're still showing
      // the page it was written to.
      if (page === this.page) {
        this._frontmatter = data.frontmatter ?? {};
        this._frontmatterRaw = data.frontmatter_raw ?? '';
        this._frontmatterError = data.frontmatter_error ?? '';
        this._modified = data.modified;
        /** @type {import('./wiki-editor.js').WikiEditor|null} */
        const editor = this.querySelector('wiki-editor');
        if (editor) editor.modified = data.modified;
      }
      return { ok: true, status: 200, error: '', data };
    } catch (err) {
      // The previous metadata transport accepted a malformed 2xx response as
      // a successful write. Keep that behavior without inventing response
      // fields: there is simply no generated response value to adopt.
      if (err instanceof SyntaxError) {
        return { ok: true, status: 200, error: '' };
      }
      if (err instanceof ApiError) {
        /** @type {unknown} */ const responseBody = err.body;
        return { ok: false, status: err.status,
          error: responseError(responseBody) || `Save failed (${err.status})` };
      }
      return { ok: false, status: 0, error: 'Save failed (network error)' };
    }
  }

  async _fetchPage() {
    this.#vaultProbeSeq++;
    this.#mutex.reload();
    this._syncMutexState();
    this._loading = true;
    this._error = '';
    this._loaded = false;
    this._body = '';
    const requested = this.page;
    try {
      const data = await DefaultService.vaultReadApiVaultPageGet(requested);
      this.#adoptPageData(data);
      this._loaded = true;
      // The server resolved the request to a canonical path — a bare name
      // like `Rust` can resolve to `notes/Rust`. Report the difference so
      // app.js can point both sidebar lists at the canonical path (#949).
      // Only while the page still matches: navigation during the fetch
      // supersedes this response.
      if (data.path && data.path !== requested && this.page === requested) {
        this.dispatchEvent(new CustomEvent('wiki-page-resolved', {
          detail: { page: requested, path: data.path },
          bubbles: true,
          composed: true,
        }));
      }
    } catch (e) {
      this._error = e instanceof ApiError
        ? (e.status === 404 ? `Page "${this.page}" not found.` : `Error loading page (${e.status}).`)
        : 'Failed to load page.';
    } finally {
      this._loading = false;
    }
  }

  /** @param {import('../lib/api-client/index.js').VaultPageResponse} data */
  #adoptPageData(data) {
    this._title = data.title;
    this._body = data.body;
    this._frontmatter = data.frontmatter;
    this._frontmatterRaw = data.frontmatter_raw;
    this._frontmatterError = data.frontmatter_error ?? '';
    this._modified = data.modified;
  }

  /**
   * True when refreshing the buffer would discard work the server has not
   * acknowledged: unsaved editor text, a queued/in-flight save, unsaved raw
   * frontmatter, a queued metadata patch, or an unresolved write error.
   */
  #hasLocalEdits() {
    if (this._metaError) return true;
    if (this.#mutex.metaInFlight) return true;
    if (Object.keys(this.#mutex.pendingFields).length) return true;
    /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
    const metadata = this.querySelector('wiki-metadata');
    if (metadata?.hasPendingChanges()) return true;
    /** @type {import('./wiki-editor.js').WikiEditor|null} */
    const editor = this.querySelector('wiki-editor');
    return Boolean(editor?.hasPendingChanges());
  }

  /**
   * Re-fetch the open page after a `vault_changed` event. Dirty buffers are
   * left alone; the existing save/conflict path handles those on the next
   * write.
   * @param {unknown} detail `{path, kind}` from the WebSocket message
   */
  async #handleVaultChanged(detail) {
    if (!this.page || !this._loaded || this._loading || this._renaming) return;
    const changedPath = detail && typeof detail === 'object' && 'path' in detail
      ? detail.path
      : '';
    // An empty path means a multi-file operation with no single target, so
    // the open page might be affected. Otherwise only refresh our own page.
    if (typeof changedPath === 'string' && changedPath
        && this.#eventPathPage(changedPath) !== this.page) return;
    const probe = ++this.#vaultProbeSeq;
    if (this.#hasLocalEdits()) return;

    const page = this.page;
    const modified = this._modified;
    let data;
    try {
      data = await DefaultService.vaultReadApiVaultPageGet(page);
    } catch {
      // Deleted or renamed externally. Leave the buffer alone; a later
      // navigation will surface the page's absence.
      return;
    }
    if (probe !== this.#vaultProbeSeq) return;      // newer probe/reload won
    if (this.page !== page || this._loading) return; // switched during probe
    if (this.#hasLocalEdits()) return;               // user typed during probe
    if ((data.modified ?? 0) === modified) return;   // unchanged — no flash

    const bodyChanged = data.body !== this._body;
    this.#adoptPageData(data);
    // The raw frontmatter editor cannot reseed while open; close it so it
    // shows the server's new bytes instead of the stale ones.
    /** @type {import('./wiki-metadata.js').WikiMetadata|null} */
    const metadata = this.querySelector('wiki-metadata');
    if (metadata) metadata.closeRaw();
    /** @type {import('./wiki-editor.js').WikiEditor|null} */
    const editor = this.querySelector('wiki-editor');
    if (editor) {
      // Metadata-only changes must not reset Milkdown (undo, cursor), but the
      // editor still needs the new mtime or its next save would 409.
      if (bodyChanged) editor.applyExternalContent(data.body, data.modified);
      else editor.modified = data.modified;
    }
  }

  /** Vault events carry file paths; pages are addressed without `.md`. */
  #eventPathPage(/** @type {string} */ path) {
    const normalized = path.replace(/\\/g, '/');
    return normalized.toLowerCase().endsWith('.md') ? normalized.slice(0, -3) : normalized;
  }

  async _toggleMode() {
    if (this._editing) {
      // Flush editor save before switching to view mode
      await this.flushSave();
      // A failed flush leaves an unresolved _metaError with its
      // Reload/Overwrite/Retry affordance. Switching to view mode now would
      // call _fetchPage(), which unconditionally wipes #pendingFields and
      // _metaError and overwrites _frontmatter from the server — silently
      // discarding the edit and the only visible sign anything went wrong.
      // Stay in edit mode so the conflict banner remains visible instead.
      if (this._metaError) return;
      this._editing = false;
      await this._fetchPage();
    } else {
      this._editing = true;
    }
    localStorage.setItem(EDIT_MODE_KEY, String(this._editing));
  }

  /**
   * Flush pending metadata and editor content immediately.
   * Resolves when all writes complete.
   */
  async flushSave() {
    await this.#flushMetadata();
    /** @type {import('./wiki-editor.js').WikiEditor|null} */
    const editor = this.querySelector('wiki-editor');
    if (editor && typeof editor.flushSave === 'function') {
      await editor.flushSave();
    }
  }

  /** Public method to force edit mode (called from app.js for new pages). */
  startEditing() {
    this._editing = true;
    localStorage.setItem(EDIT_MODE_KEY, 'true');
  }

  /** Public: re-fetch the current page from the server. Called when the
   * page's right-column tab is re-focused while already open (#2514) —
   * `page` did not change, so `willUpdate` would not fetch. */
  reload() {
    if (this.page) void this._fetchPage();
  }

  _close() {
    this.dispatchEvent(new CustomEvent('wiki-close', {
      detail: { page: this.page },
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {CustomEvent} e */
  _onSaved(e) {
    this._modified = e.detail.modified;
  }

  /**
   * The editor's conflict Reload refetched the page, so its mtime is fresh
   * and ours is stale — the next metadata write would 409 for no reason.
   * @param {CustomEvent} e
   */
  _onReloaded(e) {
    this._modified = e.detail.modified;
  }

  #startRename() {
    this._renaming = true;
    this._renameValue = this.page;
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
      this.#submitRename();
    } else if (e.key === 'Escape') {
      this.#cancelRename();
    }
  }

  async #submitRename() {
    const newPath = this._renameValue.trim();
    if (!newPath || newPath === this.page) {
      this.#cancelRename();
      return;
    }
    try {
      // Flush any pending editor save before moving the file
      /** @type {import('./wiki-editor.js').WikiEditor|null} */
      const editor = this.querySelector('wiki-editor');
      if (editor) await editor.flushSave();

      await DefaultService.vaultWriteApiVaultPagePut(
        this.page, { rename_to: newPath }, true,
      );
      this._renaming = false;
      this._renameError = '';
      // Navigate to the new page. `renamedFrom` lets app.js close the tab
      // on the old path instead of leaving a stale tab behind (#2514).
      this.dispatchEvent(new CustomEvent('wiki-open', {
        detail: { page: newPath, renamedFrom: this.page },
        bubbles: true,
        composed: true,
      }));
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        this._renameError = 'A page already exists at that path.';
      } else if (error instanceof ApiError) {
        /** @type {unknown} */ const body = error.body;
        this._renameError = responseError(body) || `Rename failed (${error.status})`;
      } else this._renameError = 'Rename failed.';
    }
  }


  // ── Bookmark toggle (#1086) ───────────────────────────────────────────
  async #togglePageBookmark() {
    if (!this.page) return;
    const label = this.page.split('/').pop();
    try {
      await toggleBookmark('vault', this.page, 'page', label);
    } catch (error) {
      if (error instanceof ApiError) {
        console.debug('wiki-page: bookmark toggle failed', error.status);
      } else {
        console.debug('wiki-page: bookmark toggle failed', error);
      }
    }
  }

  #renderBookmarkBtn() {
    const title = this._bookmarked ? 'Remove bookmark' : 'Bookmark this page';
    return html`
      <button class="wiki-bookmark-btn dc-icon-btn ${this._bookmarked ? 'active' : ''}"
        @click=${() => void this.#togglePageBookmark()} title=${title} aria-label=${title}>
        ${this._bookmarked ? '★' : '☆'}
      </button>
    `;
  }

  async #deletePage() {
    if (!(await showConfirm(`Delete "${this.page}"?`))) return;
    try {
      await DefaultService.vaultDeleteApiVaultPageDelete(this.page, true);
      this._close();
    } catch (error) {
      if (error instanceof ApiError) {
        /** @type {unknown} */ const body = error.body;
        showToast(responseError(body) || `Delete failed (${error.status})`);
      } else showToast('Delete failed.');
    }
  }

  /** @param {string} folderPath */
  #navigateFolder(folderPath) {
    this.dispatchEvent(new CustomEvent('wiki-navigate-folder', {
      detail: { folder: folderPath },
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {Event} e */
  _handleClick(e) {
    const target = e.target;
    if (!(target instanceof Element)) return;

    const link = target.closest('a.wiki-link');
    if (link) {
      const page = link.getAttribute('data-wiki-page');
      if (!page) return;

      if (this.standalone) return; // navigate normally via <a> href

      e.preventDefault();
      this.dispatchEvent(new CustomEvent('wiki-navigate', {
        detail: { page },
        bubbles: true,
        composed: true,
      }));
      return;
    }

    // Standard markdown links open in a new tab so they cannot navigate the
    // SPA away on a plain click (#2195). workspace:// links keep app.js's
    // in-session file routing, so those clicks are left to bubble.
    const anchor = target.closest('a[href]');
    if (!anchor || anchor.classList.contains('workspace-link')) return;
    e.preventDefault();
    window.open(/** @type {HTMLAnchorElement} */ (anchor).href, '_blank', 'noopener,noreferrer');
  }

  /**
   * Failure notice for a metadata write aimed at a page that is no longer on
   * screen. Rendered by the host rather than <wiki-metadata> so it survives
   * that panel's readonly/empty gating, and carries no Reload/Overwrite/Retry
   * — those would act on the wrong page.
   */
  #renderOrphanError() {
    if (!this._orphanMetaError) return nothing;
    return html`
      <div class="wiki-page-orphan-error">
        <span>${this._orphanMetaError}</span>
        <button
          type="button"
          class="wiki-page-orphan-dismiss"
          aria-label="Dismiss"
          @click=${() => { this._orphanMetaError = ''; }}
        >&times;</button>
      </div>
    `;
  }

  render() {
    const orphan = this.#renderOrphanError();
    if (this._loading) {
      return html`${orphan}<div class="wiki-page-loading">Loading...</div>`;
    }
    if (this._error) {
      return html`${orphan}<div class="wiki-page-error">${this._error}</div>`;
    }
    // Guard on load state, not on body text: a page with frontmatter but an
    // empty body is legitimate and must still render its metadata.
    if (!this._loaded) {
      return orphan;
    }

    const newTabUrl = '/vault/' + encodePagePath(this.page);
    const modeIcon = this._editing ? '\u{1f441}' : '\u{270e}';
    const modeTitle = this._editing ? 'Switch to view mode' : 'Switch to edit mode';
    const closeBtn = this.standalone ? nothing : html`
      <button class="wiki-close-btn dc-icon-btn" @click=${() => this._close()} title="Close wiki pane" aria-label="Close wiki pane">&times;</button>
    `;
    const rightButtons = html`
      <button class="wiki-edit-btn dc-icon-btn" @click=${() => this._toggleMode()} title=${modeTitle} aria-label=${modeTitle}>${modeIcon}</button>
      <button class="wiki-delete-btn dc-icon-btn" @click=${() => this.#deletePage()} title="Delete page" aria-label="Delete page">\u{1F5D1}</button>
      ${this.#renderBookmarkBtn()}
      <a href=${newTabUrl} target="_blank" rel="noopener" class="wiki-open-tab dc-icon-btn" title="Open in new tab" aria-label="Open in new tab">&#8599;</a>
      ${closeBtn}
    `;

    // Breadcrumb content: folder segments (clickable) + page name (not clickable) + rename
    const parts = this.page.split('/');
    const pageName = parts[parts.length - 1];
    const folderParts = parts.slice(0, -1);
    const breadcrumbContent = this._renaming
      ? html`
        <div class="wiki-rename-bar">
          <input
            class="wiki-rename-input"
            aria-label="New page path"
            .value=${this._renameValue}
            @input=${(/** @type {InputEvent} */ e) => { this._renameValue = /** @type {HTMLInputElement} */ (e.target).value; }}
            @keydown=${(/** @type {KeyboardEvent} */ e) => this.#handleRenameKey(e)}
          />
          <button class="wiki-rename-ok" @click=${() => this.#submitRename()} title="Confirm rename" aria-label="Confirm rename">\u2713</button>
          <button class="wiki-rename-cancel" @click=${() => this.#cancelRename()} title="Cancel rename" aria-label="Cancel rename">\u2717</button>
          ${this._renameError ? html`<span class="wiki-rename-error">${this._renameError}</span>` : nothing}
        </div>
      `
      : html`
        <span class="wiki-page-breadcrumbs">
          ${folderParts.map((seg, i) => {
            const folderPath = folderParts.slice(0, i + 1).join('/');
            return html`
              <button type="button" class="wiki-bc-segment" @click=${() => this.#navigateFolder(folderPath)}>${seg}</button>
              <span class="wiki-bc-sep">/</span>
            `;
          })}
          <span class="wiki-bc-page">${pageName}</span>
          <button class="wiki-rename-btn dc-icon-btn" @click=${() => this.#startRename()} title="Rename / move page" aria-label="Rename / move page">\u{270e}</button>
        </span>
      `;

    const metadataPanel = html`
      <wiki-metadata
        ?readonly=${!this._editing}
        .expanded=${this._metaExpanded}
        .frontmatter=${this._frontmatter}
        .frontmatterRaw=${this._frontmatterRaw}
        .frontmatterError=${this._frontmatterError}
        .metaError=${this._metaError}
        @metadata-change=${this._onMetadataChange}
        @metadata-raw-save=${this._onMetadataRawSave}
        @metadata-reload=${this._onMetadataReload}
        @metadata-overwrite=${this._onMetadataOverwrite}
        @metadata-retry=${this._onMetadataRetry}
      ></wiki-metadata>
    `;
    const metaToggle = this.#renderMetaToggle();
    const showMetadata = hasMetadata(this._frontmatter, this._frontmatterError, !this._editing);

    if (this._editing) {
      return html`
        <div class="wiki-page">
          ${orphan}
          <wiki-editor
            page=${this.page}
            .content=${this._body}
            .modified=${this._modified}
            .toolbarLeft=${html`${metaToggle}${breadcrumbContent}`}
            .toolbarPanel=${showMetadata ? metadataPanel : nothing}
            .toolbarExtra=${rightButtons}
            @saved=${this._onSaved}
            @reloaded=${this._onReloaded}
          ></wiki-editor>
        </div>
      `;
    }

    return html`
      <div class="wiki-page">
        ${orphan}
        <div class="wiki-page-toolbar">
          ${metaToggle}
          ${breadcrumbContent}
          <span class="wiki-editor-spacer"></span>
          ${this._modified ? html`<span class="wiki-page-date">${formatDate(this._modified)}</span>` : nothing}
          ${rightButtons}
        </div>
        ${showMetadata ? metadataPanel : nothing}
        <div class="wiki-page-body" @click=${this._handleClick}>
          ${unsafeHTML(renderMarkdown(this._body))}
        </div>
      </div>
    `;
  }
}

customElements.define('wiki-page', WikiPage);
