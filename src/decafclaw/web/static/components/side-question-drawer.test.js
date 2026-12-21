import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import './side-question-drawer.js';
import './chat-input.js';
import { DefaultService } from '../lib/api-client/index.js';
import { MAX_RETAINED_CONVS } from '../lib/bounded-map.js';

describe('SideQuestionDrawer (#1141)', () => {
  /** @type {any} */
  let drawer;
  /** @type {any} */
  let chatInput;

  beforeEach(() => {
    drawer = document.createElement('side-question-drawer');
    drawer.convId = 'conv-test-1';
    document.body.appendChild(drawer);

    chatInput = document.createElement('chat-input');
    document.body.appendChild(chatInput);
  });

  afterEach(() => {
    drawer.remove();
    chatInput.remove();
    vi.restoreAllMocks();
  });

  it('renders nothing when closed, renders drawer when open', async () => {
    expect(drawer.open).toBe(false);
    expect(drawer.querySelector('.drawer-header')).toBeNull();

    drawer.openDrawer();
    await drawer.updateComplete;

    expect(drawer.open).toBe(true);
    expect(drawer.querySelector('.drawer-header')).not.toBeNull();
    expect(drawer.querySelector('.drawer-title')?.textContent).toContain('Side Question');

    drawer.closeDrawer();
    await drawer.updateComplete;

    expect(drawer.open).toBe(false);
    expect(drawer.querySelector('.drawer-header')).toBeNull();
  });

  it('toggles open state', async () => {
    expect(drawer.open).toBe(false);
    drawer.toggle();
    await drawer.updateComplete;
    expect(drawer.open).toBe(true);

    drawer.toggle();
    await drawer.updateComplete;
    expect(drawer.open).toBe(false);
  });

  it('streams explanation response into ephemeral thread', async () => {
    drawer.openDrawer();
    await drawer.updateComplete;

    const sseChunks = [
      'event: chunk\ndata: {"type":"chunk","text":"Hello "}\n\n',
      'event: chunk\ndata: {"type":"chunk","text":"world!"}\n\n',
      'event: done\ndata: {"type":"done","text":"Hello world!"}\n\n',
    ];

    const encoder = new TextEncoder();
    const stream = new ReadableStream({
      async start(controller) {
        for (const chunk of sseChunks) {
          controller.enqueue(encoder.encode(chunk));
        }
        controller.close();
      },
    });

    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      /** @type {any} */ ({
        ok: true,
        body: stream,
      })
    );

    await drawer.sendQuestion('What does this function do?');
    await drawer.updateComplete;

    expect(drawer._thread.length).toBe(2);
    expect(drawer._thread[0]).toEqual({
      role: 'user',
      content: 'What does this function do?',
    });
    expect(drawer._thread[1]).toEqual({
      role: 'assistant',
      content: 'Hello world!',
    });

    const userMsg = drawer.querySelector('.side-user-msg');
    expect(userMsg?.textContent).toContain('What does this function do?');

    const assistantMsg = drawer.querySelector('.side-assistant-msg');
    expect(assistantMsg?.textContent).toContain('Hello world!');
  });

  it('copies explanation to main chat composer without auto-submitting (criterion C5)', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'What is this?' },
      { role: 'assistant', content: 'This is a test explanation.' },
    ];
    await drawer.updateComplete;
    await chatInput.updateComplete;

    const sendEventSpy = vi.fn();
    document.addEventListener('send', sendEventSpy);

    const sendToMainBtn = drawer.querySelector('.send-to-main-btn');
    expect(sendToMainBtn).not.toBeNull();

    sendToMainBtn.click();
    await drawer.updateComplete;

    const textarea = chatInput.querySelector('textarea');
    expect(textarea?.value).toBe('This is a test explanation.');

    // Crucial: verify that clicking 'Send to main conversation' does NOT auto-submit
    expect(sendEventSpy).not.toHaveBeenCalled();
  });

  it('allows stopping an in-flight side question without affecting main turn', async () => {
    drawer.openDrawer();
    await drawer.updateComplete;

    let aborted = false;
    const stream = new ReadableStream({
      start(controller) {
        const encoder = new TextEncoder();
        controller.enqueue(encoder.encode('event: chunk\ndata: {"type":"chunk","text":"Partial..."}\n\n'));
      },
      cancel() {
        aborted = true;
      },
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation((url, opts) => {
      opts?.signal?.addEventListener('abort', () => {
        aborted = true;
      });
      return Promise.resolve(/** @type {any} */ ({
        ok: true,
        body: stream,
      }));
    });

    const promise = drawer.sendQuestion('Long query');
    await drawer.updateComplete;

    drawer.stopGeneration();
    await promise;
    await drawer.updateComplete;

    expect(aborted).toBe(true);
    expect(drawer._thread.some((m) => m.content.includes('[cancelled]'))).toBe(true);
  });

  it('passes side-topic history for follow-up questions', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'Initial question' },
      { role: 'assistant', content: 'Initial answer' },
    ];
    await drawer.updateComplete;

    let requestBody = null;
    vi.spyOn(globalThis, 'fetch').mockImplementation((url, opts) => {
      requestBody = JSON.parse(opts?.body);
      const encoder = new TextEncoder();
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode('event: done\ndata: {"type":"done","text":"Follow-up answer"}\n\n'));
          controller.close();
        },
      });
      return Promise.resolve(/** @type {any} */ ({
        ok: true,
        body: stream,
      }));
    });

    await drawer.sendQuestion('Follow-up question');

    expect(requestBody).not.toBeNull();
    expect(requestBody.question).toBe('Follow-up question');
    expect(requestBody.side_history).toEqual([
      { role: 'user', content: 'Initial question' },
      { role: 'assistant', content: 'Initial answer' },
    ]);
  });

  it('clears side question thread on clearThread()', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'Q1' },
      { role: 'assistant', content: 'A1' },
    ];
    await drawer.updateComplete;

    expect(drawer._thread.length).toBe(2);
    drawer.clearThread();
    await drawer.updateComplete;

    expect(drawer._thread.length).toBe(0);
    expect(drawer.querySelector('.empty-hint')).not.toBeNull();
  });
  it('disables Clear button while generating', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'Q1' },
      { role: 'assistant', content: 'A1' },
    ];
    drawer._generating = true;
    await drawer.updateComplete;

    const clearBtn = drawer.querySelector('.drawer-clear-btn');
    expect(clearBtn?.disabled).toBe(true);
  });

  it('stops in-flight generation when switching conversation with correct convId', async () => {
    drawer.openDrawer();
    await drawer.updateComplete;

    let aborted = false;
    let cancelCalledWith = null;
    const encoder = new TextEncoder();
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('event: chunk\ndata: {"type":"chunk","text":"Chunk..."}\n\n'));
      },
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation((url, opts) => {
      opts?.signal?.addEventListener('abort', () => {
        aborted = true;
      });
      return Promise.resolve(/** @type {any} */ ({
        ok: true,
        body: stream,
      }));
    });

    vi.spyOn(DefaultService, 'handleCancelSideQuestionApiConversationsIdSideQuestionCancelPost').mockImplementation(
      (id) => {
        cancelCalledWith = id;
        return Promise.resolve(/** @type {any} */ ({ ok: true }));
      }
    );

    const promise = drawer.sendQuestion('Query on conv1');
    await drawer.updateComplete;

    // Switch conversation from conv-test-1 to conv-test-2
    drawer.convId = 'conv-test-2';
    await drawer.updateComplete;
    await promise;

    expect(aborted).toBe(true);
    expect(cancelCalledWith).toBe('conv-test-1');
    expect(drawer.convId).toBe('conv-test-2');
  });

  // -- Spawn a new conversation from a side exchange (#2196) -------------------

  /** @returns {any} the store mock wired onto the drawer */
  function wireStoreMock() {
    const store = { spawnFromSideQuestion: vi.fn().mockResolvedValue({ conv_id: 'conv-spawned' }) };
    drawer.store = store;
    return store;
  }

  it('renders Start new conversation next to Send to main on assistant answers', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'What is this?' },
      { role: 'assistant', content: 'This is a test explanation.' },
    ];
    await drawer.updateComplete;

    const sendBtn = drawer.querySelector('.send-to-main-btn');
    const spawnBtn = drawer.querySelector('.spawn-conversation-btn');
    expect(sendBtn).not.toBeNull();
    expect(spawnBtn).not.toBeNull();
    expect(spawnBtn?.textContent).toContain('Start new conversation');
    // User messages carry no action buttons.
    expect(drawer.querySelectorAll('.side-user-msg .spawn-conversation-btn')).toHaveLength(0);
  });

  it('spawn button seeds the new conversation with the paired question and answer', async () => {
    const store = wireStoreMock();
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'What is this?' },
      { role: 'assistant', content: 'This is a test explanation.' },
    ];
    await drawer.updateComplete;

    drawer.querySelector('.spawn-conversation-btn').click();
    await vi.waitFor(() => expect(store.spawnFromSideQuestion).toHaveBeenCalledTimes(1));

    expect(store.spawnFromSideQuestion).toHaveBeenCalledWith({
      parentConvId: 'conv-test-1',
      question: 'What is this?',
      answer: 'This is a test explanation.',
      sideHistory: [
        { role: 'user', content: 'What is this?' },
        { role: 'assistant', content: 'This is a test explanation.' },
      ],
    });
    await drawer.updateComplete;
    expect(drawer._statusFeedback).toBe('New conversation started!');
  });

  it('pairs each assistant answer with the question immediately before it', async () => {
    const store = wireStoreMock();
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'First question' },
      { role: 'assistant', content: 'First answer' },
      { role: 'user', content: 'Second question' },
      { role: 'assistant', content: 'Second answer' },
    ];
    await drawer.updateComplete;

    const spawnButtons = drawer.querySelectorAll('.spawn-conversation-btn');
    expect(spawnButtons).toHaveLength(2);

    // Spawn from the second answer carries the whole thread up to and
    // including that answer (#2318), not just the last exchange.
    await drawer.startNewConversation('Second answer', 3);
    expect(store.spawnFromSideQuestion).toHaveBeenCalledWith({
      parentConvId: 'conv-test-1',
      question: 'Second question',
      answer: 'Second answer',
      sideHistory: [
        { role: 'user', content: 'First question' },
        { role: 'assistant', content: 'First answer' },
        { role: 'user', content: 'Second question' },
        { role: 'assistant', content: 'Second answer' },
      ],
    });
  });

  it('spawn slices the thread at the clicked answer, dropping later turns (#2318)', async () => {
    const store = wireStoreMock();
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'First question' },
      { role: 'assistant', content: 'First answer' },
      { role: 'user', content: 'Second question' },
      { role: 'assistant', content: 'Second answer' },
    ];
    await drawer.updateComplete;

    // Spawn from the *first* answer: the later exchange must not leak in.
    await drawer.startNewConversation('First answer', 1);
    expect(store.spawnFromSideQuestion).toHaveBeenCalledWith(
      expect.objectContaining({
        sideHistory: [
          { role: 'user', content: 'First question' },
          { role: 'assistant', content: 'First answer' },
        ],
      })
    );
  });

  it('spawn reports an error when no store is wired or no question precedes', async () => {
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'Q1' },
      { role: 'assistant', content: 'A1' },
    ];
    await drawer.updateComplete;

    // No store wired: the action fails loudly instead of doing nothing.
    await drawer.startNewConversation('A1', 1);
    expect(drawer._error).toContain('store');

    // Store wired but the answer has no preceding question.
    const store = wireStoreMock();
    drawer._error = '';
    drawer._thread = [{ role: 'assistant', content: 'Orphan answer' }];
    await drawer.updateComplete;
    await drawer.startNewConversation('Orphan answer', 0);
    expect(store.spawnFromSideQuestion).not.toHaveBeenCalled();
    expect(drawer._error).toContain('question');
  });

  it('spawn keeps the button disabled while a spawn is in flight', async () => {
    let resolveSpawn = /** @type {(value: any) => void} */ (() => {});
    const store = {
      spawnFromSideQuestion: vi.fn().mockImplementation(
        () =>
          new Promise((resolve) => {
            resolveSpawn = resolve;
          })
      ),
    };
    drawer.store = store;
    drawer.openDrawer();
    drawer._thread = [
      { role: 'user', content: 'Q1' },
      { role: 'assistant', content: 'A1' },
    ];
    await drawer.updateComplete;

    const spawnPromise = drawer.startNewConversation('A1', 1);
    await drawer.updateComplete;
    expect(drawer.querySelector('.spawn-conversation-btn')?.disabled).toBe(true);

    resolveSpawn({ conv_id: 'conv-spawned' });
    await spawnPromise;
    await drawer.updateComplete;
    expect(drawer.querySelector('.spawn-conversation-btn')?.disabled).toBe(false);
  });

  it('spawn clears feedback after the success window', async () => {
    vi.useFakeTimers();
    try {
      wireStoreMock();
      drawer.openDrawer();
      drawer._thread = [
        { role: 'user', content: 'Q1' },
        { role: 'assistant', content: 'A1' },
      ];
      await drawer.updateComplete;

      await drawer.startNewConversation('A1', 1);
      await drawer.updateComplete;
      expect(drawer._statusFeedback).toBe('New conversation started!');

      vi.advanceTimersByTime(2500);
      await drawer.updateComplete;
      expect(drawer._statusFeedback).toBe('');
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('side-question-drawer IME composition (issue #2567)', () => {
  /** @type {any} */
  let drawer;

  beforeEach(() => {
    drawer = document.createElement('side-question-drawer');
    drawer.convId = 'conv-test-1';
    document.body.appendChild(drawer);
    drawer.openDrawer();
  });

  afterEach(() => {
    drawer.remove();
    vi.restoreAllMocks();
  });

  /**
   * Open the drawer, spy on send, and press Enter with the given init.
   * @param {KeyboardEventInit} [init]
   * @returns {Promise<{sendSpy: any, ev: KeyboardEvent}>}
   */
  async function pressEnter(init = {}) {
    await drawer.updateComplete;
    const sendSpy = vi.fn();
    drawer.sendQuestion = sendSpy;
    const ta = /** @type {HTMLTextAreaElement} */ (drawer.querySelector('textarea'));
    ta.value = 'hello there';
    const ev = new KeyboardEvent('keydown', {
      key: 'Enter', bubbles: true, cancelable: true, ...init,
    });
    ta.dispatchEvent(ev);
    await drawer.updateComplete;
    return { sendSpy, ev };
  }

  it('does not send on Enter while a composition is active', async () => {
    const { sendSpy, ev } = await pressEnter({ isComposing: true });

    expect(sendSpy).not.toHaveBeenCalled();
    // The IME owns Enter here: it accepts the composition, so the drawer
    // must not cancel the event either.
    expect(ev.defaultPrevented).toBe(false);
    const ta = /** @type {HTMLTextAreaElement} */ (drawer.querySelector('textarea'));
    expect(ta.value).toBe('hello there');
  });

  it('does not send on Enter with the legacy Process key (keyCode 229)', async () => {
    const { sendSpy } = await pressEnter({ keyCode: 229 });

    expect(sendSpy).not.toHaveBeenCalled();
  });

  it('still sends on Enter when no composition is active', async () => {
    const { sendSpy } = await pressEnter({ isComposing: false });

    expect(sendSpy).toHaveBeenCalledTimes(1);
    expect(sendSpy).toHaveBeenCalledWith('hello there');
  });
});

/**
 * #2708 — the per-conversation side-question threads are bounded: entries
 * past the bound are evicted least-recently-used, the active conversation is
 * pinned so it never loses its thread, and switching back restores it.
 */
describe('SideQuestionDrawer per-conversation thread bound (#2708)', () => {
  /** @type {any} */
  let drawer;

  beforeEach(() => {
    drawer = document.createElement('side-question-drawer');
    document.body.appendChild(drawer);
  });

  afterEach(() => {
    drawer.remove();
  });

  it('retains at most MAX_RETAINED_CONVS side-question threads', async () => {
    for (let i = 0; i < MAX_RETAINED_CONVS + 20; i++) {
      drawer.convId = `bound-${i}`;
      await drawer.updateComplete;
    }
    // Every switch away from a conversation stores its thread, so the churn
    // fills the cache exactly to the bound — no more.
    expect(drawer._threadsByConv.size).toBe(MAX_RETAINED_CONVS);
  });

  it('never evicts the active conversation and restores it on switch back', async () => {
    drawer.convId = 'bound-a';
    await drawer.updateComplete;
    const thread = [{ role: 'user', content: 'q' }, { role: 'assistant', content: 'a' }];
    // The live thread is the stored thread: mirror the field onto the entry.
    drawer._threadsByConv.set('bound-a', thread);
    drawer._thread = thread;
    for (let i = 0; i < MAX_RETAINED_CONVS + 10; i++) {
      drawer._threadsByConv.set(`c-${i}`, [{ role: 'user', content: 'x' }]);
    }
    expect(drawer._threadsByConv.has('bound-a')).toBe(true);
    drawer.convId = 'bound-b';
    await drawer.updateComplete;
    drawer.convId = 'bound-a';
    await drawer.updateComplete;
    expect(drawer._thread).toBe(thread);
  });
});
