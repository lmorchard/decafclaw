import { afterEach, describe, expect, it, vi } from 'vitest';

await import('./tags-sidebar.js');

// /api/vault/tags returns vault-relative paths that keep `.md`
// (collect_all_tags in src/decafclaw/tags.py), including journal files.
const TAGS = [
  { tag: 'alpha', count: 3, pages: ['agent/pages/one.md', 'agent/pages/two.md', 'agent/journal/2026/2026-10-05.md'] },
  { tag: 'beta', count: 1, pages: ['agent/pages/three.md'] },
];

const jsonResponse = (body) => ({
  ok: true,
  status: 200,
  statusText: 'OK',
  json: async () => body,
});

async function mount() {
  vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ tags: TAGS })));
  const sidebar = /** @type {any} */ (document.createElement('tags-sidebar'));
  document.body.append(sidebar);
  sidebar.active = true;
  await sidebar.updateComplete;
  await vi.waitFor(() => expect(sidebar.querySelectorAll('.wiki-item').length).toBe(2));
  return sidebar;
}

/** @param {any} sidebar @param {string} tag */
async function selectTag(sidebar, tag) {
  const row = [...sidebar.querySelectorAll('.wiki-item')]
    .find(el => el.getAttribute('title') === tag);
  row.click();
  await sidebar.updateComplete;
}

/** @param {any} sidebar */
async function clearSelection(sidebar) {
  /** @type {HTMLButtonElement} */ (sidebar.querySelector('.vault-breadcrumb-segment')).click();
  await sidebar.updateComplete;
}

/** @param {any} sidebar */
function activeTitles(sidebar) {
  return [...sidebar.querySelectorAll('.wiki-item.active')].map(el => el.getAttribute('title'));
}

describe('tags-sidebar open-page highlight', () => {
  afterEach(() => {
    document.body.innerHTML = '';
    vi.unstubAllGlobals();
  });

  it('marks only the row for the open page as active', async () => {
    const sidebar = await mount();
    sidebar.openPage = 'agent/pages/two.md';
    await selectTag(sidebar, 'alpha');

    expect(activeTitles(sidebar)).toEqual(['agent/pages/two.md']);
    const other = sidebar.querySelector('.wiki-item[title="agent/pages/one.md"]');
    expect(other.classList.contains('active')).toBe(false);
    expect(other.classList.contains('conv-item')).toBe(true);
  });

  it('updates the highlight when the open page changes while a list is shown', async () => {
    const sidebar = await mount();
    await selectTag(sidebar, 'alpha');
    expect(activeTitles(sidebar)).toEqual([]);

    sidebar.openPage = 'agent/pages/one.md';
    await sidebar.updateComplete;
    expect(activeTitles(sidebar)).toEqual(['agent/pages/one.md']);

    sidebar.openPage = null;
    await sidebar.updateComplete;
    expect(activeTitles(sidebar)).toEqual([]);
  });

  it('keeps the open page across clearing and switching the selected tag', async () => {
    const sidebar = await mount();
    sidebar.openPage = 'agent/pages/two.md';
    await selectTag(sidebar, 'alpha');
    expect(activeTitles(sidebar)).toEqual(['agent/pages/two.md']);

    await clearSelection(sidebar);
    // The tag list itself never shows a page highlight.
    expect(activeTitles(sidebar)).toEqual([]);

    await selectTag(sidebar, 'beta');
    expect(activeTitles(sidebar)).toEqual([]);

    await clearSelection(sidebar);
    await selectTag(sidebar, 'alpha');
    expect(activeTitles(sidebar)).toEqual(['agent/pages/two.md']);
  });
});

describe('tags-sidebar open-page path formats', () => {
  afterEach(() => {
    document.body.innerHTML = '';
    vi.unstubAllGlobals();
  });

  it('highlights a .md row when the open page is extensionless', async () => {
    // Vault tab, wiki-links, ?vault= URLs, and the agent open pages by
    // extensionless path (http_server uses rel.with_suffix("")).
    const sidebar = await mount();
    sidebar.openPage = 'agent/pages/two';
    await selectTag(sidebar, 'alpha');
    expect(activeTitles(sidebar)).toEqual(['agent/pages/two.md']);

    sidebar.openPage = 'agent/journal/2026/2026-10-05';
    await sidebar.updateComplete;
    expect(activeTitles(sidebar)).toEqual(['agent/journal/2026/2026-10-05.md']);
  });

  it('does not match a page whose name only shares a prefix', async () => {
    const sidebar = await mount();
    sidebar.openPage = 'agent/pages/tw';
    await selectTag(sidebar, 'alpha');
    expect(activeTitles(sidebar)).toEqual([]);
  });

  it('opens the extensionless path from a Tags-row click (#949)', async () => {
    const sidebar = await mount();
    // Every opener must send the same form the Vault list and page reads
    // use (extensionless), so `?vault=` URLs carry no `.md` and the Vault
    // sidebar's exact comparison highlights the row. app.js handles
    // wiki-open by calling navigateToPageFolder(page), which
    // conversation-sidebar forwards as openPage. Mirror that here.
    /** @type {any[]} */
    const events = [];
    sidebar.addEventListener('wiki-open', (/** @type {CustomEvent} */ e) => {
      events.push(e.detail);
      sidebar.openPage = e.detail.page;
    });
    await selectTag(sidebar, 'alpha');
    sidebar.querySelector('.wiki-item[title="agent/pages/one.md"]').click();
    await sidebar.updateComplete;
    // `fromTags` lets app.js keep the sidebar on the Tags tab (#949).
    expect(events).toEqual([{ page: 'agent/pages/one', fromTags: true }]);
    expect(sidebar.openPage).toBe('agent/pages/one');
    expect(activeTitles(sidebar)).toEqual(['agent/pages/one.md']);
  });
});

describe('conversation-sidebar forwards the open page to tags-sidebar', () => {
  afterEach(() => {
    document.body.innerHTML = '';
    vi.unstubAllGlobals();
  });

  /** @param {any} sidebar */
  async function mountSidebar(sidebar) {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ tags: [], pages: [], folders: [] })));
    await import('./conversation-sidebar.js');
    document.body.append(sidebar);
    await sidebar.updateComplete;
    return sidebar;
  }

  /** The rendered section select mirrors the sidebar tab state. */
  /** @param {any} sidebar */
  function sectionValue(sidebar) {
    return /** @type {HTMLSelectElement} */ (sidebar.querySelector('.sidebar-section-select')).value;
  }

  it('sets the page on navigateToPageFolder and clears it on clearOpenPage', async () => {
    const sidebar = /** @type {any} */ (await mountSidebar(
      document.createElement('conversation-sidebar')));
    const tags = /** @type {any} */ (sidebar.querySelector('tags-sidebar'));

    sidebar.navigateToPageFolder('agent/pages/two.md');
    expect(tags.openPage).toBe('agent/pages/two.md');

    sidebar.clearOpenPage();
    expect(tags.openPage).toBe(null);
  });

  it('navigateToPageFolder switches the sidebar to the wiki tab', async () => {
    const sidebar = /** @type {any} */ (await mountSidebar(
      document.createElement('conversation-sidebar')));
    const tags = /** @type {any} */ (sidebar.querySelector('tags-sidebar'));
    const vault = /** @type {any} */ (sidebar.querySelector('vault-sidebar'));

    expect(sectionValue(sidebar)).toBe('conversations');
    sidebar.navigateToPageFolder('agent/pages/two');
    await sidebar.updateComplete;
    expect(sectionValue(sidebar)).toBe('wiki');
    expect(tags.openPage).toBe('agent/pages/two');
    expect(vault._openWikiPage).toBe('agent/pages/two');
  });

  it('setOpenPage syncs both wikis without moving the tab (#949)', async () => {
    const sidebar = /** @type {any} */ (await mountSidebar(
      document.createElement('conversation-sidebar')));
    const tags = /** @type {any} */ (sidebar.querySelector('tags-sidebar'));
    const vault = /** @type {any} */ (sidebar.querySelector('vault-sidebar'));

    // Opening from the Tags tab must not yank the sidebar to Vault: the
    // highlight updates in place while the user stays on Tags.
    sidebar.setOpenPage('agent/pages/two');
    await sidebar.updateComplete;
    expect(sectionValue(sidebar)).toBe('conversations');
    expect(tags.openPage).toBe('agent/pages/two');
    expect(vault._openWikiPage).toBe('agent/pages/two');
  });
});
