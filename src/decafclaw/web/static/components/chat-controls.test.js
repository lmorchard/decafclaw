import { afterEach, describe, expect, it, vi } from 'vitest';
import './chat-controls.js';

function makeStore(overrides = {}) {
  return Object.assign(new EventTarget(), {
    currentConvId: 'c1',
    contextUsage: 0,
    contextLimit: 100000,
    activeModel: 'vertex-gemini-flash-3.8',
    availableModels: ['anthropic-claude-3.5-sonnet', 'vertex-gemini-flash-3.8'],
    modelGroups: [
      { name: 'Anthropic', models: ['anthropic-claude-3.5-sonnet'] },
      { name: 'Vertex', models: ['vertex-gemini-flash-3.8'] },
    ],
    defaultModel: 'vertex-gemini-flash-3.8',
    isBusy: false,
    // No delegated children by default: sessions without subagents must gain
    // no chrome (#2033). Tests override these to seed a hierarchy.
    getSubagents: () => [],
    getConversationStatus: () => 'idle',
    setModel: vi.fn(),
    ...overrides,
  });
}

/** Children of `c1` with the given live statuses. */
function subagentsWithStatuses(statuses) {
  return Object.keys(statuses).map((convId) => ({
    conv_id: convId,
    title: convId,
    kind: 'subagent',
    status: statuses[convId],
  }));
}

describe('chat-controls', () => {
  let el;

  afterEach(() => {
    el?.remove();
    vi.unstubAllGlobals();
  });

  // Mirrors the conversation-sidebar test mount: append, then assign store,
  // then await one update. The component syncs from the store in updated()
  // when `store` lands in changedProps.
  async function mount(storeOverrides = {}, { innerWidth = 1024 } = {}) {
    vi.stubGlobal('window', Object.assign(globalThis.window, { innerWidth }));
    const store = makeStore(storeOverrides);
    el = /** @type {any} */ (document.createElement('chat-controls'));
    document.body.append(el);
    el.store = store;
    await el.updateComplete;
    return { el, store };
  }
   it('applies warn and full classes to context control bar', async () => {
     const { el } = await mount({ contextUsage: 85000, contextLimit: 100000 });
     const contextControl = el.querySelector('.context-control');
     expect(contextControl.classList.contains('warn')).toBe(true);

     el._contextUsage = 100000;
     await el.updateComplete;
     expect(contextControl.classList.contains('full')).toBe(true);
   });

   it('renders model picker and context controls inline across viewports', async () => {
     const { el } = await mount({}, { innerWidth: 375 });
     expect(el.querySelector('model-picker')).toBeTruthy();
     expect(el.querySelector('#cc-model-select')).toBeNull();
     expect(el.querySelector('#cc-mode-select')).toBeNull();
     expect(el.querySelector('#cc-context-progress')).toBeTruthy();
   });

  /** Wait for the nested picker and its popup to render, then return it. */
  async function pickerOf(el) {
    const picker = /** @type {any} */ (el.querySelector('model-picker'));
    await picker.updateComplete;
    // #2011: the trigger and rows live in the nested <picker-popup>.
    await picker.querySelector('picker-popup')?.updateComplete;
    return picker;
  }

  /**
   * Scope holding the open panel's chrome (#2649): the nested popup's
   * body-level portal mount, which escapes transformed ancestors. Falls back
   * to the host when no panel is portaled (closed).
   * @param {any} host
   */
  function panelRoot(host) {
    const popup = host?._panelMount ? host : host?.querySelector('picker-popup');
    return popup?._panelMount?.querySelector('.picker-popup-panel') ? popup._panelMount : host;
  }

  it('dispatches set-model with the chosen model through the picker', async () => {
    const { el } = await mount();
    const picker = await pickerOf(el);
    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    picker.querySelector('.picker-popup-trigger').click();
    await picker.updateComplete;
    const option = [...panelRoot(picker).querySelectorAll('.picker-popup-option')]
      .find((row) => row.dataset.value === 'anthropic-claude-3.5-sonnet');
    option.click();
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ model: 'anthropic-claude-3.5-sonnet' });
    document.removeEventListener('set-model', handler);
  });

  // The store populates availableModels asynchronously from a WebSocket
  // message (CONV_HISTORY) *after* app.js assigns `store`. The component must
  // re-sync on the store's `change` event, or the model controls (gated on
  // .length > 0) stay hidden.
  it('re-syncs model controls when the store populates after connect', async () => {
    const { el, store } = await mount({
      modelGroups: [],
      availableModels: [],
      activeModel: '',
    });
    // Before the WS message: no model controls rendered.
    expect(el.querySelector('model-picker')).toBeNull();

    // Simulate the store receiving available_models and emitting change (as
    // #handleMessage does for CONV_HISTORY).
    store.availableModels = ['anthropic-claude-3.5-sonnet', 'vertex-gemini-flash-3.8'];
    store.modelGroups = [
      { name: 'Anthropic', models: ['anthropic-claude-3.5-sonnet'] },
      { name: 'Vertex', models: ['vertex-gemini-flash-3.8'] },
    ];
    store.activeModel = 'vertex-gemini-flash-3.8';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;

    expect(el.querySelector('model-picker')).toBeTruthy();
  });

  it('selects activeModel and falls back to defaultModel when activeModel is empty', async () => {
    const { el, store } = await mount({
      activeModel: '',
      defaultModel: 'vertex-gemini-flash-3.8',
      availableModels: ['anthropic-claude-3.5-sonnet', 'vertex-gemini-flash-3.8'],
    });
    const trigger = (await pickerOf(el)).querySelector('.picker-popup-trigger');
    expect(trigger.textContent).toContain('vertex-gemini-flash-3.8');

    // Setting an explicit activeModel selects it
    store.activeModel = 'anthropic-claude-3.5-sonnet';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    await el.querySelector('model-picker').updateComplete;
    expect(trigger.textContent).toContain('anthropic-claude-3.5-sonnet');

    // Switching to a session without an explicit model resets to defaultModel
    store.activeModel = '';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    await el.querySelector('model-picker').updateComplete;
    expect(trigger.textContent).toContain('vertex-gemini-flash-3.8');
  });

  it('flags an unconfigured active model', async () => {
    const { el } = await mount({
      activeModel: 'legacy-model-v1',
      availableModels: ['anthropic-claude-3.5-sonnet', 'vertex-gemini-flash-3.8'],
    });
    const trigger = (await pickerOf(el)).querySelector('.picker-popup-trigger');
    expect(trigger.textContent).toContain('legacy-model-v1');
    expect(trigger.textContent).toContain('not configured');
  });

  it('disables the picker while busy or read-only', async () => {
    const { el, store } = await mount();
    const picker = await pickerOf(el);
    expect(picker.querySelector('.picker-popup-trigger').disabled).toBe(false);

    store.isBusy = true;
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    await picker.updateComplete;
    expect(picker.querySelector('.picker-popup-trigger').disabled).toBe(true);

    store.isBusy = false;
    store.isReadOnly = true;
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    await picker.updateComplete;
    expect(picker.querySelector('.picker-popup-trigger').disabled).toBe(true);
  });

   it('dispatches toggle-context-inspector when the context meter is clicked', async () => {
     const { el } = await mount();
     const handler = vi.fn();
     document.addEventListener('toggle-context-inspector', handler);

     const contextControl = /** @type {HTMLElement} */ (el.querySelector('.context-control'));
     contextControl.dispatchEvent(new MouseEvent('click', { bubbles: true }));
     expect(handler).toHaveBeenCalledTimes(1);
     expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
     document.removeEventListener('toggle-context-inspector', handler);
   });

  // #2033 — the subagent indicator is the context meter's sibling: a compact
  // count beside it, hidden entirely when the session has no children.
  it('shows no subagent indicator when the session has no subagents', async () => {
    const { el } = await mount();
    expect(el.querySelector('.subagent-indicator')).toBeNull();
  });

  it('renders the total and active/idle/done breakdown of a session\'s subagents', async () => {
    const statuses = {
      'c1--child-aaaa': 'busy',
      'c1--child-bbbb': 'idle',
      'c1--child-cccc': 'finished',
    };
    const { el } = await mount({
      getSubagents: () => subagentsWithStatuses(statuses),
      getConversationStatus: (convId) => statuses[convId] || 'idle',
    });

    const indicator = /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator'));
    expect(indicator).toBeTruthy();
    expect(indicator.dataset.total).toBe('3');
    expect(indicator.dataset.active).toBe('1');
    expect(indicator.dataset.idle).toBe('1');
    expect(indicator.dataset.done).toBe('1');
    // `3 · 1▲ 1○ 1✓` — the exact glyphs are the builder's call.
    expect(indicator.textContent).toContain('3');
    expect(indicator.textContent).toContain('1\u25B2');
    expect(indicator.textContent).toContain('1\u25CB');
    expect(indicator.textContent).toContain('1\u2713');
  });

  it('falls back to the listing status when the live map has no entry', async () => {
    // The store's getter takes the listing status as its fallback, so a
    // listing-only 'waiting' counts as active instead of being masked by the
    // getter's 'idle' default.
    const { el } = await mount({
      getSubagents: () => subagentsWithStatuses({ 'c1--child-aaaa': 'waiting' }),
      getConversationStatus: (_convId, fallback) => fallback,
    });
    const indicator = /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator'));
    expect(indicator.dataset.active).toBe('1');
    expect(indicator.dataset.idle).toBe('0');
  });

  it('counts a waiting subagent as active', async () => {
    const { el } = await mount({
      getSubagents: () => subagentsWithStatuses({ 'c1--child-aaaa': 'waiting' }),
      getConversationStatus: () => 'waiting',
    });
    const indicator = /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator'));
    expect(indicator.dataset.active).toBe('1');
    expect(indicator.dataset.idle).toBe('0');
  });

  it('prefers the live conversation status over the listing status', async () => {
    // The session listing reports manager status (idle for a finished child);
    // the store's live map preserves 'finished' from the turn-complete push.
    const { el } = await mount({
      getSubagents: () => subagentsWithStatuses({ 'c1--child-aaaa': 'idle' }),
      getConversationStatus: () => 'finished',
    });
    const indicator = /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator'));
    expect(indicator.dataset.done).toBe('1');
    expect(indicator.dataset.idle).toBe('0');
  });

  it('dispatches toggle-subagent-panel with the current convId when clicked', async () => {
    const { el } = await mount({
      getSubagents: () => subagentsWithStatuses({ 'c1--child-aaaa': 'busy' }),
      getConversationStatus: () => 'busy',
    });
    const handler = vi.fn();
    document.addEventListener('toggle-subagent-panel', handler);

    /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator')).click();

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
    document.removeEventListener('toggle-subagent-panel', handler);
  });

  it('re-renders the indicator when the store reports new subagent statuses', async () => {
    const statuses = { 'c1--child-aaaa': 'busy' };
    const { el, store } = await mount({
      getSubagents: () => subagentsWithStatuses(statuses),
      getConversationStatus: (convId) => statuses[convId] || 'idle',
    });
    expect(/** @type {HTMLElement} */ (el.querySelector('.subagent-indicator')).dataset.active).toBe('1');

    statuses['c1--child-aaaa'] = 'finished';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;

    const indicator = /** @type {HTMLElement} */ (el.querySelector('.subagent-indicator'));
    expect(indicator.dataset.active).toBe('0');
    expect(indicator.dataset.done).toBe('1');
  });

  // #2112 — the files-modified button belongs to the conversation action
  // cluster and summons the session file panel.
  it('dispatches toggle-modified-files-panel with the current convId when clicked', async () => {
    const { el } = await mount();
    const handler = vi.fn();
    document.addEventListener('toggle-modified-files-panel', handler);

    /** @type {HTMLElement} */ (el.querySelector('.modified-files-open-btn')).click();

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
    document.removeEventListener('toggle-modified-files-panel', handler);
  });

  // Issue #2172 — the visor button toggles the drop-down shell pane through
  // the same document event the global Ctrl+` / F12 shortcut resolves to.
  it('dispatches toggle-visor when the visor button is clicked', async () => {
    const { el } = await mount();
    const handler = vi.fn();
    document.addEventListener('toggle-visor', handler);

    /** @type {HTMLElement} */ (el.querySelector('.visor-toggle-btn')).click();

    expect(handler).toHaveBeenCalledTimes(1);
    document.removeEventListener('toggle-visor', handler);
  });

  it('hides the visor button when there is no active conversation', async () => {
    const { el, store } = await mount();
    store.currentConvId = '';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    expect(el.querySelector('.visor-toggle-btn')).toBeNull();
  });

  it('hides the files-modified button when there is no active conversation', async () => {
    const { el, store } = await mount();
    store.currentConvId = '';
    store.dispatchEvent(new Event('change'));
    await el.updateComplete;
    expect(el.querySelector('.modified-files-open-btn')).toBeNull();
  });

  // Issue #1192: the copy-conversation-menu moves out of the chat-control
  // strip and into the context inspector raw pane. The strip must not mount it.
  it('no longer mounts the copy conversation menu in the control strip', async () => {
    const { el } = await mount();
    expect(el.querySelector('copy-conversation-menu')).toBeNull();
  });

  // #1684: the per-conversation shell approval panel and its trigger are
  // retired; only the model, conversation actions, and context controls remain.
  it('has no shell-approval trigger', async () => {
    const { el } = await mount();
    expect(el.querySelector('button.shell-approval-open-btn')).toBeNull();
  });

  // #2571: the chat-controls resummon pill is retired — the collapse rail of
  // the right column owns expansion and the unread indicator now. Seed a
  // dismissed canvas (the exact state the pill used to appear in) so this
  // fails if the pill ever comes back.
  it('has no canvas resummon pill even with dismissed canvas tabs', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    const { applyEvent, setActiveConv, dismiss } = await import('../lib/canvas-state.js');
    await setActiveConv('c1');
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    dismiss();
    const { el } = await mount();
    await el.updateComplete;
    // The pill subscriber only learns of the dismissed state on the next
    // publish (subscribe delivers no initial snapshot), so emit one after
    // connect — the exact moment the old pill appeared.
    applyEvent({ conv_id: 'c1', kind: 'update' });
    await el.updateComplete;
    expect(el.querySelector('.canvas-resummon-pill')).toBeNull();
    // Leave the shared canvas store clean for the next test.
    applyEvent({ conv_id: 'c1', kind: 'clear' });
  });
});
