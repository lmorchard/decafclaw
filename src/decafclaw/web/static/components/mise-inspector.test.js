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
