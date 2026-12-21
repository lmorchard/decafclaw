import { LitElement, html, nothing } from 'lit';
import './chat-message.js';
import './confirm-view.js';
import './subagent-tree.js';
import {
  PREFERENCE_EVENT,
  loadShowContextProvenance,
} from '../lib/context-provenance-preference.js';
import { parentConvIdOf } from '../lib/conversation-store.js';
import { provenanceHasItems } from './turn-provenance-row.js';

/** Shared empty message list: a stable reference so "no store" never
 * allocates a fresh array on every change event (#2707). */
const EMPTY_MESSAGES = [];

/** Shared empty provenance object. One frozen reference means a row without
 * provenance binds the same object across renders, so a streamed chunk never
 * registers as a provenance change on unchanged rows (#2707). */
const NO_PROVENANCE = Object.freeze({});

/**
 * Whether a store message renders as its own transcript row. wake_trigger is
 * hidden metadata joined onto the adjacent silent wake row by the server
 * (#2342); it must never render as its own transcript row. Thinking renders
 * as its own transcript row (#1627). Suppress empty assistant bubbles —
 * happens when the LLM returns 0 output tokens with no tool calls (rare;
 * Anthropic and Gemini both occasionally do this on confusing input). The
 * agent loop logs a warning and records the empty turn for context fidelity,
 * but there's nothing for the UI to show. A silent wake is a status row even
 * when its body is empty (#1852). An error row is always rendered: the
 * failure must never disappear just because the provider produced no text
 * (#2336).
 * @param {import('../lib/conversation-store.js').ChatMessage} m
 * @returns {boolean}
 */
function isRenderableMessage(m) {
  if (m.role === 'wake_trigger') return false;
  if (m.role === 'thinking') return (m.content || '').trim().length > 0;
  if (m.role !== 'assistant') return true;
  const hasContent = (m.content || '').trim().length > 0;
  const hasToolCalls = Array.isArray(m.tool_calls) && m.tool_calls.length > 0;
  return hasContent || hasToolCalls || !!m.suppress_user_message || !!m.is_error
    || (Array.isArray(m.citations) && m.citations.length > 0);
}

export class ChatView extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    _messages: { type: Array, state: true },
    _streamingText: { type: String, state: true },
    _streamingThinking: { type: String, state: true },
    _busy: { type: Boolean, state: true },
    _toolStatus: { type: String, state: true },
    _pendingConfirms: { type: Array, state: true },
    _convId: { type: String, state: true },
    _showScrollBtn: { type: Boolean, state: true },
    _hasMore: { type: Boolean, state: true },
    _showContextProvenance: { type: Boolean, state: true },
    _streamingProvenance: { type: Object, state: true },
    /** Session's delegated children for the inline tree (#2574); [] unless
     * the viewed conversation is the session root with children. */
    _subagents: { type: Array, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.store = null;
    this._messages = [];
    /** Source array reference `_visibleMessages` was last computed from;
     * the getter recomputes whenever `_messages` changes by reference
     * (#2707). Null forces the first computation. */
    this._visibleSource = null;
    /** Memoized transcript rows: recomputed only when the message array
     * reference changes, so streamed chunks skip the filter pass (#2707).
     * @type {import('../lib/conversation-store.js').ChatMessage[]} */
    this._visibleFiltered = [];
    /** Per-message provenance bindings (WeakMap keyed by the message
     * object), so an unchanged row binds a stable object reference across
     * renders instead of a fresh allocation (#2707).
     * @type {WeakMap<object, Record<string, object[]>>} */
    this._provenanceCache = new WeakMap();
    this._streamingText = '';
    this._streamingThinking = '';
    this._streamingProvenance = {};
    this._busy = false;
    this._toolStatus = null;
    this._showScrollBtn = false;
    this._pendingConfirms = [];
    this._convId = null;
    this._scrollOnLoad = false;
    this._hasMore = false;
    this._loadingMore = false;
    this._savedScrollHeight = 0;
    this._loadMoreGen = null;
    this._resizeObserver = null;
    this._resumeFollowing = null;
    this._showContextProvenance = loadShowContextProvenance();
    this._subagents = [];
  }

  /**
   * Memoized transcript rows: the filtered view of `_messages`. The store
   * replaces the array on every content change (append, prepend, in-place
   * row replacement), so a changed reference is exactly "messages were
   * added, removed, or replaced" and the filter recomputes; streamed
   * chunks leave the reference alone and skip the filter pass (#2707).
   * A getter — rather than state updated only in `_onStoreChange` — keeps
   * every assignment path correct, including the direct `_messages`
   * assignment that browser scenarios use to mount a view without a store.
   * @returns {import('../lib/conversation-store.js').ChatMessage[]}
   */
  get _visibleMessages() {
    if (this._visibleSource !== this._messages) {
      this._visibleSource = this._messages;
      this._visibleFiltered = this._messages.filter(isRenderableMessage);
    }
    return this._visibleFiltered;
  }

  connectedCallback() {
    super.connectedCallback();
    // Re-scroll when images load (they change height after initial render).
    // Only skip if the user has deliberately scrolled up (scroll button visible).
    this.addEventListener('load', (e) => {
      if (/** @type {Element} */ (e.target).tagName === 'IMG' && !this._showScrollBtn) {
        this.#scrollToBottom();
      }
    }, true);  // capture phase to catch img loads inside child components
    this._onStoreChange = () => {
      const prevConvId = this._convId;
      const prevMsgCount = this._messages.length;
      const prevFirstTimestamp = this._messages[0]?.timestamp;
      // The store replaces the array on every content change (append,
      // prepend, in-place row replacement), so a changed reference is
      // exactly "messages were added, removed, or replaced". Streamed
      // chunks leave the reference alone: skip the filter and keep the
      // rendered rows untouched instead of re-rendering every row (#2707).
      // The `_visibleMessages` getter recomputes the filter lazily when
      // the reference changes, so no filter pass runs here.
      const nextMessages = this.store?.currentMessages || EMPTY_MESSAGES;
      if (this._messages !== nextMessages) {
        this._messages = nextMessages;
      }
      this._streamingText = this.store?.streamingText || '';
      this._streamingThinking = this.store?.streamingThinking || '';
      this._streamingProvenance = this.store?.streamingProvenance || NO_PROVENANCE;
      this._busy = this.store?.isBusy || false;
      this._toolStatus = this.store?.toolStatus;
      this._pendingConfirms = [...(this.store?.pendingConfirms || [])];
      this._convId = this.store?.currentConvId;
      this._hasMore = this.store?.hasMore || false;
      this._subagents = this.#sessionSubagents();

      if (prevConvId !== this._convId) {
        // Conversation switched — scroll to bottom once messages arrive
        this._scrollOnLoad = true;
        this._showScrollBtn = false;
        this._savedScrollHeight = 0;
        this._loadingMore = false;
        this._loadMoreGen = null;
      }

      // Older messages were prepended (load more) — anchor scroll position.
      // The anchor is armed by #handleLoadMore and survives changes that do
      // not resolve the history request: streaming chunks, tool status, and
      // appends racing the request all leave it intact, so the genuine
      // prepend that follows is still anchored. It is consumed only when the
      // store reports the history request resolved (`historyLoadCount`
      // advanced — re-anchor for a genuine prepend, drop for an empty or
      // overlapping batch), when the message list is cleared, or when the
      // conversation switches. Dropping it precisely matters: a stale anchor
      // left armed after a focus-restoration refetch yanks the transcript to
      // `scrollHeight - saved` on the next append — the mobile "scrolls
      // backward after losing & regaining focus" report (#2175).
      if (this._savedScrollHeight > 0) {
        const saved = this._savedScrollHeight;
        const gen = this.store?.historyLoadCount;
        const historyResolved =
          typeof gen === 'number' && gen !== this._loadMoreGen;
        const cleared = prevMsgCount > 0 && this._messages.length === 0;
        const prepended =
          this._messages.length > prevMsgCount &&
          this._messages[0]?.timestamp !== prevFirstTimestamp;
        if (historyResolved || cleared || prepended) {
          this._savedScrollHeight = 0;
          this._loadingMore = false;
          this._loadMoreGen = null;
          if (prepended) {
            requestAnimationFrame(() => {
              this.scrollTop = this.scrollHeight - saved;
            });
            return;
          }
          // Fall through to the normal follow logic below.
        }
        // Unrelated change (streaming chunk, racing append): keep the anchor
        // armed for the genuine prepend and fall through to the follow logic.
      }

      if (this._scrollOnLoad && this._messages.length > 0) {
        this._scrollOnLoad = false;
        this.#scrollToBottom();
      } else if (this.#isNearBottom()) {
        this.#scrollToBottom();
      } else {
        this._showScrollBtn = true;
      }
    };
    // Track scroll position + auto-load older messages
    this.addEventListener('scroll', () => {
      // A scroll event while suspended is the browser moving the offset, not
      // the user: keep the captured follow intent from being overwritten.
      if (this._resumeFollowing === null) {
        this._showScrollBtn = !this.#isNearBottom();
      }
      if (this._hasMore && !this._loadingMore && this.scrollTop < 100) {
        this.#handleLoadMore();
      }
    });
    if (typeof ResizeObserver !== 'undefined') {
      this._resizeObserver = new ResizeObserver(() => {
        if (!this._showScrollBtn) {
          this.#scrollToBottom();
        }
      });
      this._resizeObserver.observe(this);
    }
    // Mobile browsers move the scroll offset while the page is hidden or
    // unfocused — screen lock/unlock, app switch, tab restoration, bfcache,
    // and viewport recalculation on resume can leave a transcript that was
    // following the bottom stranded above the newest messages (the mobile
    // "scrolls backward when losing & regaining focus" report, #2175).
    // Snapshot the follow intent on every suspension path and re-pin a
    // follower when any resume path fires. A user who deliberately scrolled
    // up keeps their position.
    this._captureResumeIntent = () => {
      if (this._resumeFollowing === null) {
        this._resumeFollowing = !this._showScrollBtn;
      }
    };
    this._resumeScroll = () => {
      const following = this._resumeFollowing;
      this._resumeFollowing = null;
      // The deferred rAF re-application in #scrollToBottom lands after the
      // browser's own resume-time scroll adjustments settle.
      if (following) this.#scrollToBottom();
    };
    this._onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        this._captureResumeIntent();
        return;
      }
      this._resumeScroll();
    };
    this._onPageHide = () => this._captureResumeIntent();
    this._onWindowBlur = () => this._captureResumeIntent();
    this._onWindowFocus = () => this._resumeScroll();
    this._onPageShow = () => this._resumeScroll();
    document.addEventListener('visibilitychange', this._onVisibilityChange);
    window.addEventListener('blur', this._onWindowBlur);
    window.addEventListener('focus', this._onWindowFocus);
    window.addEventListener('pagehide', this._onPageHide);
    window.addEventListener('pageshow', this._onPageShow);
    this._onContextProvenancePreference = (e) => {
      this._showContextProvenance = Boolean(e.detail?.enabled);
    };
    document.addEventListener(PREFERENCE_EVENT, this._onContextProvenancePreference);
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.store?.removeEventListener('change', this._onStoreChange);
    this._resizeObserver?.disconnect();
    this._resizeObserver = null;
    document.removeEventListener('visibilitychange', this._onVisibilityChange);
    window.removeEventListener('blur', this._onWindowBlur);
    window.removeEventListener('focus', this._onWindowFocus);
    window.removeEventListener('pagehide', this._onPageHide);
    window.removeEventListener('pageshow', this._onPageShow);
    document.removeEventListener(PREFERENCE_EVENT, this._onContextProvenancePreference);
  }

  updated(changedProps) {
    if (changedProps.has('store')) {
      const oldStore = changedProps.get('store');
      if (oldStore) oldStore.removeEventListener('change', this._onStoreChange);
      if (this.store) {
        this.store.addEventListener('change', this._onStoreChange);
        this._onStoreChange();
      }
    }
  }

  #scrollToBottom() {
    this.scrollTop = this.scrollHeight;
    this._showScrollBtn = false;
    requestAnimationFrame(() => {
      this.scrollTop = this.scrollHeight;
      this._showScrollBtn = false;
    });
  }

  #isNearBottom() {
    const threshold = 100;
    return this.scrollHeight - this.scrollTop - this.clientHeight < threshold;
  }

  #handleLoadMore() {
    if (this._loadingMore) return;
    this._loadingMore = true;
    this._savedScrollHeight = this.scrollHeight;
    // Remember the store's history-load counter so the anchor is consumed
    // exactly when the history request resolves — not by the next unrelated
    // change (#2175 review: streaming chunks used to eat the pending anchor).
    const gen = this.store?.historyLoadCount;
    this._loadMoreGen = typeof gen === 'number' ? gen : null;
    this.store?.loadMoreHistory();
  }

  /**
   * The session's delegated children for the inline tree (#2574), with live
   * statuses resolved the way the subagent panel resolves them (#2033): the
   * store's live map first, the listing's status as the fallback. The tree
   * belongs under the parent turn, so it renders only while the viewed
   * conversation is the session root — viewing a child keeps the panel's
   * pinned parent row as the return path.
   * @returns {import('../lib/api-client/index.js').SessionConversationItem[]}
   */
  #sessionSubagents() {
    const convId = this._convId;
    if (!convId || parentConvIdOf(convId)) return [];
    const listed = this.store?.getSubagents?.(convId) || [];
    return listed.map((sub) => ({
      ...sub,
      status: this.store?.getConversationStatus?.(sub.conv_id, /** @type {any} */ (sub.status))
        ?? sub.status ?? 'idle',
    }));
  }

  /**
   * The tree row's `open-subagent` event: switch the view to the child
   * conversation — the same behavior the panel's rows have (#2033). The
   * panel's outside-click handler closes an open panel on this click.
   * @param {CustomEvent} e
   */
  #handleOpenSubagent(e) {
    const convId = e.detail?.convId;
    if (!convId) return;
    this.store?.selectConversation?.(convId);
  }

  /**
   * Provenance for one message, honoring the visibility preference.
   * Legacy rows archived before #1563 carry only `recalled_facts`; derive the
   * facts capsule from them so history reloads keep their disclosure.
   *
   * The result is cached per message object (#2707): a streamed chunk must
   * not hand a row a fresh object, or every unchanged row registers a
   * property change and re-renders (markdown re-parse) on every chunk.
   * @param {import('../lib/conversation-store.js').ChatMessage} m
   * @returns {Record<string, object[]>}
   */
  #provenanceFor(m) {
    if (!this._showContextProvenance) return NO_PROVENANCE;
    const cached = this._provenanceCache.get(m);
    if (cached !== undefined) return cached;
    const provenance = (m.provenance && typeof m.provenance === 'object') ? m.provenance : {};
    /** @type {Record<string, object[]>} */
    let result;
    if (provenanceHasItems(provenance)) {
      result = provenance;
    } else {
      const facts = Array.isArray(m.recalled_facts) ? m.recalled_facts : [];
      result = facts.length ? { facts: facts.map((fact) => ({ fact })) } : NO_PROVENANCE;
    }
    this._provenanceCache.set(m, result);
    return result;
  }

  render() {
    if (!this._convId) {
      return html`<div class="empty-state">Select or create a conversation to start chatting.</div>`;
    }

    return html`
      ${this._loadingMore ? html`
        <div class="load-more"><small>Loading...</small></div>
      ` : nothing}

      ${this._visibleMessages.map(m => html`
        <chat-message
          .role=${m.role}
          .content=${m.content || ''}
          .provenance=${this.#provenanceFor(m)}
          .tool=${m.tool || ''}
          .command=${m.command || ''}
          .display_short_text=${m.display_short_text || ''}
          .links=${m.links || null}
          .media=${m.media || null}
          .toolCalls=${m.tool_calls || null}
          .toolCallId=${m.tool_call_id || ''}
          .statusHistory=${m.statusHistory || null}
          .usage=${m.usage || null}
          .lastCall=${m.last_call || null}
          .citations=${m.citations || null}
          .timestamp=${m.timestamp || ''}
          .attachments=${m.attachments || null}
          .source=${m.source || ''}
          .sourceConvId=${m.source_conv_id || ''}
          .sourceTitle=${m.source_title || ''}
          .parentConvId=${m.parent_conv_id || ''}
          .record=${m.record || m.data || null}
          .widget=${m.widget || null}
          .submitted=${!!m.submitted}
          .response=${m.response || null}
          .isError=${!!m.is_error}
          .timedOut=${!!m.timed_out}
          .timeoutSec=${m.timeout_sec ?? null}
          .failed=${!!m.failed}
          .suppressUserMessage=${!!m.suppress_user_message}
          .wakeTriggerText=${m.wake_trigger_text || ''}
          .wakeToolCalls=${m.wake_tool_call_count ?? null}
          .canEdit=${!this._busy && this._pendingConfirms.length === 0}
        ></chat-message>
      `)}

      ${(() => {
        // Thinking and answer stream as separate transcript widgets (#1627).
        // Provenance rides the first element of the turn.
        const streamingProvenance = this._showContextProvenance ? this._streamingProvenance : NO_PROVENANCE;
        const hasThinking = Boolean(this._streamingThinking);
        const hasText = Boolean(this._streamingText);
        if (hasThinking || hasText) {
          return html`
            ${hasThinking ? html`
              <chat-message
                .role=${'thinking'}
                .content=${this._streamingThinking}
                .provenance=${streamingProvenance}
                .streaming=${!hasText}
              ></chat-message>
            ` : ''}
            ${hasText ? html`
              <chat-message
                .role=${'assistant'}
                .content=${this._streamingText}
                .provenance=${hasThinking ? NO_PROVENANCE : streamingProvenance}
                .streaming=${true}
              ></chat-message>
            ` : ''}
          `;
        }
        if (this._busy && !this._toolStatus) {
          return html`
            <div class="thinking-indicator">
              <span></span><span></span><span></span>
            </div>
          `;
        }
        return '';
      })()}

      ${this._subagents.length > 0 ? html`
        <subagent-tree
          .subagents=${this._subagents}
          @open-subagent=${this.#handleOpenSubagent}
        ></subagent-tree>
      ` : nothing}

      <confirm-view .store=${this.store} .confirms=${this._pendingConfirms}></confirm-view>

      ${this._showScrollBtn ? html`
        <button
          class="scroll-to-bottom dc-floating-btn"
          @click=${() => this.#scrollToBottom()}
          aria-label="Scroll to new messages"
        >\u2193 New messages</button>
      ` : ''}
    `;
  }
}

customElements.define('chat-view', ChatView);
