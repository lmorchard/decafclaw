import { LitElement, html } from 'lit';
import { parentConvIdOf } from '../lib/conversation-store.js';
import './context-inspector.js';
import './subagent-panel.js';
import './modified-files-panel.js';
import './mcp-panel.js';

/**
 * The sidebar's context inspector (#1407) and subagent panel (#2033).
 *
 * The model picker and the context usage meter live in the composer's
 * `chat-controls` strip. The sidebar carried a copy of both behind a
 * `_hasControlsStrip` guard that was always true, so neither ever rendered;
 * extracting that dead markup would have kept it dead. What the sidebar does
 * still own is the context inspector, summoned by `chat-controls`' meter and
 * the composer's conversation menu through `toggle-context-inspector`, and
 * its siblings the subagent panel, summoned by `chat-controls`' subagent
 * indicator and the conversation menu through `toggle-subagent-panel`, and
 * the files-modified panel (#2112), summoned by the control strip's pen
 * button and the mobile menu through `toggle-modified-files-panel`.
 *
 * app.js forwards the shared store (the element lives in #chat-layout,
 * outside the sidebar, so the mobile sheet's transform can never clip the
 * dialogs — #2608); this component reads straight from it on change events
 * rather than mirroring values into reactive state (#1408).
 */
export class ConversationControls extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    _contextInspectorOpen: { type: Boolean, state: true },
    _contextVersion: { type: Number, state: true },
    _subagentPanelOpen: { type: Boolean, state: true },
    _modifiedFilesPanelOpen: { type: Boolean, state: true },
    _mcpPanelOpen: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  // Change detection for #onStoreChange only — the rendered values are read
  // straight from the store, never mirrored into reactive state (#1408). The
  // #last* fields detect transitions; they are bookkeeping, not rendered state.
  /** @type {string|null} */
  #lastConvId = null;
  /** @type {number} */
  #lastContextUsage = 0;

  constructor() {
    super();
    /** @type {import("../lib/conversation-store.js").ConversationStore | null} */
    this.store = null;
    this._contextInspectorOpen = false;
    this._contextVersion = 0;
    this._subagentPanelOpen = false;
    this._modifiedFilesPanelOpen = false;
    this._mcpPanelOpen = false;
  }

  connectedCallback() {
    super.connectedCallback();
    // chat-controls' meter and the composer's conversation menu summon the
    // inspector with this event; the inspector is owned by this element, so it
    // listens on document.
    this._onToggleInspector = () => {
      this._contextInspectorOpen = !this._contextInspectorOpen;
    };
    document.addEventListener('toggle-context-inspector', this._onToggleInspector);
    // chat-controls' subagent indicator and the composer's conversation menu
    // summon the subagent panel the same way (#2033).
    this._onToggleSubagentPanel = () => {
      this._subagentPanelOpen = !this._subagentPanelOpen;
    };
    document.addEventListener('toggle-subagent-panel', this._onToggleSubagentPanel);
    // chat-controls' files-modified button summons the session file panel
    // (#2112) the same way.
    this._onToggleModifiedFilesPanel = () => {
      this._modifiedFilesPanelOpen = !this._modifiedFilesPanelOpen;
    };
    document.addEventListener('toggle-modified-files-panel', this._onToggleModifiedFilesPanel);
    // The control strip's plug button summons the MCP server panel (#2263).
    this._onToggleMcpPanel = () => {
      this._mcpPanelOpen = !this._mcpPanelOpen;
    };
    document.addEventListener('toggle-mcp-panel', this._onToggleMcpPanel);
    // The store is the single source of truth: render() reads its getters
    // directly, so this handler only runs the per-change side effects and
    // asks Lit to re-render (#1408).
    this._onStoreChange = () => {
      const newId = this.store?.currentConvId;
      if (newId !== this.#lastConvId) {
        // Switching conversations closes the inspector and the subagent
        // panel: their contents belong to the previous conversation.
        this._contextInspectorOpen = false;
        this._subagentPanelOpen = false;
        this._modifiedFilesPanelOpen = false;
        this._mcpPanelOpen = false;
      }
      this.#lastConvId = newId;
      // Bump the inspector's version only when the usage actually changed,
      // so a turn's streaming frames do not refetch diagnostics.
      const newUsage = this.store?.contextUsage || 0;
      if (newUsage !== this.#lastContextUsage) {
        this._contextVersion++;
        this.#lastContextUsage = newUsage;
      }
      this.requestUpdate();
    };
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener('toggle-context-inspector', this._onToggleInspector);
    document.removeEventListener('toggle-subagent-panel', this._onToggleSubagentPanel);
    document.removeEventListener('toggle-modified-files-panel', this._onToggleModifiedFilesPanel);
    document.removeEventListener('toggle-mcp-panel', this._onToggleMcpPanel);
    this.store?.removeEventListener('change', this._onStoreChange);
  }

  /** @param {Map} changedProps */
  updated(changedProps) {
    if (changedProps.has('store')) {
      const oldStore = changedProps.get('store');
      if (oldStore) oldStore.removeEventListener('change', this._onStoreChange);
      if (this.store) {
        // app.js assigns `store` after the element is connected, so the
        // listener must be registered here.
        this.store.addEventListener('change', this._onStoreChange);
        this.#lastConvId = null; // force the first change to run side effects
        this._onStoreChange();
      }
    }
  }

  /** Selected conversation id, read straight from the store ('' when none). */
  get #activeId() {
    return this.store?.currentConvId || '';
  }

  /** @param {CustomEvent} e */
  #handleOpenSubagent(e) {
    const convId = e.detail?.convId;
    if (!convId) return;
    this.store?.selectConversation(convId);
    this._subagentPanelOpen = false;
  }

  /**
   * The active session's delegated children with their live status, so the
   * panel's status and duration columns agree with the strip's indicator:
   * `GET /api/sessions` carries the manager status, but the store's live map
   * preserves 'finished' after a child's turn ends (#2033). The listing's
   * `status` is the fallback for an id the live map has never seen.
   * @returns {import('../lib/api-client/index.js').SessionConversationItem[]}
   */
  get #subagents() {
    const convId = this.#activeId;
    const listed = this.store?.getSubagents?.(convId) || [];
    return listed.map((sub) => ({
      ...sub,
      status: this.store?.getConversationStatus?.(sub.conv_id, /** @type {any} */ (sub.status))
        ?? sub.status ?? 'idle',
    }));
  }

  /**
   * The session's root conversation for the panel's pinned top row (#2292):
   * the parent of a delegated child, or the active conversation itself while
   * it is the root with children. The row renders only when there is
   * something to return to or highlight — children exist, or the active
   * conversation is a child — and resolves through the store so the row
   * carries the parent's title and live status when the listing has them.
   * @returns {import('../lib/api-client/index.js').SessionConversationItem | null}
   */
  get #parent() {
    const convId = this.#activeId;
    if (!convId) return null;
    const parentId = parentConvIdOf(convId);
    const subagents = this.#subagents;
    if (!parentId && subagents.length === 0) return null;
    const item = this.store?.getParentConversation?.(convId) ?? { conv_id: parentId || convId, title: '' };
    const rootId = item.conv_id || parentId || convId;
    return {
      ...item,
      title: this.store?.getConversationTitle?.(rootId) || item.title || '',
      // Live map first, then the listing's status; '' when neither knows, so
      // the panel can show a clean fallback cell instead of a bogus status.
      status: this.store?.getConversationStatus?.(rootId, /** @type {any} */ (item.status ?? '')) ?? '',
    };
  }

  render() {
    const convId = this.#activeId;
    return html`
      <context-inspector
        .convId=${convId}
        .open=${this._contextInspectorOpen}
        .contextVersion=${this._contextVersion}
        @close=${() => { this._contextInspectorOpen = false; }}
      ></context-inspector>
      <subagent-panel
        .convId=${convId}
        .open=${this._subagentPanelOpen}
        .subagents=${this.#subagents}
        .parent=${this.#parent}
        @open-subagent=${this.#handleOpenSubagent}
        @close=${() => { this._subagentPanelOpen = false; }}
      ></subagent-panel>
      <modified-files-panel
        .convId=${convId}
        .open=${this._modifiedFilesPanelOpen}
        .messages=${Array.isArray(this.store?.currentMessages) ? [...this.store.currentMessages] : []}
        @close=${() => { this._modifiedFilesPanelOpen = false; }}
      ></modified-files-panel>
      <mcp-panel
        .convId=${convId}
        .open=${this._mcpPanelOpen}
        @close=${() => { this._mcpPanelOpen = false; }}
      ></mcp-panel>
    `;
  }
}

customElements.define('conversation-controls', ConversationControls);
