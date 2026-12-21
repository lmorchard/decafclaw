import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import './aside-history.js';

let fetchMock;
const aside = {
  id: 'asid_1',
  topic: 'stochastic foraging',
  prompt: 'Want a vault page for stochastic foraging?',
  origin_conv_id: 'conv-1',
  created_at: new Date(Date.now() - 3600 * 1000).toISOString(),
  status: 'pending',
  resolved_at: null,
  answer: null,
  fork_conv_id: null,
};
const json = (data) => new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } });

/** Fetch mock answering list calls with `records` and action calls with `{ok: true}`. */
function stubFetch(records = [aside]) {
  fetchMock = vi.fn((url) =>
    Promise.resolve(
      String(url).includes('/api/asides') && !String(url).includes('/asides/')
        ? json({ asides: records, snoozed: false })
        : json({ ok: true }),
    ),
  );
  vi.stubGlobal('fetch', fetchMock);
}

beforeEach(() => {
  stubFetch();
});
afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

/** Mount the panel and open it; resolves once the seeded list has rendered. */
async function mountOpen() {
  const el = document.createElement('aside-history');
  document.body.append(el);
  await el.updateComplete;
  el.querySelector('.aside-history-btn').click();
  await el.updateComplete;
  await vi.waitFor(() => expect(document.querySelector('.aside-history-entry')).not.toBeNull());
  return el;
}

it('opens on demand and seeds the full history over REST', async () => {
  const el = document.createElement('aside-history');
  document.body.append(el);
  await el.updateComplete;
  // Empty by default: nothing is fetched or rendered until the user opens it.
  expect(fetchMock).not.toHaveBeenCalled();
  expect(document.querySelector('.aside-history-panel')).toBeNull();

  el.querySelector('.aside-history-btn').click();
  await el.updateComplete;
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides?status=all', expect.anything()));
  await vi.waitFor(() => expect(document.querySelector('.aside-history-entry')).not.toBeNull());
});

it('lists topic, prompt, created_at, and status for each entry', async () => {
  const el = await mountOpen();
  const entry = document.querySelector('.aside-history-entry');
  expect(entry.querySelector('.aside-history-topic').textContent).toBe('stochastic foraging');
  expect(entry.querySelector('.aside-history-prompt').textContent).toContain('vault page');
  expect(entry.querySelector('.aside-history-time').textContent).toBe('1h ago');
  expect(entry.querySelector('.aside-history-time').getAttribute('title')).toBe(aside.created_at);
  expect(entry.querySelector('.aside-history-status').textContent).toBe('pending');
});

it('links origin_conv_id back to the source conversation', async () => {
  const el = await mountOpen();
  const link = document.querySelector('.aside-history-entry a.aside-history-origin');
  expect(link).not.toBeNull();
  expect(link.getAttribute('data-conv-id')).toBe('conv-1');
  // app.js's shared conversation-link interceptor routes plain clicks on
  // `a.conversation-link` into the selected conversation (#2318 pattern).
  expect(link.getAttribute('href')).toBe('?conv=conv-1');
});

it('links fork_conv_id for already-forked asides', async () => {
  stubFetch([
    {
      ...aside,
      status: 'forked',
      fork_conv_id: 'conv-forked',
      resolved_at: '2026-10-01T01:00:00Z',
    },
  ]);
  const el = await mountOpen();
  const link = document.querySelector('.aside-history-entry a.aside-history-forked');
  expect(link).not.toBeNull();
  expect(link.getAttribute('data-conv-id')).toBe('conv-forked');
  expect(link.getAttribute('href')).toBe('?conv=conv-forked');
  // Forked is terminal: no Answer/Fork controls remain.
  expect(document.querySelector('.aside-history-actions')).toBeNull();
});

it('shows the recorded answer on answered entries', async () => {
  stubFetch([{ ...aside, status: 'answered', answer: 'Yes, file a stub.' }]);
  const el = await mountOpen();
  expect(document.querySelector('.aside-history-status').textContent).toBe('answered');
  expect(document.querySelector('.aside-history-answer').textContent).toContain('Yes, file a stub.');
  expect(document.querySelector('.aside-history-actions')).toBeNull();
});

it('answers a tucked aside retroactively from the history view', async () => {
  stubFetch([{ ...aside, status: 'tucked' }]);
  const el = await mountOpen();
  document.querySelector('.aside-history-btn-answer').click();
  await el.updateComplete;
  const input = document.querySelector('.aside-history-answer-form input');
  input.value = 'On reflection, yes.';
  input.dispatchEvent(new Event('input'));
  await el.updateComplete;
  document.querySelector('.aside-history-answer-form').dispatchEvent(new Event('submit', { cancelable: true }));
  await vi.waitFor(() =>
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/asides/asid_1/answer',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ answer: 'On reflection, yes.' }) }),
    ),
  );
});

it('forks a dismissed aside and offers a one-click navigation action', async () => {
  stubFetch([{ ...aside, status: 'dismissed' }]);
  fetchMock = vi.fn((url) =>
    Promise.resolve(
      String(url).includes('/fork')
        ? json({ ok: true, aside: { ...aside, status: 'forked', fork_conv_id: 'conv-new' }, target_conv_id: 'conv-new', error: null })
        : json({ asides: [{ ...aside, status: 'dismissed' }], snoozed: false }),
    ),
  );
  vi.stubGlobal('fetch', fetchMock);
  // toast.js no-ops without the app's #toast-container.
  const container = document.createElement('div');
  container.id = 'toast-container';
  document.body.append(container);

  const el = await mountOpen();
  document.querySelector('.aside-history-btn-fork').click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_1/fork', expect.objectContaining({ method: 'POST' })));
  await vi.waitFor(() => expect(document.querySelector('.toast')).not.toBeNull());
  const action = document.querySelector('.toast a.conversation-link');
  expect(action).not.toBeNull();
  expect(action.textContent).toContain('Open');
  expect(action.getAttribute('data-conv-id')).toBe('conv-new');
  // The entry flips to forked in place and offers the forked-session link.
  await vi.waitFor(() => expect(document.querySelector('.aside-history-status').textContent).toBe('forked'));
  expect(document.querySelector('.aside-history-forked')?.getAttribute('data-conv-id')).toBe('conv-new');
});

it('status filter refetches with the selected status', async () => {
  const el = await mountOpen();
  const select = document.querySelector('.aside-history-filter');
  select.value = 'tucked';
  select.dispatchEvent(new Event('change'));
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides?status=tucked', expect.anything()));
});

it('aside-resolved push updates the entry status in place, keeping history', async () => {
  const el = await mountOpen();
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: aside.id, status: 'answered' } }));
  await el.updateComplete;
  // History keeps the entry — it is the record of what happened.
  expect(document.querySelector('.aside-history-entry')).not.toBeNull();
  expect(document.querySelector('.aside-history-status').textContent).toBe('answered');
  // ...and a resolved entry no longer offers Answer/Fork.
  expect(document.querySelector('.aside-history-actions')).toBeNull();
});

it('aside-created push prepends without refetching', async () => {
  const el = await mountOpen();
  const callsBefore = fetchMock.mock.calls.length;
  window.dispatchEvent(
    new CustomEvent('aside-created', { detail: { aside: { ...aside, id: 'asid_2', topic: 'pen plotter' } } }),
  );
  await el.updateComplete;
  const topics = [...document.querySelectorAll('.aside-history-topic')].map((n) => n.textContent);
  expect(topics).toEqual(['pen plotter', 'stochastic foraging']);
  expect(fetchMock.mock.calls.length).toBe(callsBefore);
});

it('ws-connected re-seeds the open panel', async () => {
  const el = await mountOpen();
  const callsBefore = fetchMock.mock.calls.length;
  window.dispatchEvent(new CustomEvent('ws-connected'));
  await vi.waitFor(() => expect(fetchMock.mock.calls.length).toBe(callsBefore + 1));
});

it('an outside click closes the panel', async () => {
  const el = await mountOpen();
  // The document-level close listener registers on the next frame.
  await new Promise((resolve) => requestAnimationFrame(resolve));
  document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  await el.updateComplete;
  expect(el.querySelector('.aside-history-btn').getAttribute('aria-expanded')).toBe('false');
});

it('shows an empty state when there are no asides', async () => {
  stubFetch([]);
  const el = document.createElement('aside-history');
  document.body.append(el);
  await el.updateComplete;
  el.querySelector('.aside-history-btn').click();
  await el.updateComplete;
  // The empty div appears immediately with the loading text; wait for the
  // settled state so the assertion doesn't race the fetch.
  await vi.waitFor(() => expect(document.querySelector('.aside-history-empty')?.textContent).toContain('No asides yet.'));
  expect(document.querySelector('.aside-history-empty').textContent).toContain('No asides yet.');
});

it('the margin tray behavior is untouched: no pending asides renders nothing', async () => {
  // Regression guard for the acceptance criterion: the history surface must
  // not force the tray to render. The tray seeds from the same endpoint and
  // hides resolved asides; this test pins that a resolved-only history does
  // not leak into a tray element.
  stubFetch([{ ...aside, status: 'tucked' }]);
  const el = await mountOpen();
  expect(document.querySelector('.aside-history-entry')).not.toBeNull();
  // No <aside-tray> was created by opening the history panel.
  expect(document.querySelector('aside-tray')).toBeNull();
});