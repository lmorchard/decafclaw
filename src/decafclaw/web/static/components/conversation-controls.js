import { LitElement, html } from 'lit';
import './context-inspector.js';

/**
 * The sidebar's context inspector (#1407).
 *
 * The model picker and the context usage meter live in the composer's
 * `chat-controls` strip. The sidebar carried a copy of both behind a
 * `_hasControlsStrip` guard that was always true, so neither ever rendered;
 * extracting that dead markup would have kept it dead. What the sidebar does
 * still own is the context inspector, summoned by `chat-controls`' meter and
 * the composer's conversation menu through `toggle-context-inspector`.
 *
 * The parent {@link ConversationSidebar} forwards the shared store; this
 * component reads straight from it on change events rather than mirroring
 * values into reactive state (#1408).
 */
export class ConversationControls extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    _contextInspectorOpen: { type: Boolean, state: true },
    _contextVersion: { type: Number, state: true },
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
    // The store is the single source of truth: render() reads its getters
    // directly, so this handler only runs the per-change side effects and
    // asks Lit to re-render (#1408).
    this._onStoreChange = () => {
      const newId = this.store?.currentConvId;
      if (newId !== this.#lastConvId) {
        // Switching conversations closes the inspector: its diagnostics belong
        // to the previous conversation.
        this._contextInspectorOpen = false;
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

  render() {
    return html`
      <context-inspector
        .convId=${this.#activeId}
        .open=${this._contextInspectorOpen}
        .contextVersion=${this._contextVersion}
        @close=${() => { this._contextInspectorOpen = false; }}
      ></context-inspector>
    `;
  }
}

customElements.define('conversation-controls', ConversationControls);
