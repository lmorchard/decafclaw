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

/** A minimal section envelope for detail-row fixtures. */
const section = (overrides = {}) => ({
  name: 'probe',
  status: 'ok',
  attention_count: 0,
  summary: '',
  pointers: [],
  data: {},
  error: null,
  duration_ms: 0,
  collected_at: '2026-12-09T07:00:00+00:00',
  ...overrides,
});

async function mountWithSections(sections) {
  fetchMock.mockResolvedValue(json(snapshot({ sections })));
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
  // Known sections render human titles; the raw name stays as a tooltip.
  expect(panel.textContent).toContain('Vault Cadence');
  expect(panel.textContent).toContain('3 unprocessed journal entries');
  expect(panel.textContent).toContain('FAULT');
  expect(panel.textContent).toContain('TimeoutError');
});

it('gives known sections readable titles and human status tooltips', async () => {
  const el = await mount();
  await open(el);
  const names = [...document.querySelectorAll('.mise-section-name')];
  expect(names.map((n) => n.textContent)).toEqual(['Vault Cadence', 'Schedules']);
  expect(names[0].getAttribute('title')).toBe('vault_cadence');
  const chips = [...document.querySelectorAll('.mise-status-chip')];
  expect(chips[0].getAttribute('title')).toMatch(/ready|overdue/i);
  expect(chips[1].getAttribute('title')).toMatch(/failed/i);
});

it('keeps the raw name for sections without a known title', async () => {
  const el = await mountWithSections([section({ name: 'email', status: 'ripe', summary: '3 unread' })]);
  await open(el);
  const name = document.querySelector('.mise-section-name');
  expect(name.textContent).toBe('email');
  expect(name.getAttribute('title')).toBe('email');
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
  expect(panel.textContent).toContain('Vault Cadence');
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

// -- Detail rows (#2449) ------------------------------------------------------

it('shows Tier-1 detail rows for a ripe newsletter without a toggle', async () => {
  const el = await mountWithSections([section({
    name: 'newsletter',
    status: 'ripe',
    attention_count: 2,
    data: {
      tier1_items: [
        { section: 'On the Bench', item: 'Draft the winter release notes' },
        { section: 'Needs review', item: 'Fix the backup alert' },
      ],
    },
  })]);
  await open(el);
  const rows = [...document.querySelectorAll('.mise-detail-row')].map((r) => r.textContent.trim());
  expect(rows.some((t) => t.includes('winter release notes'))).toBe(true);
  expect(rows.some((t) => t.includes('backup alert'))).toBe(true);
  // Ripe details are already visible — the toggle only offers to hide them.
  expect(document.querySelector('.mise-details-toggle')?.textContent).toContain('Hide details');
});

it('tolerates plain-string tier1 items and a missing data dict', async () => {
  const el = await mountWithSections([
    section({ name: 'newsletter', status: 'ripe', data: { tier1_items: ['Ship the docs refresh'] } }),
    section({ name: 'no_data' }),
  ]);
  await open(el);
  const rows = [...document.querySelectorAll('.mise-detail-row')].map((r) => r.textContent.trim());
  expect(rows.some((t) => t.includes('Ship the docs refresh'))).toBe(true);
});

it('renders faulted schedule rows with error reasons and conv links', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'fault',
    attention_count: 1,
    data: {
      recent_faults: [
        { schedule: 'dream', conv_id: 'conv-42', errors: ['TimeoutError: probe timed out after 5s'] },
      ],
    },
  })]);
  await open(el);
  const row = document.querySelector('.mise-detail-row');
  expect(row.textContent).toContain('dream');
  expect(row.textContent).toContain('TimeoutError');
  const link = row.querySelector('a');
  expect(link).not.toBeNull();
  expect(link.getAttribute('href')).toBe('?conv=conv-42');
  const nav = vi.fn();
  el.addEventListener('navigate-conversation', nav);
  link.click();
  expect(nav).toHaveBeenCalledWith(expect.objectContaining({ detail: { convId: 'conv-42' } }));
  // Handing off closes the panel, like the pointer links.
  expect(el._open).toBe(false);
  await el.updateComplete;
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('renders post-newsletter fault rows with conv links', async () => {
  const el = await mountWithSections([section({
    name: 'newsletter',
    status: 'fault',
    attention_count: 1,
    data: {
      post_newsletter_faults: [
        { skill_name: 'garden', conv_id: 'conv-7', has_error: true, degraded: false },
      ],
    },
  })]);
  await open(el);
  const row = document.querySelector('.mise-detail-row');
  expect(row.textContent).toContain('garden');
  const link = row.querySelector('a');
  expect(link.getAttribute('href')).toBe('?conv=conv-7');
});

it('lists due schedule names as a detail row', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'ripe',
    attention_count: 2,
    data: { due: ['dream', 'garden'] },
  })]);
  await open(el);
  const row = document.querySelector('.mise-detail-row');
  expect(row.textContent).toContain('dream');
  expect(row.textContent).toContain('garden');
});

it('renders background job rows with command, status, and conv link', async () => {
  const el = await mountWithSections([section({
    name: 'resources',
    status: 'ripe',
    attention_count: 1,
    data: {
      background_jobs: [
        { job_id: 'j1', status: 'running', command: 'make test', conv_id: 'conv-9' },
        { job_id: 'j2', status: 'error', command: 'make check', conv_id: '' },
      ],
    },
  })]);
  await open(el);
  const rows = [...document.querySelectorAll('.mise-detail-row')];
  expect(rows[0].textContent).toContain('make test');
  expect(rows[0].querySelector('a').getAttribute('href')).toBe('?conv=conv-9');
  // An error job is marked, and without a conv_id it stays plain text.
  expect(rows[1].textContent).toContain('make check');
  expect(rows[1].querySelector('a')).toBeNull();
  expect(rows[1].classList.contains('mise-detail-fault')).toBe(true);
});

it('collapses scavenger lease details behind a toggle for waiting sections', async () => {
  const el = await mountWithSections([section({
    name: 'scavenger',
    status: 'waiting',
    data: { leased_hosts: ['scavenger-1'], active_env_ids: ['env-7'] },
  })]);
  await open(el);
  // Waiting details start collapsed.
  expect(document.querySelector('.mise-detail-row')).toBeNull();
  const toggle = document.querySelector('.mise-details-toggle');
  expect(toggle.textContent).toContain('1');
  toggle.click();
  await el.updateComplete;
  const row = document.querySelector('.mise-detail-row');
  expect(row.textContent).toContain('scavenger-1');
  expect(row.textContent).toContain('env-7');
  // And back down again.
  document.querySelector('.mise-details-toggle').click();
  await el.updateComplete;
  expect(document.querySelector('.mise-detail-row')).toBeNull();
});

it('renders upcoming wake titles and times behind a toggle', async () => {
  const fireAt = new Date(Date.now() + 3600 * 1000).toISOString();
  const el = await mountWithSections([section({
    name: 'temporal',
    status: 'ok',
    data: { upcoming_wakes: [{ title: 'Standup prep', fire_at: fireAt, conv_id: 'conv-3' }] },
  })]);
  await open(el);
  document.querySelector('.mise-details-toggle').click();
  await el.updateComplete;
  const row = document.querySelector('.mise-detail-row');
  expect(row.textContent).toContain('Standup prep');
  expect(row.textContent).toMatch(/\d{1,2}:\d{2}/);
});

it('bounds detail rows at four and notes the remainder', async () => {
  const items = Array.from({ length: 6 }, (_, i) => ({ section: 'On the Bench', item: `Item ${i + 1}` }));
  const el = await mountWithSections([section({
    name: 'newsletter', status: 'ripe', data: { tier1_items: items },
  })]);
  await open(el);
  const rows = [...document.querySelectorAll('.mise-detail-row')];
  expect(rows).toHaveLength(4);
  expect(document.querySelector('.mise-panel').textContent).toContain('+2 more');
});

it('leaves modified clicks on conv detail links to the browser', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'fault',
    data: { recent_faults: [{ schedule: 'dream', conv_id: 'conv-42', errors: [] }] },
  })]);
  await open(el);
  const link = document.querySelector('.mise-detail-row a');
  // Same jsdom navigation noise as the pointer test: drop the href.
  link.removeAttribute('href');
  const nav = vi.fn();
  el.addEventListener('navigate-conversation', nav);
  link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, metaKey: true }));
  await el.updateComplete;
  expect(nav).not.toHaveBeenCalled();
  expect(el._open).toBe(true);
  expect(document.querySelector('.mise-panel')).toBeTruthy();
});

// -- "Talk to Moka" dispatch (#2515) -------------------------------------------

// The dispatch hands a structured payload to the agent via a `talk-to-moka`
// event; app.js routes it to the Home/Lobby conversation. Collect it at both
// levels, like listenNavigation: app.js hears document-level events.
function listenTalk(el) {
  const seen = { element: [], document: [] };
  const elTalk = (e) => seen.element.push(e.detail);
  const docTalk = (e) => seen.document.push(e.detail);
  el.addEventListener('talk-to-moka', elTalk);
  document.addEventListener('talk-to-moka', docTalk);
  return {
    seen,
    stop() {
      el.removeEventListener('talk-to-moka', elTalk);
      document.removeEventListener('talk-to-moka', docTalk);
    },
  };
}

it('renders an Ask agent button on each section header and dispatches the full section payload', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'fault',
    attention_count: 5,
    summary: '12 enabled · 0 due · 5 fault runs/24h',
    data: {
      recent_faults: [
        { schedule: 'improvement-triage', conv_id: 'conv-42', errors: ['command denied'] },
        { schedule: 'kindle', conv_id: 'conv-7', errors: ['Kindle session expired'] },
      ],
    },
  })]);
  await open(el);
  const btn = document.querySelector('.mise-section-header .mise-talk-btn');
  expect(btn).toBeTruthy();
  expect(btn.textContent).toBe('Ask agent');
  expect(btn.getAttribute('aria-label')).toBe('Ask agent about this section');
  const talk = listenTalk(el);
  btn.click();
  talk.stop();
  // Both the element and document hear it: app.js consumes the event from
  // document, the sidebar listens on the element.
  expect(talk.seen.element).toHaveLength(1);
  expect(talk.seen.document).toHaveLength(1);
  const text = talk.seen.element[0].text;
  // Raw material, not a question: section, status, attention count, every
  // row with its conv pointer.
  expect(text).toContain('mise-check: schedules');
  expect(text).toContain('status: fault');
  expect(text).toContain('attention 5');
  expect(text).toContain('improvement-triage');
  expect(text).toContain('pointer: conv://conv-42');
  expect(text).toContain('Kindle session expired');
  expect(text).toContain('conv://conv-7');
  // Handing off closes the panel, like the pointer links.
  expect(el._open).toBe(false);
  await el.updateComplete;
  expect(document.querySelector('.mise-panel')).toBeNull();
});

it('section payload carries rows beyond the visible cap', async () => {
  const items = Array.from({ length: 6 }, (_, i) => ({ section: 'S', item: `Item ${i + 1}` }));
  const el = await mountWithSections([section({
    name: 'newsletter', status: 'ripe', data: { tier1_items: items },
  })]);
  await open(el);
  // The panel only shows four rows …
  expect(document.querySelector('.mise-panel').textContent).toContain('+2 more');
  const talk = listenTalk(el);
  document.querySelector('.mise-section-header .mise-talk-btn').click();
  talk.stop();
  // … but the dispatch carries all of them — no hidden-fault blindness.
  const text = talk.seen.element[0].text;
  expect(text).toContain('Item 5');
  expect(text).toContain('Item 6');
});

it('fault detail rows carry a row-level Ask agent button sending just that row', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'fault',
    data: {
      recent_faults: [
        { schedule: 'dream', conv_id: 'conv-42', errors: ['TimeoutError: probe timed out after 5s'] },
        { schedule: 'kindle', conv_id: 'conv-7', errors: ['session expired'] },
      ],
    },
  })]);
  await open(el);
  const rowButtons = [...document.querySelectorAll('.mise-detail-actionable .mise-talk-btn')];
  expect(rowButtons).toHaveLength(2);
  expect(rowButtons[0].textContent).toBe('Ask agent');
  expect(rowButtons[0].getAttribute('aria-label')).toBe('Ask agent about this fault');
  const talk = listenTalk(el);
  rowButtons[1].click();
  talk.stop();
  const text = talk.seen.element[0].text;
  expect(text).toContain('mise-check: schedules');
  expect(text).toContain('kindle');
  expect(text).toContain('pointer: conv://conv-7');
  // Row-level dispatch sends just that fault's row — the other fault stays out.
  expect(text).not.toContain('dream');
  expect(text).not.toContain('conv-42');
  expect(el._open).toBe(false);
});

it('gives non-fault detail rows no row-level button', async () => {
  const el = await mountWithSections([section({
    name: 'schedules',
    status: 'ripe',
    attention_count: 2,
    data: { due: ['dream', 'garden'] },
  })]);
  await open(el);
  expect(document.querySelector('.mise-details .mise-talk-btn')).toBeNull();
  // The section header still offers the section-level dispatch.
  expect(document.querySelector('.mise-section-header .mise-talk-btn')).toBeTruthy();
});
