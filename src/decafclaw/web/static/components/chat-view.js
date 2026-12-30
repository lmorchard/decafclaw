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
  anchorIndex,
  buildRowKeys,
  rowOffsets,
  windowAt,
  windowTail,
} from '../lib/transcript-window.js';

/** Shared empty message list: a stable reference so "no store" never
 * allocates a fresh array on every change event (#2707). */
const EMPTY_MESSAGES = [];

/**
 * Keys that scroll the focused transcript toward older rows (#2825).
 * A press of one of these is a person leaving the tail, so the layout pass
 * stops following before the offset moves.
 */
const SCROLL_UP_KEYS = new Set(['ArrowUp', 'PageUp', 'Home']);

/**
 * Keys that scroll toward the tail (#2825). A press of one of these is a
 * person asking for the newest messages, so a pass that lands at the tail
 * resumes following.
 */
const SCROLL_DOWN_KEYS = new Set(['ArrowDown', 'PageDown', 'End', ' ', 'Spacebar']);

/**
 * How close to the tail a gesture must end to resume following (#2845).
 *
 * A slop, not a screenful. The pass measures after the mount has absorbed the
 * chunk that landed between the gesture and the pass, so absorbing a chunk no
 * longer requires the decision to cover a screenful — and a screenful left the
 * last page with no resting position, so the view snapped either to the bottom
 * or to the row above it.
 */
const REARM_SLOP_PX = 24;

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
    // Empty window until the first layout: updated() runs before the
    // browser paints, so the first visible frame already mounts only the
    // windowed slice (#2711).
    this._window = { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };
  }

  /** Measured row heights in px, keyed by row key (#2711). */
  #rowHeights = new Map();
  /** The one pending layout frame (#2825). Window and scroll offset are
   * computed and applied together in that single pass, so no second writer
   * can move the offset under the first. */
  #layoutRaf = null;
  /** True while a layout pass is running: a request that arrives mid-pass
   * sets #layoutAgain instead of starting a second writer (#2825). */
  #layoutBusy = false;
  /** A layout request arrived while a pass was running (#2825). */
  #layoutAgain = false;
  /** Observes mounted rows so height changes re-enter the cache (#2711). */
  #rowObserver = null;
  /** Set while a load-more prepend is translating the window: blocks the
   * layout pass from re-deriving it at the not-yet-adjusted offset until the
   * anchor frame lands (#2175). */
  #windowAnchorPending = false;
  /** Follow intent (#2825): true while the view should track the tail. Only
   * an input gesture away from the tail clears it, and only an input gesture
   * that lands at the tail restores it; the offset itself never changes it,
   * so a browser-made move or a re-window cannot strand the view. */
  #following = true;
  /** Set by an input gesture toward the tail (#2825): the next layout pass
   * that lands at the tail, within REARM_SLOP_PX, resumes following (#2845). */
  #rearmPending = false;
  /** True while a pointer is pressed on the transcript (#2825): a scrollbar
   * drag reports no wheel or touch move, only the pointer on the thumb. */
  #pointerHeld = false;
  /** scrollTop the last layout pass settled on (#2825). Input handlers
   * compare a held scrollbar drag against it to learn the direction; it is
   * never read from a scroll event to change state. */
  #lastScrollTop = 0;
  /** The anchor the current pass must restore: the row at the viewport's top
   * edge, resolved before the mount re-renders (#2825). Null while following,
   * where the target is the tail rather than a row. */
  /** The anchor row's real screen position, captured before a reading mount
   * (#2845). Cached row heights are estimates for rows that were never
   * mounted, so restoring the offset from them lands the view hundreds of
   * pixels away from where the reader left it. A mounted row's own box is
   * exact, so the pass prefers it and keeps the cache math as a fallback. */
  #pendingAnchorScreen = null;
  /** ResizeObserver watching the streaming widgets' boxes (#2809): text
   * that lands after the store change (image load, late markdown render)
   * still pulls a following view down. */
  #streamRO = null;
  /** The streaming widgets #streamRO currently observes (#2809). */
  #streamTargets = [];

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
    // Follow intent comes from input, never from the offset (#2825). The
    // browser moves the offset on its own — scroll anchoring as content
    // grows, the clamp after a collapse, a window change — and those moves
    // must not read as a person leaving the tail. A gesture toward older rows
    // stands the follow down; a gesture toward the tail only asks to resume,
    // and the layout pass grants it once the view has landed at the newest
    // messages, because only that pass knows the geometry.
    this._onWheel = (/** @type {WheelEvent} */ e) => {
      if (e.deltaY < 0) this.#standDown();
      else if (e.deltaY > 0) this.#requestRearm();
    };
    this.addEventListener('wheel', this._onWheel, { passive: true });
    /** Finger position at the previous touchmove, in client px (#2825). */
    this._touchY = null;
    this._onTouchStart = (/** @type {TouchEvent} */ e) => {
      this._touchY = e.touches[0]?.clientY ?? null;
    };
    this._onTouchMove = (/** @type {TouchEvent} */ e) => {
      const y = e.touches[0]?.clientY;
      if (y == null || this._touchY == null) { this._touchY = y ?? null; return; }
      // A finger moving down the screen pushes content up, which scrolls
      // toward older rows; moving up asks for the newest.
      if (y > this._touchY + 4) this.#standDown();
      else if (y < this._touchY - 4) this.#requestRearm();
      this._touchY = y;
    };
    this._onTouchEnd = () => { this._touchY = null; };
    this.addEventListener('touchstart', this._onTouchStart, { passive: true });
    this.addEventListener('touchmove', this._onTouchMove, { passive: true });
    this.addEventListener('touchend', this._onTouchEnd, { passive: true });
    // A scrollbar drag reports no wheel or touch move, only the pointer that
    // grabbed the thumb (#2825).
    this._onPointerDown = () => { this.#pointerHeld = true; };
    this._onPointerRelease = () => { this.#pointerHeld = false; };
    this.addEventListener('pointerdown', this._onPointerDown, { passive: true });
    window.addEventListener('pointerup', this._onPointerRelease, { passive: true });
    window.addEventListener('pointercancel', this._onPointerRelease, { passive: true });
    this._onScrollKey = (/** @type {KeyboardEvent} */ e) => {
      const target = /** @type {HTMLElement} */ (e.target);
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA'
        || target.isContentEditable)) return;
      if (SCROLL_UP_KEYS.has(e.key)) this.#standDown();
      else if (SCROLL_DOWN_KEYS.has(e.key)) this.#requestRearm();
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
            // until it lands, #windowAnchorPending keeps the layout pass from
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
              this.#scheduleLayout();
            });
            return;
          }
          // Fall through to the normal follow logic below.
        }
        // Unrelated change (streaming chunk, racing append): keep the anchor
        // armed for the genuine prepend and fall through to the follow logic.
      }

      // Every change re-runs the one layout pass (#2825). A following view
      // re-pins to the tail there; a reading view re-restores its anchor. The
      // pass is the only writer, so a burst of chunks costs one pass per
      // frame and nothing can be sampled mid-change.
      if (this._scrollOnLoad && this._messages.length > 0) {
        this._scrollOnLoad = false;
        this.#following = true;
      }
      if (!this.#following) this._showScrollBtn = true;
      this.#scheduleLayout();
    };
    // The scroll listener never decides follow intent and never schedules a
    // pin (#2825): both read the offset mid-change and fed the per-frame loop
    // that made the view oscillate. It re-windows after a real move, stands a
    // held scrollbar drag down when it moved toward older rows, and triggers
    // load-more near the top.
    this.addEventListener('scroll', () => {
      if (this._resumeFollowing === null) {
        if (this.#pointerHeld && this.scrollTop < this.#lastScrollTop) this.#standDown();
        this.#scheduleLayout();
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
        // A size change alters the visible slice: re-window (also the path
        // that windows a transcript mounted whole while its element was
        // hidden) (#2711).
        this.#scheduleLayout();
      });
      this._resizeObserver.observe(this);
      // Row heights feed the window math: observe mounted rows so a height
      // change (expanded tool result, image load) re-enters the cache without
      // waiting for the next scroll (#2711). A following view re-pins to the
      // new tail in the same pass (#2825): measured heights are what the pass
      // reads, so a tall row whose markdown lands late pulls the view down
      // without a separate chase.
      this.#rowObserver = new ResizeObserver(() => {
        this.#scheduleLayout();
      });
      // The streaming widgets render after the windowed slice and carry no
      // row key, so #rowObserver never sees them grow; the host observer sees
      // no size change because the container's box is fixed (#2809). Watch
      // their boxes so text that lands after the store change — an image
      // load, a late markdown render — still pulls a following view down.
      this.#streamRO = new ResizeObserver(() => {
        if (this.#streamTargets.length > 0) this.#scheduleLayout();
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
    if (this.#layoutRaf !== null) {
      cancelAnimationFrame(this.#layoutRaf);
      this.#layoutRaf = null;
    }
    this.removeEventListener('wheel', this._onWheel);
    this.removeEventListener('touchstart', this._onTouchStart);
    this.removeEventListener('touchmove', this._onTouchMove);
    this.removeEventListener('touchend', this._onTouchEnd);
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
    // Choose the window here, before the browser paints, so the first frame
    // after a change is already windowed (#2825). The offset is written by
    // the layout pass, which needs the mounted heights.
    this.#applyWindowForLayout();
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
   * Request a layout pass (#2825). Every trigger — a store change, a resize,
   * a scroll, a measured row growing, a resume — funnels here, and at most
   * one pass runs per frame.
   */
  #scheduleLayout() {
    if (this.#layoutRaf !== null) return;
    this.#layoutRaf = requestAnimationFrame(() => {
      this.#layoutRaf = null;
      void this.#runLayout();
    });
  }

  /**
   * Run layout passes until no request arrives while one is in flight
   * (#2825). One pass at a time means one writer: nothing can move the offset
   * between this pass's measure and its write.
   */
  async #runLayout() {
    if (this.#layoutBusy) { this.#layoutAgain = true; return; }
    this.#layoutBusy = true;
    try {
      do {
        this.#layoutAgain = false;
        await this.#layoutPass();
      } while (this.#layoutAgain);
    } finally {
      this.#layoutBusy = false;
    }
  }

  /** Running offsets for the current row list (#2825): measured heights with
   * the estimate standing in for rows that are not mounted.
   * @param {string[]} keys Row keys, positionally parallel to the rows.
   */
  #offsetsFor(keys) {
    return rowOffsets({ count: keys.length, heightAt: (i) => this.#rowHeights.get(keys[i]) ?? 0 });
  }

  /**
   * The row's top edge relative to the scroll container's top, or null when
   * the row is not mounted (#2845).
   *
   * The window math works from cached heights, and a row that was never
   * mounted has only an estimate. A mounted row's own box is exact, so the
   * pass anchors on this rather than on the estimate whenever it can.
   */
  #screenOffsetOf(key) {
    if (!key) return null;
    for (const row of Array.from(this.querySelectorAll('chat-message[data-row-key]'))) {
      if (row.getAttribute('data-row-key') !== key) continue;
      const box = this.getBoundingClientRect();
      return row.getBoundingClientRect().top - box.top;
    }
    return null;
  }

  /**
   * Content-space extent of the rows that are actually mounted (#2845).
   *
   * Read from the DOM, not from the offsets: the spacer's height and the
   * mounted boxes are the geometry the browser is drawing, and for rows that
   * were never mounted the offsets hold only an estimate. Null when nothing
   * is mounted.
   */
  #mountedBand() {
    const rows = Array.from(this.querySelectorAll('chat-message[data-row-key]'));
    if (rows.length === 0) return null;
    const box = this.getBoundingClientRect();
    const first = rows[0].getBoundingClientRect();
    const last = rows[rows.length - 1].getBoundingClientRect();
    return {
      top: this.scrollTop + (first.top - box.top),
      bottom: this.scrollTop + (last.bottom - box.top),
    };
  }

  /**
   * The first mounted row whose bottom edge is inside the viewport, with its
   * top edge relative to the container (#2845).
   *
   * This is the row a person is actually looking at. The window math picks an
   * anchor from cached heights, and for rows that were never mounted those are
   * estimates; when they are wrong the chosen row can sit more than a
   * screenful above the viewport, so its displacement says nothing about what
   * moved on screen. The visible row's own box cannot be wrong.
   */
  #firstVisibleRow() {
    const box = this.getBoundingClientRect();
    for (const row of Array.from(this.querySelectorAll('chat-message[data-row-key]'))) {
      const key = row.getAttribute('data-row-key');
      const rect = row.getBoundingClientRect();
      if (!key || rect.bottom <= box.top) continue;
      return { key, top: rect.top - box.top };
    }
    return null;
  }

  /**
   * Choose and apply the window for the current geometry, synchronously
   * (#2825). updated() calls this before paint, so the first frame after a
   * change is already windowed and no unwindowed slice flashes.
   *
   * Following: the tail. Reading: the rows around the anchor row, the one at
   * the viewport's top edge. The anchor is remembered for the pass's offset
   * write, because it must be resolved from the geometry the reader was
   * looking at, not from the geometry after the mount.
   */
  #applyWindowForLayout() {
    if (this.#windowAnchorPending) return;
    const { keys } = this.#visible();
    const count = keys.length;
    if (count === 0) {
      this.#applyWindow({ start: 0, end: 0, topHeight: 0, bottomHeight: 0 });
      return;
    }
    const vh = this.clientHeight;
    const { offsets } = this.#offsetsFor(keys);

    // A gesture toward the tail resumes following once the view is near it
    // (#2825, #2845). The pass owns the geometry, so the decision is made
    // here, against the element's own scrollHeight, never in an input
    // handler. The mount below has absorbed any chunk that landed between the
    // gesture and this pass, so the threshold is a slop rather than a
    // screenful: a screenful left the last page with no resting position.
    const distance = this.scrollHeight - this.scrollTop - vh;
    if (this.#rearmPending && vh > 0 && distance <= REARM_SLOP_PX) {
      this.#following = true;
      this.#rearmPending = false;
    }

    if (this.#following) {
      this.#pendingAnchorScreen = null;
      this.#applyWindow(windowTail({ offsets, viewportHeight: vh }));
    } else {
      // Reading (#2845). The window is re-derived from cached heights on
      // every pass, and rows that were never mounted contribute only an
      // estimate — 96px against real rows of several thousand. Re-deriving
      // moved the spacer by screens on a single wheel notch, so the view
      // jumped from the bottom to the wrong part of the history.
      //
      // The mounted rows are the only geometry that cannot be wrong. While
      // the viewport sits inside them, change nothing at all: the browser's
      // own scroll already moved the person exactly as far as they asked.
      const band = this.#mountedBand();
      // An environment with no layout (jsdom, a hidden element) reports every
      // row at zero height, so the band has no extent and cannot locate
      // anyone. There the offsets are exact by construction; use them.
      const bandLive = band && band.bottom - band.top > 0;
      const inside = bandLive && this.scrollTop >= band.top - 1
        && this.scrollTop + vh <= band.bottom + 1;
      if (inside) {
        this.#pendingAnchorScreen = null;
        return;
      }
      const cur = this._window;
      // Extend even while a gesture is in flight: nothing here writes
      // scrollTop, so a drag is not fought, and deferring would show empty
      // space past the band edge mid-drag.
      if (bandLive && cur && cur.end > cur.start) {
        // Extend from the band edge. The old window's rows keep their
        // positions, and the first visible row stays mounted across the
        // change, so its measured displacement is an exact correction — no
        // estimate enters the offset.
        this.#pendingAnchorScreen = this.#firstVisibleRow();
        if (this.scrollTop < band.top - 1) {
          const need = band.top - this.scrollTop + Math.ceil(vh / 2);
          let start = cur.start;
          let acc = 0;
          while (start > 0 && acc < need) {
            start -= 1;
            acc += this.#rowHeights.get(keys[start]) ?? ESTIMATED_ROW_HEIGHT;
          }
          this.#applyWindow({
            start,
            end: cur.end,
            topHeight: Math.max(0, band.top - acc),
            bottomHeight: cur.bottomHeight,
          });
        } else {
          const need = this.scrollTop + vh - band.bottom + Math.ceil(vh / 2);
          let end = cur.end;
          let acc = 0;
          while (end < count && acc < need) {
            acc += this.#rowHeights.get(keys[end]) ?? ESTIMATED_ROW_HEIGHT;
            end += 1;
          }
          // Nothing above the viewport moves, so no correction is needed.
          this.#pendingAnchorScreen = null;
          this.#applyWindow({
            start: Math.min(cur.start, count),
            end: Math.min(end, count),
            topHeight: cur.topHeight,
            bottomHeight: Math.max(0, offsets[count] - offsets[Math.min(end, count)]),
          });
        }
        return;
      }
      const { index, within } = anchorIndex(offsets, this.scrollTop);
      // First capture wins: one pass can call this twice (once from the
      // change, once from the pass itself), and a second capture would record
      // the row's position *after* the mount shifted it, making the correction
      // compute a delta of zero and leaving the jump in place.
      if (!this.#pendingAnchorScreen) {
        this.#pendingAnchorScreen = this.#firstVisibleRow();
      }
      this.#applyWindow(windowAt({ offsets, index, within, viewportHeight: vh }));
    }
  }

  /**
   * The one place that moves the offset (#2825).
   *
   * Following: pin to the bottom of the rendered box. The tail is fully
   * mounted and measured, so nothing is left below the viewport and one pass
   * lands exactly — the old convergence loop existed only to chase an
   * estimate.
   *
   * Reading: restore the anchor row's screen position from the offsets
   * recomputed with the freshly measured heights. Mounting cannot change
   * which rows are mounted, so a tall row entering or leaving the window
   * cannot move the reader, and the window cannot chase the offset.
   */
  async #layoutPass() {
    // A load-more prepend owns the frame until its anchor lands (#2175).
    if (this.#windowAnchorPending) return;
    this.#applyWindowForLayout();
    const { keys } = this.#visible();
    const count = keys.length;
    if (count === 0) return;
    await this.updateComplete;
    this.#measureMountedRows();
    const vh = this.clientHeight;

    if (this.#following) {
      // The browser's own geometry is the truth here: the tail is mounted, so
      // scrollHeight includes every row below the viewport at its real height.
      // Computed offsets would land short whenever a row measures differently
      // from the estimate.
      this.scrollTop = this.scrollHeight;
    } else {
      // Correct only by what a mounted row actually did on screen (#2845).
      //
      // A mounted row's box cannot be wrong, so its displacement is the
      // exact amount the content moved. Adjust the spacer by that amount
      // instead of writing scrollTop: the spacer is the only thing that moved
      // the content, the reader's offset stays where the browser put it, and a
      // wheel or drag already in flight is not fought. When the spacer cannot
      // absorb it — the newly mounted rows are taller than everything it stood
      // in for — fall back to moving the offset, which keeps the screen right
      // even though the top of the history is now known to be shorter than the
      // estimates claimed.
      const screen = this.#pendingAnchorScreen;
      const now = screen ? this.#screenOffsetOf(screen.key) : null;
      if (screen && now != null) {
        const drift = now - screen.top;
        const w = this._window;
        if (w && Math.abs(drift) >= 1) {
          const topHeight = w.topHeight - drift;
          if (topHeight >= 0) {
            this._window = { ...w, topHeight };
          } else {
            this.scrollTop = Math.max(0, this.scrollTop + drift);
          }
        }
      }
      this.#pendingAnchorScreen = null;
    }
    this.#lastScrollTop = this.scrollTop;
    this._showScrollBtn = !this.#following;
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

  /** Follow the tail and land there now (#2825). The write is synchronous so
   * callers that read scrollTop immediately — the resize handler, resume
   * paths, tests — see it; the layout pass then measures the mounted tail and
   * corrects the offset against the real heights. */
  #scrollToBottom() {
    this.#following = true;
    this.#rearmPending = false;
    this._showScrollBtn = false;
    if (this.scrollHeight > this.clientHeight) {
      this.scrollTop = this.scrollHeight;
      this.#lastScrollTop = this.scrollTop;
    }
    this.#scheduleLayout();
  }

  /** Stop following the tail: a person is reading older rows (#2825). */
  #standDown() {
    this.#following = false;
    this.#rearmPending = false;
    this._showScrollBtn = true;
  }

  /** Ask the next layout pass to resume following if it lands at the tail
   * (#2825, #2845). Nothing here reads geometry; the pass decides once, at
   * the settled offset. */
  #requestRearm() {
    this.#rearmPending = true;
    this.#scheduleLayout();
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
