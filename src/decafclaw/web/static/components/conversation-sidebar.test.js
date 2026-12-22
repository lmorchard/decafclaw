import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DefaultService } from '../lib/api-client/index.js';
import { STORAGE_KEY } from '../lib/context-provenance-preference.js';
import './conversation-sidebar.js';

vi.mock('../lib/toast.js', () => ({ showToast: vi.fn() }));

// #2519 — the conversation list inside the sidebar ensures a Home
// conversation on its first Chats render (GET /api/conversations/home).
// Stub it so these mounts make no network call.
beforeEach(() => {
  const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
  getHome.mockReset();
  getHome.mockResolvedValue({ conv_id: '' });
});

describe('conversation-sidebar section selector', () => {
  let sidebar;

  beforeEach(() => {
    vi.spyOn(DefaultService, 'bookmarksListApiBookmarksGet').mockResolvedValue({ files: [], vault: [] });
    vi.spyOn(DefaultService, 'vaultListApiVaultGet').mockResolvedValue({ pages: [], folders: [] });
    vi.spyOn(DefaultService, 'workspaceListApiWorkspaceGet').mockResolvedValue({ files: [], folders: [] });
    vi.spyOn(DefaultService, 'schedulesListApiSchedulesGet').mockResolvedValue({ schedules: [] });
    vi.spyOn(DefaultService, 'calendarEventsListApiCalendarEventsGet').mockResolvedValue({ events: [] });
    vi.spyOn(DefaultService, 'vaultTagsApiVaultTagsGet').mockResolvedValue({ tags: [] });
  });

  afterEach(() => {
    sidebar?.remove();
    vi.restoreAllMocks();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: '',
      availableModels: [],
      defaultModel: '',
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      createConversation: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('renders one section select with options in order and defaults to conversations', async () => {
    const { sidebar } = await mount();
    const selects = sidebar.querySelectorAll('select.sidebar-section-select');
    expect(selects).toHaveLength(1);

    const select = /** @type {HTMLSelectElement} */ (selects[0]);
    const options = [...select.querySelectorAll('option')].map((option) => ({
      value: option.value,
      label: option.textContent,
    }));

    expect(options).toEqual([
      { value: 'conversations', label: 'Chats' },
      { value: 'wiki', label: 'Vault' },
      { value: 'files', label: 'Files' },
      { value: 'schedules', label: 'Schedules' },
      { value: 'calendar', label: 'Calendar' },
      { value: 'tags', label: 'Tags' },
    ]);
    expect(select.value).toBe('conversations');
  });

  it('switches to wiki from the select, hides chats, shows vault, and dispatches sidebar-section-change', async () => {
    const { sidebar } = await mount();
    const handler = vi.fn();
    document.addEventListener('sidebar-section-change', handler);

    const select = /** @type {HTMLSelectElement} */ (sidebar.querySelector('.sidebar-section-select'));
    select.value = 'wiki';
    select.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;

    const vaultSidebar = /** @type {any} */ (sidebar.querySelector('vault-sidebar'));
    // The conversation list is now a child component; the sidebar hides it via
    // display:none when another section is active.
    const convList = /** @type {HTMLElement} */ (sidebar.querySelector('conversation-list'));
    expect(vaultSidebar.active).toBe(true);
    expect(vaultSidebar.getAttribute('style') || '').not.toContain('display:none');
    expect(convList.style.display).toBe('none');
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ section: 'wiki' });

    document.removeEventListener('sidebar-section-change', handler);
  });

  it('syncs the select value when switchToSchedules is called programmatically', async () => {
    const { sidebar } = await mount();

    sidebar.switchToSchedules();
    await sidebar.updateComplete;

    const select = /** @type {HTMLSelectElement} */ (sidebar.querySelector('.sidebar-section-select'));
    const schedulesSidebar = /** @type {any} */ (sidebar.querySelector('schedules-sidebar'));
    expect(select.value).toBe('schedules');
    expect(schedulesSidebar.active).toBe(true);
    expect(schedulesSidebar.getAttribute('style') || '').not.toContain('display:none');
  });

  it('renders no sidebar tab buttons', async () => {
    const { sidebar } = await mount();
    expect(sidebar.querySelectorAll('.sidebar-tab')).toHaveLength(0);
  });
});

// Temporary chat (#2799): while an ephemeral conversation is active, the
// sidebar header carries a persistent, unambiguous marker, so a person never
// mistakes the chat for a saved one. No new drawer — the existing header
// region only.
describe('conversation-sidebar ephemeral marker (#2799)', () => {
  /** @type {any} */
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    vi.restoreAllMocks();
  });

  /** @param {object} [storeOverrides] */
  async function mountWith(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: '',
      availableModels: [],
      defaultModel: '',
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      createConversation: vi.fn(),
      isEphemeral: () => false,
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('marks the header while an ephemeral conversation is active', async () => {
    const { sidebar } = await mountWith({ isEphemeral: (/** @type {string} */ id) => id === 'c1' });
    const badge = sidebar.querySelector('.sidebar-header .ephemeral-badge');
    expect(badge).toBeTruthy();
    expect(badge?.textContent).toBe('Temporary');
  });

  it('shows no marker for an ordinary conversation', async () => {
    const { sidebar } = await mountWith({ isEphemeral: () => false });
    expect(sidebar.querySelector('.sidebar-header .ephemeral-badge')).toBeFalsy();
  });

  it('the marker follows the selected conversation', async () => {
    const { sidebar, store } = await mountWith({
      currentConvId: '',
      isEphemeral: (/** @type {string} */ id) => id === 'temp1',
    });
    expect(sidebar.querySelector('.sidebar-header .ephemeral-badge')).toBeFalsy();
    store.currentConvId = 'temp1';
    store.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;
    expect(sidebar.querySelector('.sidebar-header .ephemeral-badge')?.textContent).toBe('Temporary');
  });
});

// #1407 — the model picker, context usage meter and inspector live in
// <conversation-controls>; its behavior is covered by conversation-controls.test.js.
// #2608 moved the controls element out of the sidebar into #chat-layout so
// the mobile sheet's transform can never clip its dialogs.

describe('conversation-sidebar retired shell approval controls (#1684)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: 'vertex-gemini-flash-3.8',
      availableModels: ['vertex-gemini-flash-3.8'],
      modelGroups: [{ name: 'Vertex', models: ['vertex-gemini-flash-3.8'] }],
      defaultModel: 'vertex-gemini-flash-3.8',
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      setModel: vi.fn(),
      createConversation: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('has no mode selector or shell approval panel/trigger', async () => {
    const { sidebar } = await mount();
    expect(sidebar.querySelector('#mode-select')).toBeNull();
    expect(sidebar.querySelector('shell-approval-panel')).toBeNull();
    expect(sidebar.querySelector('button.shell-approval-open-btn')).toBeNull();
  });
});

describe('conversation-sidebar collapse state', () => {
  let sidebar;

  beforeEach(() => localStorage.clear());

  afterEach(() => {
    sidebar?.remove();
    localStorage.clear();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'One' }, { conv_id: 'c2', title: 'Two' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: 'm',
      availableModels: ['m'],
      defaultModel: 'm',
      activeMode: 'default',
      availableModes: [{ name: 'default', description: 'Standard' }],
      selectConversation: vi.fn(),
      setModel: vi.fn(),
      setMode: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('stores collapse per conversation and restores it when switching back', async () => {
    const { sidebar, store } = await mount();
    expect(sidebar._collapsed).toBe(false);

    sidebar.querySelector('.collapse-btn').click();
    await sidebar.updateComplete;
    expect(sidebar._collapsed).toBe(true);
    expect(localStorage.getItem('sidebar-collapsed:c1')).toBe('true');
    expect(localStorage.getItem('sidebar-collapsed')).toBeNull();

    store.currentConvId = 'c2';
    store.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;
    expect(sidebar._collapsed).toBe(false);
    expect(sidebar.hasAttribute('collapsed')).toBe(false);

    store.currentConvId = 'c1';
    store.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;
    expect(sidebar._collapsed).toBe(true);
    expect(sidebar.hasAttribute('collapsed')).toBe(true);
  });

  it('restores the stored state when a conversation is opened in a fresh tab', async () => {
    localStorage.setItem('sidebar-collapsed:c1', 'true');

    const { sidebar } = await mount();
    expect(sidebar._collapsed).toBe(true);
    expect(sidebar.querySelector('.collapse-btn')?.title).toBe('Expand sidebar');
  });

  it('migrates the old global collapse preference to the open conversation', async () => {
    localStorage.setItem('sidebar-collapsed', 'true');

    const { sidebar } = await mount();
    expect(sidebar._collapsed).toBe(true);
    expect(localStorage.getItem('sidebar-collapsed:c1')).toBe('true');
    expect(localStorage.getItem('sidebar-collapsed')).toBeNull();
  });
});

// #1408 — the sidebar renders straight from store getters on change events;
// no reactive mirror fields remain. These pin the re-render contract: a store
// change must update the DOM even though no reactive property of the sidebar
// changed.
describe('conversation-sidebar store reads (#1408)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [
        { conv_id: 'c1', title: 'Trip planning' },
        { conv_id: 'c2', title: 'Coding' },
      ],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 45000,
      contextLimit: 100000,
      activeModel: 'vertex-gemini-flash-3.8',
      availableModels: ['vertex-gemini-flash-3.8'],
      modelGroups: [{ name: 'Vertex', models: ['vertex-gemini-flash-3.8'] }],
      defaultModel: 'vertex-gemini-flash-3.8',
      activeMode: 'default',
      availableModes: [{ name: 'default', description: 'Standard' }],
      selectConversation: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('re-renders the conversation list when the store listing changes', async () => {
    const { sidebar, store } = await mount();
    expect(sidebar.querySelectorAll('.conv-item:not(.wiki-folder-item)')).toHaveLength(2);

    store.conversations = [...store.conversations, { conv_id: 'c3', title: 'New chat' }];
    store.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;

    expect(sidebar.querySelectorAll('.conv-item:not(.wiki-folder-item)')).toHaveLength(3);
  });

  // #1407 — the context meter and model picker re-render contracts moved to
  // conversation-controls.test.js with the controls themselves.
});

describe('conversation-sidebar controls delegation (#2608)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 45000,
      contextLimit: 100000,
      activeModel: 'vertex-gemini-flash-3.8',
      availableModels: ['vertex-gemini-flash-3.8'],
      modelGroups: [{ name: 'Vertex', models: ['vertex-gemini-flash-3.8'] }],
      defaultModel: 'vertex-gemini-flash-3.8',
      selectConversation: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('no longer renders conversation-controls — #chat-layout hosts them (#2608)', async () => {
    const { sidebar } = await mount();
    // The controls (context inspector, subagent / modified-files / MCP
    // panels) moved out of the sidebar so the mobile sheet's transform
    // can never clip them; app.js wires the store into the #chat-layout
    // copy in index.html, which the browser suite exercises end to end.
    expect(sidebar.querySelector('conversation-controls')).toBeNull();
    expect(sidebar.querySelector('context-inspector')).toBeNull();
  });

  it('no longer renders a model picker or context meter', async () => {
    const { sidebar } = await mount();
    // `chat-controls` hosts the live ones; the sidebar's copies never rendered
    // in the app (#1407), so they are deleted rather than relocated.
    expect(sidebar.querySelector('model-picker')).toBeNull();
    expect(sidebar.querySelector('.model-picker')).toBeNull();
    expect(sidebar.querySelector('.context-usage')).toBeNull();
  });
});

// #2064 — tapping a session row on mobile selects the conversation behind the
// drawer. The row announces `conversation-select` so the sidebar can dismiss
// itself instead of covering the opened conversation.
describe('conversation-sidebar mobile drawer (#2064)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'One' }, { conv_id: 'c2', title: 'Two' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: '',
      availableModels: [],
      defaultModel: '',
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  it('closes the mobile drawer when a session row is tapped', async () => {
    const { sidebar, store } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    expect(sidebar.hasAttribute('mobile-open')).toBe(true);

    const rows = [...sidebar.querySelectorAll('conversation-list .conv-item')];
    const row = /** @type {HTMLElement} */ (rows.find((el) => el.textContent.includes('Two')));
    row.click();
    await sidebar.updateComplete;

    expect(store.selectConversation).toHaveBeenCalledWith('c2');
    expect(sidebar._mobileOpen).toBe(false);
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });
});

// #2609 — on phone-width viewports the open sidebar is a two-detent bottom
// sheet: detent 1 ('deck', ~58% height) is the thumb deck with the workspace
// grid, conversation tiles, and the dock footer; detent 2 ('section', ~92%)
// is the browser behind a `← Deck` header. Desktop (>= 640px) is untouched.
describe('conversation-sidebar mobile deck (#2609)', () => {
  let sidebar;

  afterEach(() => {
    sidebar?.remove();
    sidebar = null;
    localStorage.clear();
  });

  async function mount(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }, { conv_id: 'c2', title: 'Coding' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 45000,
      contextLimit: 100000,
      activeModel: 'm1',
      availableModels: ['m1', 'm2'],
      defaultModel: 'm1',
      modelGroups: [{ name: 'Models', models: ['m1', 'm2'] }],
      isBusy: false,
      isReadOnly: false,
      currentConversationTitle: 'Trip planning',
      selectConversation: vi.fn(),
      getSubagents: () => [],
      currentMessages: [],
      setModel: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      createConversation: vi.fn(),
      ...storeOverrides,
    });
    sidebar = /** @type {any} */ (document.createElement('conversation-sidebar'));
    document.body.append(sidebar);
    // jsdom's matchMedia never matches; the deck mounts on the flag the
    // real browser sets from the 639px breakpoint.
    sidebar._isMobileViewport = true;
    sidebar.store = store;
    await sidebar.updateComplete;
    return { sidebar, store };
  }

  /** @param {any} root @param {string} label */
  const pill = (root, label) =>
    [...root.querySelectorAll('.deck-workspace .deck-pill')]
      .find((b) => b.textContent.trim() === label);
  /** @param {any} root @param {string} label */
  const tile = (root, label) =>
    [...root.querySelectorAll('.deck-tiles .deck-tile')]
      .find((b) => b.textContent.includes(label));

  it('openMobile shows the deck with workspace grid, tiles, and dock footer', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;

    expect(sidebar.hasAttribute('mobile-open')).toBe(true);
    expect(sidebar._mobileDetent).toBe('deck');
    expect(sidebar.hasAttribute('mobile-detent')).toBe(false);

    const deck = sidebar.querySelector('.mobile-deck');
    expect(deck).toBeTruthy();
    const pills = [...sidebar.querySelectorAll('.deck-workspace .deck-pill')];
    expect(pills.map((b) => b.textContent.trim())).toEqual(
      ['Chats', 'Vault', 'Files', 'Schedules', 'Calendar', 'Tags'],
    );
    expect(sidebar.querySelector('.deck-tiles')).toBeTruthy();

    // Dock footer: gauges strip (active — this is the visible instance, and
    // the #2648 bars variant), Model pill, and Context % pill.
    const gauges = /** @type {any} */ (sidebar.querySelector('.dock-footer host-gauges'));
    expect(gauges).toBeTruthy();
    expect(gauges.active).toBe(true);
    expect(gauges.bars).toBe(true);
    expect(sidebar.querySelector('.dock-footer model-picker')).toBeTruthy();
    expect(sidebar.querySelector('.deck-context-pill')?.textContent.trim()).toBe('45%');

    // #2648: pills and tiles carry their card-surface classes — the CSS in
    // mobile.css paints them as flat cards instead of Pico's default buttons.
    expect(pills.every((b) => b.classList.contains('deck-pill'))).toBe(true);
    const tiles = [...sidebar.querySelectorAll('.deck-tiles .deck-tile')];
    expect(tiles.length).toBeGreaterThan(0);
    expect(tiles.every((b) => b.classList.contains('deck-tile'))).toBe(true);

    // The deck replaces the desktop header/footer rather than duplicating
    // the theme, notification, and config controls.
    expect(sidebar.querySelector('.sidebar-header')).toBeNull();
    expect(sidebar.querySelector('.sidebar-footer')).toBeNull();
  });

  it('every opening starts at the deck detent', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (pill(sidebar, 'Vault')).click();
    await sidebar.updateComplete;
    expect(sidebar._mobileDetent).toBe('section');

    sidebar.closeMobile();
    await sidebar.updateComplete;
    expect(sidebar._mobileDetent).toBe('deck');

    sidebar.openMobile();
    await sidebar.updateComplete;
    expect(sidebar._mobileDetent).toBe('deck');
    expect(sidebar.querySelector('.mobile-deck')).toBeTruthy();
  });

  it('a workspace pill expands to the section browser with a back button', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;

    const handler = vi.fn();
    document.addEventListener('sidebar-section-change', handler);
    /** @type {any} */ (pill(sidebar, 'Vault')).click();
    await sidebar.updateComplete;
    document.removeEventListener('sidebar-section-change', handler);

    expect(sidebar._mobileDetent).toBe('section');
    expect(sidebar.getAttribute('mobile-detent')).toBe('section');
    // The deck is gone; only the selected section shows.
    expect(sidebar.querySelector('.mobile-deck')).toBeNull();
    const vault = /** @type {any} */ (sidebar.querySelector('vault-sidebar'));
    expect(vault.active).toBe(true);
    expect(vault.getAttribute('style') || '').not.toContain('display:none');
    expect(/** @type {any} */ (sidebar.querySelector('conversation-list')).style.display).toBe('none');
    expect(sidebar.querySelector('.deck-section-title')?.textContent).toBe('Vault');
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ section: 'wiki' });

    // Back returns to the deck without losing the sheet.
    /** @type {any} */ (sidebar.querySelector('.deck-back-btn')).click();
    await sidebar.updateComplete;
    expect(sidebar._mobileDetent).toBe('deck');
    expect(sidebar.hasAttribute('mobile-open')).toBe(true);
    expect(sidebar.querySelector('.mobile-deck')).toBeTruthy();
  });

  it('the detent 2 header carries the deck utility controls (#2650)', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;

    /** @type {any} */ (pill(sidebar, 'Vault')).click();
    await sidebar.updateComplete;

    const header = /** @type {any} */ (sidebar.querySelector('.deck-section-header'));
    expect(header).toBeTruthy();
    expect(header.querySelector('.deck-back-btn')).toBeTruthy();
    expect(header.querySelector('.deck-section-title')?.textContent).toBe('Vault');

    // The deck header's utility controls are shared with the secondary
    // views: System & MCP, notifications, theme, Agent Config, close.
    const utils = [...header.querySelectorAll('.deck-util-btn')];
    expect(utils.some((b) => b.getAttribute('aria-label') === 'System and MCP')).toBe(true);
    expect(header.querySelector('notification-inbox')).toBeTruthy();
    expect(header.querySelector('theme-toggle')).toBeTruthy();
    expect(utils.some((b) => b.getAttribute('aria-label') === 'Agent Config')).toBe(true);

    // The shared close control dismisses the sheet from detent 2 too.
    /** @type {any} */ (header.querySelector('.mobile-close-btn')).click();
    await sidebar.updateComplete;
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });

  it('the gauges button opens the System & MCP pane', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;

    /** @type {any} */ (sidebar.querySelector('.deck-gauges-btn')).click();
    await sidebar.updateComplete;

    expect(sidebar._mobileDetent).toBe('section');
    expect(sidebar.querySelector('.deck-section-title')?.textContent).toBe('System & MCP');
    const pane = sidebar.querySelector('.deck-system-pane');
    expect(pane).toBeTruthy();
    // The pane hosts the MCP trigger, the mise inspector, the capsules
    // preference, and sign out — the controls the footer used to carry.
    expect([...pane.querySelectorAll('.deck-system-item')].some((b) => b.textContent.includes('MCP'))).toBe(true);
    expect(pane.querySelector('mise-inspector')).toBeTruthy();
    expect(pane.querySelector('.deck-capsule-toggle input')).toBeTruthy();
    expect([...pane.querySelectorAll('.deck-system-item')].some((b) => b.textContent.includes('Sign out'))).toBe(true);
  });

  it('the MCP trigger fires toggle-mcp-panel and closes the sheet', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (sidebar.querySelector('.deck-gauges-btn')).click();
    await sidebar.updateComplete;

    const handler = vi.fn();
    document.addEventListener('toggle-mcp-panel', handler);
    const mcp = [...sidebar.querySelectorAll('.deck-system-item')]
      .find((b) => b.textContent.includes('MCP'));
    /** @type {any} */ (mcp).click();
    await sidebar.updateComplete;
    document.removeEventListener('toggle-mcp-panel', handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });

  it('the capsules toggle persists and broadcasts the preference (#1563)', async () => {
    localStorage.removeItem(STORAGE_KEY);
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (sidebar.querySelector('.deck-gauges-btn')).click();
    await sidebar.updateComplete;

    const toggle = /** @type {HTMLInputElement} */ (sidebar.querySelector('.deck-capsule-toggle input'));
    expect(toggle.checked).toBe(true);
    const handler = vi.fn();
    document.addEventListener('context-provenance-preference-changed', handler);
    toggle.checked = false;
    toggle.dispatchEvent(new Event('change', { bubbles: true }));
    await sidebar.updateComplete;
    document.removeEventListener('context-provenance-preference-changed', handler);

    expect(localStorage.getItem(STORAGE_KEY)).toBe('false');
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ enabled: false });
  });

  it('conversation tiles fire their document events and close the sheet', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;

    const canvasHandler = vi.fn();
    const stopHandler = vi.fn();
    const inspectorHandler = vi.fn();
    document.addEventListener('conversation-action', canvasHandler);
    document.addEventListener('stop', stopHandler);
    document.addEventListener('toggle-context-inspector', inspectorHandler);

    /** @type {any} */ (tile(sidebar, 'Canvas')).click();
    await sidebar.updateComplete;
    expect(canvasHandler).toHaveBeenCalledTimes(1);
    expect(canvasHandler.mock.calls[0][0].detail).toEqual({ action: 'canvas' });
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);

    // Re-open for the remaining tiles.
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (tile(sidebar, 'Inspect')).click();
    await sidebar.updateComplete;
    expect(inspectorHandler).toHaveBeenCalledTimes(1);
    expect(inspectorHandler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });

    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (tile(sidebar, 'Attach')).click();
    await sidebar.updateComplete;
    // Attach delegates to the composer, which owns the file input.
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);

    document.removeEventListener('conversation-action', canvasHandler);
    document.removeEventListener('stop', stopHandler);
    document.removeEventListener('toggle-context-inspector', inspectorHandler);
  });

  it('shows the Stop tile only while busy, and it fires stop', async () => {
    const { sidebar, store } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    expect(tile(sidebar, 'Stop')).toBeUndefined();

    store.isBusy = true;
    store.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;
    const stop = /** @type {any} */ (tile(sidebar, 'Stop'));
    expect(stop).toBeTruthy();
    // The danger modifier survives the #2648 card-surface restyle.
    expect(stop.classList.contains('deck-tile-stop')).toBe(true);

    const handler = vi.fn();
    document.addEventListener('stop', handler);
    stop.click();
    await sidebar.updateComplete;
    document.removeEventListener('stop', handler);
    expect(handler).toHaveBeenCalledTimes(1);
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });

  it('hides the Attach tile when the conversation is read-only', async () => {
    const { sidebar } = await mount({ isReadOnly: true });
    sidebar.openMobile();
    await sidebar.updateComplete;
    expect(tile(sidebar, 'Attach')).toBeUndefined();
    // The rest of the deck still mounts.
    expect(sidebar.querySelector('.mobile-deck')).toBeTruthy();
  });

  it('shows Files and Sub tiles with the design reading order; Sub is always present (#2648)', async () => {
    // Zero subagents: the tile stays in the grid, dimmed and disabled.
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    const zero = /** @type {any} */ (tile(sidebar, 'Sub (0)'));
    expect(zero).toBeTruthy();
    expect(zero.disabled).toBe(true);
    expect(zero.classList.contains('deck-tile-dim')).toBe(true);
    // A disabled tile fires nothing, so the sheet stays open.
    zero.click();
    await sidebar.updateComplete;
    expect(sidebar.hasAttribute('mobile-open')).toBe(true);
    // Files still omits at zero modified files.
    expect(tile(sidebar, 'Files')).toBeUndefined();

    // One subagent: the same tile becomes live.
    sidebar.closeMobile();
    sidebar.store.getSubagents = () => [{ conv_id: 's1' }];
    sidebar.store.dispatchEvent(new Event('change'));
    sidebar.openMobile();
    await sidebar.updateComplete;
    expect(tile(sidebar, 'Sub (0)')).toBeUndefined();
    const live = /** @type {any} */ (tile(sidebar, 'Sub (1)'));
    expect(live).toBeTruthy();
    expect(live.disabled).toBe(false);
    expect(live.classList.contains('deck-tile-dim')).toBe(false);

    const handler = vi.fn();
    document.addEventListener('toggle-subagent-panel', handler);
    live.click();
    await sidebar.updateComplete;
    document.removeEventListener('toggle-subagent-panel', handler);
    // The tile fires its panel event and dismisses the sheet.
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });

  it('keeps the design tile order, omitting conditional tiles without reordering', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    const labels = [...sidebar.querySelectorAll('.deck-tiles .deck-tile')].map((b) => b.textContent.trim());
    // No modified files, not busy, not read-only: Files and Stop omit; the
    // seven remaining tiles keep the design's reading order.
    expect(labels).toHaveLength(7);
    expect(labels.some((l) => l.includes('Files'))).toBe(false);
    expect(labels.some((l) => l.includes('Stop'))).toBe(false);
    const wanted = ['Canvas', 'Terminal', 'Visor', 'Side ?', 'Sub (0)', 'Attach', 'Inspect'];
    const positions = wanted.map((label) => labels.findIndex((l) => l.includes(label)));
    expect(positions).toEqual([0, 1, 2, 3, 4, 5, 6]);
  });

  it('a selected conversation closes the sheet and resets the detent', async () => {
    const { sidebar, store } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (pill(sidebar, 'Chats')).click();
    await sidebar.updateComplete;
    expect(sidebar._mobileDetent).toBe('section');

    const rows = [...sidebar.querySelectorAll('conversation-list .conv-item')];
    const row = /** @type {HTMLElement} */ (rows.find((el) => el.textContent.includes('Coding')));
    row.click();
    await sidebar.updateComplete;

    expect(store.selectConversation).toHaveBeenCalledWith('c2');
    expect(sidebar._mobileOpen).toBe(false);
    expect(sidebar._mobileDetent).toBe('deck');
  });

  it('opening a Vault page closes the sheet', async () => {
    const { sidebar } = await mount();
    sidebar.openMobile();
    await sidebar.updateComplete;
    /** @type {any} */ (pill(sidebar, 'Vault')).click();
    await sidebar.updateComplete;
    expect(sidebar.hasAttribute('mobile-open')).toBe(true);

    // The vault sidebar's wiki-open event is the same one a page row fires.
    const vs = /** @type {any} */ (sidebar.querySelector('vault-sidebar'));
    vs.dispatchEvent(new CustomEvent('wiki-open', { detail: { page: 'notes/Rust' }, bubbles: true, composed: true }));
    await sidebar.updateComplete;
    expect(sidebar.hasAttribute('mobile-open')).toBe(false);
  });

  it('never mounts the deck at desktop widths', async () => {
    const { sidebar } = await mount();
    sidebar._isMobileViewport = false;
    sidebar.openMobile();
    await sidebar.updateComplete;

    expect(sidebar.querySelector('.mobile-deck')).toBeNull();
    expect(sidebar.querySelector('.sidebar-header')).toBeTruthy();
    expect(sidebar.querySelector('.sidebar-footer')).toBeTruthy();
    // The desktop section select still works.
    const select = /** @type {HTMLSelectElement} */ (sidebar.querySelector('.sidebar-section-select'));
    select.value = 'wiki';
    select.dispatchEvent(new Event('change'));
    await sidebar.updateComplete;
    expect(/** @type {any} */ (sidebar.querySelector('vault-sidebar')).active).toBe(true);
  });
});
