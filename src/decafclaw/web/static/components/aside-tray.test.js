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

it('fork creates a dedicated session and offers a one-click navigation action', async () => {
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
  await vi.waitFor(() => expect(document.querySelector('.toast')).not.toBeNull());
  // The toast carries a clickable conversation link (#2668): app.js's shared
  // conversation-link interceptor routes a plain click into the forked
  // session, so the user can jump without focus being yanked away.
  const action = document.querySelector('.toast a.conversation-link');
  expect(action).not.toBeNull();
  expect(action.textContent).toContain('Open');
  expect(action.getAttribute('data-conv-id')).toBe('conv-new');
  expect(action.getAttribute('href')).toBe('?conv=conv-new');
});

// -- Ambient connection embers (#2153) -------------------------------------------

const ember = {
  id: 'asid_e1',
  topic: 'Jane Doe',
  prompt: 'Browsing Jane Doe today touches Jane Doe, who has a people card in your vault. Worth a glance before you move on.',
  origin_conv_id: '',
  created_at: '2026-10-01T00:00:00Z',
  status: 'pending',
  resolved_at: null,
  answer: null,
  fork_conv_id: null,
  kind: 'ember',
  ember_kind: 'person',
  entity: 'Jane Doe',
  source: 'people-card',
  tab_url: 'https://example.org/jane',
  tab_title: 'Jane Doe today',
};

async function mountWith(records) {
  fetchMock = vi.fn((url) =>
    Promise.resolve(String(url).includes('/api/asides') && !String(url).includes('/asides/') ? json({ asides: records, snoozed: false }) : json({ ok: true })),
  );
  vi.stubGlobal('fetch', fetchMock);
  const el = document.createElement('aside-tray');
  document.body.append(el);
  await el.updateComplete;
  await vi.waitFor(() => expect(el._asides.length).toBe(records.length));
  return el;
}

it('renders ambient embers as quiet pills, not cards', async () => {
  const el = await mountWith([ember]);
  const pill = el.querySelector('.ember-pill');
  expect(pill).not.toBeNull();
  expect(pill.textContent).toContain('Jane Doe');
  expect(pill.textContent).toContain('👤');
  // Quiet by default: no resonance card is shown until the pill is clicked.
  expect(el.querySelector('.ember-card')).toBeNull();
});

it('clicking an ember pill opens the resonance card with 1-turn actions', async () => {
  const el = await mountWith([ember]);
  el.querySelector('.ember-pill').click();
  await el.updateComplete;
  const card = el.querySelector('.ember-card');
  expect(card).not.toBeNull();
  expect(card.textContent).toContain('people card in your vault');
  const labels = [...card.querySelectorAll('button')].map((b) => b.textContent.trim());
  expect(labels).toContain('Stash');
  expect(labels).toContain('Discuss');
  expect(labels).toContain('Dismiss');
});

it('stash appends the connection to the journal and closes the ember', async () => {
  const el = await mountWith([ember]);
  el.querySelector('.ember-pill').click();
  await el.updateComplete;
  const stashBtn = [...el.querySelectorAll('.ember-card button')].find((b) => b.textContent.trim() === 'Stash');
  stashBtn.click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_e1/stash', expect.objectContaining({ method: 'POST' })));
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: ember.id, status: 'stashed' } }));
  await el.updateComplete;
  expect(el.querySelector('.ember-pill')).toBeNull();
});

it('discuss seeds a dedicated session through the fork endpoint', async () => {
  const el = await mountWith([ember]);
  el.querySelector('.ember-pill').click();
  await el.updateComplete;
  const discussBtn = [...el.querySelectorAll('.ember-card button')].find((b) => b.textContent.trim() === 'Discuss');
  discussBtn.click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_e1/fork', expect.objectContaining({ method: 'POST' })));
});

it('dismiss closes the ember', async () => {
  const el = await mountWith([ember]);
  el.querySelector('.ember-pill').click();
  await el.updateComplete;
  const dismissBtn = [...el.querySelectorAll('.ember-card button')].find((b) => b.textContent.trim() === 'Dismiss');
  dismissBtn.click();
  await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/asides/asid_e1/dismiss', expect.objectContaining({ method: 'POST' })));
});

it('unclicked embers evaporate on the resolved push without refetching', async () => {
  const el = await mountWith([ember]);
  const callsBefore = fetchMock.mock.calls.length;
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: ember.id, status: 'evaporated' } }));
  await el.updateComplete;
  expect(el.querySelector('.ember-pill')).toBeNull();
  expect(fetchMock.mock.calls.length).toBe(callsBefore);
});

it('adds pushed embers without refetching', async () => {
  const el = await mountWith([]);
  window.dispatchEvent(new CustomEvent('aside-created', { detail: { aside: ember } }));
  await el.updateComplete;
  expect(el.querySelector('.ember-pill')?.textContent).toContain('Jane Doe');
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

// -- Snooze toggle and state sync (#2669) ------------------------------------------

function snoozeMock() {
  fetchMock = vi.fn((url, opts) => {
    if (String(url).includes('/snooze')) {
      const body = JSON.parse(String(opts.body));
      const until = body.seconds > 0 ? Date.now() / 1000 + body.seconds : Date.now() / 1000;
      return Promise.resolve(json({ ok: true, snooze_until: until }));
    }
    return Promise.resolve(json({ asides: [aside], snoozed: false }));
  });
  vi.stubGlobal('fetch', fetchMock);
}

it('snooze button toggles: an hour of quiet, then unsnooze with seconds 0', async () => {
  snoozeMock();
  const el = await mount();
  const btn = el.querySelector('.aside-tray-snooze');
  expect(btn.textContent.trim()).toBe('Snooze');
  btn.click();
  await vi.waitFor(() => expect(el._snoozed).toBe(true));
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/asides/snooze',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ seconds: 3600 }) }),
  );
  await vi.waitFor(() => expect(btn.textContent.trim()).toBe('Unsnooze'));
  btn.click();
  await vi.waitFor(() => expect(el._snoozed).toBe(false));
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/asides/snooze',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ seconds: 0 }) }),
  );
  await vi.waitFor(() => expect(btn.textContent.trim()).toBe('Snooze'));
});

it('reflects snooze state pushed from another tab, including unsnooze', async () => {
  const el = await mount();
  window.dispatchEvent(new CustomEvent('aside-snoozed', { detail: { snooze_until: Date.now() / 1000 + 3600 } }));
  await el.updateComplete;
  expect(el._snoozed).toBe(true);
  expect(el.querySelector('.aside-tray-snooze').textContent.trim()).toBe('Unsnooze');
  // Unsnooze from another tab posts seconds: 0 — the past timestamp must win.
  window.dispatchEvent(new CustomEvent('aside-snoozed', { detail: { snooze_until: Date.now() / 1000 - 5 } }));
  await el.updateComplete;
  expect(el._snoozed).toBe(false);
  expect(el.querySelector('.aside-tray-snooze').textContent.trim()).toBe('Snooze');
});

it('shows the active snooze after a reload', async () => {
  fetchMock = vi.fn((url) =>
    Promise.resolve(
      String(url).includes('/api/asides') && !String(url).includes('/asides/')
        ? json({ asides: [aside], snoozed: true })
        : json({ ok: true }),
    ),
  );
  vi.stubGlobal('fetch', fetchMock);
  const el = await mount();
  expect(el._snoozed).toBe(true);
  expect(el.querySelector('.aside-tray-snooze').textContent.trim()).toBe('Unsnooze');
});

it('unsnooze is reachable with zero pending cards', async () => {
  // The render guard keeps the header alive while snoozed, so the user can
  // always end the quiet period early even when nothing is pending (#2669).
  fetchMock = vi.fn((url) =>
    Promise.resolve(
      String(url).includes('/api/asides') && !String(url).includes('/asides/')
        ? json({ asides: [], snoozed: true })
        : json({ ok: true, snooze_until: Date.now() / 1000 }),
    ),
  );
  vi.stubGlobal('fetch', fetchMock);
  const el = document.createElement('aside-tray');
  document.body.append(el);
  await el.updateComplete;
  await vi.waitFor(() => expect(el._snoozed).toBe(true));
  const btn = el.querySelector('.aside-tray-snooze');
  expect(btn).not.toBeNull();
  expect(el.querySelector('.aside-card')).toBeNull();
  expect(btn.textContent.trim()).toBe('Unsnooze');
  btn.click();
  await vi.waitFor(() =>
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/asides/snooze',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ seconds: 0 }) }),
    ),
  );
  await vi.waitFor(() => expect(el._snoozed).toBe(false));
  await el.updateComplete;
  // Unsnoozed with zero cards: the guard collapses the tray entirely.
  expect(el.querySelector('.aside-tray-snooze')).toBeNull();
});

it('clears the snooze label when the deadline passes while the tab stays open', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    snoozeMock();
    const el = await mount();
    expect(el._snoozed).toBe(false);
    el.querySelector('.aside-tray-snooze').click();
    await vi.waitFor(() => expect(el._snoozed).toBe(true));
    expect(el.querySelector('.aside-tray-snooze').textContent.trim()).toBe('Unsnooze');
    // The hour elapses with no push and no reload: the label flips back.
    await vi.advanceTimersByTimeAsync(3600 * 1000);
    await el.updateComplete;
    expect(el._snoozed).toBe(false);
    expect(el.querySelector('.aside-tray-snooze').textContent.trim()).toBe('Snooze');
  } finally {
    vi.useRealTimers();
  }
});

it('an aside-resolved push with status tucked removes the card', async () => {
  const el = await mount();
  window.dispatchEvent(new CustomEvent('aside-resolved', { detail: { id: aside.id, status: 'tucked' } }));
  await el.updateComplete;
  expect(el._asides).toEqual([]);
  expect(el.querySelector('.aside-card')).toBeNull();
});