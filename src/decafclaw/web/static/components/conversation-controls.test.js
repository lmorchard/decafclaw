import { afterEach, describe, expect, it, vi } from 'vitest';
import './conversation-controls.js';

vi.mock('../lib/toast.js', () => ({ showToast: vi.fn() }));

/**
 * `conversation-controls` owns the sidebar's context inspector (#1407).
 *
 * The model picker and context usage meter that used to sit in the sidebar are
 * gone: they were gated on a `_hasControlsStrip` flag that was always true in
 * the app, and `chat-controls` hosts the live copies. These tests pin the
 * surviving responsibility — the inspector — and the absence of the dead
 * markup.
 */
describe('conversation-controls (#1407)', () => {
  let controls;

  afterEach(() => {
    controls?.remove();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      contextUsage: 0,
      contextLimit: 0,
      availableModels: ['vertex-gemini-flash-3.8'],
      getSubagents: () => [],
      getConversationStatus: () => 'idle',
      selectConversation: vi.fn(),
      ...storeOverrides,
    });
    controls = /** @type {any} */ (document.createElement('conversation-controls'));
    document.body.append(controls);
    controls.store = store;
    await controls.updateComplete;
    return { controls, store };
  }

  /** @param {any} el */
  function inspector(el) {
    return /** @type {any} */ (el.querySelector('context-inspector'));
  }

  /** @param {any} el */
  function subagentPanel(el) {
    return /** @type {any} */ (el.querySelector('subagent-panel'));
  }

  it('renders only the inspector for the active conversation', async () => {
    const { controls } = await mount();

    expect(inspector(controls)?.convId).toBe('c1');
    expect(inspector(controls)?.open).toBe(false);
    // The dead sidebar copies must not come back (#1407).
    expect(controls.querySelector('.model-picker')).toBeNull();
    expect(controls.querySelector('model-picker')).toBeNull();
    expect(controls.querySelector('.context-usage')).toBeNull();
  });

  it('opens the inspector on toggle-context-inspector and closes on the next one', async () => {
    const { controls } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-context-inspector'));
    await controls.updateComplete;
    expect(inspector(controls)?.open).toBe(true);

    document.dispatchEvent(new CustomEvent('toggle-context-inspector'));
    await controls.updateComplete;
    expect(inspector(controls)?.open).toBe(false);
  });

  it('closes the inspector when the conversation changes', async () => {
    const { controls, store } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-context-inspector'));
    await controls.updateComplete;
    expect(inspector(controls)?.open).toBe(true);

    store.currentConvId = 'c2';
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;

    expect(inspector(controls)?.convId).toBe('c2');
    expect(inspector(controls)?.open).toBe(false);
  });

  it('bumps contextVersion only when context usage changes', async () => {
    const { controls, store } = await mount();
    const start = inspector(controls).contextVersion;

    // A change that does not move usage leaves the version alone.
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;
    expect(inspector(controls).contextVersion).toBe(start);

    store.contextUsage = 90000;
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;
    expect(inspector(controls).contextVersion).toBe(start + 1);
  });
});

/**
 * #2033 — the subagent panel is the context inspector's cousin: summoned from
 * the `chat-controls` indicator through `toggle-subagent-panel`, owned here,
 * and closed on conversation change for the same reason the inspector is.
 */
describe('conversation-controls subagent panel (#2033)', () => {
  /** @type {any} */
  let controls;

  afterEach(() => {
    controls?.remove();
    controls = null;
  });

  const CHILD = {
    conv_id: 'c1--child-abcdef12',
    title: 'Subtask abcdef12',
    kind: 'subagent',
    status: 'busy',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:01:00Z',
  };

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      contextUsage: 0,
      contextLimit: 0,
      availableModels: [],
      getSubagents: () => [CHILD],
      getConversationStatus: (convId) => (convId === CHILD.conv_id ? 'busy' : 'idle'),
      selectConversation: vi.fn(),
      ...storeOverrides,
    });
    controls = /** @type {any} */ (document.createElement('conversation-controls'));
    document.body.append(controls);
    controls.store = store;
    await controls.updateComplete;
    return { controls, store };
  }

  /** @param {any} el */
  function panel(el) {
    return /** @type {any} */ (el.querySelector('subagent-panel'));
  }

  it('renders the panel closed with the current conversation\'s subagents', async () => {
    const { controls } = await mount();
    expect(panel(controls)?.convId).toBe('c1');
    expect(panel(controls)?.open).toBe(false);
    expect(panel(controls)?.subagents).toEqual([CHILD]);
  });

  it('opens the panel on toggle-subagent-panel and closes on the next one', async () => {
    const { controls } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(true);

    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(false);
  });

  it('closes the panel when the conversation changes', async () => {
    const { controls, store } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(true);

    store.currentConvId = 'c2';
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;

    expect(panel(controls)?.convId).toBe('c2');
    expect(panel(controls)?.open).toBe(false);
  });

  it('switches the conversation view to the clicked subagent row and closes the panel', async () => {
    const { controls, store } = await mount();
    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    await panel(controls).updateComplete;

    // Click the real row inside the panel's body-level mount: the row click
    // must reach the owner's `open-subagent` listener on this element, which
    // is what selects the conversation. Synthesizing the event on the panel
    // would only test the owner's reaction.
    const row = /** @type {HTMLElement|null} */ (document.querySelector('.subagent-panel-mount .subagent-row'));
    expect(row).toBeTruthy();
    row.click();
    await controls.updateComplete;

    expect(store.selectConversation).toHaveBeenCalledWith(CHILD.conv_id);
    expect(panel(controls)?.open).toBe(false);
  });

  it('replaces the panel rows when the store reports a changed hierarchy', async () => {
    let children = [CHILD];
    const { controls, store } = await mount({ getSubagents: () => children });

    children = [{ ...CHILD, conv_id: 'c1--child-99999999', title: 'Subtask 99999999' }];
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;

    expect(panel(controls)?.subagents.map((sub) => sub.conv_id)).toEqual(['c1--child-99999999']);
  });

  it('prefers the live child status over the listing status', async () => {
    // The listing reports manager status; a child that just finished reads
    // 'idle' until the store's live map supplies 'finished'.
    const { controls } = await mount({
      getSubagents: () => [{ ...CHILD, status: 'idle' }],
      getConversationStatus: () => 'finished',
    });
    expect(panel(controls)?.subagents[0].status).toBe('finished');
  });

  it('falls back to the listing status when the live map has no entry', async () => {
    // The store's getter takes the listing status as its fallback, so a
    // listing-only 'waiting' survives an id the live map never recorded.
    const { controls } = await mount({
      getSubagents: () => [{ ...CHILD, status: 'waiting' }],
      getConversationStatus: (_convId, fallback) => fallback,
    });
    expect(panel(controls)?.subagents[0].status).toBe('waiting');
  });

  it('returns to the parent conversation when the pinned parent row is clicked from a subagent (#2292)', async () => {
    const { controls, store } = await mount({
      currentConvId: CHILD.conv_id,
      getSubagents: () => [CHILD],
      getParentConversation: () => ({
        conv_id: 'c1',
        title: 'Root task',
        kind: 'parent',
        status: 'idle',
        created_at: CHILD.created_at,
        updated_at: CHILD.updated_at,
      }),
      getConversationTitle: () => 'Root task',
    });
    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: CHILD.conv_id } }));
    await controls.updateComplete;
    await panel(controls).updateComplete;

    // The pinned top row is the return path: clicking it selects the parent
    // and closes the panel through the same `open-subagent` flow a child row
    // uses.
    const parentRow = /** @type {HTMLElement|null} */ (
      document.querySelector('.subagent-panel-mount .subagent-parent-row')
    );
    expect(parentRow).toBeTruthy();
    expect(parentRow?.querySelector('.subagent-title')?.textContent?.trim()).toBe('Root task');
    parentRow.click();
    await controls.updateComplete;

    expect(store.selectConversation).toHaveBeenCalledWith('c1');
    expect(panel(controls)?.open).toBe(false);
  });

  it('passes the resolved root as the panel\'s pinned parent row (#2292)', async () => {
    // Viewing the root with children: the row is the current conversation —
    // live status and title resolved from the store, highlighted, and inert.
    const { controls } = await mount({
      currentConvId: 'c1',
      getSubagents: () => [CHILD],
      getParentConversation: () => ({ conv_id: 'c1', title: '', status: 'idle' }),
      getConversationStatus: (convId) => (convId === 'c1' ? 'finished' : 'idle'),
    });
    document.dispatchEvent(new CustomEvent('toggle-subagent-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    await panel(controls).updateComplete;

    expect(panel(controls)?.parent).toMatchObject({ conv_id: 'c1', status: 'finished' });
    const parentRow = /** @type {HTMLElement|null} */ (
      document.querySelector('.subagent-panel-mount .subagent-parent-row')
    );
    expect(parentRow?.classList.contains('subagent-parent-current')).toBe(true);
  });
});

/**
 * #2112 — the files-modified panel is the subagent panel's cousin: summoned
 * from `chat-controls`, owned here, closed on conversation change.
 */
describe('conversation-controls files modified panel (#2112)', () => {
  /** @type {any} */
  let controls;

  const MESSAGES = [{
    role: 'tool',
    tool: 'workspace_write',
    timestamp: '2026-01-01T00:01:00Z',
    links: [{ kind: 'workspace', path: 'reports/q4.md', label: 'reports/q4.md' }],
  }];

  afterEach(() => {
    controls?.remove();
    controls = null;
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      contextUsage: 0,
      contextLimit: 0,
      availableModels: [],
      currentMessages: MESSAGES,
      getSubagents: () => [],
      getConversationStatus: () => 'idle',
      selectConversation: vi.fn(),
      ...storeOverrides,
    });
    controls = /** @type {any} */ (document.createElement('conversation-controls'));
    document.body.append(controls);
    controls.store = store;
    await controls.updateComplete;
    return { controls, store };
  }

  /** @param {any} el */
  function panel(el) {
    return /** @type {any} */ (el.querySelector('modified-files-panel'));
  }

  it('renders the panel closed with the active session transcript', async () => {
    const { controls } = await mount();
    expect(panel(controls)?.convId).toBe('c1');
    expect(panel(controls)?.open).toBe(false);
    expect(panel(controls)?.messages).toEqual(MESSAGES);
  });

  it('opens the panel on toggle-modified-files-panel and closes on the next one', async () => {
    const { controls } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-modified-files-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(true);

    document.dispatchEvent(new CustomEvent('toggle-modified-files-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(false);
  });

  it('closes the panel when the conversation changes', async () => {
    const { controls, store } = await mount();

    document.dispatchEvent(new CustomEvent('toggle-modified-files-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    expect(panel(controls)?.open).toBe(true);

    store.currentConvId = 'c2';
    store.currentMessages = [];
    store.dispatchEvent(new Event('change'));
    await controls.updateComplete;

    expect(panel(controls)?.convId).toBe('c2');
    expect(panel(controls)?.open).toBe(false);
    expect(panel(controls)?.messages).toEqual([]);
  });

  it('lets a row click open the file editor and close the panel', async () => {
    const { controls } = await mount();
    document.dispatchEvent(new CustomEvent('toggle-modified-files-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    await panel(controls).updateComplete;

    const opened = vi.fn();
    document.addEventListener('file-open', opened);
    const row = /** @type {HTMLElement|null} */ (
      document.querySelector('.modified-files-panel-mount .modified-files-row')
    );
    expect(row).toBeTruthy();
    row.click();
    await controls.updateComplete;
    document.removeEventListener('file-open', opened);

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail).toEqual({ path: 'reports/q4.md' });
    expect(panel(controls)?.open).toBe(false);
  });

  it('refreshes an open panel when the transcript gains a file touch', async () => {
    const messages = [...MESSAGES];
    await mount({ currentMessages: messages });
    document.dispatchEvent(new CustomEvent('toggle-modified-files-panel', { detail: { convId: 'c1' } }));
    await controls.updateComplete;
    await panel(controls).updateComplete;
    expect(document.querySelectorAll('.modified-files-panel-mount .modified-files-row')).toHaveLength(1);

    // The store appends to the same array; the owner must hand the panel a
    // fresh array so Lit sees the change while the panel stays open.
    messages.push({
      role: 'tool',
      tool: 'workspace_edit',
      timestamp: '2026-01-01T00:02:00Z',
      links: [{ kind: 'workspace', path: 'notes/draft.md', label: 'notes/draft.md' }],
    });
    controls.store.dispatchEvent(new Event('change'));
    await controls.updateComplete;
    await panel(controls).updateComplete;

    expect(document.querySelectorAll('.modified-files-panel-mount .modified-files-row')).toHaveLength(2);
  });
});
