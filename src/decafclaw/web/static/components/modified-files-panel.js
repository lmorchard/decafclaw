import { LitElement, html, nothing, render } from 'lit';
import { formatTime } from '../lib/utils.js';
import { buildNativeWorkspaceUrl } from '../lib/api-client/index.js';
import { handleConversationLinkClick, isModifiedClick } from '../lib/conversation-links.js';
import { deriveModifiedFiles } from '../lib/modified-files.js';

/**
 * The files-modified panel (#2112), a cousin to `<subagent-panel>`.
 *
 * `chat-controls` hosts a compact button that dispatches
 * `toggle-modified-files-panel`, which this panel's owner
 * (`conversation-controls`) toggles. The rows come from the active session's
 * transcript: completed resource-writing tool results carry a validated
 * in-session link, so the list needs no per-session server state. The panel
 * groups the rows into "Workspace Files" and "Vault Pages" sections (#2203).
 *
 * Each row's path is a link carrying the same classes and data attributes
 * conversation links use, and row clicks route through the shared
 * `handleConversationLinkClick` (#2203): a plain click dispatches `file-open`
 * or `wiki-open` — the events the files/vault sidebars send — so `app.js`
 * opens the workspace file editor or the in-session wiki viewer, and the
 * panel is a shortcut into the existing navigation rather than a second
 * viewer. A modified click keeps the browser's new-tab behavior on the
 * link's href, like conversation links.
 *
 * The panel portals to a body-level `.modified-files-panel-mount` div for the
 * same reason the inspector and subagent panel do: the transformed mobile
 * sidebar would otherwise clip a fixed-position panel.
 *
 * When the control-strip trigger is in view, the panel anchors near it
 * (#2202): the trigger's viewport rect is published as `--mfp-*` CSS
 * variables, the same popover-style proximity anchoring `<picker-popup>`
 * uses. Without a trigger in view the panel keeps its default bottom-right
 * placement.
 */
export class ModifiedFilesPanel extends LitElement {
  static properties = {
    convId: { type: String },
    open: { type: Boolean, reflect: true },
    /** Active-session transcript rows, so the panel can derive the file list. */
    messages: { type: Array },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.convId = '';
    this.open = false;
    /** @type {Array<object>} */
    this.messages = [];
    /** @type {HTMLElement|null} */
    this._panelMount = null;
    /** @type {((e: MouseEvent) => void)|null} */
    this._onDocClick = null;
    /** @type {(() => void)|null} */
    this._onViewportChange = null;
    /** Inline `--mfp-*` variables anchoring the panel near the trigger (#2202). */
    this._anchorStyle = '';
  }

  connectedCallback() {
    super.connectedCallback();
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'modified-files-panel-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.#cleanupListeners();
    if (this._panelMount) {
      render(nothing, this._panelMount);
      this._panelMount.remove();
      this._panelMount = null;
    }
  }

  /** @param {Map<string, unknown>} changed */
  updated(changed) {
    if (changed.has('open')) {
      if (this.open) {
        // Anchor near the trigger button before the first paint (#2202), then
        // follow it across viewport changes while the panel is open — the
        // same resize/scroll tracking `<picker-popup>` does.
        this.#positionPanel();
        this._onViewportChange = () => {
          this.#positionPanel();
          this.requestUpdate();
        };
        window.addEventListener('resize', this._onViewportChange);
        window.addEventListener('scroll', this._onViewportChange, true);
        // Defer so the click that opened the panel does not immediately close
        // it (same reason as the context inspector and subagent panel).
        requestAnimationFrame(() => {
          if (!this.open) return;
          this._onDocClick = (e) => {
            if (this._panelMount?.contains(/** @type {Node} */ (e.target))) return;
            if (this.contains(/** @type {Node} */ (e.target))) return;
            const target = e.target instanceof Element ? e.target : null;
            if (target?.closest('chat-controls .modified-files-open-btn, .modified-files-menu-item')) return;
            this.dispatchEvent(new Event('close'));
          };
          document.addEventListener('click', this._onDocClick, true);
        });
      } else {
        this.#cleanupListeners();
        this._anchorStyle = '';
      }
    }
    // The panel lives outside the component's render root, so every update
    // re-renders it into the body-level mount explicitly. Pass the host so a
    // row handler runs with this element as `this`; otherwise its `file-open`
    // event originates on the `<tr>` and skips this element's listeners.
    if (this._panelMount) {
      render(this.#panel(), this._panelMount, { host: this });
    }
  }

  #cleanupListeners() {
    if (this._onDocClick) {
      document.removeEventListener('click', this._onDocClick, true);
      this._onDocClick = null;
    }
    if (this._onViewportChange) {
      window.removeEventListener('resize', this._onViewportChange);
      window.removeEventListener('scroll', this._onViewportChange, true);
      this._onViewportChange = null;
    }
  }

  /**
   * Popover-style proximity anchoring (#2202), mirroring `<picker-popup>`:
   * read the control-strip trigger's viewport rect and publish the position
   * as `--mfp-*` variables the panel's fixed layout consumes, so the panel
   * opens beside the button that summoned it instead of a detached corner.
   * The control strip hugs the viewport bottom, so the panel flips above the
   * trigger when the space below is too small for a usable list. With no
   * trigger in view, the panel keeps its default bottom-right placement.
   */
  #positionPanel() {
    const trigger = document.querySelector('.modified-files-open-btn');
    if (!trigger) {
      this._anchorStyle = '';
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const viewportWidth = window.innerWidth || 1024;
    const viewportHeight = window.innerHeight || 768;
    const width = Math.min(600, viewportWidth - 16);
    const left = Math.min(Math.max(8, rect.left), Math.max(8, viewportWidth - width - 8));
    const spaceBelow = viewportHeight - rect.bottom - 8;
    const spaceAbove = rect.top - 8;
    if (spaceBelow < 200 && spaceAbove > spaceBelow) {
      const bottom = viewportHeight - rect.top + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceAbove));
      this._anchorStyle = `--mfp-left:${left}px;--mfp-right:auto;--mfp-top:auto;`
        + `--mfp-bottom:${bottom}px;--mfp-width:${width}px;--mfp-max:${maxHeight}px;`;
    } else {
      const top = rect.bottom + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceBelow));
      this._anchorStyle = `--mfp-left:${left}px;--mfp-right:auto;--mfp-top:${top}px;`
        + `--mfp-bottom:auto;--mfp-width:${width}px;--mfp-max:${maxHeight}px;`;
    }
  }

  /**
   * Clock time for a touch today, with a short date prefix once the span
   * crosses midnight. Absolute time avoids a ticking clock for an idle panel.
   * @param {string} ts
   * @returns {string}
   */
  #touchedAt(ts) {
    const touched = new Date(ts);
    if (Number.isNaN(touched.getTime())) return '';
    const now = new Date();
    const sameYear = touched.getFullYear() === now.getFullYear();
    const sameDay = sameYear
      && touched.getMonth() === now.getMonth()
      && touched.getDate() === now.getDate();
    if (sameDay) return formatTime(ts);
    const date = touched.toLocaleDateString([], sameYear
      ? { month: 'short', day: 'numeric' }
      : { year: 'numeric', month: 'short', day: 'numeric' });
    return `${date} ${formatTime(ts)}`;
  }

  /**
   * The href behind a row link, mirroring the conversation links tool rows
   * render (#1829): workspace rows point at the raw workspace route, vault
   * rows at the in-session vault viewer route. A plain click is routed
   * in-session by `handleConversationLinkClick`; the href only serves
   * modified clicks, which keep the browser's new-tab behavior.
   * @param {{kind: string, path: string}} file
   * @returns {string}
   */
  #linkHref(file) {
    if (file.kind === 'vault') {
      return '/vault/' + file.path.split('/').map(encodeURIComponent).join('/');
    }
    return buildNativeWorkspaceUrl(file.path, 'raw');
  }

  /**
   * Row click: route through the shared conversation-link router so panel
   * rows open exactly like conversation links — a plain click opens the
   * target in the in-session viewer/editor, a modified click keeps the
   * browser's new-tab behavior on the link's href. Clicks on the row's other
   * cells carry no anchor target for the router, so they route through the
   * same handlers directly.
   * @param {MouseEvent} event
   * @param {{kind: string, path: string}} file
   */
  #handleRowClick(event, file) {
    if (!file.path || isModifiedClick(event)) return;
    const handlers = {
      showWikiPage: (page) => this.dispatchEvent(new CustomEvent('wiki-open', {
        detail: { page },
        bubbles: true,
        composed: true,
      })),
      showFilePage: (path) => this.dispatchEvent(new CustomEvent('file-open', {
        detail: { path },
        bubbles: true,
        composed: true,
      })),
    };
    if (!handleConversationLinkClick(event, handlers)) {
      // The click landed on a non-anchor cell (action/when): route the row's
      // resource through the same handlers the router would have called.
      if (file.kind === 'vault') handlers.showWikiPage(file.path);
      else handlers.showFilePage(file.path);
    }
    // The panel is only a shortcut, so close after the handoff.
    this.dispatchEvent(new Event('close'));
  }

  render() {
    // The panel renders into this._panelMount (document.body) via updated();
    // the host itself stays an empty anchor in its parent template.
    return nothing;
  }

  #panel() {
    if (!this.open) return nothing;
    const files = deriveModifiedFiles(this.messages);
    const sections = [
      { title: 'Workspace Files', files: files.filter((file) => file.kind === 'workspace') },
      { title: 'Vault Pages', files: files.filter((file) => file.kind === 'vault') },
    ].filter((section) => section.files.length > 0);

    return html`
      <div class="modified-files-panel" role="dialog" aria-modal="true" aria-label="Files modified in this session"
           style=${this._anchorStyle}
           @click=${(e) => e.stopPropagation()}>
        <div class="modified-files-panel-header dc-overlay-header">
          <h3>Files modified</h3>
          <button
            type="button"
            class="modified-files-panel-close dc-overlay-close-x"
            title="Close files modified"
            aria-label="Close files modified"
            @click=${() => this.dispatchEvent(new Event('close'))}
          >&times;</button>
        </div>
        ${files.length === 0 ? html`
          <p class="modified-files-empty">No files modified in this session</p>
        ` : html`
          <div class="modified-files-panel-body">
            <table class="modified-files-table">
              <thead>
                <tr>
                  <th scope="col">Path</th>
                  <th scope="col">Action</th>
                  <th scope="col">When</th>
                </tr>
              </thead>
              <tbody>
                ${sections.map((section) => html`
                  <tr class="modified-files-section-row">
                    <td colspan="3" class="modified-files-section">${section.title}</td>
                  </tr>
                  ${section.files.map((file) => html`
                    <tr class="modified-files-row" data-kind=${file.kind}
                        @click=${(e) => this.#handleRowClick(/** @type {MouseEvent} */ (e), file)}>
                      <td class="modified-files-path">
                        <a class=${`modified-files-path-link ${file.kind === 'vault' ? 'wiki-link' : 'workspace-link'}`}
                           href=${this.#linkHref(file)}
                           data-workspace-path=${file.kind === 'workspace' ? file.path : nothing}
                           data-wiki-page=${file.kind === 'vault' ? file.path : nothing}
                           title=${file.path}>${file.path}</a>
                      </td>
                      <td class="modified-files-action">${file.action}</td>
                      <td class="modified-files-when">${this.#touchedAt(file.timestamp)}</td>
                    </tr>
                  `)}
                `)}
              </tbody>
            </table>
          </div>
        `}
      </div>
    `;
  }
}

customElements.define('modified-files-panel', ModifiedFilesPanel);
