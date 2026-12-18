import { beforeEach, describe, expect, it, vi } from 'vitest';

await import('./model-catalog.js');

const CATALOG = {
  default_model: 'local/llama3.2',
  default_pointer: 'local/llama3.2',
  picker_models: ['hand-model', 'local/llama3.2'],
  providers: {
    local: {
      discovered_at: '2026-11-05T12:00:00+00:00',
      error: '',
      models: [
        { key: 'local/llama3.2', id: 'llama3.2', enabled: true, chat: true, tools: true, context_window_size: 131072, owned_by: 'ollama', selectable: true },
        { key: 'local/qwen2.5', id: 'qwen2.5', enabled: false, chat: null, tools: null, context_window_size: null, owned_by: '', selectable: false },
      ],
    },
  },
};

const jsonResponse = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Headers({ 'Content-Type': 'application/json' }),
  json: async () => body,
  text: async () => JSON.stringify(body),
});

async function mountCatalog(initialCatalog = CATALOG) {
  const fetchMock = vi.fn(async (url, options) => {
    const u = new URL(url, 'http://test');
    const method = (options?.method || 'GET').toUpperCase();
    if (u.pathname === '/api/models/catalog' && method === 'GET') {
      return jsonResponse(initialCatalog);
    }
    if (u.pathname === '/api/models/catalog/discover') {
      return jsonResponse(initialCatalog);
    }
    if (u.pathname === '/api/models/catalog/model') {
      const body = JSON.parse(options.body);
      // Server truth: the response reflects the toggle.
      const providers = Object.fromEntries(
        Object.entries(initialCatalog.providers).map(([name, p]) => [
          name,
          {
            ...p,
            models: p.models.map(m => (m.key === body.key ? { ...m, enabled: body.enabled } : m)),
          },
        ])
      );
      return jsonResponse({ ...initialCatalog, providers });
    }
    if (u.pathname === '/api/models/catalog/provider') {
      const body = JSON.parse(options.body);
      return jsonResponse({ ...initialCatalog, bulk: body });
    }
    if (u.pathname === '/api/models/catalog/default') {
      const body = JSON.parse(options.body);
      return jsonResponse({ ...initialCatalog, default_pointer: body.model });
    }
    if (u.pathname === '/api/models/catalog/aux_approval') {
      const body = JSON.parse(options.body);
      return jsonResponse({ ...initialCatalog, aux_approval_pointer: body.model, aux_approval_model: body.model });
    }
    if (u.pathname === '/api/models/catalog/reflection') {
      const body = JSON.parse(options.body);
      return jsonResponse({ ...initialCatalog, reflection_pointer: body.model, reflection_model: body.model });
    }
    if (u.pathname === '/api/models/catalog/verifier') {
      const body = JSON.parse(options.body);
      return jsonResponse({ ...initialCatalog, verifier_pointer: body.model, verifier_model: body.model });
    }
    return jsonResponse({});
  });
  vi.stubGlobal('fetch', fetchMock);

  const el = /** @type {any} */ (document.createElement('model-catalog'));
  document.body.append(el);
  await el.updateComplete;
  await new Promise(r => setTimeout(r, 10));
  await el.updateComplete;
  return { el, fetchMock };
}

/** @param {any} el @param {string} id */
function pickerFor(el, id) {
  return /** @type {any} */ (el.querySelector(`#${id}`));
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

/** @param {any} picker */
async function openPicker(picker) {
  picker.querySelector('.picker-popup-trigger').click();
  await picker.updateComplete;
  // The popup is a nested element; wait for its rows to land.
  await picker.querySelector('picker-popup')?.updateComplete;
}

/** @param {any} picker @param {string} model */
async function chooseModel(picker, model) {
  await openPicker(picker);
  const row = [...panelRoot(picker).querySelectorAll('.picker-popup-option')]
    .find((option) => option.dataset.value === model);
  expect(row).toBeTruthy();
  row.click();
  await picker.updateComplete;
}

describe('model-catalog component', () => {
  beforeEach(() => {
    document.body.innerHTML = '';
    vi.unstubbedGlobals?.();
    vi.unstubAllGlobals();
  });

  it('renders providers, model rows with capability meta, and the default badge', async () => {
    const { el } = await mountCatalog();

    expect(el.querySelector('.model-catalog-provider-name').textContent).toBe('local');
    const rows = el.querySelectorAll('.model-catalog-model');
    expect(rows.length).toBe(2);

    const llama = el.querySelector('[data-model-key="local/llama3.2"]');
    expect(llama.querySelector('input[type="checkbox"]').checked).toBe(true);
    expect(llama.querySelector('.model-catalog-default-badge')).toBeTruthy();
    expect(llama.querySelector('.model-catalog-model-meta').textContent).toContain('chat');
    expect(llama.querySelector('.model-catalog-model-meta').textContent).toContain('131,072 ctx');

    const qwen = el.querySelector('[data-model-key="local/qwen2.5"]');
    expect(qwen.querySelector('input[type="checkbox"]').checked).toBe(false);
    // Unknown capabilities say so instead of implying support.
    expect(qwen.querySelector('.model-catalog-model-meta').textContent).toContain('chat?');
    expect(qwen.querySelector('.model-catalog-model-meta').textContent).toContain('tools?');
  });

  it('renders each provider as a collapsed details with an enabled count', async () => {
    const { el } = await mountCatalog();

    const details = el.querySelector('details.model-catalog-provider');
    expect(details).toBeTruthy();
    // Collapsed by default — provider lists can be very long.
    expect(details.open).toBe(false);
    const count = details.querySelector('.model-catalog-provider-count');
    expect(count.textContent).toContain('1/2 enabled');
  });

  it('select all posts a provider bulk enable', async () => {
    const { el, fetchMock } = await mountCatalog();

    el.querySelector('.model-catalog-bulk-btn').click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/provider'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ provider: 'local', enabled: true });
  });

  it('deselect all posts a provider bulk disable', async () => {
    const { el, fetchMock } = await mountCatalog();

    const buttons = [...el.querySelectorAll('.model-catalog-bulk-btn')];
    expect(buttons.length).toBe(2);
    buttons[1].click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/provider'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ provider: 'local', enabled: false });
  });

  it('bulk buttons keep the disclosure open-state neutral', async () => {
    const { el } = await mountCatalog();

    const details = el.querySelector('details.model-catalog-provider');
    const button = details.querySelector('.model-catalog-bulk-btn');
    // jsdom does not implement summary click-to-toggle, so assert the
    // handler prevents the default the browser would act on.
    const event = new MouseEvent('click', { bubbles: true, cancelable: true });
    button.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
  });

  it('omits bulk buttons for a provider with no models', async () => {
    const { el } = await mountCatalog({
      ...CATALOG,
      providers: {
        local: { discovered_at: '2026-11-05T12:00:00+00:00', error: '', models: [] },
      },
    });

    const details = el.querySelector('details.model-catalog-provider');
    expect(details.querySelectorAll('.model-catalog-bulk-btn').length).toBe(0);
    expect(details.textContent).toContain('No models discovered.');
  });

  it('toggling a model posts the enable flag', async () => {
    const { el, fetchMock } = await mountCatalog();

    const qwen = el.querySelector('[data-model-key="local/qwen2.5"]');
    qwen.querySelector('input[type="checkbox"]').click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/model'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ key: 'local/qwen2.5', enabled: true });
  });

  it('renders a model-select for every settings pointer and no model select', async () => {
    const { el } = await mountCatalog();

    expect(el.querySelectorAll('select').length).toBe(0);
    for (const id of [
      'catalog-default-picker',
      'catalog-aux-approval-picker',
      'catalog-reflection-picker',
      'catalog-verifier-picker',
    ]) {
      const select = pickerFor(el, id);
      expect(select).toBeTruthy();
      expect(select.tagName.toLowerCase()).toBe('model-select');
      expect(select.querySelector('.picker-popup-trigger')).toBeTruthy();
    }
    // #2011: the settings page must not reach the conversation picker at all —
    // that element is the only path to `store.setModel`.
    expect(el.querySelectorAll('model-picker').length).toBe(0);
  });

  it('default selector shows the raw pointer and posts a new choice', async () => {
    const { el, fetchMock } = await mountCatalog();

    const select = pickerFor(el, 'catalog-default-picker');
    expect(select.querySelector('.picker-popup-trigger').textContent).toContain('local/llama3.2');

    await openPicker(select);
    expect(panelRoot(select).querySelector('[data-value=""]').textContent).toContain('(config.json default)');
    const selected = panelRoot(select).querySelector('.picker-popup-option.selected');
    expect(selected.dataset.value).toBe('local/llama3.2');

    const row = [...panelRoot(select).querySelectorAll('.picker-popup-option')]
      .find((option) => option.dataset.value === 'hand-model');
    row.click();
    await select.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/default'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ model: 'hand-model' });
  });

  it('auto-approval selector lists the use-conversation-model default and posts the pointer', async () => {
    const { el, fetchMock } = await mountCatalog({
      ...CATALOG,
      aux_approval_pointer: '',
      aux_approval_model: '',
    });

    const select = pickerFor(el, 'catalog-aux-approval-picker');
    expect(select).toBeTruthy();
    expect(select.querySelector('.picker-popup-trigger').textContent).toContain('(use conversation model)');

    await openPicker(select);
    expect(panelRoot(select).querySelector('.picker-popup-option.selected').dataset.value).toBe('');
    expect([...panelRoot(select).querySelectorAll('.picker-popup-option')].map(o => o.dataset.value))
      .toEqual(['', 'hand-model', 'local/llama3.2']);

    const row = [...panelRoot(select).querySelectorAll('.picker-popup-option')]
      .find((option) => option.dataset.value === 'hand-model');
    row.click();
    await select.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/aux_approval'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ model: 'hand-model' });
  });

  it('warns when the selected auto-approval model lacks tool support', async () => {
    const catalog = {
      ...CATALOG,
      aux_approval_pointer: 'local/norulex',
      aux_approval_model: 'local/norulex',
      providers: {
        local: {
          ...CATALOG.providers.local,
          models: [
            { key: 'local/norulex', id: 'norulex', enabled: true, chat: true, tools: false, context_window_size: 4096, owned_by: '', selectable: true },
          ],
        },
      },
    };
    const { el } = await mountCatalog(catalog);
    expect(pickerFor(el, 'catalog-aux-approval-picker')).toBeTruthy();
    // The judgment is a forced-tool call — a model known to lack tool
    // support gets a warning (#1213).
    expect(el.querySelector('.model-catalog-judge-warning')).toBeTruthy();

    // Unknown tool support (null) stays silent, as does no pointer at all.
    const unknown = await mountCatalog({
      ...catalog,
      providers: {
        local: {
          ...catalog.providers.local,
          models: catalog.providers.local.models.map(m => ({ ...m, tools: null })),
        },
      },
    });
    expect(unknown.el.querySelector('.model-catalog-judge-warning')).toBeFalsy();

    const inherit = await mountCatalog({ ...catalog, aux_approval_pointer: '', aux_approval_model: '' });
    expect(inherit.el.querySelector('.model-catalog-judge-warning')).toBeFalsy();
  });

  it('reflection selector lists enabled models plus an inherit option', async () => {
    const { el } = await mountCatalog({
      ...CATALOG,
      reflection_pointer: '',
      reflection_model: '',
    });

    const select = pickerFor(el, 'catalog-reflection-picker');
    expect(select).toBeTruthy();
    expect(select.querySelector('.picker-popup-trigger').textContent)
      .toContain('(config.json reflection / inherit)');

    await openPicker(select);
    expect([...panelRoot(select).querySelectorAll('.picker-popup-option')].map(o => o.dataset.value))
      .toEqual(['', 'hand-model', 'local/llama3.2']);
    // Inherit (empty pointer) is the default when nothing is selected.
    expect(panelRoot(select).querySelector('.picker-popup-option.selected').dataset.value).toBe('');

    const verifier = pickerFor(el, 'catalog-verifier-picker');
    expect(verifier).toBeTruthy();
    expect(verifier.querySelector('.picker-popup-trigger').textContent)
      .toContain('(config.json verifier / inherit)');
    await openPicker(verifier);
    expect([...panelRoot(verifier).querySelectorAll('.picker-popup-option')].map(o => o.dataset.value))
      .toEqual(['', 'hand-model', 'local/llama3.2']);
  });

  it('reflection selector shows the judge pointer and posts a new choice', async () => {
    const { el, fetchMock } = await mountCatalog({
      ...CATALOG,
      reflection_pointer: 'local/llama3.2',
      reflection_model: 'local/llama3.2',
    });

    const select = pickerFor(el, 'catalog-reflection-picker');
    expect(select.querySelector('.picker-popup-trigger').textContent).toContain('local/llama3.2');

    await chooseModel(select, 'hand-model');
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/reflection'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ model: 'hand-model' });
  });

  it('verifier selector posts the verifier pointer', async () => {
    const { el, fetchMock } = await mountCatalog({
      ...CATALOG,
      verifier_pointer: 'local/llama3.2',
      verifier_model: 'local/llama3.2',
    });

    const select = pickerFor(el, 'catalog-verifier-picker');
    await chooseModel(select, 'hand-model');
    await new Promise(r => setTimeout(r, 10));

    const post = fetchMock.mock.calls.find(([url]) => url.endsWith('/api/models/catalog/verifier'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ model: 'hand-model' });
  });

  it('clearing every selector posts an empty pointer', async () => {
    const { el, fetchMock } = await mountCatalog({
      ...CATALOG,
      aux_approval_pointer: 'hand-model',
      aux_approval_model: 'hand-model',
      reflection_pointer: 'hand-model',
      reflection_model: 'hand-model',
      verifier_pointer: 'hand-model',
      verifier_model: 'hand-model',
    });

    const cases = [
      ['catalog-default-picker', '/api/models/catalog/default'],
      ['catalog-aux-approval-picker', '/api/models/catalog/aux_approval'],
      ['catalog-reflection-picker', '/api/models/catalog/reflection'],
      ['catalog-verifier-picker', '/api/models/catalog/verifier'],
    ];
    for (const [id, path] of cases) {
      await chooseModel(pickerFor(el, id), '');
      await new Promise(r => setTimeout(r, 10));
      await el.updateComplete;

      const post = fetchMock.mock.calls.find(([url]) => url.endsWith(path));
      expect(post).toBeTruthy();
      expect(JSON.parse(post[1].body)).toEqual({ model: '' });
    }
  });

  it('warns when the reflection judge equals the active conversation model', async () => {
    class FakeStore extends EventTarget {
      constructor(activeModel = '') { super(); this._activeModel = activeModel; }
      get activeModel() { return this._activeModel; }
    }
    const store = new FakeStore('local/llama3.2');
    const { el } = await mountCatalog({
      ...CATALOG,
      reflection_pointer: 'local/llama3.2',
      reflection_model: 'local/llama3.2',
    });
    el.store = store;
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));
    await el.updateComplete;

    expect(el.querySelector('.model-catalog-judge-warning')).toBeTruthy();

    // A different judge is fine — no warning.
    await chooseModel(pickerFor(el, 'catalog-reflection-picker'), 'hand-model');
    await new Promise(r => setTimeout(r, 10));
    await el.updateComplete;
    expect(el.querySelector('.model-catalog-judge-warning')).toBeFalsy();
  });

  it('refresh button triggers discovery', async () => {
    const { el, fetchMock } = await mountCatalog();

    el.querySelector('.model-catalog-refresh-btn').click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));

    expect(fetchMock.mock.calls.some(([url]) => url.endsWith('/api/models/catalog/discover'))).toBe(true);
  });

  it('filters model rows on input, matching provider names too', async () => {
    const { el } = await mountCatalog();

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'llama';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;

    const rows = [...el.querySelectorAll('.model-catalog-model')];
    expect(rows.length).toBe(1);
    expect(rows[0].getAttribute('data-model-key')).toBe('local/llama3.2');

    // A provider-name match shows that provider's whole list.
    input.value = 'local';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(2);
  });

  it('filtering is case-insensitive, auto-expands sections, and keeps real counts', async () => {
    const { el } = await mountCatalog();

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'QWEN';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;

    const details = el.querySelector('details.model-catalog-provider');
    // Matching sections are expanded while the filter is active…
    expect(details.open).toBe(true);
    expect(details.querySelectorAll('.model-catalog-model').length).toBe(1);
    // …but the summary count stays a real total, not a filtered count.
    expect(details.querySelector('.model-catalog-provider-count').textContent).toContain('1/2 enabled');
  });

  it('hides zero-match sections and says so when nothing matches', async () => {
    const { el } = await mountCatalog({
      ...CATALOG,
      providers: {
        ...CATALOG.providers,
        other: {
          discovered_at: '2026-11-05T12:00:00+00:00',
          error: '',
          models: [
            { key: 'other/mistral', id: 'mistral', enabled: false, chat: true, tools: true, context_window_size: 8192, owned_by: '', selectable: true },
          ],
        },
      },
    });

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'mistral';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;

    const names = [...el.querySelectorAll('details.model-catalog-provider')]
      .map(d => d.querySelector('.model-catalog-provider-name').textContent);
    expect(names).toEqual(['other']);

    input.value = 'zzz-no-match';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('details.model-catalog-provider').length).toBe(0);
    expect(el.querySelector('.model-catalog-no-match')).toBeTruthy();
  });

  it('clearing the filter restores the full collapsed list', async () => {
    const { el } = await mountCatalog();

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'qwen';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(1);

    input.value = '';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(2);
    expect(el.querySelector('.model-catalog-no-match')).toBeFalsy();
    // Without an active filter the disclosure is user-controlled again.
    expect(el.querySelector('details.model-catalog-provider').open).toBe(false);
  });

  it('esc clears the filter', async () => {
    const { el } = await mountCatalog();

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'llama';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(1);

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await el.updateComplete;
    expect(input.value).toBe('');
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(2);
  });

  it('toggle then filter keeps the checkbox in sync with the catalog', async () => {
    // Both models start enabled; unchecking the first row makes its
    // user-touched checkbox disagree with the (now false) attribute binding.
    const bothEnabled = {
      ...CATALOG,
      providers: {
        local: {
          ...CATALOG.providers.local,
          models: CATALOG.providers.local.models.map(m => ({ ...m, enabled: true })),
        },
      },
    };
    const { el } = await mountCatalog(bothEnabled);

    const llama = el.querySelector('[data-model-key="local/llama3.2"]');
    llama.querySelector('input[type="checkbox"]').click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));
    expect(el.querySelector('[data-model-key="local/llama3.2"] input').checked).toBe(false);

    // Filter down to only qwen2.5: its row must not inherit the touched
    // checkbox from llama3.2's row via positional reuse.
    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'qwen';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;

    const qwen = el.querySelector('[data-model-key="local/qwen2.5"]');
    expect(qwen).toBeTruthy();
    // The catalog says qwen2.5 is enabled, so the checkbox must read enabled.
    expect(qwen.querySelector('input[type="checkbox"]').checked).toBe(true);
  });

  it('a catalog refresh keeps the typed filter and filtered rows', async () => {
    const { el, fetchMock } = await mountCatalog();

    const input = el.querySelector('.model-catalog-filter-input');
    input.value = 'qwen';
    input.dispatchEvent(new Event('input'));
    await el.updateComplete;
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(1);

    el.querySelector('.model-catalog-refresh-btn').click();
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));
    await el.updateComplete;

    expect(fetchMock.mock.calls.some(([url]) => url.endsWith('/api/models/catalog/discover'))).toBe(true);
    expect(input.value).toBe('qwen');
    expect(el.querySelectorAll('.model-catalog-model').length).toBe(1);
    expect(el.querySelector('[data-model-key="local/qwen2.5"]')).toBeTruthy();
    expect(el.querySelector('[data-model-key="local/llama3.2"]')).toBeFalsy();
  });

  it('shows an error banner when the catalog request fails', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ error: 'nope' }, 500)));
    const el = /** @type {any} */ (document.createElement('model-catalog'));
    document.body.append(el);
    await el.updateComplete;
    await new Promise(r => setTimeout(r, 10));
    await el.updateComplete;

    expect(el.querySelector('.model-catalog-error')).toBeTruthy();
  });
});
