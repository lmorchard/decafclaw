import { LitElement, html, nothing } from 'lit';
import { DefaultService } from '../lib/api-client/index.js';
import { activateOnEnterOrSpace } from '../lib/row-activation.js';

/**
 * Tag rows carry vault paths with `.md` (from /api/vault/tags), while pages
 * opened elsewhere use extensionless paths. Compare without the suffix.
 * @param {string|null} path
 */
const withoutMd = (path) => (path || '').replace(/\.md$/, '');

export class TagsSidebar extends LitElement {
  static properties = {
    active: { type: Boolean },
    // Page open in the wiki pane, set by conversation-sidebar. Independent
    // of _selectedTag: it highlights whenever a list containing it renders.
    openPage: { type: String, attribute: false },
    _tags: { type: Array, state: true },
    _loading: { type: Boolean, state: true },
    _selectedTag: { type: String, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.active = false;
    /** @type {string|null} */
    this.openPage = null;
    /** @type {import('../lib/api-client/index.js').VaultTagEntry[]} */
    this._tags = [];
    this._loading = false;
    /** @type {string|null} */
    this._selectedTag = null;
  }

  connectedCallback() {
    super.connectedCallback();
    this._onVaultChanged = () => {
      if (this.active) this.#fetchTags();
    };
    window.addEventListener('vault-changed', this._onVaultChanged);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('vault-changed', this._onVaultChanged);
  }

  /** @param {Map} changedProps */
  updated(changedProps) {
    // Re-fetch on every false→true transition of `active`.
    if (changedProps.has('active') && this.active && !changedProps.get('active')) {
      this.#fetchTags();
    }
  }

  async #fetchTags() {
    this._loading = true;
    try {
      const data = await DefaultService.vaultTagsApiVaultTagsGet();
      this._tags = data.tags;
    } catch {
      this._tags = [];
    } finally {
      this._loading = false;
    }
  }

  /** @param {string} tag */
  #selectTag(tag) {
    this._selectedTag = tag;
  }

  #clearSelection() {
    this._selectedTag = null;
  }

  /** @param {string} page */
  #openPage(page) {
    // Send the same extensionless form the Vault list and page reads use
    // (`rel.with_suffix("")`), so `?vault=` URLs carry no `.md` and the
    // Vault sidebar's exact comparison highlights the row (#949).
    // `fromTags` tells app.js to keep the sidebar on the Tags tab, where
    // the highlight is visible (#949).
    this.dispatchEvent(new CustomEvent('wiki-open', {
      detail: { page: withoutMd(page), fromTags: true },
      bubbles: true,
      composed: true,
    }));
  }

  #renderTagList() {
    if (!this._tags.length) {
      return html`<p style="padding: 1rem; color: var(--pico-muted-color);">${this._loading ? 'Loading tags...' : 'No tags found.'}</p>`;
    }
    return html`
      ${this._tags.map(t => html`
        <div class="conv-item wiki-item" title=${t.tag}
          tabindex="0" aria-label=${`Open tag ${t.tag}`}
          @click=${() => this.#selectTag(t.tag)}
          @keydown=${activateOnEnterOrSpace(() => this.#selectTag(t.tag))}>
          <span class="conv-title">${t.tag}</span>
          <span class="conv-type-badge">${t.count}</span>
        </div>
      `)}
    `;
  }

  #renderTagPages() {
    const entry = this._tags.find(t => t.tag === this._selectedTag);
    const pages = entry?.pages || [];
    const openPage = this.openPage ? withoutMd(this.openPage) : null;
    return html`
      <div class="vault-breadcrumbs">
        <button type="button" class="vault-breadcrumb-segment" @click=${() => this.#clearSelection()}>tags</button>
        <span class="vault-breadcrumb-sep">/</span>
        <span class="vault-breadcrumb-segment active">${this._selectedTag}</span>
      </div>
      ${pages.length
        ? pages.map(p => html`
            <div class="conv-item wiki-item ${withoutMd(p) === openPage ? 'active' : ''}" title=${p}
              tabindex="0" aria-label=${`Open page ${p}`}
              @click=${() => this.#openPage(p)}
              @keydown=${activateOnEnterOrSpace(() => this.#openPage(p))}>
              <span class="conv-title">${p}</span>
            </div>
          `)
        : html`<p style="padding: 1rem; color: var(--pico-muted-color);">No pages.</p>`
      }
    `;
  }

  render() {
    return html`
      <div class="conv-list">
        ${this._selectedTag ? this.#renderTagPages() : this.#renderTagList()}
      </div>
    `;
  }
}

customElements.define('tags-sidebar', TagsSidebar);
