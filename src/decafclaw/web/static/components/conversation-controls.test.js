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
