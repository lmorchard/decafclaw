import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DefaultService } from '../lib/api-client/index.js';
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
