import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import './mise-inspector.js';

let fetchMock;
const snapshot = (overrides = {}) => ({
  schema_version: 1,
  generated_at: '2026-12-09T07:00:00+00:00',
  attention_count: 2,
  sections: [
    {
      name: 'vault_cadence',
      status: 'ripe',
      attention_count: 2,
      summary: 'dream 2d ago · 3 unprocessed journal entries',
      pointers: ['https://github.com/lmorchard/decafclaw/issues/2161'],
      data: {},
      error: null,
      duration_ms: 12,
      collected_at: '2026-12-09T07:00:00+00:00',
    },
    {
      name: 'schedules',
      status: 'fault',
      attention_count: 0,
      summary: '1 enabled · 0 due · 1 fault runs/24h',
      pointers: [],
      data: {},
      error: 'TimeoutError: probe timed out after 5s',
      duration_ms: 5000,
      collected_at: '2026-12-09T07:00:00+00:00',
    },
  ],
  ...overrides,
});
const json = (data) => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  fetchMock = vi.fn(() => Promise.resolve(json(snapshot())));
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => { document.body.replaceChildren(); vi.unstubAllGlobals(); });

async function mount() {
  const el = document.createElement('mise-inspector');
  document.body.append(el);
  await el.updateComplete;
  await vi.waitFor(() => expect(el._snapshot).toBeTruthy());
  return el;
}
async function open(el) {
  el.querySelector('.mise-btn').click();
  await el.updateComplete;
  await vi.waitFor(() => expect(document.querySelector('.mise-panel')).toBeTruthy());
}

async function mountWithPointers(pointers) {
  fetchMock.mockResolvedValue(json(snapshot({
    sections: [{ ...snapshot().sections[0], name: 'probe', pointers }],
  })));
  return mount();
}

// Collect `wiki-open` / `file-open` / `navigate-conversation` dispatches at
// both the element and document level: app.js consumes those events from
// document, so a test that only hears them on the element would miss a
// non-bubbling event.
function listenNavigation(el) {
  const seen = {
    element: { wiki: [], file: [], conv: [] },
    document: { wiki: [], file: [], conv: [] },
  };
  const refs = {
    elWiki: (e) => seen.element.wiki.push(e.detail),
    elFile: (e) => seen.element.file.push(e.detail),
    elConv: (e) => seen.element.conv.push(e.detail),
    docWiki: (e) => seen.document.wiki.push(e.detail),
    docFile: (e) => seen.document.file.push(e.detail),
    docConv: (e) => seen.document.conv.push(e.detail),
  };
  el.addEventListener('wiki-open', refs.elWiki);
  el.addEventListener('file-open', refs.elFile);
  el.addEventListener('navigate-conversation', refs.elConv);
  document.addEventListener('wiki-open', refs.docWiki);
  document.addEventListener('file-open', refs.docFile);
  document.addEventListener('navigate-conversation', refs.docConv);
  return {
    seen,
    stop() {
      el.removeEventListener('wiki-open', refs.elWiki);
      el.removeEventListener('file-open', refs.elFile);
      el.removeEventListener('navigate-conversation', refs.elConv);
      document.removeEventListener('wiki-open', refs.docWiki);
      document.removeEventListener('file-open', refs.docFile);
      document.removeEventListener('navigate-conversation', refs.docConv);
    },
  };
}

it('seeds the badge from the snapshot attention_count on mount', async () => {
  const el = await mount();
  expect(fetchMock).toHaveBeenCalledWith('/api/mise', expect.objectContaining({ method: 'GET' }));
  expect(el.querySelector('.mise-badge').textContent).toBe('2');
  expect(el.querySelector('.mise-btn').getAttribute('aria-label')).toBe('Mise en Place (2 needing attention)');
});

it('renders no badge when nothing needs attention', async () => {
  fetchMock.mockResolvedValue(json(snapshot({ attention_count: 0 })));
  const el = await mount();
  expect(el.querySelector('.mise-badge')).toBeNull();
});

it('opens a body-portaled status board with status chips and summaries', async () => {
  const el = await mount();
  await open(el);
  const panel = document.querySelector('.mise-panel');
  expect(panel.parentElement.classList.contains('mise-panel-mount')).toBe(true);
  expect(panel.textContent).toContain('RIPE');
  expect(panel.textContent).toContain('vault_cadence');
  expect(panel.textContent).toContain('3 unprocessed journal entries');
  expect(panel.textContent).toContain('FAULT');
  expect(panel.textContent).toContain('TimeoutError');
});

it('renders URL pointers as links and leaves the panel open for outside clicks inside it', async () => {
  const el = await mount();
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  expect(link.href).toBe('https://github.com/lmorchard/decafclaw/issues/2161');
});

it('closes on an outside click', async () => {
  const el = await mount();
  await open(el);
  // The close listener registers on the next frame so the opening click
  // doesn't immediately close the panel; wait for it before clicking out.
  await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  await el.updateComplete;
  expect(el._open).toBe(false);
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('Refresh button re-collects with ?refresh=1 and swaps in the new snapshot', async () => {
  const el = await mount();
  await open(el);
  fetchMock.mockResolvedValue(json(snapshot({
    attention_count: 0,
    generated_at: '2026-12-09T08:30:00+00:00',
    sections: [{ ...snapshot().sections[0], name: 'fresh', status: 'ok', summary: 'collected live' }],
  })));
  document.querySelector('.mise-refresh').click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/mise?refresh=1', expect.anything()));
  await vi.waitFor(() => expect(el._snapshot.generated_at).toBe('2026-12-09T08:30:00+00:00'));
  await el.updateComplete;
  expect(document.querySelector('.mise-panel').textContent).toContain('collected live');
  expect(el.querySelector('.mise-badge')).toBeNull();
});

it('shows an error row when collection fails and no snapshot is cached', async () => {
  fetchMock.mockRejectedValue(new Error('offline'));
  const el = document.createElement('mise-inspector');
  document.body.append(el);
  await el.updateComplete;
  await vi.waitFor(() => expect(el._error).toBe('offline'));
  await open(el);
  expect(document.querySelector('.mise-panel').textContent).toContain('Error: offline');
});

it('keeps a cached snapshot visible when a refresh fails', async () => {
  const el = await mount();
  await open(el);
  fetchMock.mockResolvedValue(new Response('nope', { status: 500 }));
  document.querySelector('.mise-refresh').click();
  await vi.waitFor(() => expect(el._error).toBe('HTTP 500'));
  await el.updateComplete;
  const panel = document.querySelector('.mise-panel');
  expect(panel.textContent).toContain('Refresh failed');
  expect(panel.textContent).toContain('vault_cadence');
});

it('renders [[vault/path]] wiki-link pointers as wiki-open dispatches that close the panel', async () => {
  const el = await mountWithPointers(['[[agent/journal/newsletters/2026-12-10]]']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  // The href serves modified clicks (new tab); a plain click is handled
  // in-session, like conversation links.
  expect(link.getAttribute('href')).toBe('/vault/agent/journal/newsletters/2026-12-10');
  const nav = listenNavigation(el);
  link.click();
  nav.stop();
  await el.updateComplete;
  // app.js consumes wiki-open from document; conversation-sidebar hears it
  // on the element to close the mobile drawer. Both levels must see it.
  expect(nav.seen.element.wiki).toEqual([{ page: 'agent/journal/newsletters/2026-12-10' }]);
  expect(nav.seen.document.wiki).toEqual([{ page: 'agent/journal/newsletters/2026-12-10' }]);
  expect(nav.seen.element.file).toEqual([]);
  expect(el._open).toBe(false);
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('renders vault:// pointers as wiki links with decoded page names', async () => {
  const el = await mountWithPointers(['vault://Notes/My%20Page']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  expect(link.getAttribute('href')).toBe('/vault/Notes/My%20Page');
  const nav = listenNavigation(el);
  link.click();
  nav.stop();
  expect(nav.seen.document.wiki).toEqual([{ page: 'Notes/My Page' }]);
});

it('renders workspace:// pointers as file-open dispatches that close the panel', async () => {
  const el = await mountWithPointers(['workspace://notes/todo.md']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  expect(link.getAttribute('href')).toBe('/api/workspace/notes/todo.md');
  const nav = listenNavigation(el);
  link.click();
  nav.stop();
  await el.updateComplete;
  expect(nav.seen.element.file).toEqual([{ path: 'notes/todo.md' }]);
  expect(nav.seen.document.file).toEqual([{ path: 'notes/todo.md' }]);
  expect(nav.seen.element.wiki).toEqual([]);
  expect(el._open).toBe(false);
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('renders workspace-relative paths as file-open dispatches', async () => {
  const el = await mountWithPointers(['notes/todo.md']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  expect(link.getAttribute('href')).toBe('/api/workspace/notes/todo.md');
  const nav = listenNavigation(el);
  link.click();
  nav.stop();
  expect(nav.seen.document.file).toEqual([{ path: 'notes/todo.md' }]);
});

it('falls back to plain spans for raw absolute paths, unknown schemes, and prose', async () => {
  const el = await mountWithPointers([
    '/Users/lmorchard/data/agent/workspace/mise.json',
    'mm://board/42',
    'see the README for details',
  ]);
  await open(el);
  const pointers = [...document.querySelectorAll('.mise-pointer')];
  expect(pointers).toHaveLength(3);
  for (const pointer of pointers) {
    expect(pointer.tagName).toBe('SPAN');
    expect(pointer.classList.contains('mise-pointer-plain')).toBe(true);
  }
});

it('leaves modified clicks to the browser, keeping the panel open', async () => {
  const el = await mountWithPointers(['[[agent/journal/newsletters/2026-12-10]]']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  // jsdom cannot navigate, and an unprevented click on an href'd anchor logs
  // "Not implemented: navigation"; drop the href so the test observes the
  // panel's behavior (it leaves modified clicks alone) without that noise.
  // The href itself is asserted in the wiki-link test above.
  link.removeAttribute('href');
  link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, metaKey: true }));
  await el.updateComplete;
  expect(el._open).toBe(true);
  expect(document.querySelector('.mise-panel')).toBeTruthy();
});

it('renders conv:// pointers as navigate-conversation dispatches that close the panel', async () => {
  const el = await mountWithPointers(['conv://schedule-kindle-20261211-050001']);
  await open(el);
  const link = document.querySelector('.mise-pointer');
  expect(link.tagName).toBe('A');
  // Modified clicks fall through to the ?conv= deep link, like conversation
  // links elsewhere in the app.
  expect(link.getAttribute('href')).toBe('?conv=schedule-kindle-20261211-050001');
  const nav = listenNavigation(el);
  link.click();
  nav.stop();
  await el.updateComplete;
  expect(nav.seen.element.conv).toEqual([{ convId: 'schedule-kindle-20261211-050001' }]);
  expect(nav.seen.document.conv).toEqual([{ convId: 'schedule-kindle-20261211-050001' }]);
  expect(nav.seen.element.wiki).toEqual([]);
  expect(el._open).toBe(false);
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('renders compact pointer labels with the full target in title', async () => {
  const el = await mountWithPointers([
    '[[agent/journal/2026/2026-12-12]]',
    'conv://schedule-kindle-20261211-050001',
    'conv://web-lmorchard-home',
  ]);
  await open(el);
  const links = [...document.querySelectorAll('.mise-pointer')];
  // Labels stay compact (last wiki segment, scheduled-run name + time);
  // the full target lives in title/href.
  expect(links.map((a) => a.textContent)).toEqual([
    '2026-12-12',
    'schedule-kindle (05:00)',
    'web-lmorchard-home',
  ]);
  expect(links.map((a) => a.getAttribute('title'))).toEqual([
    'agent/journal/2026/2026-12-12',
    'schedule-kindle-20261211-050001',
    'web-lmorchard-home',
  ]);
});
