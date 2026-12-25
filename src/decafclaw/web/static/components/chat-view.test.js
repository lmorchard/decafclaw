import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import './chat-view.js';
import { STORAGE_KEY, PREFERENCE_EVENT } from '../lib/context-provenance-preference.js';

/**
 * Tests for #1090: transcript scroll following and resize behavior.
 */

describe('chat-view scroll following on resize (#1090)', () => {
  let fakeROCallbacks = [];
  let observedElements = [];
  let disconnected = false;

  class TestResizeObserver {
    constructor(callback) {
      this.callback = callback;
      fakeROCallbacks.push(callback);
    }
    observe(el) {
      observedElements.push(el);
    }
    disconnect() {
      disconnected = true;
    }
  }

  const originalRO = globalThis.ResizeObserver;

  beforeEach(() => {
    fakeROCallbacks = [];
    observedElements = [];
    disconnected = false;
    globalThis.ResizeObserver = TestResizeObserver;
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalRO;
    document.body.innerHTML = '';
    vi.restoreAllMocks();
  });

  function createFakeStore(overrides = {}) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'user', content: 'hello' },
        { role: 'assistant', content: 'hi there' },
      ],
      streamingText: '',
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      ...overrides,
    });
  }

  it('observes the element with ResizeObserver and disconnects on unmount', async () => {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    document.body.appendChild(el);
    await el.updateComplete;

    expect(observedElements).toContain(el);

    el.remove();
    expect(disconnected).toBe(true);
  });

  it('adjusts scroll to bottom on resize when following new messages', async () => {
    const store = createFakeStore();
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await el.updateComplete;

    // Simulate geometry: initially 500px tall, content is 1000px, scrolled to bottom (500)
    Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true });
    el.scrollTop = 500;
    el._showScrollBtn = false;

    // Now sticky slot appears: clientHeight shrinks to 350px
    Object.defineProperty(el, 'clientHeight', { value: 350, configurable: true });

    // Trigger the ResizeObserver callback
    expect(fakeROCallbacks.length).toBeGreaterThan(0);
    for (const cb of fakeROCallbacks) {
      cb([{ target: el }]);
    }

    // Scroll should be adjusted to bottom (scrollHeight = 1000) and button not shown
    expect(el.scrollTop).toBe(1000);
    expect(el._showScrollBtn).toBe(false);
  });

  it('does not scroll to bottom on resize if user has scrolled up', async () => {
    const store = createFakeStore();
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await el.updateComplete;

    // Simulate geometry: user scrolled up
    Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: 2000, configurable: true });
    el.scrollTop = 200;
    el._showScrollBtn = true;

    // Resize occurs
    Object.defineProperty(el, 'clientHeight', { value: 350, configurable: true });
    for (const cb of fakeROCallbacks) {
      cb([{ target: el }]);
    }

    // Should NOT force scroll to bottom
    expect(el.scrollTop).toBe(200);
    expect(el._showScrollBtn).toBe(true);
  });

  it('mounts streaming thinking as its own transcript widget (#1627)', async () => {
    const store = createFakeStore({
      currentMessages: [],
      isBusy: true,
      streamingText: '',
      streamingThinking: 'Reasoning through the problem...',
    });
    const el = /** @type {any} */ (document.createElement('chat-view'));
    document.body.appendChild(el);
    el.store = store;
    await el.updateComplete;
    await el.updateComplete;
    const messages = /** @type {any[]} */ ([...el.querySelectorAll('chat-message')]);
    expect(messages).toHaveLength(1);
    const thinkingMsg = messages[0];
    expect(thinkingMsg.role).toBe('thinking');
    expect(thinkingMsg.content).toBe('Reasoning through the problem...');
    expect(thinkingMsg.streaming).toBe(true);
    await thinkingMsg.updateComplete;
    const thinking = thinkingMsg.querySelector('thinking-message');
    expect(thinking).toBeTruthy();
    await thinking.updateComplete;
    expect(thinking.querySelector('.thought-block')).toBeTruthy();
    expect(thinking.querySelector('.thought-spinner')).toBeTruthy();
    expect(el.querySelector('.thinking-indicator')).toBeNull();
  });

  it('streams thinking and answer as separate widgets (#1627)', async () => {
    const store = createFakeStore({
      currentMessages: [],
      isBusy: true,
      streamingText: 'The answer is 42.',
      streamingThinking: 'Reasoning through the problem...',
    });
    const el = /** @type {any} */ (document.createElement('chat-view'));
    document.body.appendChild(el);
    el.store = store;
    await el.updateComplete;
    await el.updateComplete;

    const messages = /** @type {any[]} */ ([...el.querySelectorAll('chat-message')]);
    expect(messages.map((m) => m.role)).toEqual(['thinking', 'assistant']);
    expect(messages[0].content).toBe('Reasoning through the problem...');
    expect(messages[1].content).toBe('The answer is 42.');
    await messages[1].updateComplete;
    const assistant = messages[1].querySelector('assistant-message');
    await assistant.updateComplete;
    expect(assistant.querySelector('.thought-block')).toBeNull();
  });

  it('renders archived thinking as a standalone widget (#1627)', async () => {
    const store = createFakeStore({
      currentMessages: [
        { role: 'user', content: 'hello' },
        { role: 'thinking', content: 'Internal thought with no content', timestamp: 't1' },
        { role: 'assistant', content: '', timestamp: 't1' },
      ],
    });
    const el = /** @type {any} */ (document.createElement('chat-view'));
    document.body.appendChild(el);
    el.store = store;
    await el.updateComplete;
    await el.updateComplete;

    const messages = /** @type {any[]} */ ([...el.querySelectorAll('chat-message')]);
    expect(messages).toHaveLength(2);
    expect(messages[1].role).toBe('thinking');
    expect(messages[1].content).toBe('Internal thought with no content');

    await messages[1].updateComplete;
    const thinking = messages[1].querySelector('thinking-message');
    expect(thinking).toBeTruthy();
    await thinking.updateComplete;
    expect(thinking.querySelector('.thought-block')).toBeTruthy();
  });
});

describe('chat-view load-more scroll anchoring (#2175)', () => {
  let fakeROCallbacks = [];

  class TestResizeObserver {
    constructor(callback) {
      fakeROCallbacks.push(callback);
    }
    observe() {}
    disconnect() {}
  }

  const originalRO = globalThis.ResizeObserver;

  beforeEach(() => {
    fakeROCallbacks = [];
    globalThis.ResizeObserver = TestResizeObserver;
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalRO;
    document.body.innerHTML = '';
  });

  /** Fake store whose messages/hasMore the test can mutate between changes. */
  function createLoadMoreStore() {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'user', content: 'm1', timestamp: 't1' },
        { role: 'assistant', content: 'm2', timestamp: 't2' },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: true,
      // Mirrors the real store's history-load signal: advances when a
      // CONV_HISTORY response lands (even one that dedupes to no new rows).
      historyLoadCount: 0,
      loadMoreCalls: 0,
      loadMoreHistory() { this.loadMoreCalls++; },
    });
  }

  async function mountLoaded() {
    const store = createLoadMoreStore();
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await el.updateComplete;
    // Geometry: 500px viewport, 1000px of content, writable so the test can
    // change the content height between store changes.
    Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true, writable: true });
    // Let the initial conversation-switch scroll's deferred rAF re-application
    // land before the test starts mutating geometry/scrollTop.
    await nextFrame();
    return { store, el };
  }

  /** A person's gesture toward older rows (#2825). The component takes follow
   * intent from input, so a test that means "the user scrolled" dispatches the
   * gesture a browser would deliver before the offset moves. */
  function gestureUp(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 }));
  }

  /** A person's gesture back toward the tail (#2825). */
  function gestureDown(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: 100 }));
  }

  /** User sits at the top of the transcript; a scroll event arms load-more. */
  function triggerLoadMore(el) {
    gestureUp(el);
    el.scrollTop = 0;
    el.dispatchEvent(new Event('scroll'));
  }

  function nextFrame() {
    return new Promise((resolve) => requestAnimationFrame(resolve));
  }

  it('arms load-more when the user scrolls to the top', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);
    expect(store.loadMoreCalls).toBe(1);
    expect(el._savedScrollHeight).toBe(1000);
  });

  it('drops the pending anchor when load-more returns no new rows', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);

    // The load-more response arrives with no new rows: the store's
    // history-load counter advances (CONV_HISTORY landed) while the message
    // list stays the same (message-store dedupe, #1823).
    store.historyLoadCount++;
    store.dispatchEvent(new Event('change'));
    expect(el._savedScrollHeight).toBe(0);
    expect(el._loadingMore).toBe(false);

    // A later append (e.g. the user's message echo after focus restoration)
    // must not be yanked by the stale anchor.
    el.scrollHeight = 1500;
    store.currentMessages = [...store.currentMessages, { role: 'user', content: 'm3', timestamp: 't3' }];
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    expect(el.scrollTop).toBe(0);
    expect(el._showScrollBtn).toBe(true);
  });

  it('keeps the pending anchor across an unrelated store change (streaming chunk)', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);

    // A streaming chunk fires `change` without touching the message list.
    // It must not consume the armed anchor, or the genuine load-more
    // prepend that follows would land unanchored (viewport left at the top
    // of the newly prepended page).
    store.streamingText = 'partial answer…';
    store.dispatchEvent(new Event('change'));
    expect(el._savedScrollHeight).toBe(1000);
    expect(el._loadingMore).toBe(true);

    // The real load-more response then prepends older rows: still anchored.
    el.scrollHeight = 1800;
    store.currentMessages = [
      { role: 'user', content: 'm0', timestamp: 't0' },
      ...store.currentMessages,
    ];
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    // Anchored to the pre-prepend position: 1800 - 1000 saved height.
    expect(el.scrollTop).toBe(800);
    expect(el._savedScrollHeight).toBe(0);
    expect(el._loadingMore).toBe(false);
  });

  it('keeps the anchor for the genuine prepend after a racing append', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);

    // A new message arrives before the load-more response: the first row is
    // unchanged, so this is an append, not a prepend. It must not jump the
    // view backward…
    el.scrollHeight = 1500;
    store.currentMessages = [...store.currentMessages, { role: 'user', content: 'm3', timestamp: 't3' }];
    store.dispatchEvent(new Event('change'));
    await nextFrame();
    expect(el.scrollTop).toBe(0);

    // …and it must not consume the anchor either: the genuine load-more
    // prepend that follows is still anchored.
    el.scrollHeight = 2300;
    store.currentMessages = [
      { role: 'user', content: 'm0', timestamp: 't0' },
      ...store.currentMessages,
    ];
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    // 2300 - 1000 saved height.
    expect(el.scrollTop).toBe(1300);
    expect(el._savedScrollHeight).toBe(0);
    expect(el._loadingMore).toBe(false);
  });

  it('treats an append as an append while load-more is pending', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);

    // A new message arrives before the load-more response: the first row is
    // unchanged, so this is an append, not a prepend.
    el.scrollHeight = 1500;
    store.currentMessages = [...store.currentMessages, { role: 'user', content: 'm3', timestamp: 't3' }];
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    expect(el.scrollTop).toBe(0);
    expect(el._showScrollBtn).toBe(true);
  });

  it('still anchors scroll when load-more genuinely prepends older rows', async () => {
    const { store, el } = await mountLoaded();
    triggerLoadMore(el);

    el.scrollHeight = 1800;
    store.currentMessages = [
      { role: 'user', content: 'm0', timestamp: 't0' },
      ...store.currentMessages,
    ];
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    // Anchored to the pre-prepend position: 1800 - 1000 saved height.
    expect(el.scrollTop).toBe(800);
  });
});

describe('chat-view scroll restoration on visibility regain (#2175)', () => {
  /** Shadow jsdom's always-'visible' visibilityState and fire the event. */
  function setVisibility(state) {
    Object.defineProperty(document, 'visibilityState', { value: state, configurable: true });
    document.dispatchEvent(new Event('visibilitychange'));
  }

  function nextFrame() {
    return new Promise((resolve) => requestAnimationFrame(resolve));
  }

  /**
   * Mount a chat-view whose transcript is `scrollHeight` tall inside a
   * `clientHeight` viewport. Geometry is writable so a test can mutate it
   * between store changes.
   */
  async function mountWithGeometry(scrollHeight) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'user', content: 'm1', timestamp: 't1' },
        { role: 'assistant', content: 'm2', timestamp: 't2' },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      historyLoadCount: 0,
      loadMoreHistory() {},
    });
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await el.updateComplete;
    Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true, writable: true });
    // Let the initial conversation-switch scroll's deferred rAF re-application
    // land before the test starts mutating geometry/scrollTop.
    await nextFrame();
    return { store, el };
  }

  afterEach(() => {
    // Drop the visibilityState shadow so later tests see jsdom's default.
    delete document.visibilityState;
    document.body.innerHTML = '';
  });

  it('re-pins a bottom follower when the page regains visibility (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    // User is following from the bottom of the transcript.
    el.scrollTop = 500;
    el._showScrollBtn = false;
    await nextFrame();

    // The page goes hidden (screen lock / app switch on mobile)…
    setVisibility('hidden');
    // …while hidden the browser moves the scroll offset (scroll restoration,
    // viewport recalculation, or its own scroll anchoring fighting the app's
    // follow logic) and fires a scroll event for the move. That event is not
    // the user scrolling, so it must not flip the follow intent.
    el.scrollTop = 300;
    el.dispatchEvent(new Event('scroll'));
    expect(el._showScrollBtn).toBe(false);

    // Focus regained: the view must return to the bottom it was pinned to.
    setVisibility('visible');
    await nextFrame();

    expect(el.scrollTop).toBe(1000);
    expect(el._showScrollBtn).toBe(false);
  });

  it('does not force a deliberate scroll-up onto the bottom (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    // User deliberately scrolled up to read older messages.
    el.scrollTop = 200;
    el._showScrollBtn = true;
    await nextFrame();

    setVisibility('hidden');
    setVisibility('visible');
    await nextFrame();

    expect(el.scrollTop).toBe(200);
    expect(el._showScrollBtn).toBe(true);
  });

  it('stops restoring scroll after the view disconnects (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    el.scrollTop = 500;
    el._showScrollBtn = false;
    await nextFrame();

    el.remove();
    setVisibility('hidden');
    el.scrollTop = 300;
    setVisibility('visible');
    await nextFrame();

    // No listener leak: the detached view is not scrolled on its behalf.
    expect(el.scrollTop).toBe(300);
  });

  it('re-pins when focus is lost and regained without visibilitychange (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    el.scrollTop = 500;
    el._showScrollBtn = false;
    await nextFrame();

    window.dispatchEvent(new Event('blur'));
    el.scrollTop = 300;
    el.dispatchEvent(new Event('scroll'));
    window.dispatchEvent(new Event('focus'));
    await nextFrame();

    expect(el.scrollTop).toBe(1000);
    expect(el._showScrollBtn).toBe(false);
  });

  it('re-pins after a bfcache pagehide/pageshow round trip (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    el.scrollTop = 500;
    el._showScrollBtn = false;
    await nextFrame();

    window.dispatchEvent(new Event('pagehide'));
    el.scrollTop = 300;
    el.dispatchEvent(new Event('scroll'));
    window.dispatchEvent(new Event('pageshow'));
    await nextFrame();

    expect(el.scrollTop).toBe(1000);
    expect(el._showScrollBtn).toBe(false);
  });

  it('does not force a deliberate scroll-up onto the bottom on focus regain (#2175)', async () => {
    const { el } = await mountWithGeometry(1000);
    el.scrollTop = 200;
    el._showScrollBtn = true;
    await nextFrame();

    window.dispatchEvent(new Event('blur'));
    window.dispatchEvent(new Event('focus'));
    await nextFrame();

    expect(el.scrollTop).toBe(200);
    expect(el._showScrollBtn).toBe(true);
  });
});

describe('chat-view context provenance preference (#1563)', () => {
  afterEach(() => {
    document.body.innerHTML = '';
    localStorage.clear();
  });

  function storeWithProvenance(provenance) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'user', content: 'hello' },
        { role: 'assistant', content: 'hi', provenance },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
  }

  async function mount(store = storeWithProvenance({ facts: [{ fact: 'User prefers espresso.' }] })) {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await el.updateComplete;
    await el.updateComplete;
    return el;
  }

  function assistantMessage(el) {
    return /** @type {any} */ ([...el.querySelectorAll('chat-message')][1]);
  }

  it('passes provenance to assistant messages by default', async () => {
    const el = await mount();
    expect(assistantMessage(el).provenance).toEqual({ facts: [{ fact: 'User prefers espresso.' }] });
  });

  it('derives a facts capsule from legacy recalled_facts history rows', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'user', content: 'hello' },
        { role: 'assistant', content: 'hi', recalled_facts: ['User prefers espresso.'] },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);
    expect(assistantMessage(el).provenance).toEqual({ facts: [{ fact: 'User prefers espresso.' }] });
  });

  it('hides provenance when the stored preference is off', async () => {
    localStorage.setItem(STORAGE_KEY, 'false');
    const el = await mount();
    expect(assistantMessage(el).provenance).toEqual({});
  });

  it('reacts to a preference change without a reload', async () => {
    const el = await mount();
    expect(assistantMessage(el).provenance.facts).toHaveLength(1);

    document.dispatchEvent(new CustomEvent(PREFERENCE_EVENT, { detail: { enabled: false } }));
    await el.updateComplete;

    expect(assistantMessage(el).provenance).toEqual({});
  });

  it('does not mount an empty assistant bubble just to show provenance (#1539 follow-up)', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'user', content: 'hello' }],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: { journals: [{ timestamp: '2026-11-19 09:00', text: 'Thinking.' }] },
      isBusy: true,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    expect([...el.querySelectorAll('chat-message')]).toHaveLength(1);
    expect(el.querySelector('.thinking-indicator')).toBeTruthy();
  });

  it('renders an empty silent wake row instead of dropping it (#1852)', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'assistant', content: '', suppress_user_message: true }],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    const row = el.querySelector('chat-message');
    expect(row).toBeTruthy();
    expect(row?.suppressUserMessage).toBe(true);
    expect(row?.querySelector('.wake-status')).toBeTruthy();
  });

  it('threads wake trigger metadata onto the silent wake row and keeps wake_trigger hidden (#2342)', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'wake_trigger', content: 'Scheduled wake triggered: inbox check' },
        {
          role: 'assistant',
          content: '',
          suppress_user_message: true,
          wake_trigger_text: 'Scheduled wake triggered: inbox check',
          wake_tool_call_count: 2,
        },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    const rows = [...el.querySelectorAll('chat-message')];
    // wake_trigger is hidden metadata: it must not render as its own row.
    expect(rows).toHaveLength(1);
    const row = /** @type {any} */ (rows[0]);
    expect(row.wakeTriggerText).toBe('Scheduled wake triggered: inbox check');
    expect(row.wakeToolCalls).toBe(2);
    await row.updateComplete;
    // The joined metadata fills the disclosure that used to expand empty.
    expect(row.querySelector('.wake-status .wake-meta')?.textContent).toContain('inbox check');
  });

  it('renders archived error assistant rows instead of dropping them (#2336)', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [
        { role: 'assistant', content: '[error: LLM returned no usable output after retry.]', is_error: true },
        { role: 'assistant', content: '', is_error: true },
      ],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    const rows = [...el.querySelectorAll('chat-message')];
    expect(rows).toHaveLength(2);
    expect(rows[0].isError).toBe(true);
    expect(rows[1].isError).toBe(true);

    await rows[0].updateComplete;
    const assistant = rows[0].querySelector('assistant-message');
    await assistant.updateComplete;
    expect(assistant.querySelector('.message.assistant.error')).toBeTruthy();
    expect(assistant.textContent).toContain('[error: LLM returned no usable output after retry.]');
  });

  it('renders streaming provenance once text starts streaming (#1563)', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'user', content: 'hello' }],
      streamingText: 'Espresso it is.',
      streamingThinking: '',
      streamingProvenance: { journals: [{ timestamp: '2026-11-19 09:00', text: 'Thinking.' }] },
      isBusy: true,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    const messages = [...el.querySelectorAll('chat-message')];
    expect(messages).toHaveLength(2);
    const streamingMsg = messages[1];
    expect(streamingMsg.streaming).toBe(true);
    expect(streamingMsg.provenance).toEqual({ journals: [{ timestamp: '2026-11-19 09:00', text: 'Thinking.' }] });
  });

  it('hides streaming provenance when preference is disabled (#1563)', async () => {
    localStorage.setItem(STORAGE_KEY, 'false');
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'user', content: 'hello' }],
      streamingText: 'some text',
      streamingThinking: '',
      streamingProvenance: { facts: [{ fact: 'User prefers espresso.' }] },
      isBusy: true,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
    });
    const el = await mount(store);

    const streamingMsg = [...el.querySelectorAll('chat-message')][1];
    expect(streamingMsg.provenance).toEqual({});
  });
});

describe('chat-view inline subagent tree (#2574)', () => {
  /** @type {any} */
  let el;

  afterEach(() => {
    el?.remove();
    el = null;
  });

  /**
   * @param {Record<string, unknown>} [overrides]
   */
  function createFakeStore(overrides = {}) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'user', content: 'hello' }, { role: 'assistant', content: 'hi there' }],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      getSubagents: () => [],
      getConversationStatus: (/** @type {string} */ id, /** @type {string} */ fallback) => fallback,
      selectConversation: () => {},
      ...overrides,
    });
  }

  /** @param {Record<string, unknown>} [overrides] */
  async function mountStore(overrides = {}) {
    el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = createFakeStore(overrides);
    document.body.appendChild(el);
    await el.updateComplete;
    return el;
  }

  it('renders the tree under the parent turn when the session has children', async () => {
    const child = {
      conv_id: 'conv-1--child-abcdef12',
      title: 'Subtask abcdef12',
      kind: 'subagent',
      status: 'busy',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:01:00Z',
      last_tool: 'shell',
    };
    el = await mountStore({ getSubagents: () => [child] });

    const tree = /** @type {any} */ (el.querySelector('subagent-tree'));
    expect(tree).toBeTruthy();
    // The tree renders in its own update cycle after the host's.
    await tree.updateComplete;
    // Under the transcript: the message rows precede the tree.
    const messages = [...el.querySelectorAll('chat-message')];
    const treeIndex = [...el.children].indexOf(/** @type {any} */ (tree));
    const messageIndexes = messages.map((m) => [...el.children].indexOf(/** @type {any} */ (m)));
    expect(Math.min(...messageIndexes)).toBeLessThan(treeIndex);

    const row = tree.querySelector('.subagent-tree-row');
    expect(row?.querySelector('.subagent-tree-title')?.textContent?.trim()).toBe('Subtask abcdef12');
    expect(row?.querySelector('.subagent-tree-tool')?.textContent?.trim()).toBe('shell');
  });

  it('selects the child conversation when a tree row is clicked', async () => {
    const selectConversation = vi.fn();
    const child = {
      conv_id: 'conv-1--child-abcdef12',
      title: 'Subtask abcdef12',
      kind: 'subagent',
      status: 'busy',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:01:00Z',
      last_tool: 'shell',
    };
    el = await mountStore({ getSubagents: () => [child], selectConversation });
    const tree = /** @type {any} */ (el.querySelector('subagent-tree'));
    await tree.updateComplete;

    /** @type {HTMLElement} */ (el.querySelector('subagent-tree .subagent-tree-row')).click();
    expect(selectConversation).toHaveBeenCalledTimes(1);
    expect(selectConversation).toHaveBeenCalledWith('conv-1--child-abcdef12');
  });

  it('hides the tree while viewing a child conversation', async () => {
    const child = {
      conv_id: 'conv-1--child-abcdef12',
      title: 'Subtask abcdef12',
      kind: 'subagent',
      status: 'busy',
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:01:00Z',
      last_tool: 'shell',
    };
    el = await mountStore({
      currentConvId: 'conv-1--child-abcdef12',
      getSubagents: () => [child],
    });
    expect(el.querySelector('subagent-tree')).toBeNull();
  });

  it('renders no tree when the session has no children', async () => {
    el = await mountStore();
    expect(el.querySelector('subagent-tree')).toBeNull();
  });
});

// #2735 — the edit affordance is a conversation-level gate: chat-view feeds
// every row the store's idle state, so the Edit button disappears the moment
// a turn starts or a confirmation is pending.
describe('chat-view edit affordance gating (#2735)', () => {
  /** @type {any} */
  let el;

  afterEach(() => {
    el?.remove();
    el = null;
  });

  /** @param {Record<string, unknown>} [overrides] */
  async function mountStore(overrides = {}) {
    el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: [{ role: 'user', content: 'hello', timestamp: '2026-11-20T03:31:22.123456' }],
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      getSubagents: () => [],
      getConversationStatus: (/** @type {string} */ id, /** @type {string} */ fallback) => fallback,
      selectConversation: () => {},
      ...overrides,
    });
    document.body.appendChild(el);
    await el.updateComplete;
    const msg = el.querySelector('chat-message');
    await msg?.updateComplete;
    return el;
  }

  it('offers Edit on user rows while the conversation is idle', async () => {
    el = await mountStore();
    expect(el.querySelector('chat-message button.edit-btn')).not.toBeNull();
  });

  it('hides Edit while a turn is busy', async () => {
    el = await mountStore({ isBusy: true });
    expect(el.querySelector('chat-message button.edit-btn')).toBeNull();
  });

  it('hides Edit while a confirmation is pending', async () => {
    el = await mountStore({
      pendingConfirms: [{ confirmation_id: 'c1', message: 'approve?' }],
    });
    expect(el.querySelector('chat-message button.edit-btn')).toBeNull();
  });
});

describe('chat-view bottom follow reaches the true bottom (#2774)', () => {
  let fakeROCallbacks = [];
  /** Height every mounted row reports: taller than ESTIMATED_ROW_HEIGHT, the
   * geometry that broke the single-pass pin (assistant answers, tool results). */
  const REAL_ROW_HEIGHT = 200;

  class TestResizeObserver {
    constructor(callback) {
      fakeROCallbacks.push(callback);
    }
    observe() {}
    disconnect() {}
  }

  const originalRO = globalThis.ResizeObserver;

  beforeEach(() => {
    fakeROCallbacks = [];
    globalThis.ResizeObserver = TestResizeObserver;
    // jsdom performs no layout: every element's rect is 0 unless mocked.
    // Mounted transcript rows report REAL_ROW_HEIGHT so #syncWindow's
    // measurement cache fills the way it does in a real browser.
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(
      /** @this {Element} */ function () {
        const zero = { x: 0, y: 0, width: 0, height: 0, top: 0, right: 0, bottom: 0, left: 0 };
        if (this.matches('chat-message[data-row-key]')) {
          return { ...zero, height: REAL_ROW_HEIGHT };
        }
        return zero;
      },
    );
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalRO;
    document.body.innerHTML = '';
    vi.restoreAllMocks();
  });

  function nextFrame() {
    return new Promise((resolve) => requestAnimationFrame(resolve));
  }

  /** Store with `count` unique messages; timestamps t0..tN-1 so row keys
   * identify rows deterministically. */
  function createFollowStore(count = 200) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: Array.from({ length: count }, (_, i) => ({
        role: i % 2 === 0 ? 'user' : 'assistant',
        content: `message ${i}`,
        timestamp: `t${i}`,
      })),
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      historyLoadCount: 0,
      loadMoreHistory() {},
    });
  }

  /**
   * Emulate browser scroll geometry on the element, because jsdom performs
   * no layout: scrollHeight is the windowed DOM's real composition (top
   * spacer + mounted rows + bottom spacer), and setting scrollTop clamps to
   * the content end exactly like a browser. Without this, any pin trivially
   * "reaches the bottom" and the #2774 defect cannot appear.
   * @param {any} el
   */
  function emulateScrollGeometry(el) {
    Object.defineProperty(el, 'clientHeight', { value: 600, configurable: true });
    /** @type {number} */
    let rawScrollTop = 0;
    Object.defineProperty(el, 'scrollTop', {
      configurable: true,
      get: () => rawScrollTop,
      set: (v) => {
        rawScrollTop = Math.max(0, Math.min(v, el.scrollHeight - el.clientHeight));
      },
    });
    Object.defineProperty(el, 'scrollHeight', {
      configurable: true,
      get: () => {
        const w = el._window || { topHeight: 0, bottomHeight: 0 };
        let mounted = 0;
        for (const _row of el.querySelectorAll('chat-message[data-row-key]')) {
          mounted += REAL_ROW_HEIGHT;
        }
        return w.topHeight + mounted + w.bottomHeight;
      },
    });
  }

  /** Mount a chat-view with emulated geometry and a store attached. */
  function mountFollow(store) {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    emulateScrollGeometry(el);
    el.store = store;
    document.body.appendChild(el);
    return el;
  }

  function mountedRowKeys(el) {
    return [...el.querySelectorAll('chat-message[data-row-key]')]
      .map((row) => /** @type {any} */ (row).getAttribute('data-row-key'));
  }

  /** Bottom distance in px: 0 means the view sits at the content end. */
  function bottomDistance(el) {
    return el.scrollHeight - el.scrollTop - el.clientHeight;
  }

  it('lands the initial follow at the true bottom when rows exceed the estimate', async () => {
    const el = mountFollow(createFollowStore(200));
    // The conversation-switch follow and its pin passes settle within the
    // frame budget; drain a few frames before asserting.
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();

    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    const keys = mountedRowKeys(el);
    expect(keys[keys.length - 1]).toMatch(/^t199\|/);
  });

  it('stays at the true bottom when a tall message is appended while following', async () => {
    const store = createFollowStore(200);
    const el = mountFollow(store);
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    // A completed turn appends a tall answer; the estimate stands in for the
    // new row until the pin mounts and measures it.
    store.currentMessages = [
      ...store.currentMessages,
      { role: 'assistant', content: 'message 200', timestamp: 't200' },
    ];
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();

    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    const keys = mountedRowKeys(el);
    expect(keys[keys.length - 1]).toMatch(/^t200\|/);
  });

  it('keeps the mounted row count bounded while pinned to the bottom', async () => {
    const el = mountFollow(createFollowStore(2000));
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();

    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    expect(mountedRowKeys(el).length).toBeLessThanOrEqual(40);
  });

  it('never moves the offset backward while following a tall row (#2825)', async () => {
    // The reported flicker was two stable positions alternating per frame
    // when a tall approval prompt entered the mounted window: the old code
    // derived the window from scrollTop and the pin from scrollHeight, so
    // mounting the tall row and re-windowing fed each other. Content only
    // grows here, so any backward step in scrollTop is that loop.
    const store = createFollowStore(200);
    const el = mountFollow(store);
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    const before = el.scrollTop;
    store.currentMessages = [
      ...store.currentMessages,
      { role: 'assistant', content: 'Approve this command?', timestamp: 'tall' },
    ];
    store.dispatchEvent(new Event('change'));

    /** @type {number[]} */
    const samples = [before];
    for (let i = 0; i < 6; i++) {
      await nextFrame();
      await el.updateComplete;
      samples.push(el.scrollTop);
    }

    for (let i = 1; i < samples.length; i++) {
      expect(samples[i]).toBeGreaterThanOrEqual(samples[i - 1]);
    }
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
  });

  it('does not move a reader when tall rows stream in below (#2825)', async () => {
    const store = createFollowStore(200);
    const el = mountFollow(store);
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;
    await nextFrame();

    // A person scrolls up into history: the follow stands down.
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 }));
    el.scrollTop = 1200;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await el.updateComplete;
    await nextFrame();

    const parked = el.scrollTop;
    const parkedKeys = mountedRowKeys(el);

    // A turn streams tall rows below the reader. Nothing they are looking at
    // changes, so their offset and their mounted rows must not either.
    store.currentMessages = [
      ...store.currentMessages,
      { role: 'assistant', content: 'streamed answer', timestamp: 'stream-1' },
      { role: 'assistant', content: 'another streamed answer', timestamp: 'stream-2' },
    ];
    store.dispatchEvent(new Event('change'));
    await nextFrame();
    await el.updateComplete;
    await nextFrame();
    await el.updateComplete;

    expect(el.scrollTop).toBe(parked);
    expect(el._showScrollBtn).toBe(true);
    // The row in the middle of what the reader was looking at is still
    // mounted, and the window stayed bounded. Overscan rows at the edges may
    // differ: a row measured taller than the estimate refines its own
    // boundary, which is invisible above and below the viewport.
    const middle = parkedKeys[Math.floor(parkedKeys.length / 2)];
    expect(mountedRowKeys(el)).toContain(middle);
    expect(mountedRowKeys(el).length).toBeLessThanOrEqual(40);
  });
});

describe('chat-view streamed-chunk update economy (#2707)', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  /** Fake store with `count` archived rows the test can mutate between changes. */
  function makeStore(count, overrides = {}) {
    const currentMessages = [];
    for (let i = 0; i < count; i++) {
      currentMessages.push(i % 2 === 0
        ? { role: 'user', content: `user ${i}`, timestamp: `t${i}` }
        : { role: 'assistant', content: `assistant ${i}`, timestamp: `t${i}` });
    }
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages,
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: true,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      historyLoadCount: 0,
      loadMoreCalls: 0,
      loadMoreHistory() { this.loadMoreCalls++; },
      ...overrides,
    });
  }

  /** Mount, then drain update cycles until every chat-message has settled. */
  async function settle(el) {
    for (let i = 0; i < 3; i++) {
      await el.updateComplete;
      await Promise.all(
        [...el.querySelectorAll('chat-message')].map((row) => row.updateComplete),
      );
    }
  }

  async function mountStore(store) {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    await settle(el);
    return el;
  }

  /**
   * Count reactive updates per mounted chat-message by shadowing `updated`
   * on each instance. Returns a Map keyed by the row element.
   * @param {Element} el
   * @returns {Map<Element, () => number>}
   */
  function wrapRowUpdates(el) {
    const counters = new Map();
    for (const row of el.querySelectorAll('chat-message')) {
      let count = 0;
      const original = /** @type {any} */ (row).updated;
      /** @type {any} */ (row).updated = function (changed) {
        count++;
        return original.call(this, changed);
      };
      counters.set(row, () => count);
    }
    return counters;
  }

  it('performs no property update on an unchanged row when a chunk lands', async () => {
    const store = makeStore(20);
    const el = await mountStore(store);
    const counters = wrapRowUpdates(el);

    store.streamingText = 'partial answer…';
    store.dispatchEvent(new Event('change'));
    await settle(el);

    for (const [row, count] of counters) {
      expect(count(), `row ${row.content} re-rendered`).toBe(0);
    }
  });

  it('updates only the streaming row as chunks accumulate', async () => {
    const store = makeStore(5);
    const el = await mountStore(store);

    store.streamingText = 'hello';
    store.dispatchEvent(new Event('change'));
    await settle(el);

    const rows = [...el.querySelectorAll('chat-message')];
    expect(rows).toHaveLength(6); // 5 archived + the streaming row
    const streaming = /** @type {any} */ (rows[5]);
    expect(streaming.content).toBe('hello');

    const counters = wrapRowUpdates(el);
    store.streamingText = 'hello world';
    store.dispatchEvent(new Event('change'));
    await settle(el);

    for (const [row, count] of counters) {
      if (row === rows[5]) {
        expect(count()).toBe(1); // the streaming row is the only updater
      } else {
        expect(count(), `row ${(/** @type {any} */ (row)).content} re-rendered`).toBe(0);
      }
    }
    expect(streaming.content).toBe('hello world');
  });

  it('renders an appended message without re-rendering existing rows', async () => {
    const store = makeStore(5);
    const el = await mountStore(store);
    const counters = wrapRowUpdates(el);

    store.currentMessages = [
      ...store.currentMessages,
      { role: 'user', content: 'new echo', timestamp: 't-new' },
    ];
    store.dispatchEvent(new Event('change'));
    await settle(el);

    const rows = [...el.querySelectorAll('chat-message')];
    expect(rows).toHaveLength(6);
    expect(/** @type {any} */ (rows[5]).content).toBe('new echo');
    for (const [row, count] of counters) {
      expect(count(), `row ${(/** @type {any} */ (row)).content} re-rendered`).toBe(0);
    }
  });

  it('re-renders exactly the row whose message object was replaced', async () => {
    const store = makeStore(5);
    const el = await mountStore(store);
    const rows = [...el.querySelectorAll('chat-message')];
    const counters = wrapRowUpdates(el);

    // The store replaces the last message object (copy-on-write, as
    // markUserMessageFailed/replaceToolCall do) instead of mutating it.
    store.currentMessages = store.currentMessages.map((m, i) =>
      i === 4 ? { ...m, content: 'updated content' } : m);
    store.dispatchEvent(new Event('change'));
    await settle(el);

    expect(/** @type {any} */ (rows[4]).content).toBe('updated content');
    expect(counters.get(rows[4])()).toBe(1);
    for (const [row, count] of counters) {
      if (row !== rows[4]) {
        expect(count(), `row ${(/** @type {any} */ (row)).content} re-rendered`).toBe(0);
      }
    }
  });

  it('anchors the load-more prepend after a burst of streaming chunks (#2175)', async () => {
    const store = makeStore(2, { hasMore: true });
    const el = await mountStore(store);
    Object.defineProperty(el, 'clientHeight', { value: 500, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true, writable: true });
    await new Promise((resolve) => requestAnimationFrame(resolve));

    // User sits at the top: load-more arms.
    el.scrollTop = 0;
    el.dispatchEvent(new Event('scroll'));
    expect(store.loadMoreCalls).toBe(1);
    expect(el._savedScrollHeight).toBe(1000);

    // A burst of chunks must not eat the armed anchor.
    for (const text of ['a', 'ab', 'abc', 'abcd', 'abcde']) {
      store.streamingText = text;
      store.dispatchEvent(new Event('change'));
    }
    await settle(el);
    expect(el._savedScrollHeight).toBe(1000);
    expect(el._loadingMore).toBe(true);

    // The genuine load-more prepend that follows is still anchored.
    el.scrollHeight = 1800;
    store.currentMessages = [
      { role: 'user', content: 'm0', timestamp: 't-before' },
      ...store.currentMessages,
    ];
    store.dispatchEvent(new Event('change'));
    await new Promise((resolve) => requestAnimationFrame(resolve));

    // Anchored to the pre-prepend position: 1800 - 1000 saved height.
    expect(el.scrollTop).toBe(800);
    expect(el._savedScrollHeight).toBe(0);
    expect(el._loadingMore).toBe(false);
  });

  it('renders rows when _messages is assigned directly, without a store (#2707 regression)', async () => {
    // Browser scenarios mount chat-view by assigning the reactive state
    // properties directly instead of wiring a store. The streamed-chunk
    // memoization must not strand rows in that path: the filtered list
    // recomputes whenever the `_messages` reference changes, however the
    // reference was assigned.
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el._convId = 'conv-1';
    el._messages = [
      { role: 'user', content: 'hello' },
      { role: 'wake_trigger', content: 'hidden metadata' },
      { role: 'assistant', content: 'hi there' },
    ];
    document.body.appendChild(el);
    await settle(el);

    const rows = [...el.querySelectorAll('chat-message')];
    expect(rows).toHaveLength(2);
    expect(/** @type {any} */ (rows[0]).content).toBe('hello');
    expect(/** @type {any} */ (rows[1]).content).toBe('hi there');
  });
});

describe('chat-view bounded transcript window (#2711)', () => {
  let fakeROCallbacks = [];

  class TestResizeObserver {
    constructor(callback) {
      fakeROCallbacks.push(callback);
    }
    observe() {}
    disconnect() {}
  }

  const originalRO = globalThis.ResizeObserver;

  beforeEach(() => {
    fakeROCallbacks = [];
    globalThis.ResizeObserver = TestResizeObserver;
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalRO;
    document.body.innerHTML = '';
  });

  function nextFrame() {
    return new Promise((resolve) => requestAnimationFrame(resolve));
  }

  /** A person's gesture toward older rows (#2825): the component takes follow
   * intent from input, so a test meaning "the user scrolled" dispatches the
   * gesture a browser would deliver before the offset moves. */
  function gestureUp(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 }));
  }

  /** A person's gesture back toward the tail (#2825). */
  function gestureDown(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: 100 }));
  }

  /** Store with `count` unique messages; timestamps t0..tN-1 so row keys are stable. */
  function createHugeStore(count = 2000, overrides = {}) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: Array.from({ length: count }, (_, i) => ({
        role: i % 2 === 0 ? 'user' : 'assistant',
        content: `message ${i}`,
        timestamp: `t${i}`,
      })),
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: false,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: true,
      historyLoadCount: 0,
      loadMoreCalls: 0,
      loadMoreHistory() { this.loadMoreCalls++; },
      ...overrides,
    });
  }

  /**
   * Mount a chat-view with geometry injected before the first render, so the
   * window is computed from the start (jsdom performs no layout of its own).
   * @param {any} store
   * @param {{clientHeight?: number, scrollHeight?: number}} [geometry]
   */
  async function mountHuge(store, geometry = {}) {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    el.store = store;
    document.body.appendChild(el);
    const { clientHeight = 600, scrollHeight } = geometry;
    if (clientHeight) {
      Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true });
    }
    if (scrollHeight !== undefined) {
      Object.defineProperty(el, 'scrollHeight', { value: scrollHeight, configurable: true, writable: true });
    }
    await el.updateComplete;
    await el.updateComplete;
    // Let the initial conversation-switch scroll's deferred rAF re-application
    // land before the test mutates scrollTop (same pattern as the #2175
    // tests above), or it clobbers the test's position.
    await nextFrame();
    return el;
  }

  function mountedRows(el) {
    return [...el.querySelectorAll('chat-message[data-row-key]')];
  }

  it('mounts a bounded number of rows for a 2,000-message transcript', async () => {
    const el = await mountHuge(createHugeStore(2000));
    const mounted = mountedRows(el);
    // Bound: viewport 600px / 96px estimate ≈ 7 visible rows + 2×8 overscan.
    // 40 leaves headroom for boundary rows without approaching the old
    // mount-everything behavior.
    expect(mounted.length).toBeGreaterThan(0);
    expect(mounted.length).toBeLessThanOrEqual(40);
  });

  it('moves the mounted window with scroll and stays bounded', async () => {
    const el = await mountHuge(createHugeStore(2000));
    // A chat opens at the newest message, so the first window is the tail.
    expect(mountedRows(el).some((m) => m.content === 'message 1999')).toBe(true);

    // A person scrolls deep into the transcript: row 1000 starts at
    // 1000×96 = 96,000px. The gesture is what stands the follow down, so the
    // window re-derives around the anchor instead of re-pinning the tail.
    gestureUp(el);
    el.scrollTop = 96 * 1000;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await el.updateComplete;

    const mounted = mountedRows(el);
    expect(mounted.length).toBeLessThanOrEqual(40);
    expect(mounted.some((m) => m.content === 'message 1000')).toBe(true);
    // Rows far above the viewport are no longer mounted.
    expect(mounted.some((m) => m.content === 'message 0')).toBe(false);
  });

  it('still loads older messages at the top and keeps the anchored position (#2175)', async () => {
    const store = createHugeStore(2000);
    // Content height matches the estimate total (2000 × 96px) so the anchor
    // math is deterministic in jsdom, which performs no layout.
    const el = await mountHuge(store, { scrollHeight: 2000 * 96 });

    // User sits at the top: a gesture stands the follow down, then a scroll
    // event arms load-more.
    gestureUp(el);
    el.scrollTop = 50;
    el.dispatchEvent(new Event('scroll'));
    expect(store.loadMoreCalls).toBe(1);
    expect(el._savedScrollHeight).toBe(2000 * 96);
    // The scroll-driven window update lands on the next frame.
    await nextFrame();
    await el.updateComplete;

    const firstRowBefore = mountedRows(el).find((m) => m.content === 'message 0');
    expect(firstRowBefore).toBeTruthy();

    // The load-more response prepends 50 older rows; the browser reports the
    // taller content (50 × 96px more).
    el.scrollHeight = 2000 * 96 + 50 * 96;
    store.currentMessages = [
      ...Array.from({ length: 50 }, (_, i) => ({ role: 'user', content: `old ${i}`, timestamp: `old${i}` })),
      ...store.currentMessages,
    ];
    store.historyLoadCount++;
    store.dispatchEvent(new Event('change'));
    await nextFrame();
    await el.updateComplete;

    // Anchored to the pre-prepend position, not yanked to the new top.
    expect(el.scrollTop).toBe(50 * 96);
    expect(el._savedScrollHeight).toBe(0);
    // The same row element survives the window move (repeat moved it, did
    // not recreate it), so its in-place state is preserved.
    const firstRowAfter = mountedRows(el).find((m) => m.content === 'message 0');
    expect(firstRowAfter).toBe(firstRowBefore);
    expect(mountedRows(el).length).toBeLessThanOrEqual(40);
  });

  it('keeps an expanded tool result expanded while it stays in the window', async () => {
    const store = createHugeStore(2000);
    // Row 2 is an expandable tool result; the rest stay plain rows.
    store.currentMessages[2] = {
      role: 'tool',
      tool: 'shell',
      content: 'tool output for row 2',
      timestamp: 't2',
      tool_call_id: 'call-2',
    };
    const el = await mountHuge(store);

    // A chat opens at the tail, so row 2 is unmounted until the reader
    // scrolls up to it.
    gestureUp(el);
    el.scrollTop = 0;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await el.updateComplete;

    const rowEl = mountedRows(el).find((m) => m.toolCallId === 'call-2');
    expect(rowEl).toBeTruthy();
    const toolEl = /** @type {any} */ (rowEl.querySelector('tool-message'));
    await toolEl.updateComplete;
    const header = toolEl.querySelector('.tool-result-header');
    expect(header).toBeTruthy();
    header.click();
    await toolEl.updateComplete;
    expect(toolEl._expanded).toBe(true);

    // Shift the window down three rows: row 2 stays in the window, rows
    // beyond the old boundary enter it.
    el.scrollTop = 96 * 3;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await el.updateComplete;

    expect(el.contains(rowEl)).toBe(true);
    const stillExpanded = /** @type {any} */ (rowEl.querySelector('tool-message'));
    expect(stillExpanded).toBe(toolEl);
    expect(stillExpanded._expanded).toBe(true);
    expect(mountedRows(el).some((m) => m.content === 'message 17')).toBe(true);
    expect(mountedRows(el).length).toBeLessThanOrEqual(40);
  });
});

describe('chat-view bottom follow survives a streaming burst (#2809)', () => {
  const originalRO = globalThis.ResizeObserver;

  class TestResizeObserver {
    constructor(callback) {
      this.callback = callback;
    }
    observe() {}
    disconnect() {}
  }

  beforeEach(() => {
    globalThis.ResizeObserver = TestResizeObserver;
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalRO;
    document.body.innerHTML = '';
  });

  function nextFrame() {
    return new Promise((resolve) => requestAnimationFrame(resolve));
  }

  /** A person's gesture toward older rows (#2825): the component takes follow
   * intent from input, so a test meaning "the user scrolled" dispatches the
   * gesture a browser would deliver before the offset moves. */
  function gestureUp(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 }));
  }

  /** A person's gesture back toward the tail (#2825). */
  function gestureDown(el) {
    el.dispatchEvent(new WheelEvent('wheel', { deltaY: 100 }));
  }

  /** Store with `count` unique messages; timestamps t0..tN-1 so row keys
   * identify rows deterministically. */
  function createBurstStore(count = 200) {
    return Object.assign(new EventTarget(), {
      currentConvId: 'conv-1',
      currentMessages: Array.from({ length: count }, (_, i) => ({
        role: i % 2 === 0 ? 'user' : 'assistant',
        content: `message ${i}`,
        timestamp: `t${i}`,
      })),
      streamingText: '',
      streamingThinking: '',
      streamingProvenance: {},
      isBusy: true,
      toolStatus: null,
      pendingConfirms: [],
      hasMore: false,
      historyLoadCount: 0,
      loadMoreHistory() {},
    });
  }

  /**
   * Emulate browser scroll geometry: a 600px viewport, a writable
   * scrollHeight the test grows between store changes (the burst's late
   * height jumps), and a clamping scrollTop setter like a browser's. jsdom
   * performs no layout, so without this any pin trivially "reaches the
   * bottom" and the #2809 latch cannot appear.
   * @param {any} el
   */
  function emulateBurstGeometry(el) {
    Object.defineProperty(el, 'clientHeight', { value: 600, configurable: true });
    Object.defineProperty(el, 'scrollHeight', { value: 1000, configurable: true, writable: true });
    let rawScrollTop = 0;
    Object.defineProperty(el, 'scrollTop', {
      configurable: true,
      get: () => rawScrollTop,
      set: (v) => {
        rawScrollTop = Math.max(0, Math.min(v, el.scrollHeight - el.clientHeight));
      },
    });
  }

  /** Mount a chat-view with emulated burst geometry and a store attached. */
  function mountBurst(store) {
    const el = /** @type {any} */ (document.createElement('chat-view'));
    emulateBurstGeometry(el);
    el.store = store;
    document.body.appendChild(el);
    return el;
  }

  /** Bottom distance in px: 0 means the view sits at the content end. */
  function bottomDistance(el) {
    return el.scrollHeight - el.scrollTop - el.clientHeight;
  }

  /** Append `count` messages, growing the emulated geometry by 200px per
   * change — the shape of a live burst: every chunk outgrows the geometry
   * the previous pin chased. */
  function appendBurstMessages(store, el, count) {
    for (let i = 0; i < count; i++) {
      store.currentMessages = [
        ...store.currentMessages,
        { role: 'assistant', content: `burst ${i}`, timestamp: `t-b${i}` },
      ];
      el.scrollHeight += 200;
      store.dispatchEvent(new Event('change'));
    }
  }

  it('keeps following when the tail grows under a pinned view (#2809 latch)', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    // The tail grows 400px under the view with no scroll event (a late
    // markdown render, a height jump between burst pins), then a new chunk
    // arrives.
    el.scrollHeight += 400;
    store.currentMessages = [
      ...store.currentMessages,
      { role: 'assistant', content: 'burst 0', timestamp: 't-b0' },
    ];
    store.dispatchEvent(new Event('change'));
    await nextFrame();
    await nextFrame();

    // A following view re-pins to the new tail. Sampling the distance at
    // store-change time instead latches following off for the rest of the
    // turn: the grown geometry reads >100px away, the button flips on, and
    // no later chunk ever pins again.
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    expect(el._showScrollBtn).toBe(false);
  });

  it('coalesces a burst of synchronous changes to one pin per frame', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    // Count scrollTop writes through a setter spy.
    let writes = 0;
    let rawScrollTop = el.scrollTop;
    Object.defineProperty(el, 'scrollTop', {
      configurable: true,
      get: () => rawScrollTop,
      set: (v) => {
        writes++;
        rawScrollTop = Math.max(0, Math.min(v, el.scrollHeight - el.clientHeight));
      },
    });

    appendBurstMessages(store, el, 10);
    // The whole burst lands in one synchronous block: no pin may run per
    // chunk — the follow pin is coalesced to one per frame.
    expect(writes).toBe(0);

    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    // One coalesced chase per frame: a handful of writes, not one per chunk.
    expect(writes).toBeGreaterThan(0);
    expect(writes).toBeLessThanOrEqual(6);

    // The view keeps following after the burst (no latch).
    writes = 0;
    appendBurstMessages(store, el, 1);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    expect(writes).toBeGreaterThan(0);
  });

  it('re-arms the follow when the user comes back down to the tail (#2809)', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();

    // A drag up stands the follow down mid-turn -- the phone case in the
    // reopened report.
    gestureUp(el);
    el.scrollTop = 100;
    el.dispatchEvent(new Event('scroll'));
    expect(el._showScrollBtn).toBe(true);

    // A chunk lands before the flick back, so the tail has grown by the time
    // the user's move is observed: the request is to re-arm on "within a
    // screenful of the tail", not on the exact end.
    el.scrollHeight += 200;
    store.dispatchEvent(new Event('change'));
    await nextFrame();

    // The flick back down: a downward move that ends at the tail.
    gestureDown(el);
    el.scrollTop = el.scrollHeight;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await nextFrame();

    // Following is restored, so the rest of the turn keeps up with the tail
    // instead of growing further behind every chunk (512 -> 683 -> 853px in
    // the reproduction).
    expect(el._showScrollBtn).toBe(false);
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    appendBurstMessages(store, el, 3);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
    expect(el._showScrollBtn).toBe(false);
  });

  it('keeps the follow when the browser clamps after a collapse (#2809)', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    // A tall thought block collapses as the answer starts: the content
    // shrinks under the view and the browser clamps scrollTop. The answer
    // has regrown by the time the scroll event is observed, so the offset
    // sits far from the tail — with no gesture behind the move. Reading the
    // distance as a person scrolling away latches the follow off for the
    // rest of the turn; the report's "next assistant message appears
    // partially off-screen" state.
    el.scrollHeight = 800;
    el.scrollTop = 20;
    el.dispatchEvent(new Event('scroll'));
    await nextFrame();
    await nextFrame();

    expect(el._showScrollBtn).toBe(false);
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);
  });

  it('ends the follow on a real scroll gesture mid-stream (#2809)', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();
    expect(bottomDistance(el)).toBeLessThanOrEqual(1);

    // A wheel gesture is the person scrolling. The content shrinks under the
    // drag (a thought block closing) and the tail is far away by the time
    // the scroll event lands; the gesture, not the geometry, says who moved.
    gestureUp(el);
    el.scrollHeight = 800;
    el.scrollTop = 20;
    el.dispatchEvent(new Event('scroll'));
    expect(el._showScrollBtn).toBe(true);

    // Their position wins for the rest of the turn.
    appendBurstMessages(store, el, 1);
    await nextFrame();
    await nextFrame();
    expect(el.scrollTop).toBe(20);
    expect(el._showScrollBtn).toBe(true);
  });

  it('keeps a scrolled-up user\u2019s position through a burst (#2809)', async () => {
    const store = createBurstStore();
    const el = mountBurst(store);
    await nextFrame();
    await nextFrame();

    // The user scrolls up to read history: following must stop.
    gestureUp(el);
    el.scrollTop = 100;
    el.dispatchEvent(new Event('scroll'));
    expect(el._showScrollBtn).toBe(true);

    appendBurstMessages(store, el, 5);
    await nextFrame();
    await nextFrame();

    // Their position wins: no pin chases the burst, and the button stays
    // available for the ride back down.
    expect(el.scrollTop).toBe(100);
    expect(el._showScrollBtn).toBe(true);
    expect(bottomDistance(el)).toBeGreaterThan(100);
  });
});
