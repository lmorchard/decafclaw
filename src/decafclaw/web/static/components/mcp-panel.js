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
 * MCP server panel (#2263): per-conversation tool availability for the active
 * chat, with tool count and schema payload size (#2351).
 *
 * `chat-controls` hosts the plug button that dispatches `toggle-mcp-panel`;
 * `conversation-controls` owns this panel and toggles its `open` property.
 * The "This chat" checkbox is an availability toggle: checked means the
 * server's tools are usable in this conversation, unchecked means suppressed
 * for this conversation only (the session sidecar). Global enable/disable
 * lives on the settings surface (config panel's MCP tab), not here.
 *
 * The panel portals to a body-level mount like the context inspector so a
 * transformed mobile sidebar cannot clip it, and anchors near the plug
 * button (#2351, mirroring #2202): the trigger's viewport rect is published
 * as `--mcp-*` CSS variables the fixed layout consumes. With no trigger in
 * view (the mobile conversation-actions menu hides the strip) the panel
 * keeps its default bottom-right placement.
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
    /** @type {(() => void)|null} */
    this._onViewportChange = null;
    /** Inline `--mcp-*` variables anchoring the panel near the trigger (#2351). */
    this._anchorStyle = '';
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
    this.#cleanupListeners();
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
        // Anchor near the trigger button before the first paint (#2351), then
        // follow it across viewport changes while the panel is open — the
        // same resize/scroll tracking the files-modified panel (#2202) uses.
        this.#positionPanel();
        this._onViewportChange = () => {
          this.#positionPanel();
          this.requestUpdate();
        };
        window.addEventListener('resize', this._onViewportChange);
        window.addEventListener('scroll', this._onViewportChange, true);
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
        this.#cleanupListeners();
        this._anchorStyle = '';
      }
    }
    if (this._panelMount) render(this.#panel(), this._panelMount, { host: this });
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
   * Popover-style proximity anchoring (#2351), mirroring the files-modified
   * panel (#2202): read the plug button's viewport rect and publish the
   * position as `--mcp-*` variables the panel's fixed layout consumes, so
   * the panel opens beside the button that summoned it instead of a detached
   * corner. The control strip hugs the viewport bottom, so the panel flips
   * above the trigger when the space below is too small for a usable table.
   * With no trigger in view, the panel keeps its default bottom-right
   * placement.
   */
  #positionPanel() {
    const trigger = document.querySelector('.mcp-open-btn');
    if (!trigger) {
      this._anchorStyle = '';
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const viewportWidth = window.innerWidth || 1024;
    const viewportHeight = window.innerHeight || 768;
    const width = Math.min(680, viewportWidth - 16);
    const left = Math.min(Math.max(8, rect.left), Math.max(8, viewportWidth - width - 8));
    const spaceBelow = viewportHeight - rect.bottom - 8;
    const spaceAbove = rect.top - 8;
    if (spaceBelow < 200 && spaceAbove > spaceBelow) {
      const bottom = viewportHeight - rect.top + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceAbove));
      this._anchorStyle = `--mcp-left:${left}px;--mcp-right:auto;--mcp-top:auto;`
        + `--mcp-bottom:${bottom}px;--mcp-width:${width}px;--mcp-max:${maxHeight}px;`;
    } else {
      const top = rect.bottom + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceBelow));
      this._anchorStyle = `--mcp-left:${left}px;--mcp-right:auto;--mcp-top:${top}px;`
        + `--mcp-bottom:auto;--mcp-width:${width}px;--mcp-max:${maxHeight}px;`;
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
      <div class="mcp-panel" role="dialog" aria-modal="true" aria-label="MCP servers"
           style=${this._anchorStyle}>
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
                    class="mcp-chat-toggle"
                    aria-label=${`Use ${row.name} in this chat`}
                    .checked=${!row.suppressed}
                    ?disabled=${!row.enabled}
                    @change=${(e) => this.#toggleSuppressed(row.name, !e.target.checked)}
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