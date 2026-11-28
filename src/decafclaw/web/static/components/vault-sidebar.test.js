import { afterEach, describe, expect, it, vi } from 'vitest';

import './vault-sidebar.js';

const jsonResponse = (body) => new Response(JSON.stringify(body), {
  status: 200,
  headers: { 'Content-Type': 'application/json' },
});

// #1524 — the vault create actions sit at the bottom of the list.
describe('vault-sidebar create actions (#1524)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    document.body.replaceChildren();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mount() {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ files: [], vault: [] })));
    sidebar = /** @type {any} */ (document.createElement('vault-sidebar'));
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return sidebar;
  }

  it('renders + Page / + Folder below the scrollable list in browse view', async () => {
    const el = await mount();
    const actions = [...el.querySelectorAll('.vault-action-btns')]
      .find((node) => node.parentElement === el);
    expect(actions).toBeTruthy();
    expect(actions.previousElementSibling.classList.contains('conv-list')).toBe(true);
    expect(actions.querySelector('.wiki-new-page-btn')).toBeTruthy();
    expect(actions.querySelector('.wiki-new-folder-btn')).toBeTruthy();
    expect(el.querySelector('.conv-list .vault-action-btns')).toBeNull();
  });

  it('omits the create actions in the recent view', async () => {
    const el = await mount();
    el._vaultView = 'recent';
    await el.updateComplete;
    expect(el.querySelector('.vault-action-btns')).toBeNull();
  });
});

// #1417 — the create actions drive the branded prompt/toast primitives.
describe('vault-sidebar create flows (#1417)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    document.body.replaceChildren();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  /** @param {boolean} failPost */
  async function mount(failPost = false) {
    const fetchMock = vi.fn().mockImplementation(async (url, options = {}) => {
      if ((options?.method ?? 'GET') === 'POST') {
        return failPost
          ? new Response(JSON.stringify({ error: 'folder exists' }), { status: 409, headers: { 'Content-Type': 'application/json' } })
          : new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      // The sidebar GETs both the vault listing and the shared bookmarks.
      const body = String(url).includes('/api/vault')
        ? { folders: [], pages: [] }
        : { files: [], vault: [] };
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    sidebar = /** @type {any} */ (document.createElement('vault-sidebar'));
    sidebar._vaultFolder = 'agent/日本語';
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return fetchMock;
  }

  it('creates a page through the branded prompt', async () => {
    const fetchMock = await mount();
    sidebar.querySelector('.wiki-new-page-btn').click();
    const dialog = document.querySelector('.dc-confirm-dialog');
    expect(dialog?.querySelector('.dc-confirm-message')?.textContent).toBe('New page name:');
    /** @type {HTMLInputElement} */ (dialog?.querySelector('.dc-confirm-input')).value = 'Created #1';
    dialog?.querySelector('.dc-confirm-ok')?.click();
    await vi.waitFor(() => expect(fetchMock.mock.calls.some(
      ([, options]) => (options?.method ?? 'GET') === 'POST')).toBe(true));
    const post = fetchMock.mock.calls.find(([, options]) => (options?.method ?? 'GET') === 'POST');
    expect(JSON.parse(/** @type {string} */ (post[1].body))).toEqual({ name: 'agent/日本語/Created #1' });
  });

  it('cancels the page create without a request', async () => {
    const fetchMock = await mount();
    sidebar.querySelector('.wiki-new-page-btn').click();
    document.querySelector('.dc-confirm-dialog .dc-confirm-cancel')?.click();
    await new Promise((r) => setTimeout(r, 0));
    expect(document.querySelector('.dc-confirm-backdrop')).toBeNull();
    expect(fetchMock.mock.calls.every(
      ([, options]) => (options?.method ?? 'GET') === 'GET')).toBe(true);
  });

  it('toasts a failed folder create with the server error', async () => {
    const toasts = document.createElement('div');
    toasts.id = 'toast-container';
    document.body.append(toasts);
    await mount(true);
    sidebar.querySelector('.wiki-new-folder-btn').click();
    /** @type {HTMLInputElement} */ (document.querySelector('.dc-confirm-dialog .dc-confirm-input')).value =
      'Folder #1';
    document.querySelector('.dc-confirm-dialog .dc-confirm-ok')?.click();
    await vi.waitFor(() => expect(toasts.querySelector('.toast')?.textContent).toBe('folder exists'));
  });
});
