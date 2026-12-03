import { LitElement, html, nothing, render } from 'lit';
import { formatTime } from '../lib/utils.js';
import { deriveModifiedFiles } from '../lib/modified-files.js';

/**
 * The files-modified panel (#2112), a cousin to `<subagent-panel>`.
 *
 * `chat-controls` hosts a compact button that dispatches
 * `toggle-modified-files-panel`, which this panel's owner
 * (`conversation-controls`) toggles. The rows come from the active session's
 * transcript: completed workspace write/edit tool results carry a validated
 * workspace link, so the list needs no per-session server state.
 *
 * Clicking a row dispatches `file-open`, the same event the files sidebar
 * uses. `app.js` turns that into the workspace file editor, so the panel is a
 * shortcut into the existing navigation rather than a second viewer.
 *
 * The panel portals to a body-level `.modified-files-panel-mount` div for the
 * same reason the inspector and subagent panel do: the transformed mobile
 * sidebar would otherwise clip a fixed-position panel.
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

  /** @param {string} path */
  #handleRowClick(path) {
    if (!path) return;
    // Match the files sidebar: `file-open` with a path opens the workspace
    // file editor. The panel is only a shortcut, so close after the handoff.
    this.dispatchEvent(new CustomEvent('file-open', {
      detail: { path },
      bubbles: true,
      composed: true,
    }));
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

    return html`
      <div class="modified-files-panel" role="dialog" aria-modal="true" aria-label="Files modified in this session"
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
          <table class="modified-files-table">
            <thead>
              <tr>
                <th scope="col">Path</th>
                <th scope="col">Action</th>
                <th scope="col">When</th>
              </tr>
            </thead>
            <tbody>
              ${files.map((file) => html`
                <tr class="modified-files-row" data-path=${file.path}
                    @click=${() => this.#handleRowClick(file.path)}>
                  <td class="modified-files-path">
                    <button type="button" class="modified-files-path-btn"
                            title=${file.path}>${file.path}</button>
                  </td>
                  <td class="modified-files-action">${file.action}</td>
                  <td class="modified-files-when">${this.#touchedAt(file.timestamp)}</td>
                </tr>
              `)}
            </tbody>
          </table>
        `}
      </div>
    `;
  }
}

customElements.define('modified-files-panel', ModifiedFilesPanel);
