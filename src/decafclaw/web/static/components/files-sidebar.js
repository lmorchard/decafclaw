import { LitElement, html, nothing } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { activateOnEnterOrSpace } from '../lib/row-activation.js';
import { isBookmarked, load as loadBookmarks, subscribe as subscribeBookmarks, toggle as toggleBookmark } from '../lib/bookmarks-store.js';

/**
 * @typedef {import('../lib/api-client/index.js').WorkspaceFileEntry} FileEntry
 * @typedef {import('../lib/api-client/index.js').WorkspaceFolderEntry} FolderEntry
 */

export class FilesSidebar extends LitElement {
  static properties = {
    active: { type: Boolean },
    _currentFolder: { type: String, state: true },
    _files: { type: Array, state: true },
    _folders: { type: Array, state: true },
    _recentFiles: { type: Array, state: true },
    _view: { type: String, state: true },
    _loading: { type: Boolean, state: true },
    _showHidden: { type: Boolean, state: true },
    _openFilePath: { type: String, state: true },
    _everActivated: { type: Boolean, state: true },
    _bookmarks: { type: Object, state: true },
    _searchQuery: { type: String, state: true },
    _searchResults: { type: Array, state: true },
    _searchPending: { type: Boolean, state: true },
    _searchError: { type: String, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.active = false;
    this._currentFolder = '';
    /** @type {FileEntry[]} */
    this._files = [];
    /** @type {FolderEntry[]} */
    this._folders = [];
    /** @type {FileEntry[]} */
    this._recentFiles = [];
    this._view = 'browse'; // 'browse' | 'recent'
    this._loading = false;
    this._showHidden = localStorage.getItem('files-show-hidden') === 'true';
    /** @type {string|null} */
    this._openFilePath = null;
    // Set to true on first Files-tab activation. Gates the workspace-file-deleted
    // listener so it doesn't fire before the user has opened the Files tab.
    this._everActivated = false;
    /** @type {import('../lib/api-client/index.js').BookmarksResponse} */
    this._bookmarks = { files: [], vault: [] };
    /** @type {string} current filename-search query (#2021) */
    this._searchQuery = '';
    /** @type {import('../lib/api-client/index.js').WorkspaceFileEntry[]} */
    this._searchResults = [];
    this._searchPending = false;
    this._searchError = '';
    /** @type {ReturnType<typeof setTimeout>|null} */
    this._searchTimer = null;
    /** @type {number} newest search request; stale responses are dropped */
    this._searchSeq = 0;
  }

  connectedCallback() {
    super.connectedCallback();
    this._onFileDeleted = () => {
      if (!this._everActivated) return;
      if (this._searchQuery.trim()) void this.#runSearch(this._searchQuery, { silent: true });
      else this.#refresh();
    };
    window.addEventListener('workspace-file-deleted', this._onFileDeleted);
    // Auto-refetch current view on agent turn completion so newly-written files
    // appear without the user hitting Refresh. Scoped to the active tab to
    // avoid wasted fetches when the sidebar is showing something else.
    this._onTurnComplete = () => {
      if (!this.active || !this._everActivated) return;
      // Silent refetch — keep the existing listing visible instead of swapping
      // it for the "Loading files..." placeholder.
      if (this._searchQuery.trim()) void this.#runSearch(this._searchQuery, { silent: true });
      else this.#refresh({ silent: true });
    };
    window.addEventListener('turn-complete', this._onTurnComplete);
    // Pinned Bookmarks section (#1086): shared store, one GET per session.
    this._unsubBookmarks = subscribeBookmarks(snap => { this._bookmarks = snap; });
    void loadBookmarks();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('workspace-file-deleted', this._onFileDeleted);
    window.removeEventListener('turn-complete', this._onTurnComplete);
    if (this._unsubBookmarks) this._unsubBookmarks();
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
  }

  /** @param {Map} changedProps */
  updated(changedProps) {
    // Re-fetch on every false→true transition of `active`, mirroring
    // <vault-sidebar>. `_everActivated` stays as a latch so the
    // workspace-file-deleted listener doesn't fire before the user has ever
    // opened the Files tab.
    if (changedProps.has('active') && this.active && !changedProps.get('active')) {
      this._everActivated = true;
      if (this._searchQuery.trim()) void this.#runSearch(this._searchQuery, { silent: true });
      else this.#refresh();
    }
  }

  /** @param {{silent?: boolean}} [opts] */
  #refresh(opts = {}) {
    if (this._view === 'recent') this.#fetchRecent(opts);
    else this.#fetchBrowse(opts);
  }

  /** @param {{silent?: boolean}} [opts] */
  async #fetchBrowse(opts = {}) {
    const silent = opts.silent === true;
    if (!silent) this._loading = true;
    try {
      const data = await DefaultService.workspaceListApiWorkspaceGet(this._currentFolder || undefined);
      this._folders = data.folders || [];
      this._files = data.files || [];
    } catch (e) {
      if (silent) {
        if (e instanceof ApiError) {
          console.debug('files-sidebar: silent refresh got non-ok response', e.status);
        } else {
          console.debug('files-sidebar: silent refresh failed', e);
        }
        return;
      }
      this._folders = [];
      this._files = [];
      if (e instanceof ApiError && e.status === 404) this._currentFolder = '';
    } finally {
      if (!silent) this._loading = false;
    }
  }

  /** @param {{silent?: boolean}} [opts] */
  async #fetchRecent(opts = {}) {
    const silent = opts.silent === true;
    if (!silent) this._loading = true;
    try {
      const data = await DefaultService.workspaceRecentApiWorkspaceRecentGet();
      this._recentFiles = data.files || [];
    } catch (e) {
      if (silent) {
        if (e instanceof ApiError) {
          console.debug('files-sidebar: silent refresh got non-ok response', e.status);
        } else {
          console.debug('files-sidebar: silent refresh failed', e);
        }
        return;
      }
      this._recentFiles = [];
    } finally {
      if (!silent) this._loading = false;
    }
  }

  #switchView(view) {
    this._view = view;
    if (view === 'recent') this.#fetchRecent();
    else this.#fetchBrowse();
  }

  /** @param {string} folderPath */
  #navigateToFolder(folderPath) {
    this._currentFolder = folderPath;
    if (this._view !== 'browse') this._view = 'browse';
    this.#fetchBrowse();
  }

  /**
   * Public: navigate the sidebar to a specific folder.
   * @param {string} folderPath
   */
  navigateToFolder(folderPath) {
    this.#navigateToFolder(folderPath);
  }

  /**
   * Navigate the sidebar to the folder containing a given file path.
   * @param {string} filePath
   */
  navigateToFileFolder(filePath) {
    this._openFilePath = filePath;
    // Recent view isn't folder-scoped — clicking a recent file shouldn't
    // refetch the browse list (and thus blank the list / reset scroll).
    if (this._view === 'recent') return;
    const lastSlash = filePath.lastIndexOf('/');
    const folder = lastSlash >= 0 ? filePath.substring(0, lastSlash) : '';
    if (folder !== this._currentFolder) {
      this._currentFolder = folder;
      this.#fetchBrowse();
    }
  }

  /** Clear the open file highlight (called when file pane is closed). */
  clearOpenFile() {
    this._openFilePath = null;
  }

  /** @param {FileEntry} f */
  #handleFileClick(f) {
    if (f.secret) return;
    this.dispatchEvent(new CustomEvent('file-open', {
      detail: { path: f.path, kind: f.kind, readonly: f.readonly },
      bubbles: true,
      composed: true,
    }));
  }

  /**
   * Accessible name for a file row. Secret files do not open, so say why.
   * @param {FileEntry} f
   * @param {string} name - the name or path that the row shows
   */
  #fileRowLabel(f, name) {
    return f.secret ? `${name}, hidden from the UI by policy` : `Open file ${name}`;
  }

  #toggleShowHidden() {
    this._showHidden = !this._showHidden;
    localStorage.setItem('files-show-hidden', String(this._showHidden));
  }

  /** Format a UNIX-seconds timestamp as a short relative time. */
  #formatRelativeTime(mtime) {
    const seconds = Math.floor((Date.now() / 1000) - mtime);
    if (seconds < 60) return 'just now';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    if (days < 30) return `${days}d ago`;
    return new Date(mtime * 1000).toLocaleDateString();
  }

  /** Format a byte count as a short human-readable size (e.g. "1.2 KB"). */
  #formatBytes(n) {
    if (n == null || isNaN(n)) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    return `${(n / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }

  /** @param {FileEntry} f */
  #fileIcon(f) {
    if (f.secret) return '\u{1F510}'; // 🔐
    if (f.readonly) return '\u{1F512}'; // 🔒
    if (f.kind === 'image') return '\u{1F5BC}\u{FE0F}'; // 🖼️
    if (f.kind === 'text') return '\u{1F4C4}'; // 📄
    return '\u{1F4E6}'; // 📦
  }

  /** @param {string} name */
  #isHidden(name) {
    return name.startsWith('.');
  }

  #renderBreadcrumbs() {
    if (!this._currentFolder) {
      return html`<span class="vault-breadcrumb-segment active">files</span>`;
    }
    const segments = this._currentFolder.split('/');
    return html`
      <button type="button" class="vault-breadcrumb-segment" @click=${() => this.#navigateToFolder('')}>files</button>
      ${segments.map((seg, i) => {
        const path = segments.slice(0, i + 1).join('/');
        const isLast = i === segments.length - 1;
        return html`
          <span class="vault-breadcrumb-sep">/</span>
          ${isLast
            ? html`<span class="vault-breadcrumb-segment active">${seg}</span>`
            : html`<button type="button" class="vault-breadcrumb-segment" @click=${() => this.#navigateToFolder(path)}>${seg}</button>`
          }
        `;
      })}
    `;
  }

  // ── Bookmarks (#1086) ─────────────────────────────────────────────────

  /** @param {import('../lib/api-client/index.js').BookmarkEntry} b */
  #openBookmark(b) {
    if (b.kind === 'dir') {
      this.#navigateToFolder(b.path);
      return;
    }
    // No kind in the detail: app.js infers text/image/binary from the path.
    this.dispatchEvent(new CustomEvent('file-open', {
      detail: { path: b.path },
      bubbles: true,
      composed: true,
    }));
  }

  #renderBookmarks() {
    const entries = this._bookmarks.files;
    if (!entries.length) return nothing;
    return html`
      <div class="bookmark-section">
        <div class="bookmark-section-header">\u{1F516} Bookmarks</div>
        ${entries.map(b => html`
          <div class="bookmark-row" title=${b.path}
            tabindex="0"
            aria-label=${b.kind === 'dir' ? `Open folder ${b.label}` : `Open file ${b.label}`}
            @click=${() => this.#openBookmark(b)}
            @keydown=${activateOnEnterOrSpace(() => this.#openBookmark(b))}>
            <span class="conv-title">${b.kind === 'dir' ? '\u{1F4C1}' : '\u{1F4C4}'} ${b.label}</span>
          </div>
        `)}
      </div>
    `;
  }

  /**
   * ☆/★ toggle rendered on folder rows.
   * @param {import('../lib/bookmarks-store.js').BookmarkTarget} target
   * @param {string} folderPath
   * @param {string} folderName
   */
  #folderBookmarkBtn(target, folderPath, folderName) {
    const on = this._bookmarks[target].some(b => b.path === folderPath);
    const title = on ? 'Remove bookmark' : 'Bookmark this folder';
    return html`
      <button type="button" class="folder-bm-btn dc-icon-btn ${on ? 'active' : ''}"
        title=${title} aria-label=${`${on ? 'Remove' : 'Add'} bookmark for ${folderName}`}
        @click=${(/** @type {Event} */ e) => { e.stopPropagation(); void this.#toggleFolderBookmark(target, folderPath, folderName); }}>
        ${on ? '★' : '☆'}
      </button>
    `;
  }

  /**
   * @param {import('../lib/bookmarks-store.js').BookmarkTarget} target
   * @param {string} folderPath
   * @param {string} folderName
   */
  async #toggleFolderBookmark(target, folderPath, folderName) {
    try {
      await toggleBookmark(target, folderPath, target === 'files' ? 'dir' : 'folder', folderName);
    } catch (e) {
      if (e instanceof ApiError) {
        console.debug('files-sidebar: bookmark toggle failed', e.status);
      } else {
        console.debug('files-sidebar: bookmark toggle failed', e);
      }
    }
  }


  #renderBrowse() {
    const folders = this._showHidden
      ? this._folders
      : this._folders.filter(f => !this.#isHidden(f.name));
    const files = this._showHidden
      ? this._files
      : this._files.filter(f => !this.#isHidden(f.name));
    const hasContent = folders.length > 0 || files.length > 0;
    return html`
      <div class="vault-breadcrumbs">${this.#renderBreadcrumbs()}</div>
      ${folders.map(f => html`
        <div class="conv-item wiki-item wiki-folder-item" title=${f.path}
          tabindex="0" aria-label=${`Open folder ${f.name}`}
          @click=${() => this.#navigateToFolder(f.path)}
          @keydown=${activateOnEnterOrSpace(() => this.#navigateToFolder(f.path))}>
          <span class="conv-title">\u{1F4C1} ${f.name}</span>
          ${this.#folderBookmarkBtn('files', f.path, f.name)}
        </div>
      `)}
      ${files.map(f => {
        const isOpen = f.path === this._openFilePath;
        const secretTitle = f.secret ? 'This file is hidden from the UI by policy' : f.path;
        return html`
          <div
            class="conv-item wiki-item ${isOpen ? 'active' : ''} ${f.secret ? 'secret' : ''}"
            tabindex="0"
            aria-label=${this.#fileRowLabel(f, f.name)}
            @click=${() => this.#handleFileClick(f)}
            @keydown=${activateOnEnterOrSpace(() => this.#handleFileClick(f))}
            title=${secretTitle}
          >
            <span class="conv-title">${this.#fileIcon(f)} ${f.name}</span>
            <span class="recent-time">${this.#formatRelativeTime(f.modified)} · ${this.#formatBytes(f.size)}</span>
          </div>
        `;
      })}
      ${!hasContent
        ? html`<p style="padding: 1rem; color: var(--pico-muted-color);">${this._loading ? 'Loading files...' : 'Empty folder.'}</p>`
        : nothing
      }
    `;
  }

  #renderRecent() {
    const files = this._showHidden
      ? this._recentFiles
      : this._recentFiles.filter(f => !this.#isHidden(f.name));
    if (!files.length) {
      return html`<p style="padding: 1rem; color: var(--pico-muted-color);">${this._loading ? 'Loading files...' : 'No recent changes.'}</p>`;
    }
    return html`
      ${files.map(f => {
        const isOpen = f.path === this._openFilePath;
        const lastSlash = f.path.lastIndexOf('/');
        const folder = lastSlash >= 0 ? f.path.substring(0, lastSlash) : '';
        const secretTitle = f.secret ? 'This file is hidden from the UI by policy' : f.path;
        return html`
          <div
            class="conv-item wiki-item recent-item ${isOpen ? 'active' : ''} ${f.secret ? 'secret' : ''}"
            tabindex="0"
            aria-label=${this.#fileRowLabel(f, f.path)}
            @click=${() => this.#handleFileClick(f)}
            @keydown=${activateOnEnterOrSpace(() => this.#handleFileClick(f))}
            title=${secretTitle}
          >
            ${folder ? html`<span class="recent-folder">${folder}/</span>` : nothing}
            <span class="conv-title">${this.#fileIcon(f)} ${f.name}</span>
            <span class="recent-time">${this.#formatRelativeTime(f.modified)} · ${this.#formatBytes(f.size)}</span>
          </div>
        `;
      })}
    `;
  }

  // ── Search (#2021) ────────────────────────────────────────────────────
  // The workspace index holds file names, not contents. The placeholder and
  // empty state say so, so a name-only match is never mistaken for content
  // search.

  /** Search input above the browse/recent content, mirroring chat search. */
  #renderSearchBox() {
    const hasQuery = Boolean(this._searchQuery.trim());
    return html`
      <div class="conv-search">
        <input
          class="conv-search-input files-search-input"
          type="search"
          placeholder="Search file names…"
          aria-label="Search file names (file contents are not indexed)"
          .value=${this._searchQuery}
          aria-busy=${this._searchPending ? 'true' : 'false'}
          @input=${this.#handleSearchInput}
          @keydown=${this.#handleSearchKeydown}
        />
        ${hasQuery ? html`
          <button
            type="button"
            class="conv-search-clear dc-icon-btn"
            title="Clear search"
            aria-label="Clear search"
            @click=${() => { this.#clearSearch(); this.#focusSearchInput(); }}
          >×</button>
        ` : nothing}
      </div>
    `;
  }

  /** @param {InputEvent} e */
  #handleSearchInput(e) {
    const query = /** @type {HTMLInputElement} */ (e.target).value;
    this._searchQuery = query;
    // Invalidate any in-flight request for an older query.
    this._searchSeq++;
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    if (!query.trim()) {
      this._searchSeq++;
      this._searchResults = [];
      this._searchPending = false;
      this._searchError = '';
      return;
    }
    this._searchPending = true;
    this._searchTimer = setTimeout(() => {
      this._searchTimer = null;
      void this.#runSearch(query);
    }, 200);
  }

  /** @param {KeyboardEvent} e */
  #handleSearchKeydown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      this.#clearSearch();
      this.#focusSearchInput();
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (this._searchTimer) {
        clearTimeout(this._searchTimer);
        this._searchTimer = null;
      }
      void this.#runSearch(this._searchQuery);
    }
  }

  /**
   * @param {string} query
   * @param {{silent?: boolean}} [opts]
   */
  async #runSearch(query, opts = {}) {
    if (!query.trim()) return;
    const silent = opts.silent === true;
    const seq = ++this._searchSeq;
    if (!silent) this._searchPending = true;
    this._searchError = '';
    try {
      const data = await DefaultService.workspaceSearchApiWorkspaceSearchGet(query, 20);
      if (seq !== this._searchSeq) return;
      this._searchResults = data.results || [];
    } catch (err) {
      if (seq !== this._searchSeq) return;
      if (!silent) {
        this._searchResults = [];
        this._searchError = 'Search failed';
      }
      console.error('File name search failed:', err instanceof ApiError ? err.body?.error : err);
    } finally {
      if (seq === this._searchSeq && !silent) this._searchPending = false;
    }
  }

  #clearSearch() {
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    this._searchSeq++;
    this._searchQuery = '';
    this._searchResults = [];
    this._searchPending = false;
    this._searchError = '';
  }

  #focusSearchInput() {
    /** @type {HTMLInputElement|null} */ (this.querySelector('.files-search-input'))?.focus();
  }

  /** @param {FileEntry} f */
  #selectSearchResult(f) {
    if (f.secret) return;
    this._openFilePath = f.path;
    this.#handleFileClick(f);
    this.#clearSearch();
  }

  #renderSearchResults() {
    if (this._searchError) {
      return html`<p class="conv-search-status" role="alert">${this._searchError}</p>`;
    }
    if (this._searchPending && this._searchResults.length === 0) {
      return html`<p class="conv-search-status">Searching…</p>`;
    }
    const results = this._showHidden
      ? this._searchResults
      : this._searchResults.filter(f => !this.#isHidden(f.name));
    if (results.length === 0) {
      return html`<p class="conv-search-status">No matching file names — search matches paths only, not file contents.</p>`;
    }
    return html`
      <div class="conv-search-results" role="list" aria-label="File name search results">
        ${results.map((f) => {
          const lastSlash = f.path.lastIndexOf('/');
          const folder = lastSlash >= 0 ? f.path.substring(0, lastSlash) : '';
          const secretTitle = f.secret ? 'This file is hidden from the UI by policy' : f.path;
          return html`
            <div
              class="conv-item wiki-item conv-search-result ${f.secret ? 'secret' : ''}"
              role="listitem"
              tabindex="0"
              aria-label=${this.#fileRowLabel(f, f.path)}
              @click=${(/** @type {MouseEvent} */ e) => {
                if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
                this.#selectSearchResult(f);
              }}
              @keydown=${activateOnEnterOrSpace(() => this.#selectSearchResult(f))}
              title=${secretTitle}
            >
              <div class="conv-search-body">
                <div class="conv-search-heading">
                  <span class="conv-title">${this.#fileIcon(f)} ${f.name}</span>
                </div>
                <span class="conv-search-meta">${folder ? `${folder}/` : ''}${this.#formatRelativeTime(f.modified)} · ${this.#formatBytes(f.size)}</span>
              </div>
            </div>
          `;
        })}
      </div>
    `;
  }

  render() {
    return html`
      <div class="conv-list">
        ${this.#renderSearchBox()}
        ${this._searchQuery.trim() ? this.#renderSearchResults() : html`
        ${this.#renderBookmarks()}
        <div class="vault-view-toggle">
          <button class="${this._view === 'browse' ? 'active' : ''}"
            @click=${() => this.#switchView('browse')}>Browse</button>
          <button class="${this._view === 'recent' ? 'active' : ''}"
            @click=${() => this.#switchView('recent')}>Recent</button>
        </div>
        <div class="vault-action-btns">
          <label style="display:flex;align-items:center;gap:0.4rem;font-size:0.85em;margin:0;cursor:pointer;">
            <input type="checkbox" .checked=${this._showHidden} @change=${() => this.#toggleShowHidden()} style="margin:0;" />
            Show hidden
          </label>
          <button class="outline" @click=${() => this.#refresh()} title="Refresh">Refresh</button>
        </div>
        ${this._view === 'browse' ? this.#renderBrowse() : this.#renderRecent()}
        `}
      </div>
    `;
  }
}

customElements.define('files-sidebar', FilesSidebar);
