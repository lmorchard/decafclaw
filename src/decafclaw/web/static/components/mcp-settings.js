import { LitElement, html } from 'lit';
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
 * MCP settings surface (#2351): global enable/disable for the configured
 * servers, hosted as a tab in the config panel — the settings entry point the
 * sidebar gear opens. Global toggles persist in `mcp_servers.json` and apply
 * live; per-conversation availability stays in the conversation-scoped
 * `<mcp-panel>` popover summoned by the control strip's plug button.
 */
export class McpSettings extends LitElement {
  static properties = {
    _rows: { type: Array, state: true },
    _loading: { type: Boolean, state: true },
    _error: { type: String, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    /** @type {McpServerInfo[]} */
    this._rows = [];
    this._loading = false;
    this._error = '';
  }

  connectedCallback() {
    super.connectedCallback();
    this.#fetchRows();
  }

  async #fetchRows() {
    this._loading = true;
    this._error = '';
    try {
      this._rows = await DefaultService.mcpListServers();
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

  render() {
    if (this._error) {
      return html`<p class="mcp-settings-error" role="alert">${this._error}</p>`;
    }
    if (this._loading && this._rows.length === 0) {
      return html`<p class="mcp-settings-empty">Loading...</p>`;
    }
    if (this._rows.length === 0) {
      return html`<p class="mcp-settings-empty">No MCP servers configured.</p>`;
    }
    return html`
      <div class="mcp-settings-list">
        ${this._rows.map((row) => html`
          <div class="mcp-settings-row" data-server=${row.name} data-enabled=${row.enabled ? 'true' : 'false'}>
            <div class="mcp-settings-info">
              <span class="mcp-settings-name"><code>${row.name}</code></span>
              <span class="mcp-settings-status" data-status=${row.status}>${row.status}</span>
              <span class="mcp-settings-meta">${row.tool_count} tools &middot; ${formatBytes(row.schema_bytes)}</span>
            </div>
            <label class="mcp-settings-enable">
              <input
                type="checkbox"
                class="mcp-global-toggle"
                aria-label=${`Enable ${row.name} globally`}
                .checked=${row.enabled}
                @change=${(e) => this.#toggleGlobal(row.name, e.target.checked)}
              >
              <span>Enabled</span>
            </label>
          </div>
        `)}
      </div>
    `;
  }
}

customElements.define('mcp-settings', McpSettings);