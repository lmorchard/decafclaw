import { afterEach, describe, expect, it, vi } from 'vitest';

import { DefaultService } from '../lib/api-client/index.js';
import './files-sidebar.js';

const jsonResponse = (body) => new Response(JSON.stringify(body), {
  status: 200,
  headers: { 'Content-Type': 'application/json' },
});

// #2021 — the Files sidebar searches file names only. The UI must say so:
// the workspace index has no content index, so a term inside a file cannot
// match and the input must not imply otherwise.
describe('files-sidebar name search (#2021)', () => {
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
    sidebar = /** @type {any} */ (document.createElement('files-sidebar'));
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return sidebar;
  }

  function type(input, value) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  const file = {
    name: 'api-notes.md',
    path: 'docs/api-notes.md',
    size: 128,
    modified: Date.now() / 1000,
    kind: 'text',
    readonly: false,
    secret: false,
  };

  it('labels the search as filename matching', async () => {
    const el = await mount();
    const input = el.querySelector('.files-search-input');
    expect(input).toBeTruthy();
    expect(input.getAttribute('placeholder')).toContain('file names');
    expect(input.getAttribute('aria-label')).toContain('contents are not indexed');
  });

  it('debounces the query and renders path matches', async () => {
    vi.useFakeTimers();
    const request = vi
      .spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet')
      .mockResolvedValue({ results: [file], complete: true });
    const el = await mount();
    const input = el.querySelector('.files-search-input');

    type(input, 'api-notes');
    await el.updateComplete;
    expect(request).not.toHaveBeenCalled();
    expect(el.querySelector('.conv-search-status')?.textContent).toContain('Searching');

    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    expect(request).toHaveBeenCalledWith('api-notes', 20);
    expect(el.querySelector('.conv-title')?.textContent).toContain('api-notes.md');
    expect(el.querySelector('.conv-search-meta')?.textContent).toContain('docs/');
    // The browse/recent view is replaced while a query is active.
    expect(el.querySelector('.vault-view-toggle')).toBeNull();
  });

  it('states that a no-match result covers names only', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet').mockResolvedValue({
      results: [],
      complete: true,
    });
    const el = await mount();

    type(el.querySelector('.files-search-input'), 'inside-file-text');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    const status = el.querySelector('.conv-search-status')?.textContent;
    expect(status).toContain('No matching file names');
    expect(status).toContain('not file contents');
  });

  it('opens a result and clears the search', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet').mockResolvedValue({
      results: [file],
      complete: true,
    });
    const el = await mount();
    const opened = vi.fn();
    el.addEventListener('file-open', opened);

    type(el.querySelector('.files-search-input'), 'api-notes');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    el.querySelector('.conv-search-result').click();
    await el.updateComplete;

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail.path).toBe('docs/api-notes.md');
    expect(el._searchQuery).toBe('');
    expect(el.querySelector('.conv-search-results')).toBeNull();
  });

  it('clears the query and results on Escape', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet').mockResolvedValue({
      results: [file],
      complete: true,
    });
    const el = await mount();
    const input = el.querySelector('.files-search-input');
    type(input, 'api-notes');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await el.updateComplete;

    expect(el._searchQuery).toBe('');
    expect(el.querySelector('.conv-search-results')).toBeNull();
  });

  it('shows an error state instead of an empty list', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet').mockRejectedValue(new Error('boom'));
    const el = await mount();

    type(el.querySelector('.files-search-input'), 'api-notes');
    await vi.advanceTimersByTimeAsync(200);
    await el.updateComplete;

    expect(el.querySelector('.conv-search-status[role="alert"]')?.textContent).toContain('Search failed');
  });

  it('drops a slow response for a query the user already replaced', async () => {
    vi.useFakeTimers();
    /** @type {Array<(value: any) => void>} */
    const pending = [];
    vi.spyOn(DefaultService, 'workspaceSearchApiWorkspaceSearchGet').mockImplementation(
      () => new Promise((resolve) => pending.push(resolve)),
    );
    const el = await mount();
    const input = el.querySelector('.files-search-input');

    type(input, 'first');
    await vi.advanceTimersByTimeAsync(200);
    type(input, 'second');
    await vi.advanceTimersByTimeAsync(200);
    expect(pending).toHaveLength(2);

    pending[1]({ results: [file], complete: true });
    await vi.advanceTimersByTimeAsync(0);
    await el.updateComplete;
    expect(el.querySelector('.conv-title')?.textContent).toContain('api-notes.md');

    pending[0]({ results: [], complete: true });
    await vi.advanceTimersByTimeAsync(0);
    await el.updateComplete;
    expect(el.querySelector('.conv-title')?.textContent).toContain('api-notes.md');
    expect(el.querySelector('.conv-search-status')).toBeNull();
  });
});
