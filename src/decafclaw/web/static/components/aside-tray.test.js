import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import './aside-tray.js';

let fetchMock;
const aside = {
  id: 'asid_1',
  topic: 'stochastic foraging',
  prompt: 'Want a vault page for stochastic foraging?',
  origin_conv_id: 'conv-1',
  created_at: '2026-10-01T00:00:00Z',
  status: 'pending',
  resolved_at: null,
  answer: null,
  fork_conv_id: null,
};
const json = (data) => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  fetchMock = vi.fn((url) =>
    Promise.resolve(url.includes('/api/asides') && !url.includes('/asides/') ? json({ asides: [aside], snoozed: false }) : json({ ok: true })),
  );
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

async function mount() {
  const el = document.createElement('aside-tray');
  document.body.append(el);
  await el.updateComplete;
  await vi.waitFor(() => expect(el._asides.length).toBe(1));
  return el;
}

it('seeds pending asides over REST and renders the tray', async () => {
  const el = await mount();
  expect(fetchMock).toHaveBeenCalledWith('/api/asides', expect.objectContaining({ method: 'GET' }));
  expect(el.querySelector('.aside-card-topic').textContent).toBe('stochastic foraging');
  expect(el.querySelector('.aside-card-prompt').textContent).toContain('vault page');
});

it('hides resolved asides pushed over the wire', async () => {
  const el = await mount();
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: aside.id, status: 'dismissed' } }));
  await el.updateComplete;
  expect(el._asides).toEqual([]);
  expect(el.querySelector('.aside-card')).toBeNull();
});

it('adds pushed asides without refetching', async () => {
  const el = await mount();
  window.dispatchEvent(
    new CustomEvent('aside-created', { detail: { aside: { ...aside, id: 'asid_2', topic: 'pen plotter' } } }),
  );
  await el.updateComplete;
  expect(el._asides.map((a) => a.id)).toEqual(['asid_2', 'asid_1']);
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it('dismiss posts and waits for the resolved push', async () => {
  const el = await mount();
  el.querySelector('.aside-btn-dismiss').click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_1/dismiss', expect.objectContaining({ method: 'POST' })));
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: aside.id, status: 'dismissed' } }));
  await el.updateComplete;
  expect(el.querySelector('.aside-card')).toBeNull();
});

it('answer submits the one-line micro-commit', async () => {
  const el = await mount();
  el.querySelector('.aside-btn-answer').click();
  await el.updateComplete;
  const input = el.querySelector('.aside-answer-form input');
  input.value = 'Yes, file a stub.';
  input.dispatchEvent(new Event('input'));
  await el.updateComplete;
  el.querySelector('.aside-answer-form').dispatchEvent(new Event('submit', { cancelable: true }));
  await vi.waitFor(() =>
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/asides/asid_1/answer',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ answer: 'Yes, file a stub.' }) }),
    ),
  );
});

it('fork creates a dedicated session and toasts the target', async () => {
  fetchMock = vi.fn((url) =>
    Promise.resolve(
      String(url).includes('/fork')
        ? json({ ok: true, aside: null, target_conv_id: 'conv-new', error: null })
        : json({ asides: [aside], snoozed: false }),
    ),
  );
  vi.stubGlobal('fetch', fetchMock);
  // toast.js no-ops without the app's #toast-container.
  const container = document.createElement('div');
  container.id = 'toast-container';
  document.body.append(container);
  const el = await mount();
  el.querySelector('.aside-btn-fork').click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_1/fork', expect.objectContaining({ method: 'POST' })));
  await vi.waitFor(() => expect(document.querySelector('.toast')?.textContent).toContain('conv-new'));
});