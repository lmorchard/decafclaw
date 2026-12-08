import { LitElement, html, nothing, render } from 'lit';
import { DefaultService } from '../lib/api-client/index.js';
import { showToast } from '../lib/toast.js';

/** @typedef {import('../lib/api-client/index.js').McpServerInfo} McpServerInfo */

/** @param {number} bytes */
function formatBytes(bytes) {
  if (!bytes) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

/**
 * MCP server panel (#2263): global enable/disable and per-conversation
 * suppression, with tool count and schema payload size.
 *
 * `chat-controls` hosts the plug button that dispatches `toggle-mcp-panel`;
 * `conversation-controls` owns this panel and toggles its `open` property.
 * Global toggles persist in `mcp_servers.json` and apply live; conversation
 * toggles write the session sidecar and hide the server's tools only for this
 * conversation. The panel portals to a body-level mount like the context
 * inspector so a transformed mobile sidebar cannot clip it.
 */
export class McpPanel extends LitElement {
  static properties = {
    convId: { type: String },
    open: { type: Boolean, reflect: true },
    _rows: { type: Array, state: true },
    _loading: { type: Boolean, state: true },
    _error: { type: String, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.convId = '';
    this.open = false;
    /** @type {McpServerInfo[]} */
    this._rows = [];
    this._loading = false;
    this._error = '';
    /** @type {HTMLElement|null} */
    this._panelMount = null;
    /** @type {(() => void)|null} */
    this._onDocClick = null;
  }

  connectedCallback() {
    super.connectedCallback();
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'mcp-panel-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.#removeDocClick();
    if (this._panelMount) {
      render(nothing, this._panelMount);
      this._panelMount.remove();
      this._panelMount = null;
    }
  }

  updated(changed) {
    if ((changed.has('open') || changed.has('convId')) && this.open && this.convId) {
      this.#fetchRows();
    }
    if (changed.has('open')) {
      if (this.open) {
        // Defer so the click that opened the panel does not close it again.
        requestAnimationFrame(() => {
          if (!this.open) return;
          this._onDocClick = (e) => {
            if (this._panelMount?.contains(/** @type {Node} */ (e.target))) return;
            if (this.contains(/** @type {Node} */ (e.target))) return;
            const target = e.target instanceof Element ? e.target : null;
            if (target?.closest('chat-controls .mcp-open-btn')) return;
            this.dispatchEvent(new Event('close'));
          };
          document.addEventListener('click', this._onDocClick, true);
        });
      } else {
        this.#removeDocClick();
      }
    }
    if (this._panelMount) render(this.#panel(), this._panelMount, { host: this });
  }

  #removeDocClick() {
    if (this._onDocClick) {
      document.removeEventListener('click', this._onDocClick, true);
      this._onDocClick = null;
    }
  }

  async #fetchRows() {
    if (!this.convId) return;
    this._loading = true;
    this._error = '';
    try {
      this._rows = await DefaultService.mcpConversationListServers(this.convId);
    } catch (err) {
      this._error = err instanceof Error ? err.message : String(err);
    } finally {
      this._loading = false;
    }
  }

  /** @param {string} name @param {boolean} enabled */
  async #toggleGlobal(name, enabled) {
    try {
      await DefaultService.mcpSetServerEnabled(name, { enabled });
      await this.#fetchRows();
    } catch (err) {
      showToast(`MCP toggle failed: ${err instanceof Error ? err.message : err}`);
    }
  }

  /** @param {string} name @param {boolean} suppressed */
  async #toggleSuppressed(name, suppressed) {
    try {
      await DefaultService.mcpSetConversationSuppression(this.convId, name, { suppressed });
      await this.#fetchRows();
    } catch (err) {
      showToast(`MCP suppression failed: ${err instanceof Error ? err.message : err}`);
    }
  }

  #panel() {
    if (!this.open) return nothing;
    return html`
      <div class="mcp-panel" role="dialog" aria-modal="true" aria-label="MCP servers">
        <div class="mcp-panel-header">
          <h3>MCP servers</h3>
          <button
            type="button"
            class="mcp-panel-close dc-overlay-close-x"
            title="Close"
            aria-label="Close"
            @click=${() => this.dispatchEvent(new Event('close'))}
          >&times;</button>
        </div>
        ${this._error ? html`<p class="mcp-panel-error" role="alert">${this._error}</p>` : nothing}
        ${this._loading && this._rows.length === 0
          ? html`<p class="mcp-panel-empty">Loading...</p>`
          : this.#table()}
      </div>
    `;
  }

  #table() {
    if (this._rows.length === 0) {
      return html`<p class="mcp-panel-empty">No MCP servers configured.</p>`;
    }
    return html`
      <div class="mcp-panel-body">
        <table class="mcp-table">
          <thead>
            <tr>
              <th scope="col">Server</th>
              <th scope="col">Status</th>
              <th scope="col">Tools</th>
              <th scope="col">Payload</th>
              <th scope="col">Global</th>
              <th scope="col">This chat</th>
            </tr>
          </thead>
          <tbody>
            ${this._rows.map((row) => html`
              <tr data-server=${row.name} data-suppressed=${row.suppressed ? 'true' : 'false'}>
                <td class="mcp-name"><code>${row.name}</code></td>
                <td class="mcp-status" data-status=${row.status}>${row.status}</td>
                <td class="mcp-tool-count">${row.tool_count}</td>
                <td class="mcp-payload">${formatBytes(row.schema_bytes)}</td>
                <td>
                  <input
                    type="checkbox"
                    class="mcp-global-toggle"
                    aria-label=${`Enable ${row.name} globally`}
                    .checked=${row.enabled}
                    @change=${(e) => this.#toggleGlobal(row.name, e.target.checked)}
                  >
                </td>
                <td>
                  <input
                    type="checkbox"
                    class="mcp-suppress-toggle"
                    aria-label=${`Suppress ${row.name} in this conversation`}
                    .checked=${row.suppressed}
                    ?disabled=${!row.enabled}
                    @change=${(e) => this.#toggleSuppressed(row.name, e.target.checked)}
                  >
                </td>
              </tr>
            `)}
          </tbody>
        </table>
      </div>
    `;
  }
}

customElements.define('mcp-panel', McpPanel);
