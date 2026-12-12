import { afterEach, describe, expect, it, vi } from 'vitest';

import { DefaultService } from '../lib/api-client/index.js';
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

// #2021 — vault content search mirrors the chat search interaction.
describe('vault-sidebar search (#2021)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    document.body.replaceChildren();
    vi.restoreAllMocks();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function mount() {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ files: [], vault: [] })));
    sidebar = /** @type {any} */ (document.createElement('vault-sidebar'));
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return sidebar;
  }

  function type(input, value) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  const result = {
    title: 'Homelab Routing',
    path: 'agent/pages/Homelab Routing',
    source_type: 'page',
    snippet: '…edge routing uses Caddy…',
    score: 0.9,
  };

  it('debounces the query and renders ranked content results', async () => {
    vi.useFakeTimers();
    const request = vi
      .spyOn(DefaultService, 'vaultSearchApiVaultSearchGet')
      .mockResolvedValue({ results: [result], complete: true });
    const el = await mount();
    const input = el.querySelector('.vault-search-input');

    type(input, 'caddy');
    await el.updateComplete;
    expect(request).not.toHaveBeenCalled();
    expect(el.querySelector('.conv-search-status')?.textContent).toContain('Searching');

    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    expect(request).toHaveBeenCalledWith('caddy', 20);
    expect(el.querySelector('.conv-search-snippet')?.textContent).toContain('Caddy');
    expect(el.querySelector('.conv-search-meta')?.textContent).toContain('agent/pages/Homelab Routing');
    // The browse/recent view is replaced while a query is active.
    expect(el.querySelector('.vault-view-toggle')).toBeNull();
  });

  it('opens a result and clears the search', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'vaultSearchApiVaultSearchGet').mockResolvedValue({
      results: [result],
      complete: true,
    });
    const el = await mount();
    const opened = vi.fn();
    el.addEventListener('wiki-open', opened);

    type(el.querySelector('.vault-search-input'), 'caddy');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    el.querySelector('.conv-search-result').click();
    await el.updateComplete;

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail.page).toBe(result.path);
    expect(el._searchQuery).toBe('');
    expect(el.querySelector('.conv-search-results')).toBeNull();
    expect(el.querySelector('.vault-view-toggle')).toBeTruthy();
  });

  it('clears the query and results on Escape', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'vaultSearchApiVaultSearchGet').mockResolvedValue({
      results: [result],
      complete: true,
    });
    const el = await mount();
    const input = el.querySelector('.vault-search-input');
    type(input, 'caddy');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await el.updateComplete;

    expect(el._searchQuery).toBe('');
    expect(el.querySelector('.conv-search-results')).toBeNull();
  });

  it('drops a slow response for a query the user already replaced', async () => {
    vi.useFakeTimers();
    /** @type {Array<(value: any) => void>} */
    const pending = [];
    vi.spyOn(DefaultService, 'vaultSearchApiVaultSearchGet').mockImplementation(
      () => new Promise((resolve) => pending.push(resolve)),
    );
    const el = await mount();
    const input = el.querySelector('.vault-search-input');

    type(input, 'first');
    await vi.advanceTimersByTimeAsync(200);
    type(input, 'second');
    await vi.advanceTimersByTimeAsync(200);
    expect(pending).toHaveLength(2);

    pending[1]({ results: [result], complete: true });
    await vi.advanceTimersByTimeAsync(0);
    await el.updateComplete;
    expect(el.querySelector('.conv-search-snippet')?.textContent).toContain('Caddy');

    pending[0]({ results: [], complete: true });
    await vi.advanceTimersByTimeAsync(0);
    await el.updateComplete;
    expect(el.querySelector('.conv-search-snippet')?.textContent).toContain('Caddy');
    expect(el.querySelector('.conv-search-status')).toBeNull();
  });

  it('shows an error state instead of an empty list', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'vaultSearchApiVaultSearchGet').mockRejectedValue(new Error('boom'));
    const el = await mount();

    type(el.querySelector('.vault-search-input'), 'caddy');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    expect(el.querySelector('.conv-search-status[role="alert"]')?.textContent).toContain('Search failed');
  });
});

// #949 — every opener (Tags row, [[link]], URL) sends the same
// extensionless page form, so the Vault list's exact comparison
// highlights the open page.
describe('vault-sidebar open-page highlight (#949)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    document.body.replaceChildren();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mount() {
    const fetchMock = vi.fn(async (/** @type {string} */ url) => {
      if (String(url).includes('/api/vault')) {
        return jsonResponse({
          folders: [],
          pages: [{ path: 'notes/Rust', title: 'Rust', summary: '' }],
        });
      }
      return jsonResponse({ files: [], vault: [] });
    });
    vi.stubGlobal('fetch', fetchMock);
    sidebar = /** @type {any} */ (document.createElement('vault-sidebar'));
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return fetchMock;
  }

  it('highlights the row for the extensionless path openers send', async () => {
    const fetchMock = await mount();
    sidebar.navigateToPageFolder('notes/Rust');
    await vi.waitFor(() => {
      expect(sidebar.querySelector('.wiki-item.active')?.getAttribute('title')).toBe('notes/Rust');
    });
    // The page's folder is fetched so the highlighted row is in the list.
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('folder=notes'))).toBe(true);
  });

  it('clears the highlight when the wiki pane closes', async () => {
    await mount();
    sidebar.navigateToPageFolder('notes/Rust');
    await vi.waitFor(() => expect(sidebar.querySelector('.wiki-item.active')).toBeTruthy());

    sidebar.clearOpenPage();
    await sidebar.updateComplete;
    expect(sidebar.querySelector('.wiki-item.active')).toBeNull();
  });
});
