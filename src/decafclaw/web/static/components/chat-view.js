import { LitElement, html, nothing } from 'lit';
import { repeat } from 'lit/directives/repeat.js';
import './chat-message.js';
import './confirm-view.js';
import './subagent-tree.js';
import {
  PREFERENCE_EVENT,
  loadShowContextProvenance,
} from '../lib/context-provenance-preference.js';
import { parentConvIdOf } from '../lib/conversation-store.js';
import { provenanceHasItems } from './turn-provenance-row.js';
import {
  ESTIMATED_ROW_HEIGHT,
  buildRowKeys,
  computeTailWindow,
  computeWindow,
} from '../lib/transcript-window.js';

/** Shared empty message list: a stable reference so "no store" never
 * allocates a fresh array on every change event (#2707). */
const EMPTY_MESSAGES = [];

/**
 * Bound on the mount→measure→pin passes #scrollToBottom takes (#2774).
 * Each pass mounts the tail rows, lets them measure, and re-pins; the loop
 * always ends because the budget is finite even if geometry never settles.
 */
const BOTTOM_PIN_PASSES = 3;

/**
 * How long after a real scroll gesture — wheel, touch drag, scrollbar press,
 * or a scroll key — a scroll move still counts as the person's (#2809).
 * The browser moves the offset on its own too: scroll anchoring as content
 * grows, and the clamp after content collapses (a thought block closing, the
 * turn-end swap of the streaming widgets for archived rows). Those moves
 * carry no gesture and must never end the follow. Touch momentum keeps
 * scrolling after the finger lifts, so the window outlives the gesture.
 */
const USER_SCROLL_INPUT_MS = 1000;

/** Keys a person presses to scroll the focused transcript (#2809). */
const SCROLL_KEYS = new Set([
  'ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ', 'Spacebar',
]);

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
    /** Mounted row window for the transcript (#2711): half-open index range
     * plus the spacer heights standing in for unmounted rows. */
    _window: { type: Object, state: true },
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
    // Empty window until the first #syncWindow: updated() runs before the
    // browser paints, so the first visible frame already mounts only the
    // windowed slice (#2711).
    this._window = { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };
  }

  /** Measured row heights in px, keyed by row key (#2711). */
  #rowHeights = new Map();
  /** Pending rAF handle for a scroll-driven window update (#2711). */
  #windowRaf = null;
  /** Observes mounted rows so height changes re-enter the cache (#2711). */
  #rowObserver = null;
  /** Set while a load-more prepend is translating the window: blocks
   * #syncWindow from re-deriving it at the not-yet-adjusted scroll offset
   * until the anchor rAF lands (#2711). */
  #windowAnchorPending = false;
  /** True while a bottom-pin chain is converging (#2774): the scroll listener
   * must not flip the button from geometry that is mid-change. */
  #pinning = false;
  /** Set while a pin chain is active and a new follow request arrives
   * (#2809): the running chain re-reads the latest geometry on its next
   * pass instead of a sibling chain racing it on shared pin state. */
  #pinRequested = false;
  /** Follow intent (#2809): true while the view is at (or was just pinned
   * to) the tail. Store changes re-pin on this intent instead of sampling
   * the distance against geometry that a burst has already outgrown — the
   * one-way latch that ended following for the rest of a turn. Only a
   * user scroll away (or a pin standing down for one) clears it. */
  #following = true;
  /** Pending rAF handle for the coalesced follow pin (#2809): a burst of
   * chunks schedules one pin per frame, not one chain per chunk. */
  #followRaf = null;
  /** ResizeObserver watching the streaming widgets' boxes (#2809): text
   * that lands after the store change (image load, late markdown render)
   * still pulls a following view down. */
  #streamRO = null;
  /** The streaming widgets #streamRO currently observes (#2809). */
  #streamTargets = [];
  /** scrollHeight at the last pin, so the next pass knows whether the
   * geometry moved under the pin (#2774). */
  #lastPinScrollHeight = 0;
  /** scrollTop at the last pin, so a pass can tell "the user moved the view"
   * (stand down) from "the geometry moved under us" (re-pin) (#2774). */
  #lastPinnedScrollTop = 0;
  /** scrollTop at the previous scroll event (#2809), so the listener can tell
   * a downward move (toward the tail) from the browser correcting the offset
   * upward as content above grows. */
  #lastSeenScrollTop = 0;
  /** performance.now() of the last real scroll gesture — wheel, touch drag,
   * scrollbar press, or a scroll key (#2809). A move with no recent gesture
   * is the browser keeping the offset on content that changed under it
   * (scroll anchoring, the clamp after a collapse), never a person. */
  #userInputAt = -Infinity;
  /** True while a pointer is pressed on the transcript (#2809). A scrollbar
   * drag reports no wheel or touch move, only the pointer that grabbed the
   * thumb, so the press itself is the gesture for as long as it lasts. */
  #pointerDown = false;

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
    // A real scroll gesture is the only thing that ends the follow (#2809).
    // The browser moves the offset on its own too — scroll anchoring as
    // content grows, the clamp after a collapse — and those moves must not
    // read as a person scrolling away. Wheel and touch cover the pointing
    // devices, window keydown covers the keyboard (skipping editable targets
    // so typing in the composer never counts), and a pressed pointer covers a
    // scrollbar drag, which reports no wheel or touch move of its own.
    this._onUserScrollInput = () => { this.#userInputAt = performance.now(); };
    this.addEventListener('wheel', this._onUserScrollInput, { passive: true });
    this.addEventListener('touchmove', this._onUserScrollInput, { passive: true });
    this._onPointerDown = () => {
      this.#pointerDown = true;
      this._onUserScrollInput();
    };
    this._onPointerRelease = () => {
      this.#pointerDown = false;
      this._onUserScrollInput();
    };
    this.addEventListener('pointerdown', this._onPointerDown, { passive: true });
    window.addEventListener('pointerup', this._onPointerRelease, { passive: true });
    window.addEventListener('pointercancel', this._onPointerRelease, { passive: true });
    this._onScrollKey = (/** @type {KeyboardEvent} */ e) => {
      const target = /** @type {HTMLElement} */ (e.target);
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA'
        || target.isContentEditable)) return;
      if (SCROLL_KEYS.has(e.key)) this._onUserScrollInput();
    };
    window.addEventListener('keydown', this._onScrollKey, { passive: true });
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
        this.#following = true;
        this._savedScrollHeight = 0;
        this._loadingMore = false;
        this._loadMoreGen = null;
        // Heights are per-conversation: drop the old cache and re-window
        // from the first render (#2711).
        this.#rowHeights.clear();
        this._window = { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };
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
            // Translate the window by the number of prepended rows so the
            // render following this change still mounts the same content:
            // repeat() then moves those elements (preserving their state)
            // instead of recreating them (#2711). The anchor rAF below
            // re-pins the scroll offset and recomputes the exact window;
            // until it lands, #windowAnchorPending keeps #syncWindow from
            // re-deriving the window at the not-yet-adjusted scroll offset.
            const delta = this._messages.length - prevMsgCount;
            const win = this._window;
            if (delta > 0 && win) {
              this._window = {
                start: win.start + delta,
                end: win.end + delta,
                // Prepended rows are new: unknown heights, estimate stands in.
                topHeight: win.topHeight + delta * ESTIMATED_ROW_HEIGHT,
                bottomHeight: win.bottomHeight,
              };
              this.#windowAnchorPending = true;
            }
            requestAnimationFrame(() => {
              this.#windowAnchorPending = false;
              this.scrollTop = this.scrollHeight - saved;
              // Re-window at the anchored position: the prepended rows are
              // above the viewport (their height lives in the top spacer),
              // and the rows the user was looking at shift by the prepended
              // height (#2175 anchor; window math, #2711).
              this.#syncWindow();
            });
            return;
          }
          // Fall through to the normal follow logic below.
        }
        // Unrelated change (streaming chunk, racing append): keep the anchor
        // armed for the genuine prepend and fall through to the follow logic.
      }

      // Follow on intent, not on a distance sample (#2809): while the view
      // is following, every change re-pins through the frame-coalesced
      // #scheduleFollowPin. Sampling the distance here read geometry a
      // burst had already outgrown — one miss flipped the button on and
      // latched following off for the rest of the turn, because nothing
      // ever re-pinned.
      if (this._scrollOnLoad && this._messages.length > 0) {
        this._scrollOnLoad = false;
        this.#scheduleFollowPin();
      } else if (this.#following) {
        this.#scheduleFollowPin();
      } else {
        this._showScrollBtn = true;
      }
    };
    // Track scroll position + auto-load older messages
    this.addEventListener('scroll', () => {
      // A scroll event while suspended is the browser moving the offset, not
      // the user: keep the captured follow intent from being overwritten.
      // While a bottom-pin chain is converging (#2774) the geometry is
      // mid-change; the chain owns the button state instead of letting a
      // transient distance flicker it back on.
      if (this._resumeFollowing === null && !this.#pinning) {
        // Only a position we did not pin to can be a person's move (#2809).
        // The echo of our own pin lands at #lastPinnedScrollTop, and the
        // follow intent — not a distance sampled off mid-change geometry —
        // decides whether the next frame re-pins. #isUserScrollMove tells a
        // gesture (and the clamp/anchor moves the browser makes without one)
        // apart, so a collapsed thought block cannot latch the follow off.
        const movedDown = this.scrollTop > this.#lastSeenScrollTop;
        this.#lastSeenScrollTop = this.scrollTop;
        if (this.scrollTop !== this.#lastPinnedScrollTop) {
          const nearTail = this.#isNearBottom();
          if (this.#isUserScrollMove()) {
            this.#following = nearTail;
            this._showScrollBtn = !this.#following;
          } else if (!this.#following && movedDown && this.#isWithinScreenOfTail()) {
            // Only a deliberate scroll away may clear the follow intent, so a
            // move that is not one must not leave it cleared (#2809). The
            // reported symptom is a phone turn that stops keeping up with the
            // tail with the button up: a drag stands the follow down, the
            // flick back down is not a deliberate move *away*, and nothing
            // re-armed it, so every later chunk grew the distance.
            //
            // Three conditions keep this from taking a reader's position: the
            // move must not be a deliberate scroll away, it must be downward,
            // and it must end within a screenful of the tail. The scroll event
            // lands a frame after the touch, by which time a chunk has already
            // pushed the tail past the pin's 100px threshold, so "a screenful"
            // stands in for "the newest messages".
            this.#scheduleFollowPin();
          }
          if (this.#following) this.#scheduleFollowPin();
        }
      }
      if (this._hasMore && !this._loadingMore && this.scrollTop < 100) {
        this.#handleLoadMore();
      }
      // Move the mounted window to the new scroll position (#2711).
      this.#scheduleWindowUpdate();
    });
    if (typeof ResizeObserver !== 'undefined') {
      this._resizeObserver = new ResizeObserver(() => {
        if (!this._showScrollBtn) {
          this.#scrollToBottom();
        }
        // A size change alters the visible slice: re-window at the current
        // scroll position (also the path that windows a transcript that was
        // mounted whole while its element was hidden) (#2711).
        this.#scheduleWindowUpdate();
      });
      this._resizeObserver.observe(this);
      // Row heights feed the window math: observe mounted rows so a height
      // change (expanded tool result, image load) re-enters the cache
      // without waiting for the next scroll (#2711). While following, a
      // height change also owes a pin (#2809): the convergence chain's
      // passes are bounded, and a tall row whose markdown finishes
      // rendering after the chain ends would otherwise strand the view
      // above the tail. Overlapping schedules coalesce through the single
      // in-flight chain (#pinRequested). The button state gates the pin
      // the way the host observer's does: a visible button means the user
      // owns the scroll position.
      this.#rowObserver = new ResizeObserver(() => {
        this.#scheduleWindowUpdate();
        if (this.#following && !this._showScrollBtn) this.#scheduleFollowPin();
      });
      // The streaming widgets render after the windowed slice and carry no
      // row key, so #rowObserver never sees them grow; the host observer
      // sees no size change because the container's box is fixed (#2809).
      // Watch their boxes so text that lands after the store change — an
      // image load, a late markdown render — still pulls a following view
      // down.
      this.#streamRO = new ResizeObserver(() => {
        if (this.#streamTargets.length > 0 && this.#following && !this._showScrollBtn) {
          this.#scheduleFollowPin();
        }
      });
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
    this.#rowObserver?.disconnect();
    this.#rowObserver = null;
    this.#streamRO?.disconnect();
    this.#streamRO = null;
    this.#streamTargets = [];
    if (this.#windowRaf !== null) {
      cancelAnimationFrame(this.#windowRaf);
      this.#windowRaf = null;
    }
    if (this.#followRaf !== null) {
      cancelAnimationFrame(this.#followRaf);
      this.#followRaf = null;
    }
    this.removeEventListener('wheel', this._onUserScrollInput);
    this.removeEventListener('touchmove', this._onUserScrollInput);
    this.removeEventListener('pointerdown', this._onPointerDown);
    window.removeEventListener('pointerup', this._onPointerRelease);
    window.removeEventListener('pointercancel', this._onPointerRelease);
    window.removeEventListener('keydown', this._onScrollKey);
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
    // Keep the mounted window aligned with the current scroll geometry and
    // feed measured row heights back into the cache (#2711). updated() runs
    // before the browser paints, so setting _window here re-renders within
    // the same frame — no flash of unwindowed rows.
    this.#syncWindow();
    // Point the streaming-widget observer at the current streaming row(s)
    // (#2809).
    this.#syncStreamingObserver();
  }

  /** The transcript rows to window over: the memoized visible-message
   * filter (#2707) plus a stable key per row. The filter is recomputed only
   * when the `_messages` reference changes, so streamed chunks skip the
   * filter pass; keys are content-derived, so they stay stable across
   * renders for the same messages.
   * @returns {{list: any[], keys: string[]}}
   */
  #visible() {
    const list = this._visibleMessages;
    return { list, keys: buildRowKeys(list) };
  }

  /**
   * Measure every mounted row into the height cache (#2711). jsdom (and any
   * not-yet-laid-out element) reports 0, which stays "unknown" — the
   * estimate stands in. Margins count: chat-message rows carry margin-bottom,
   * and a spacer must stand in for the full occupied height or the window
   * math drifts.
   */
  #measureMountedRows() {
    for (const row of Array.from(this.querySelectorAll('chat-message[data-row-key]'))) {
      const key = row.getAttribute('data-row-key');
      if (!key) continue;
      const rect = row.getBoundingClientRect();
      if (!(rect.height > 0)) continue;
      const style = getComputedStyle(row);
      const marginY = (parseFloat(style.marginTop) || 0) + (parseFloat(style.marginBottom) || 0);
      this.#rowHeights.set(key, rect.height + marginY);
      if (this.#rowObserver) this.#rowObserver.observe(row);
    }
  }

  /** Adopt a computed window only when it differs, so updates converge
   * (#2711). */
  #applyWindow(w) {
    const cur = this._window;
    if (!cur || cur.start !== w.start || cur.end !== w.end
      || cur.topHeight !== w.topHeight || cur.bottomHeight !== w.bottomHeight) {
      this._window = w;
    }
  }

  /**
   * Measure mounted rows, then point the window at the current scroll
   * position (#2711). Setting _window to a changed value re-renders; when
   * nothing moved, the state is left untouched so updates converge.
   */
  #syncWindow() {
    // While a load-more prepend is translating the window, the scroll offset
    // is momentarily stale; re-deriving now would unmount the anchored rows.
    // The anchor rAF clears the flag and re-syncs at the pinned position.
    // While a bottom-pin chain converges (#2774), the same staleness applies:
    // the chain owns the window until it settles. With the single in-flight
    // chain (#2809) that window is only ever owned for one chase at a time,
    // so a burst cannot starve this path.
    if (this.#windowAnchorPending || this.#pinning) return;
    const { list, keys } = this.#visible();
    // Feed measured heights into the cache (#2711).
    this.#measureMountedRows();
    const w = computeWindow({
      count: list.length,
      heightAt: (i) => this.#rowHeights.get(keys[i]) ?? 0,
      scrollTop: this.scrollTop,
      viewportHeight: this.clientHeight,
    });
    this.#applyWindow(w);
  }

  /**
   * Mount the tail rows so their real heights enter the cache and the bottom
   * spacer disappears (#2774). The caller measures the mounted rows and pins
   * scrollTop; repeating until scrollHeight stabilizes converges on the true
   * geometry, because unmounted rows only stand in at ESTIMATED_ROW_HEIGHT.
   */
  #mountTail() {
    const { list, keys } = this.#visible();
    if (list.length === 0) return;
    this.#applyWindow(computeTailWindow({
      count: list.length,
      heightAt: (i) => this.#rowHeights.get(keys[i]) ?? 0,
      viewportHeight: this.clientHeight,
    }));
  }

  /** Coalesce scroll-driven window updates to one per frame (#2711). */
  #scheduleWindowUpdate() {
    if (this.#windowRaf !== null) return;
    this.#windowRaf = requestAnimationFrame(() => {
      this.#windowRaf = null;
      this.#syncWindow();
    });
  }

  /**
   * Point the streaming-widget observer at the current streaming row(s)
   * (#2809). The widgets carry `data-follow-stream`; when the streaming text
   * empties (turn end) the observation is dropped. The stub-safe
   * disconnect-then-observe pattern keeps every test ResizeObserver (which
   * implements only observe/disconnect) working.
   */
  #syncStreamingObserver() {
    if (!this.#streamRO) return;
    const targets = (this._streamingText || this._streamingThinking)
      ? Array.from(this.querySelectorAll('[data-follow-stream]'))
      : [];
    if (targets.length === this.#streamTargets.length
      && targets.every((t, i) => t === this.#streamTargets[i])) return;
    this.#streamRO.disconnect();
    this.#streamTargets = targets;
    for (const t of targets) this.#streamRO.observe(t);
  }

  #scrollToBottom() {
    // First pin is synchronous, matching the historical timing: callers
    // (resize handler, resume paths, tests) that read scrollTop immediately
    // after this call see the pin land. The convergence passes that follow
    // refine it as the tail rows measure (#2774).
    this.#following = true;
    this.#pinNow();
  }

  /** The immediate pin: land scrollTop at the current scrollHeight, then
   * run the bounded convergence passes (#2774). */
  #pinNow() {
    // Nothing to pin through: writing scrollTop = scrollHeight here would
    // drop the view to the top for this frame and let the scroll listener
    // read that as the user's position (a #2711 window update then lands at
    // the wrong offset). The follow intent stays set; the next change pins
    // once the content outgrows the viewport.
    if (this.scrollHeight <= this.clientHeight) {
      this._showScrollBtn = false;
      return;
    }
    this.scrollTop = this.scrollHeight;
    this._showScrollBtn = false;
    this.#lastPinnedScrollTop = this.scrollTop;
    this.#lastPinScrollHeight = this.scrollHeight;
    this.#syncWindow();
    this.#pinToBottom(BOTTOM_PIN_PASSES);
  }

  /**
   * Frame-coalesced follow pin for store-change-driven following (#2809).
   * The follow intent updates synchronously; the pin itself runs at most
   * once per frame, at the post-render scrollHeight, so a burst of chunks
   * costs one chase per frame instead of one contending chain per chunk.
   * Sibling chains sharing #lastPinnedScrollTop / #lastPinScrollHeight made
   * each other stand down or declare "converged" against geometry a pending
   * chunk had already outgrown — the tail was lost and never regained.
   */
  #scheduleFollowPin() {
    this._showScrollBtn = false;
    this.#following = true;
    if (this.#followRaf !== null) return;
    this.#followRaf = requestAnimationFrame(() => {
      this.#followRaf = null;
      // The user scrolled away between scheduling this pin and the frame
      // landing: their position wins (#2809). The scroll listener keeps
      // the button state consistent when that happens.
      if (!this.#following) return;
      this.#pinNow();
    });
  }

  /**
   * Converge the bottom pin (#2774).
   *
   * With windowing, scrollHeight only reflects mounted rows: unmounted rows
   * stand in at ESTIMATED_ROW_HEIGHT, and real rows are often taller. A
   * single `scrollTop = scrollHeight` therefore lands above the true bottom —
   * the reported "scrolling resets back into history". Each pass mounts the
   * tail rows, waits for them to render, measures them, and re-pins; the loop
   * ends when scrollHeight stops changing, when BOTTOM_PIN_PASSES runs out,
   * or when the user moves the view (their position wins).
   *
   * Single in-flight (#2809): a follow request that arrives while a chain is
   * active only sets #pinRequested, and the running chain re-reads the latest
   * geometry on its next pass. One chain means the stand-down and convergence
   * comparisons never read state a sibling chain has overwritten.
   * @param {number} passesLeft Remaining mount→measure→pin passes.
   */
  async #pinToBottom(passesLeft) {
    if (this.#pinning) {
      this.#pinRequested = true;
      return;
    }
    // Nothing to pin through: claiming the chain here would hold #pinning
    // across an await for no reason, and #syncWindow ignores the frame while
    // #pinning is set -- a scroll-driven window update would be dropped
    // (a #2711 window never moving under a spurious follow pin).
    if (this.scrollHeight <= this.clientHeight) return;
    this.#pinning = true;
    try {
      while (passesLeft > 0) {
        this.#pinRequested = false;
        // A person who moved the view while we were converging wins: stand
        // down and let their position (and the scroll listener's button
        // state) rule. Any other move — the browser anchoring or clamping
        // the offset on content that changed under it — is adopted, and the
        // pass below re-pins to the new end (#2809).
        if (this.scrollTop !== this.#lastPinnedScrollTop) {
          if (this.#isUserScrollMove()) {
            this.#following = this.#isNearBottom();
            this._showScrollBtn = !this.#following;
            return;
          }
          this.#lastPinnedScrollTop = this.scrollTop;
        }
        // Only chase the tail when there is scrollable overflow to pin
        // through; with none, the scroll-driven windowing rules as before
        // (#2711).
        if (this.scrollHeight <= this.clientHeight) return;
        this.#mountTail();
        // Let the mounted rows render before measuring them: reading a rect
        // forces layout in a browser, and in jsdom the rows exist by the time
        // updateComplete settles.
        await this.updateComplete;
        this.#measureMountedRows();
        const previous = this.#lastPinScrollHeight;
        this.scrollTop = this.scrollHeight;
        this._showScrollBtn = false;
        this.#lastPinnedScrollTop = this.scrollTop;
        this.#lastPinScrollHeight = this.scrollHeight;
        if (this.scrollHeight === previous && !this.#pinRequested) {
          // Geometry settled at the pinned position and nothing new arrived
          // while we were measuring: converged.
          return;
        }
        passesLeft--;
      }
    } finally {
      this.#pinning = false;
    }
  }

  /**
   * Whether the offset moved the way a person scrolls, rather than the way
   * the browser keeps it on content that changed under it (#2809).
   *
   * Two signals say a person moved it:
   * 1. The content height is unchanged since our last pin. No anchoring or
   *    clamping is in play then, so whatever moved the offset is a person —
   *    and a scrollbar drag between chunks produces exactly this.
   * 2. A real gesture is in progress or recent: a wheel, a touch drag, a
   *    scroll key, or a pointer pressed on the transcript (a scrollbar
   *    thumb being held). This is also what re-arms the follow when a touch
   *    ends at the tail (#2817).
   *
   * A move with neither — the browser anchoring the offset as rows mount and
   * unmount, or clamping it after content collapsed — must never end the
   * follow: a thought block collapsing as the answer starts otherwise
   * strands the view for the rest of the turn (#2809). The content height
   * alone cannot tell those apart, because window churn changes it for
   * reasons that have nothing to do with the person.
   * @returns {boolean}
   */
  #isUserScrollMove() {
    if (this.scrollHeight === this.#lastPinScrollHeight) return true;
    if (this.#pointerDown) return true;
    return performance.now() - this.#userInputAt < USER_SCROLL_INPUT_MS;
  }

  #isNearBottom() {
    const threshold = 100;
    return this.scrollHeight - this.scrollTop - this.clientHeight < threshold;
  }

  /**
   * Whether the view sits within a screenful of the tail (#2809).
   *
   * The follow re-arm reads this instead of {@link isNearBottom}: the scroll
   * event arrives a frame after the touch, and a streamed chunk grows the
   * tail in between, so the exact distance at the end of a flick is already
   * stale. A screenful still means "at the newest messages", and a reader
   * further up in history is not dragged down.
   * @returns {boolean}
   */
  #isWithinScreenOfTail() {
    return this.scrollHeight - this.scrollTop - this.clientHeight < this.clientHeight;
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

    // Windowed transcript (#2711): only rows near the viewport are mounted;
    // spacers carry the height of everything else so scroll geometry (and
    // the #2175 load-more anchor) stays correct. repeat() keys rows by a
    // stable identity, so a row that stays in the window keeps its element —
    // and its in-place state, e.g. an expanded tool result.
    const { list, keys } = this.#visible();
    const win = this._window || { start: 0, end: list.length, topHeight: 0, bottomHeight: 0 };
    const start = Math.max(0, Math.min(win.start, list.length));
    const end = Math.max(start, Math.min(win.end, list.length));

    return html`
      ${this._loadingMore ? html`
        <div class="load-more"><small>Loading...</small></div>
      ` : nothing}

      ${win.topHeight > 0 ? html`
        <div class="transcript-spacer" style="height:${win.topHeight}px" aria-hidden="true"></div>
      ` : nothing}

      ${repeat(list.slice(start, end), (_m, i) => keys[start + i], (m, i) => html`
        <chat-message
          data-row-key=${keys[start + i]}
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

      ${win.bottomHeight > 0 ? html`
        <div class="transcript-spacer" style="height:${win.bottomHeight}px" aria-hidden="true"></div>
      ` : nothing}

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
                data-follow-stream
                .role=${'thinking'}
                .content=${this._streamingThinking}
                .provenance=${streamingProvenance}
                .streaming=${!hasText}
              ></chat-message>
            ` : ''}
            ${hasText ? html`
              <chat-message
                data-follow-stream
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
