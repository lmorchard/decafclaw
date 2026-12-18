import { LitElement, html, nothing } from 'lit';
import { subscribe as subscribeCanvas, resummon } from '../lib/canvas-state.js';
import { SIDE_EFFECT_COMMANDS } from '../lib/constants.js';
import './model-picker.js';
import './host-gauges.js';

/** @typedef {{ provider: string, model: string }} ModelConfig */

export class ChatControls extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    _activeModel: { type: String, state: true },
    _modelGroups: { type: Array, state: true },
    _defaultModel: { type: String, state: true },
    _contextUsage: { type: Number, state: true },
    _contextLimit: { type: Number, state: true },
    _isBusy: { type: Boolean, state: true },
    _isReadOnly: { type: Boolean, state: true },
    // True while the viewport is phone-width: the whole strip is display:none
    // there, so its gauges instance must stop polling and let the mobile
    // deck footer's copy own the request rate (#2609).
    _compact: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.store = null;
    this._activeModel = '';
    this._modelGroups = [];
    this._defaultModel = '';
    this._contextUsage = 0;
    this._contextLimit = 100000;
    this._isBusy = false;
    this._isReadOnly = false;
    this._compact = false;
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.store?.removeEventListener('change', this.#onStoreChange);
    this.#canvasUnsub?.();
    this.#canvasUnsub = null;
    this._mq?.removeEventListener('change', this._onMqChange);
    this._mq = null;
  }

  connectedCallback() {
    super.connectedCallback();
    // Canvas resummon pill state (issue #1190): the control bar owns the
    // pill now, so subscribe to the shared canvas snapshot here.
    this.#canvasUnsub = subscribeCanvas((snap) => {
      this._canvasSnapshot = snap;
      this.requestUpdate();
    });
    // The mobile sheet replaces this strip on phone-width viewports; track
    // the breakpoint so the hidden gauges instance stops polling (#2609).
    this._mq = window.matchMedia?.('(max-width: 639px)');
    this._onMqChange = () => { this._compact = Boolean(this._mq?.matches); };
    this._compact = Boolean(this._mq?.matches);
    this._mq?.addEventListener('change', this._onMqChange);
  }

  #onStoreChange = () => {
    this.#syncFromStore();
    // The subagent indicator reads the session hierarchy straight from the
    // store (no mirrored state, #1408); a status push must still re-render it.
    this.requestUpdate();
  };

  /** Latest canvas snapshot for the active conversation (pill visibility). */
  _canvasSnapshot = null;
  #canvasUnsub = null;
  /** @type {MediaQueryList|null} */
  _mq = null;
  /** @type {(() => void)|null} */
  _onMqChange = null;

  #syncFromStore() {
    if (!this.store) return;
    this._activeModel = this.store.activeModel || '';
    this._modelGroups = this.store.modelGroups || [];
    this._defaultModel = this.store.defaultModel || '';
    this._contextUsage = this.store.contextUsage || 0;
    // The store uses 0 as the "no limit known" sentinel; `??` preserves it
    // (a bare `||` would coerce 0 to the 100000 default and mis-render usage).
    this._contextLimit = this.store.contextLimit ?? 100000;
    this._isBusy = Boolean(this.store.isBusy);
    this._isReadOnly = Boolean(this.store.isReadOnly);
  }

  updated(changedProps) {
    if (changedProps.has('store')) {
      const oldStore = changedProps.get('store');
      if (oldStore) oldStore.removeEventListener('change', this.#onStoreChange);
      if (this.store) {
        // app.js assigns `store` after the element is connected, so the
        // listener must be registered here. The store populates availableModels
        // asynchronously from a WebSocket message, so without this the model
        // controls would never appear.
        this.store.addEventListener('change', this.#onStoreChange);
        this.#syncFromStore();
      }
    }
  }

  // Conversation action cluster (issue #1190): compact controls hosted in the
  // control bar. The context meter keeps the right end of the strip via its
  // own margin-left:auto.
  #handleTerminalClick() {
    const store = this.store;
    const convId = store?.currentConvId || '';
    if (!convId) return;
    store?.sendMessage?.(SIDE_EFFECT_COMMANDS.TERMINAL);
  }

  // The visor button (issue #2172) toggles the drop-down shell pane. The
  // pane lives in app.js's DOM wiring; this dispatches the same document
  // event the global Ctrl+` / F12 shortcut resolves to, so both entry
  // points share one code path.
  #handleVisorClick() {
    this.dispatchEvent(new CustomEvent('toggle-visor', {
      bubbles: true,
      composed: true,
    }));
  }

  #handleSideQuestion() {
    this.dispatchEvent(new CustomEvent('open-side-question', { bubbles: true, composed: true }));
  }

  // The files-modified button summons the session file panel (#2112). The
  // panel is owned by conversation-controls, which listens on document — the
  // same pattern as the context inspector and subagent panel.
  #handleModifiedFilesClick() {
    this.dispatchEvent(new CustomEvent('toggle-modified-files-panel', {
      detail: { convId: this.store?.currentConvId || '' },
      bubbles: true,
      composed: true,
    }));
  }

  // The plug button summons the MCP server panel (#2263). The panel is owned
  // by conversation-controls, which listens on document — same pattern as the
  // files panel and context inspector.
  #handleMcpClick() {
    this.dispatchEvent(new CustomEvent('toggle-mcp-panel', {
      detail: { convId: this.store?.currentConvId || '' },
      bubbles: true,
      composed: true,
    }));
  }

  // The context meter summons the context inspector. The inspector is owned
  // by conversation-controls, which listens for this event on document.
  #handleContextClick() {
    this.dispatchEvent(new CustomEvent('toggle-context-inspector', {
      detail: { convId: this.store?.currentConvId || '' },
      bubbles: true,
      composed: true,
    }));
  }

  // The subagent indicator summons the subagent detail panel (#2033), the
  // context meter's sibling. The panel is owned by conversation-controls,
  // which listens for this event on document.
  #handleSubagentClick() {
    this.dispatchEvent(new CustomEvent('toggle-subagent-panel', {
      detail: { convId: this.store?.currentConvId || '' },
      bubbles: true,
      composed: true,
    }));
  }

  /**
   * Light subagent counts for the active session (#2033): total, active
   * (busy or waiting), idle, and done. Reads the store's session hierarchy —
   * the same `GET /api/sessions` payload the sidebar uses — so there is no
   * extra request and no second source of truth.
   * @returns {{total: number, active: number, idle: number, done: number}}
   */
  #getSubagentSummary() {
    const convId = this.store?.currentConvId || '';
    const subagents = this.store?.getSubagents?.(convId) || [];
    let active = 0;
    let idle = 0;
    let done = 0;
    for (const sub of subagents) {
      // The live status map outranks the listing's manager status: a finished
      // child reads 'idle' from the server after its turn ends. The listing's
      // `status` is the fallback for an id the live map has never seen.
      const status = this.store?.getConversationStatus?.(sub.conv_id, /** @type {any} */ (sub.status))
        ?? sub.status ?? 'idle';
      if (status === 'busy' || status === 'waiting') active++;
      else if (status === 'finished') done++;
      else idle++;
    }
    return { total: subagents.length, active, idle, done };
  }

  #getContextStatus() {
    if (this._contextLimit <= 0) return { pct: 0, formatted: '', cls: '', warn: false, danger: false };
    const pct = Math.round((this._contextUsage / this._contextLimit) * 100);
    const danger = pct >= 100;
    const warn = pct >= 80 && !danger;
    const cls = danger ? 'full' : warn ? 'warn' : '';
    return { pct: Math.min(100, pct), formatted: `${pct}%`, cls, warn, danger };
  }

  render() {
    const { formatted: contextPct, cls: contextCls } = this.#getContextStatus();
    const convId = this.store?.currentConvId || '';
    const canvas = this._canvasSnapshot;
    const showResummon = Boolean(
      convId && canvas && Array.isArray(canvas.tabs) && canvas.tabs.length > 0 && !canvas.visible,
    );
    const subagents = this.#getSubagentSummary();
    const subagentLabel = `Subagents: ${subagents.total} total, ${subagents.active} active, `
      + `${subagents.idle} idle, ${subagents.done} done`;

    return html`
      <!-- Model control -->
      ${this._modelGroups.length > 0 ? html`
        <div class="control model-control">
          <label>Model</label>
          <model-picker
            .groups=${this._modelGroups}
            .activeModel=${this._activeModel}
            .defaultModel=${this._defaultModel}
            ?disabled=${this._isBusy || this._isReadOnly}
            .convId=${convId}
          ></model-picker>
        </div>
      ` : nothing}

      <!-- Conversation actions (issue #1190): compact controls in the control
           bar. The context meter below keeps the strip's right end via its own
           margin-left:auto.

           Issue #1192: the copy-conversation-menu moved OUT of this cluster
           into the context inspector raw pane (conversation export copy now
           lives there), so the cluster keeps the canvas resummon pill, the
           terminal button, and the side-question button. -->
      ${convId ? html`
        <div class="control actions-control">
          ${showResummon && canvas ? html`
            <button
              type="button"
              class="canvas-resummon-pill dc-floating-btn"
              data-unread=${canvas.unreadDot ? 'true' : 'false'}
              title="Canvas"
              aria-label=${canvas.unreadDot ? 'Canvas (unread update)' : 'Canvas'}
              @click=${() => resummon()}
            >&#x1F4C4;<span class="resummon-label"> Canvas</span></button>
          ` : nothing}
          <button
            type="button"
            class="modified-files-open-btn dc-floating-btn"
            title="Files modified in this session"
            aria-label="Files modified in this session"
            @click=${this.#handleModifiedFilesClick}
          >&#x1F4DD;</button>
          <button
            type="button"
            class="mcp-open-btn dc-floating-btn"
            title="MCP servers"
            aria-label="MCP servers"
            @click=${this.#handleMcpClick}
          >&#x1F50C;</button>
          <button
            type="button"
            class="terminal-open-btn dc-floating-btn"
            title="Open a terminal"
            aria-label="Open a terminal"
            @click=${this.#handleTerminalClick}
          >&gt;_</button>
          <button
            type="button"
            class="visor-toggle-btn dc-floating-btn"
            title="Toggle visor terminal (Ctrl+&#96;)"
            aria-label="Toggle visor terminal"
            @click=${this.#handleVisorClick}
          >&#x25BE;</button>
          <button
            type="button"
            class="side-question-action-btn dc-floating-btn"
            title="Ask side question"
            aria-label="Ask side question"
            @click=${this.#handleSideQuestion}
          >&#x2753;</button>
        </div>
      ` : nothing}

      <!-- Host capacity gauges (VM 302). Reads the server-side sampler, not
           /proc: CPU needs a delta between two samples. Sits ahead of the
           context meter, which keeps the strip's right end via margin-left:auto. -->
      <host-gauges .active=${!this._compact}></host-gauges>

      <!-- Subagent indicator (#2033): the context meter's sibling. Light
           detail only — total plus an active/idle/done breakdown. Hidden
           entirely when the session has no children so ordinary sessions
           gain no chrome. -->
      ${subagents.total > 0 ? html`
        <div class="control subagent-indicator" role="button" tabindex="0"
             title=${subagentLabel} aria-label=${subagentLabel}
             data-total=${subagents.total} data-active=${subagents.active}
             data-idle=${subagents.idle} data-done=${subagents.done}
             @click=${this.#handleSubagentClick}
             @keydown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); this.#handleSubagentClick(); }}}>
          <span class="subagent-total">${subagents.total}</span>
          <span class="subagent-breakdown">
            ${subagents.active ? html`<span class="subagent-count active">${subagents.active}&#x25B2;</span>` : nothing}
            ${subagents.idle ? html`<span class="subagent-count idle">${subagents.idle}&#x25CB;</span>` : nothing}
            ${subagents.done ? html`<span class="subagent-count done">${subagents.done}&#x2713;</span>` : nothing}
          </span>
        </div>
      ` : nothing}

      <!-- Context usage control -->
      <div class="control context-control ${contextCls}" role="button" tabindex="0"
           title="Click for context details" @click=${this.#handleContextClick}
           @keydown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); this.#handleContextClick(); }}}>
        <label>Context</label>
        <div class="context-usage-bar" id="cc-context-progress">
          <div class="context-usage-fill" style="width: ${this.#getContextStatus().pct}%"></div>
        </div>
        <span class="usage-label">${contextPct}</span>
      </div>
    `;
  }
}

customElements.define('chat-controls', ChatControls);
