import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DefaultService } from '../lib/api-client/index.js';
import { MESSAGE_TYPES } from '../lib/message-types.js';
import { showToast } from '../lib/toast.js';
import { showPrompt, showConfirm } from '../lib/confirm.js';
import { folderNameError } from './conversation-list.js';
// The real store on a fake socket, for the folder-navigation loading tests
// (#2321): the component's clear-and-flag behavior lives in the store, so a
// mock store would only re-test the mock.
import { FakeWS, flush, makeStore } from '../lib/test-utils.js';

vi.mock('../lib/toast.js', () => ({ showToast: vi.fn() }));
vi.mock('../lib/confirm.js', () => ({ showPrompt: vi.fn(), showConfirm: vi.fn() }));

// #2519 — the first Chats render of a page load ensures the Home
// conversation exists (GET /api/conversations/home) so it lists as an
// ordinary row. Stub the endpoint for every test here so mounts that don't
// exercise Home make no network call; Home-specific tests re-mock it with
// a real conv_id.
beforeEach(() => {
  const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
  getHome.mockReset();
  getHome.mockResolvedValue({ conv_id: '' });
});

// #1115 — the list renders the server-grouped session hierarchy
// (`GET /api/sessions`). #2013 removed the sidebar's subagent rows and session
// chevron: the kebab is a row's only control, and #2033 replaces subagent
// visibility from the conversation control bar.
const parent = { conv_id: 'web-alice-r1', title: 'Root chat', updated_at: '2026-01-02T00:00:00+00:00' };
const child = { conv_id: 'web-alice-r1--child-abcdef12', title: 'Subtask abcdef12', kind: 'subagent', status: 'busy' };

/**
 * Mount a conversation list with the server-grouped session hierarchy. The
 * list sits inside an un-upgraded `conversation-sidebar` so the `sidebar.css`
 * selectors (scoped to that tag) apply, as they do in the app.
 * @param {object} [storeOverrides]
 */
async function mountSessionList(storeOverrides = {}) {
  const store = Object.assign(new EventTarget(), {
    currentConvId: 'web-alice-r1',
    conversations: [parent],
    sessions: [
      {
        session_id: 'web-alice-r1',
        title: 'Root chat',
        updated_at: '2026-01-02T00:00:00+00:00',
        status: 'idle',
        conversations: [{ ...parent, kind: 'parent' }, { ...child }],
      },
    ],
    folders: [],
    archivedConversations: [],
    archivedFolders: [],
    systemConversations: [],
    systemFolders: [],
    pinnedSessions: [],
    contextUsage: 0,
    contextLimit: 0,
    activeModel: '',
    availableModels: [],
    defaultModel: '',
    activeMode: 'default',
    availableModes: [],
    commands: [],
    getConversationStatus: vi.fn(() => 'busy'),
    selectConversation: vi.fn(),
    cancelSubagent: vi.fn(),
    listConversations: vi.fn(),
    listSessions: vi.fn(),
    navigateToFolder: vi.fn(),
    ...storeOverrides,
  });
  const shell = document.createElement('conversation-sidebar');
  document.body.append(shell);
  const list = /** @type {any} */ (document.createElement('conversation-list'));
  shell.append(list);
  list.store = store;
  list.active = true;
  await list.updateComplete;
  return { list, store };
}

describe('conversation-list session hierarchy (#1115, #2013)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  it('rejects folder names containing a slash', async () => {
    expect(folderNameError('blogging / lmorchard.com')).toBe("Folder names cannot contain '/'.");
    expect(folderNameError('blogging')).toBeNull();
    const createFolder = vi.fn(async () => true);
    const { list } = await mountSessions({ createFolder });
    showPrompt.mockResolvedValueOnce('blogging / lmorchard.com');
    /** @type {HTMLElement} */ (list.querySelector('.wiki-new-folder-btn')).click();
    await Promise.resolve();
    expect(showToast).toHaveBeenCalledWith("Folder names cannot contain '/'.");
    expect(createFolder).not.toHaveBeenCalled();
  });

  async function mountSessions(storeOverrides = {}) {
    const mounted = await mountSessionList(storeOverrides);
    list = mounted.list;
    return mounted;
  }

  it('renders a session with children as its parent row only', async () => {
    const { list } = await mountSessions();
    expect(list.querySelector('.conv-subagent')).toBeFalsy();
    expect(list.querySelector('.conv-subagent-cancel')).toBeFalsy();
    expect(list.querySelector('button.conv-session-toggle')).toBeFalsy();
    const [row] = list.querySelectorAll('.conv-session .conv-item');
    expect(row.textContent).toContain('Root chat');
    expect(row.querySelector('.conv-menu-btn')).toBeTruthy();
  });

  it('renders no session chevron or session-head wrapper anywhere in the list', async () => {
    const sibling = {
      session_id: 'web-alice-r2',
      title: 'Other chat',
      updated_at: '2026-01-01T00:00:00+00:00',
      status: 'idle',
      conversations: [{ conv_id: 'web-alice-r2', title: 'Other chat', kind: 'parent' }],
    };
    const { list, store } = await mountSessions();
    store.sessions = [...store.sessions, sibling];
    store.dispatchEvent(new Event('change'));
    await list.updateComplete;

    expect(list.querySelectorAll('.conv-session').length).toBe(2);
    expect(list.querySelector('.conv-session-toggle')).toBeFalsy();
    expect(list.querySelector('.conv-session-head')).toBeFalsy();
  });

  it('falls back to client-side grouping of the flat list when sessions are empty', async () => {
    const { list } = await mountSessions({
      sessions: [],
      conversations: [
        { conv_id: 'web-alice-r1', title: 'Root chat' },
        { conv_id: 'web-alice-r1--child-abcdef12', title: 'Subtask abcdef12' },
      ],
    });
    const rows = [...list.querySelectorAll('.conv-session .conv-item')];
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain('Root chat');
    // The grouped child stays in the data; the sidebar no longer lists it.
    expect(list.querySelector('.conv-subagent')).toBeFalsy();
    expect(list.textContent).not.toContain('Subtask abcdef12');
  });

  it('navigating chat folders delegates to the store folder navigation (#2321)', async () => {
    const { list, store } = await mountSessions({ folders: [{ name: 'Work', path: 'Work' }] });
    /** @type {HTMLElement} */ (list.querySelector('.wiki-folder-item')).click();
    await list.updateComplete;
    expect(store.navigateToFolder).toHaveBeenCalledWith('', 'Work');
    expect(store.listSessions).not.toHaveBeenCalled();
  });
});

// #2469 — folder rows carried only a bare delete button, and the double-click
// rename could never fire because the first click navigates into the folder.
// Folder actions now live in the row's kebab menu, like session rows.
describe('conversation-list folder kebab menu (#2469)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
    // Keep one-shot prompt values from leaking into later tests: the dblclick
    // test queues a value that the new (handler-free) code never consumes.
    showPrompt.mockReset();
    showConfirm.mockReset();
  });

  async function mountFolders(storeOverrides = {}) {
    const mounted = await mountSessionList({
      folders: [
        { name: 'Work', path: 'Work' },
        { name: '_archived', path: '_archived', virtual: true },
      ],
      ...storeOverrides,
    });
    list = mounted.list;
    return mounted;
  }

  const folderRow = () => list.querySelector('.wiki-folder-item[title="Work"]');
  const menuItems = (/** @type {Element} */ row) =>
    [...row.querySelectorAll('.conv-menu-item')].map((b) => b.textContent.trim());
  const menuItem = (/** @type {string} */ text) =>
    [...folderRow().querySelectorAll('.conv-menu-item')].find((b) => b.textContent.includes(text));

  it('renders a kebab with Rename and Delete items on real folder rows', async () => {
    await mountFolders();
    const row = folderRow();
    const kebab = row.querySelector('.conv-menu-btn');
    expect(kebab).toBeTruthy();
    expect(kebab.getAttribute('aria-label')).toBe('Folder actions');
    expect(menuItems(row)).toEqual(['Rename…', 'Delete folder']);
    // The bare delete button is gone — actions live in the menu now.
    expect(row.querySelector('button.conv-archive')).toBeFalsy();
  });

  it('offers no actions on virtual folder rows', async () => {
    await mountFolders();
    const archived = [...list.querySelectorAll('.wiki-folder-item')].find((el) => el.title === '_archived');
    expect(archived.querySelector('.conv-menu')).toBeFalsy();
    expect(archived.querySelector('button.conv-archive')).toBeFalsy();
  });

  it('renaming from the menu calls the store with the new path', async () => {
    const renameFolder = vi.fn(async () => true);
    await mountFolders({ renameFolder });
    showPrompt.mockResolvedValueOnce('Projects');
    menuItem('Rename').click();
    await vi.waitFor(() => expect(renameFolder).toHaveBeenCalledWith('Work', 'Projects'));
  });

  it('deleting from the menu confirms first, then calls the store', async () => {
    const deleteFolder = vi.fn(async () => true);
    await mountFolders({ deleteFolder });
    showConfirm.mockResolvedValueOnce(true);
    menuItem('Delete').click();
    await vi.waitFor(() => expect(deleteFolder).toHaveBeenCalledWith('Work'));
  });

  it('toggling the kebab does not navigate into the folder', async () => {
    const navigateToFolder = vi.fn();
    await mountFolders({ navigateToFolder });
    folderRow().querySelector('.conv-menu > summary').click();
    await flush();
    expect(navigateToFolder).not.toHaveBeenCalled();
  });

  it('double-clicking a folder row no longer triggers a rename', async () => {
    const renameFolder = vi.fn(async () => true);
    await mountFolders({ renameFolder });
    showPrompt.mockResolvedValueOnce('Projects');
    folderRow().dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
    await flush();
    expect(renameFolder).not.toHaveBeenCalled();
  });
});

// #2144 — pinned sessions render in a global section above the folders, with
// row-menu actions that call the store's pin/unpin methods.
describe('conversation-list pinned sessions (#2144)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  const pinned = {
    session_id: 'web-alice-r1',
    title: 'Root chat',
    updated_at: '2026-01-02T00:00:00+00:00',
    status: 'idle',
    conversations: [{ ...parent, kind: 'parent' }],
  };

  async function mountPinned(storeOverrides = {}) {
    const mounted = await mountSessionList({
      folders: [{ name: 'Work', path: 'Work' }],
      sessions: [],
      pinnedSessions: [pinned],
      ...storeOverrides,
    });
    list = mounted.list;
    return mounted;
  }

  it('renders the pinned section above the folders', async () => {
    await mountPinned();
    const section = list.querySelector('.conv-pinned');
    expect(section).toBeTruthy();
    expect(section.textContent).toContain('Pinned');
    expect(section.querySelector('.conv-item').textContent).toContain('Root chat');
    // The section precedes the folder rows in document order.
    const folder = list.querySelector('.wiki-folder-item');
    expect(folder).toBeTruthy();
    expect(section.compareDocumentPosition(folder) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('does not show the empty placeholder when only pinned sessions exist', async () => {
    await mountPinned();
    expect(list.textContent).not.toContain('No conversations');
  });

  it('does not duplicate a pinned top-level session in the flat fallback list', async () => {
    await mountPinned({ conversations: [parent] });
    expect(list.querySelectorAll('.conv-session .conv-item')).toHaveLength(1);
  });

  it('offers Unpin on a pinned row and calls the store', async () => {
    const unpinSession = vi.fn(async () => true);
    const { list } = await mountPinned({ unpinSession });
    const row = list.querySelector('.conv-pinned .conv-item');
    const item = [...row.querySelectorAll('.conv-menu-item')].find((b) => b.textContent.includes('Unpin'));
    expect(item).toBeTruthy();
    item.click();
    await Promise.resolve();
    expect(unpinSession).toHaveBeenCalledWith('web-alice-r1');
  });

  it('offers Pin to top on an unpinned session row and calls the store', async () => {
    const pinSession = vi.fn(async () => true);
    const { list } = await mountPinned({ pinSession, pinnedSessions: [], sessions: [pinned] });
    // With no pinned rows the session renders in the normal hierarchy.
    const row = list.querySelector('.conv-session .conv-item');
    const item = [...row.querySelectorAll('.conv-menu-item')].find((b) => b.textContent.includes('Pin to top'));
    expect(item).toBeTruthy();
    item.click();
    await Promise.resolve();
    expect(pinSession).toHaveBeenCalledWith('web-alice-r1');
  });
});

// #2013 — the kebab is hidden at rest on hover-capable devices and revealed by
// hover, focus, or an open menu. Touch devices have no hover, so the reveal is
// gated to a hover-capable media query and the kebab stays visible at rest on
// coarse pointers. jsdom neither applies `@media` rules to computed styles nor
// simulates `:hover`, so the reveal rules are asserted structurally from the
// parsed stylesheet.
describe('conversation-list kebab visibility (#2013)', () => {
  const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../styles');
  /** @type {HTMLStyleElement} */
  let styleEl;
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    styleEl?.remove();
    document.body.replaceChildren();
  });

  async function mountStyled() {
    styleEl = document.createElement('style');
    styleEl.textContent = fs.readFileSync(path.join(stylesDir, 'sidebar.css'), 'utf8');
    document.head.append(styleEl);
    ({ list } = await mountSessionList());
    return list;
  }

  /**
   * Flatten a stylesheet's style rules, remembering the media conditions that
   * enclose each one.
   * @param {CSSStyleSheet} sheet
   * @param {string[]} [media]
   * @returns {Array<{selectors: string[], style: CSSStyleDeclaration, media: string[]}>}
   */
  function styleRules(sheet, media = []) {
    /** @type {Array<{selectors: string[], style: CSSStyleDeclaration, media: string[]}>} */
    const out = [];
    for (const rule of sheet.cssRules) {
      const mediaRule = /** @type {CSSMediaRule} */ (rule);
      if (mediaRule.conditionText !== undefined) {
        out.push(...styleRules(mediaRule, [...media, mediaRule.conditionText]));
      } else {
        const styleRule = /** @type {CSSStyleRule} */ (rule);
        if (typeof styleRule.selectorText !== 'string') continue; // @keyframes etc.
        out.push({
          selectors: styleRule.selectorText.split(',').map((s) => s.trim().replace(/\s+/g, ' ')),
          style: styleRule.style,
          media,
        });
      }
    }
    return out;
  }

  const REST = 'conversation-sidebar .conv-menu > summary';
  const HOVER = 'conversation-sidebar .conv-item:hover .conv-menu > summary';
  const FOCUS = 'conversation-sidebar .conv-item:focus-within .conv-menu > summary';
  const OPEN = 'conversation-sidebar .conv-menu[open] > summary';

  /** @param {Array<{selectors: string[], style: CSSStyleDeclaration, media: string[]}>} rules */
  const revealRules = (rules) => rules.flatMap((r) => r.selectors.map((selector) => ({
    selector,
    opacity: r.style.opacity,
    hoverCapable: r.media.some((m) => /\(\s*hover:\s*hover\s*\)/.test(m)),
  })));

  it('stays visible at rest on a coarse-pointer device', async () => {
    const mounted = await mountStyled();
    const kebab = mounted.querySelector('.conv-item .conv-menu > summary');
    expect(kebab).toBeTruthy();
    // jsdom applies the un-media-queried base rule, which is the coarse default.
    expect(getComputedStyle(kebab).opacity).toBe('1');

    const base = styleRules(styleEl.sheet)
      .filter((r) => r.media.length === 0)
      .flatMap((r) => r.selectors.map((selector) => ({ selector, opacity: r.style.opacity })));
    expect(base).toContainEqual({ selector: REST, opacity: '1' });
  });

  it('rests hidden on a hover-capable device', async () => {
    await mountStyled();
    const base = revealRules(styleRules(styleEl.sheet))
      .filter((r) => r.selector === REST);
    const hoverCapable = base.filter((r) => r.hoverCapable);
    expect(hoverCapable).toHaveLength(1);
    expect(hoverCapable[0].opacity).toBe('0');
  });

  it('reveals the kebab on hover, focus-within, and an open menu', async () => {
    await mountStyled();
    const reveal = revealRules(styleRules(styleEl.sheet));
    for (const selector of [HOVER, FOCUS, OPEN]) {
      expect(reveal).toContainEqual({ selector, opacity: '1', hoverCapable: true });
    }
  });

  it('leaves no subagent-row or session-chevron rules behind', async () => {
    await mountStyled();
    const selectors = revealRules(styleRules(styleEl.sheet)).map((r) => r.selector);
    for (const gone of ['conv-subagent', 'conv-session-toggle', 'conv-session-head']) {
      expect(selectors.filter((s) => s.includes(gone))).toEqual([]);
    }
  });

  // Pico styles every `details summary::after` with a floating chevron, which
  // landed beside the kebab's own `⋮` as a second, meaningless control. jsdom
  // loads no Pico stylesheet, so assert the app's suppression rule is declared
  // rather than probing a computed pseudo-element.
  it('suppresses the injected summary chevron on the row kebab', async () => {
    await mountStyled();
    const rule = styleRules(styleEl.sheet)
      .flatMap((r) => r.selectors.map((selector) => ({ selector, style: r.style })))
      .find((r) => r.selector === `${REST}::after`);
    expect(rule).toBeTruthy();
    expect(rule.style.display).toBe('none');
  });

  // Scoped narrowly to the one labeled summary that carries its own
  // affordance: the thought block and model-catalog provider are summaries
  // too, and there Pico's chevron is the only expand affordance.
  it('limits the summary-chevron suppression to labeled summaries', async () => {
    await mountStyled();
    // The Specialist flyout trigger's chevron (#2622) is a decorative
    // ::after on a portaled menu row — not a summary, and not an escape
    // from the kebab suppression — so it is the one allowed exception.
    const allowedSubmenu = [
      '.new-session-menu-mount .new-session-submenu-trigger .new-session-menu-item-name::after',
      '.new-session-menu-mount .new-session-submenu-trigger[aria-expanded="true"] .new-session-menu-item-name::after',
    ];
    const offenders = styleRules(styleEl.sheet)
      .flatMap((r) => r.selectors)
      .filter((selector) => selector.endsWith('::after')
        && !selector.startsWith(REST)
        && !allowedSubmenu.includes(selector));
    expect(offenders).toEqual([]);
  });
});

// #1277 — moving a session root into a folder by drag and drop, or through
// the keyboard/mobile "Move to…" picker.
describe('conversation-list session move (#1277)', () => {
  const root = { conv_id: 'web-alice-r1', title: 'Root chat', updated_at: '2026-01-02T00:00:00+00:00' };
  const child = { conv_id: 'web-alice-r1--child-abcdef12', title: 'Subtask abcdef12', kind: 'subagent' };
  let list;

  afterEach(() => {
    list?.remove();
    vi.clearAllMocks();
  });

  async function flush() {
    await new Promise((r) => setTimeout(r, 0));
    await /** @type {any} */ (list).updateComplete;
  }

  /** Open the session menu and click its Move item. */
  async function openMovePicker(el) {
    const menu = el.querySelector('.conv-session .conv-menu');
    menu.open = true;
    await flush();
    const item = [...el.querySelectorAll('.conv-menu-item')].find((i) => i.textContent.includes('Move to folder'));
    item.click();
    await flush();
  }

  async function mountMove(storeOverrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'web-alice-r1',
      currentFolder: '',
      conversations: [root],
      sessions: [{
        session_id: 'web-alice-r1',
        title: 'Root chat',
        conversations: [{ ...root, kind: 'parent' }, { ...child }],
      }],
      folders: [
        { name: 'Work', path: 'Work' },
        { name: 'Archived', path: '_archived', virtual: true },
      ],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: '',
      availableModels: [],
      defaultModel: '',
      activeMode: 'default',
      availableModes: [],
      getConversationStatus: vi.fn(() => 'idle'),
      selectConversation: vi.fn(),
      cancelSubagent: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      listAllFolders: vi.fn(async () => ['Work', 'Work/Plans']),
      moveConversation: vi.fn(async () => true),
      ...storeOverrides,
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    return { list, store };
  }

  /** @param {string} convId */
  function dragStartEvent(convId) {
    const ev = new Event('dragstart', { bubbles: true, cancelable: true });
    // @ts-ignore test shim — jsdom has no DataTransfer
    ev.dataTransfer = { setData: vi.fn(), effectAllowed: '' };
    ev.__convId = convId;
    return ev;
  }

  /** @param {string} [convId] */
  function dropEvent(convId) {
    const ev = new Event('drop', { bubbles: true, cancelable: true });
    // @ts-ignore test shim — jsdom has no DataTransfer
    ev.dataTransfer = { getData: () => convId || '', dropEffect: '' };
    return ev;
  }

  function folderRow(path) {
    return [...list.querySelectorAll('.wiki-folder-item')].find((el) => el.title === path);
  }

  it('drags a root row onto a folder row and moves the session there', async () => {
    const { list: el, store } = await mountMove();
    const rootRow = el.querySelector('.conv-session .conv-item');
    expect(rootRow.getAttribute('draggable')).toBe('true');

    rootRow.dispatchEvent(dragStartEvent('web-alice-r1'));
    const target = folderRow('Work');
    expect(target).toBeTruthy();
    target.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    await el.updateComplete;
    // Visible drop highlight while hovered.
    expect(target.classList.contains('drop-target')).toBe(true);

    target.dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(store.moveConversation).toHaveBeenCalledWith('web-alice-r1', 'Work');
  });

  it('drops on the Chats breadcrumb to move back to the top level', async () => {
    const { list: el, store } = await mountMove({ currentFolder: 'Work' });
    folderRow('Work').click();
    await flush();
    const rootRow = el.querySelector('.conv-session .conv-item');
    rootRow.dispatchEvent(dragStartEvent('web-alice-r1'));
    const chats = [...el.querySelectorAll('.vault-breadcrumb-segment')].find((b) => b.textContent.trim() === 'Chats');
    expect(chats).toBeTruthy();
    chats.dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(store.moveConversation).toHaveBeenCalledWith('web-alice-r1', '');
  });

  it('highlighting an ancestor breadcrumb segment tracks the drag', async () => {
    const { list: el } = await mountMove({
      currentFolder: 'Work/Plans',
      folders: [{ name: 'Plans', path: 'Work/Plans' }],
    });
    folderRow('Work/Plans').click();
    await flush();
    el.querySelector('.conv-session .conv-item').dispatchEvent(dragStartEvent('web-alice-r1'));
    const work = [...el.querySelectorAll('.vault-breadcrumb-segment')].find((b) => b.textContent.trim() === 'Work');
    work.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    await el.updateComplete;
    expect(work.classList.contains('drop-target')).toBe(true);
  });

  it('ignores drops on virtual folders', async () => {
    const { list: el, store } = await mountMove();
    folderRow('_archived').dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(store.moveConversation).not.toHaveBeenCalled();
  });

  it('does nothing when dropping into the folder the session already occupies', async () => {
    const { list: el, store } = await mountMove({
      currentFolder: 'Work',
      folders: [{ name: 'Work', path: 'Work' }],
    });
    el.querySelector('.conv-session .conv-item').dispatchEvent(dragStartEvent('web-alice-r1'));
    folderRow('Work').dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(store.moveConversation).not.toHaveBeenCalled();
  });

  it('opens the picker with Top level and every full folder path, excluding virtual folders', async () => {
    const { list: el, store } = await mountMove({
      listAllFolders: vi.fn(async () => ['Work', 'Work/Plans', 'a/b']),
    });
    await openMovePicker(el);
    const options = [...el.querySelectorAll('.conv-move-option')].map((o) => o.textContent.trim());
    expect(options[0]).toBe('Top level (current)');
    expect(options).toContain('Work');
    expect(options).toContain('Work/Plans');
    expect(options).toContain('a/b');
    expect(options.some((t) => t.includes('_archived') || t.includes('_system'))).toBe(false);

    const nested = [...el.querySelectorAll('.conv-move-option')].find((o) => o.textContent.trim() === 'a/b');
    nested.click();
    await flush();
    expect(store.moveConversation).toHaveBeenCalledWith('web-alice-r1', 'a/b');
    expect(el.querySelector('.conv-move-picker')).toBeFalsy();
  });

  it('marks the current folder disabled and focuses the first option', async () => {
    const { list: el } = await mountMove({ currentFolder: 'Work' });
    await openMovePicker(el);
    const work = [...el.querySelectorAll('.conv-move-option')].find((o) => o.textContent.includes('Work'));
    expect(work.disabled).toBe(true);
    expect(work.textContent).toContain('(current)');
    expect(document.activeElement).toBe(el.querySelector('.conv-move-option:not([disabled])'));
  });

  it('closes with Escape and returns focus to the move action', async () => {
    const { list: el } = await mountMove();
    const trigger = el.querySelector('.conv-session .conv-item .conv-menu-btn');
    await openMovePicker(el);
    expect(el.querySelector('.conv-move-picker')).toBeTruthy();

    el.querySelector('.conv-move-picker').dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    await flush();
    expect(el.querySelector('.conv-move-picker')).toBeFalsy();
    expect(document.activeElement).toBe(trigger);
  });

  it('focuses the close button when no destination is enabled, so Escape still closes', async () => {
    const { list: el } = await mountMove({
      currentFolder: '',
      listAllFolders: vi.fn(async () => []),
    });
    const trigger = el.querySelector('.conv-session .conv-item .conv-menu-btn');
    await openMovePicker(el);
    const close = el.querySelector('.conv-move-picker-close');
    expect(close).toBeTruthy();
    expect(document.activeElement).toBe(close);

    el.querySelector('.conv-move-picker').dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    await flush();
    expect(el.querySelector('.conv-move-picker')).toBeFalsy();
    expect(document.activeElement).toBe(trigger);
  });

  it('focuses inside the picker while folders are still loading, so Escape closes it', async () => {
    /** @type {(paths: string[]) => void} */
    let resolveFolders = () => {};
    const pending = new Promise((resolve) => { resolveFolders = /** @type {any} */ (resolve); });
    const { list: el } = await mountMove({
      listAllFolders: vi.fn(() => pending),
    });
    const trigger = el.querySelector('.conv-session .conv-item .conv-menu-btn');
    await openMovePicker(el);

    const picker = el.querySelector('.conv-move-picker');
    expect(picker).toBeTruthy();
    expect(picker.textContent).toContain('Loading folders');
    const close = el.querySelector('.conv-move-picker-close');
    expect(document.activeElement).toBe(close);
    expect(picker.contains(document.activeElement)).toBe(true);

    // Keydown only reaches the dialog's Escape handler through the focused
    // element, so this also proves the dialog is keyboard-reachable mid-walk.
    document.activeElement.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
    );
    await flush();
    expect(el.querySelector('.conv-move-picker')).toBeFalsy();
    expect(document.activeElement).toBe(trigger);

    // The late folder list must not reopen the picker or steal focus back.
    resolveFolders(['Work']);
    await flush();
    expect(el.querySelector('.conv-move-picker')).toBeFalsy();
    expect(document.activeElement).toBe(trigger);
  });

  it('offers no move action and no drag source on archived rows', async () => {
    const { list: el, store } = await mountMove({
      archivedConversations: [{ conv_id: 'web-alice-a1', title: 'Old chat' }],
    });
    folderRow('_archived').click();
    store.dispatchEvent(new Event('change'));
    await flush();
    const row = el.querySelector('.conv-item.archived');
    expect(row).toBeTruthy();
    expect(row.getAttribute('draggable')).toBeNull();
    expect([...row.querySelectorAll('.conv-menu-item')].some((i) => i.textContent.includes('Move to folder'))).toBe(false);
  });

  it('offers no move action and no drag source on system rows', async () => {
    const { list: el, store } = await mountMove({
      folders: [{ name: 'System', path: '_system', virtual: true }],
      systemConversations: [{ conv_id: 'web-system-1', title: 'System chat', conv_type: 'scheduler' }],
    });
    folderRow('_system').click();
    store.dispatchEvent(new Event('change'));
    await flush();
    const row = el.querySelector('.conv-item.system');
    expect(row).toBeTruthy();
    expect(row.getAttribute('draggable')).toBeNull();
    expect([...row.querySelectorAll('.conv-menu-item')].some((i) => i.textContent.includes('Move to folder'))).toBe(false);
  });

  it('clears the drop-target highlight on dragend, dragleave, and drop', async () => {
    const { list: el } = await mountMove();
    const rootRow = el.querySelector('.conv-session .conv-item');
    const target = folderRow('Work');

    rootRow.dispatchEvent(dragStartEvent('web-alice-r1'));
    target.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    await el.updateComplete;
    expect(target.classList.contains('drop-target')).toBe(true);
    rootRow.dispatchEvent(new Event('dragend', { bubbles: true }));
    await el.updateComplete;
    expect(target.classList.contains('drop-target')).toBe(false);

    rootRow.dispatchEvent(dragStartEvent('web-alice-r1'));
    target.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    await el.updateComplete;
    expect(target.classList.contains('drop-target')).toBe(true);
    const leave = new Event('dragleave', { bubbles: true, cancelable: true });
    // @ts-ignore test shim — jsdom Event has no relatedTarget
    leave.relatedTarget = document.body;
    target.dispatchEvent(leave);
    await el.updateComplete;
    expect(target.classList.contains('drop-target')).toBe(false);

    rootRow.dispatchEvent(dragStartEvent('web-alice-r1'));
    target.dispatchEvent(new Event('dragover', { bubbles: true, cancelable: true }));
    await el.updateComplete;
    expect(target.classList.contains('drop-target')).toBe(true);
    target.dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(target.classList.contains('drop-target')).toBe(false);
  });

  it('shows a toast when the move fails', async () => {
    const { list: el, store } = await mountMove({ moveConversation: vi.fn(async () => false) });
    el.querySelector('.conv-session .conv-item').dispatchEvent(dragStartEvent('web-alice-r1'));
    folderRow('Work').dispatchEvent(dropEvent('web-alice-r1'));
    await flush();
    expect(store.moveConversation).toHaveBeenCalled();
    expect(showToast).toHaveBeenCalledWith('Failed to move conversation');
  });
});

// #1515 — open a session in a new browser tab from the list.
// #1524 — the create actions sit at the bottom of the list.
describe('conversation-list row actions', () => {
  let list;
  let store;

  afterEach(() => {
    list?.remove();
    vi.restoreAllMocks();
  });

  async function mount() {
    store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [
        { conv_id: 'c1', title: 'Trip planning' },
        { conv_id: 'c2', title: 'Coding task' },
      ],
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
      activeMode: 'default',
      availableModes: [],
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    // Assigning the store triggers a second (store-driven) update.
    await list.updateComplete;
    await list.updateComplete;
    return list.querySelector('.conv-item[title="Coding task"]');
  }

  it('selects the conversation on a plain click', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const row = await mount();
    row.click();
    expect(store.selectConversation).toHaveBeenCalledWith('c2');
    expect(open).not.toHaveBeenCalled();
  });

  for (const modifier of ['metaKey', 'ctrlKey']) {
    it(`opens a ${modifier} click in a new tab without changing the selection`, async () => {
      const open = vi.spyOn(window, 'open').mockImplementation(() => null);
      const row = await mount();
      const event = new MouseEvent('click', { bubbles: true, cancelable: true, [modifier]: true });
      row.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(true);
      expect(store.selectConversation).not.toHaveBeenCalled();
      expect(open).toHaveBeenCalledTimes(1);
      const [url, target, features] = open.mock.calls[0];
      expect(new URL(url, location.href).searchParams.get('conv')).toBe('c2');
      expect(target).toBe('_blank');
      expect(features).toBe('noopener');
    });
  }

  it('opens a middle click in a new tab without changing the selection', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const row = await mount();
    const event = new MouseEvent('auxclick', { bubbles: true, cancelable: true, button: 1 });
    row.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    expect(store.selectConversation).not.toHaveBeenCalled();
    expect(open).toHaveBeenCalledTimes(1);
  });

  it('ignores non-middle aux clicks', async () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const row = await mount();
    row.dispatchEvent(new MouseEvent('auxclick', { bubbles: true, cancelable: true, button: 2 }));
    expect(open).not.toHaveBeenCalled();
    expect(store.selectConversation).not.toHaveBeenCalled();
  });

  it('renders the create actions below the scrollable list', async () => {
    await mount();
    const actions = [...list.querySelectorAll('.vault-action-btns')]
      .find((el) => el.parentElement === list);
    expect(actions).toBeTruthy();
    expect(actions.previousElementSibling.classList.contains('conv-list')).toBe(true);
    // Exactly two create controls (#2519): the new-session menu and + Folder.
    expect(actions.children).toHaveLength(2);
    expect(actions.querySelector('.new-session-menu-btn')?.textContent).toContain('+ New');
    expect(actions.querySelector('.wiki-new-folder-btn')).toBeTruthy();
    // The standalone + Chat / + Specialist buttons and the Home button are gone.
    expect(actions.querySelector('.new-conv-btn')).toBeFalsy();
    expect(actions.querySelector('.specialist-launcher')).toBeFalsy();
    expect(actions.querySelector('.home-lobby-btn')).toBeFalsy();
    expect(actions.textContent).not.toContain('⌂ Home');
    expect(actions.previousElementSibling.querySelector('.vault-action-btns')).toBeNull();
  });
});

describe('conversation-list activity indicators', () => {
  let list;

  afterEach(() => {
    list?.remove();
  });

  async function mountWithStatuses(statuses = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [
        { conv_id: 'c1', title: 'Trip planning' },
        { conv_id: 'c2', title: 'Coding task' },
        { conv_id: 'c3', title: 'Refactoring' },
        { conv_id: 'c4', title: 'Idle chat' },
      ],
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
      getConversationStatus: (id) => statuses[id] || 'idle',
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    return { list, store };
  }

  it('renders busy spinner indicator on busy conversation rows', async () => {
    const { list } = await mountWithStatuses({ c2: 'busy' });
    const row = list.querySelector('.conv-item[title*="Coding task"]');
    expect(row).toBeTruthy();
    expect(row.classList.contains('status-busy')).toBe(true);
    expect(row.getAttribute('title')).toContain('(busy)');
    const indicator = row.querySelector('.conv-status.busy');
    expect(indicator).toBeTruthy();
    expect(indicator.querySelector('.conv-status-spinner')).toBeTruthy();
  });

  it('renders waiting indicator on waiting conversation rows', async () => {
    const { list } = await mountWithStatuses({ c3: 'waiting' });
    const row = list.querySelector('.conv-item[title*="Refactoring"]');
    expect(row).toBeTruthy();
    expect(row.classList.contains('status-waiting')).toBe(true);
    expect(row.getAttribute('title')).toContain('(waiting for answer)');
    const indicator = row.querySelector('.conv-status.waiting');
    expect(indicator).toBeTruthy();
    expect(indicator.textContent).toContain('●');
  });

  it('renders finished checkmark indicator on finished background conversation rows', async () => {
    const { list } = await mountWithStatuses({ c2: 'finished' });
    const row = list.querySelector('.conv-item[title*="Coding task"]');
    expect(row).toBeTruthy();
    expect(row.classList.contains('status-finished')).toBe(true);
    expect(row.getAttribute('title')).toContain('(finished)');
    const indicator = row.querySelector('.conv-status.finished');
    expect(indicator).toBeTruthy();
    expect(indicator.textContent).toContain('✓');
  });

  it('omits status indicator on idle conversation rows', async () => {
    const { list } = await mountWithStatuses({});
    const row = list.querySelector('.conv-item[title="Idle chat"]');
    expect(row).toBeTruthy();
    expect(row.querySelector('.conv-status')).toBeNull();
  });
});

describe('conversation-list on-demand retitle action', () => {
  let list;

  afterEach(() => {
    list?.remove();
  });

  it('renders a Regenerate title button on active conversation rows and invokes store.retitleConversation', async () => {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [
        { conv_id: 'c1', title: 'Trip planning' },
        { conv_id: 'c2', title: 'Coding task' },
      ],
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
      retitleConversation: vi.fn(),
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    await list.updateComplete;

    const row = list.querySelector('.conv-item[title*="Trip planning"]');
    expect(row).toBeTruthy();
    const menu = row.querySelector('details.conv-menu');
    menu.open = true;
    await list.updateComplete;
    const retitleBtn = [...row.querySelectorAll('.conv-menu-item')].find((b) => b.textContent.includes('Regenerate title'));
    expect(retitleBtn).toBeTruthy();

    retitleBtn.click();
    expect(store.retitleConversation).toHaveBeenCalledWith('c1');
  });
});

describe('conversation-list session search (#1451)', () => {
  let list;

  afterEach(() => {
    list?.remove();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  async function mount() {
    const store = Object.assign(new EventTarget(), {
      currentConvId: 'c1',
      conversations: [{ conv_id: 'c1', title: 'Trip planning' }, { conv_id: 'c2', title: 'Coding' }],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      contextUsage: 0,
      contextLimit: 0,
      activeModel: '',
      availableModels: [],
      modelGroups: [],
      defaultModel: '',
      activeMode: 'default',
      availableModes: [],
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    return { list, store };
  }

  function type(input, value) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }

  const match = {
    conv_id: 'web-testuser-c9',
    title: 'Homelab Edge Routing',
    updated_at: '2026-11-20T12:00:00+00:00',
    snippet: '…fails on CORS headers; allowlist the origin…',
    matched_role: 'user',
    archived: false,
  };

  it('debounces the query, shows content snippets, and replaces the listing', async () => {
    vi.useFakeTimers();
    const request = vi
      .spyOn(DefaultService, 'searchConversationsApiConversationsSearchGet')
      .mockResolvedValue({ query: 'cors', matches: [match] });
    const { list } = await mount();
    const input = list.querySelector('.conv-search-input');

    type(input, 'cors');
    await list.updateComplete;
    expect(request).not.toHaveBeenCalled();
    expect(list.querySelector('.conv-search-status')?.textContent).toContain('Searching');

    await vi.advanceTimersByTimeAsync(200);
    await list.updateComplete;

    expect(request).toHaveBeenCalledWith('cors', 20, true);
    expect(list.querySelector('.conv-search-snippet')?.textContent).toContain('CORS headers');
    expect(list.querySelector('.conv-search-meta')?.textContent).toContain('matched user message');
    // The normal folder/session listing is replaced while a query is active.
    expect(list.querySelector('.conv-session')).toBeNull();
  });

  it('selects a result, clears the query, and restores the listing', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'searchConversationsApiConversationsSearchGet').mockResolvedValue({
      query: 'cors',
      matches: [match],
    });
    const { list, store } = await mount();
    type(list.querySelector('.conv-search-input'), 'cors');
    await vi.advanceTimersByTimeAsync(200);
    await list.updateComplete;

    list.querySelector('.conv-search-result').click();
    await list.updateComplete;

    expect(store.selectConversation).toHaveBeenCalledWith(match.conv_id, match.title);
    expect(list._searchQuery).toBe('');
    expect(list.querySelector('.conv-search-results')).toBeNull();
    expect(list.querySelector('.conv-search-input').value).toBe('');
  });

  it('shows a no-match message and clears on Escape', async () => {
    vi.useFakeTimers();
    vi.spyOn(DefaultService, 'searchConversationsApiConversationsSearchGet').mockResolvedValue({
      query: 'zzz',
      matches: [],
    });
    const { list } = await mount();
    const input = list.querySelector('.conv-search-input');
    type(input, 'zzz');
    await vi.advanceTimersByTimeAsync(200);
    await list.updateComplete;
    expect(list.querySelector('.conv-search-status')?.textContent).toContain('No matching sessions');

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await list.updateComplete;
    expect(list._searchQuery).toBe('');
    expect(list.querySelector('.conv-search-results')).toBeNull();
  });

  it('drops a slow response for a query the user already replaced', async () => {
    vi.useFakeTimers();
    /** @type {Array<(value: any) => void>} */
    const pending = [];
    vi.spyOn(DefaultService, 'searchConversationsApiConversationsSearchGet').mockImplementation(
      () => new Promise((resolve) => pending.push(resolve)),
    );
    const { list } = await mount();
    const input = list.querySelector('.conv-search-input');

    type(input, 'first');
    await vi.advanceTimersByTimeAsync(200);
    type(input, 'second');
    await vi.advanceTimersByTimeAsync(200);
    expect(pending).toHaveLength(2);

    pending[1]({ query: 'second', matches: [match] });
    await vi.advanceTimersByTimeAsync(0);
    await list.updateComplete;
    expect(list.querySelector('.conv-search-snippet')?.textContent).toContain('CORS headers');

    pending[0]({ query: 'first', matches: [] });
    await vi.advanceTimersByTimeAsync(0);
    await list.updateComplete;
    expect(list.querySelector('.conv-search-snippet')?.textContent).toContain('CORS headers');
    expect(list.querySelector('.conv-search-status')).toBeNull();
  });
});

// #1415 — a failed listing with nothing to render shows an error node instead
// of the silently-empty "No conversations" placeholder.
describe('conversation-list listing error state (#1415)', () => {
  let list;

  afterEach(() => {
    list?.remove();
  });

  async function mount(overrides = {}) {
    const store = Object.assign(new EventTarget(), {
      currentConvId: '',
      conversations: [],
      sessions: [],
      folders: [],
      archivedConversations: [],
      archivedFolders: [],
      systemConversations: [],
      systemFolders: [],
      conversationsError: '',
      archivedConversationsError: '',
      systemConversationsError: '',
      sessionsError: '',
      getConversationStatus: vi.fn(() => 'idle'),
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      listArchivedConversations: vi.fn(),
      listSystemConversations: vi.fn(),
      ...overrides,
    });
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    return { list, store };
  }

  const noConversations = () => list.querySelector('.conv-list')?.textContent.includes('No conversations');

  it('renders an error node when the active listing failed and nothing renders', async () => {
    await mount({ conversationsError: 'Internal Server Error (500)' });
    const error = list.querySelector('.conv-list-error');
    expect(error).toBeTruthy();
    expect(error.textContent).toBe('Internal Server Error (500)');
    expect(error.getAttribute('role')).toBe('alert');
    expect(noConversations()).toBe(false);
  });

  it('renders the sessions error when only the hierarchy listing failed', async () => {
    await mount({ sessionsError: 'Could not reach the server' });
    const error = list.querySelector('.conv-list-error');
    expect(error?.textContent).toBe('Could not reach the server');
  });

  it('keeps the placeholder when nothing failed', async () => {
    await mount();
    expect(list.querySelector('.conv-list-error')).toBeNull();
    expect(noConversations()).toBe(true);
  });

  it('keeps stale rows instead of an error node when a refresh failed', async () => {
    await mount({
      conversations: [{ conv_id: 'c1', title: 'Stale chat' }],
      conversationsError: 'boom (500)',
    });
    expect(list.querySelector('.conv-list-error')).toBeNull();
    expect(list.querySelector('.conv-title')?.textContent).toBe('Stale chat');
  });

  it('renders the archived section error when its listing failed', async () => {
    await mount({ archivedConversationsError: 'boom (500)' });
    // Navigate to the archived section like a breadcrumb click would.
    list._chatSection = '_archived';
    await list.updateComplete;
    expect(list.querySelector('.conv-list-error')?.textContent).toBe('boom (500)');
  });

  it('renders the system section error when its listing failed', async () => {
    await mount({ systemConversationsError: 'boom (503)' });
    list._chatSection = '_system';
    await list.updateComplete;
    expect(list.querySelector('.conv-list-error')?.textContent).toBe('boom (503)');
  });

  it('clears the error node when a later refresh succeeds', async () => {
    const { store } = await mount({ conversationsError: 'boom (500)' });
    expect(list.querySelector('.conv-list-error')).toBeTruthy();
    store.conversationsError = '';
    store.dispatchEvent(new Event('change'));
    await list.updateComplete;
    expect(list.querySelector('.conv-list-error')).toBeNull();
    expect(noConversations()).toBe(true);
  });
});

// #2321 — navigating the sidebar to another folder used to leave the previous
// folder's rows on screen until the new listing arrived. The list now shows a
// loading indicator while the store's navigation fetch is in flight, and
// same-folder background refreshes never blank the rows.
describe('conversation-list folder navigation loading (#2321)', () => {
  /** @type {any} */
  let list;
  /** @type {FakeWS} */
  let ws;
  /** @type {import('../lib/conversation-store.js').ConversationStore} */
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /**
   * Resolve functions of the in-flight deferred fetches, in call order per
   * endpoint, so overlapping requests resolve oldest-first (#1443).
   * @type {Record<string, Array<(response: Response) => void>>}
   */
  let pending;

  const jsonResponse = (body) => new Response(JSON.stringify(body), {
    headers: { 'Content-Type': 'application/json' },
  });
  const errorResponse = (body, status) => new Response(JSON.stringify({ error: body }), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

  /**
   * Resolve the oldest in-flight fetch for `endpoint` with `response`.
   * @param {string} endpoint
   * @param {Response} response
   */
  const resolveOldest = (endpoint, response) => {
    const resolve = pending[endpoint]?.shift();
    expect(resolve, `no in-flight ${endpoint} fetch to resolve`).toBeTruthy();
    resolve(response);
  };

  beforeEach(() => {
    ws = new FakeWS();
    pending = {};
    fetchMock = vi.fn((url) => {
      const href = String(url);
      const key = href.includes('/api/sessions')
        ? 'sessions'
        : href.includes('/api/conversations/archived')
          ? 'archived'
          : href.includes('/api/conversations/system')
            ? 'system'
            : 'conversations';
      return new Promise((resolve) => {
        (pending[key] ||= []).push(resolve);
      });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /**
   * Mount the list on the real store seeded with one resolved listing pair.
   * @param {object} conversationsBody the `GET /api/conversations` body
   * @param {object} [sessionsBody] the `GET /api/sessions` body
   */
  async function mountSeeded(conversationsBody, sessionsBody) {
    store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse(conversationsBody));
    if (sessionsBody !== undefined) fetchMock.mockResolvedValueOnce(jsonResponse(sessionsBody));
    await store.listConversations();
    if (sessionsBody !== undefined) await store.listSessions();
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    await list.updateComplete;
    return { list, store };
  }

  const loadingIndicator = () => list.querySelector('.conv-list-loading');
  const listBusy = () => list.querySelector('.conv-list')?.getAttribute('aria-busy');

  it('clears the old rows and shows a loading indicator until the navigation fetch resolves', async () => {
    await mountSeeded(
      { folder: '', folders: [{ name: 'Work', path: 'Work' }], conversations: [{ conv_id: 'c-old', title: 'Old chat' }] },
      { folder: '', sessions: [] },
    );
    expect(list.querySelector('.conv-item[title="Old chat"]')).toBeTruthy();

    /** @type {HTMLElement} */ (list.querySelector('.wiki-folder-item')).click();
    await list.updateComplete;

    // The old folder's rows are gone and the indicator stands in for the
    // "No conversations" placeholder while the fetch is in flight.
    expect(list.querySelector('.conv-item[title="Old chat"]')).toBeNull();
    expect(loadingIndicator()).toBeTruthy();
    expect(listBusy()).toBe('true');
    expect(list.querySelector('.conv-list')?.textContent).not.toContain('No conversations');

    // The generated client awaits header resolution before fetch; yield once
    // for the deferred requests to register.
    await flush();
    resolveOldest('conversations', jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c-new', title: 'New chat' }],
    }));
    resolveOldest('sessions', jsonResponse({
      folder: 'Work',
      sessions: [{ session_id: 'c-new', title: 'New chat', conversations: [{ conv_id: 'c-new', title: 'New chat', kind: 'parent' }] }],
    }));
    await flush();
    await list.updateComplete;

    expect(loadingIndicator()).toBeNull();
    expect(listBusy()).toBe('false');
    expect(list.querySelector('.conv-item[title="New chat"]')).toBeTruthy();
  });

  it('keeps the loading indicator up while a superseded click is still pending (#1443)', async () => {
    await mountSeeded(
      { folder: '', folders: [{ name: 'Work', path: 'Work' }], conversations: [] },
      { folder: '', sessions: [] },
    );
    const row = /** @type {HTMLElement} */ (list.querySelector('.wiki-folder-item'));
    // Two clicks before the re-render: the second supersedes the first.
    row.click();
    row.click();
    await list.updateComplete;
    await flush();
    expect(pending.conversations).toHaveLength(2);
    expect(loadingIndicator()).toBeTruthy();

    // The superseded response must not clear the indicator or apply rows.
    resolveOldest('conversations', jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c-stale', title: 'Stale chat' }],
    }));
    resolveOldest('sessions', jsonResponse({ folder: 'Work', sessions: [] }));
    await flush();
    await list.updateComplete;
    expect(loadingIndicator()).toBeTruthy();
    expect(list.querySelector('.conv-item[title="Stale chat"]')).toBeNull();

    resolveOldest('conversations', jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c-latest', title: 'Latest chat' }],
    }));
    resolveOldest('sessions', jsonResponse({ folder: 'Work', sessions: [] }));
    await flush();
    await list.updateComplete;
    expect(loadingIndicator()).toBeNull();
    expect(list.querySelector('.conv-item[title="Latest chat"]')).toBeTruthy();
  });

  it('shows the error alert when a folder navigation fails (#1415)', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});
    await mountSeeded(
      { folder: '', folders: [{ name: 'Work', path: 'Work' }], conversations: [{ conv_id: 'c-old', title: 'Old chat' }] },
      { folder: '', sessions: [] },
    );
    /** @type {HTMLElement} */ (list.querySelector('.wiki-folder-item')).click();
    await list.updateComplete;
    expect(loadingIndicator()).toBeTruthy();

    await flush();
    resolveOldest('conversations', errorResponse('boom', 500));
    resolveOldest('sessions', errorResponse('boom', 500));
    await flush();
    await list.updateComplete;

    expect(loadingIndicator()).toBeNull();
    const error = list.querySelector('.conv-list-error');
    expect(error).toBeTruthy();
    expect(error.getAttribute('role')).toBe('alert');
    expect(error.textContent).toContain('500');
    expect(list.querySelector('.conv-item[title="Old chat"]')).toBeNull();
    log.mockRestore();
  });

  it('does not blank rows or show the indicator on a reconnect refresh', async () => {
    await mountSeeded(
      { folder: '', folders: [], conversations: [{ conv_id: 'c-old', title: 'Old chat' }] },
      { folder: '', sessions: [] },
    );
    // The socket reopens: the store refetches the viewed folder in the
    // background. Rows stay on screen and no loading indicator appears.
    ws.fireOpen();
    await flush();
    await list.updateComplete;
    expect(list.querySelector('.conv-item[title="Old chat"]')).toBeTruthy();
    expect(loadingIndicator()).toBeNull();

    resolveOldest('conversations', jsonResponse({
      folder: '', folders: [], conversations: [{ conv_id: 'c-old', title: 'Old chat' }],
    }));
    resolveOldest('sessions', jsonResponse({ folder: '', sessions: [] }));
    await flush();
    await list.updateComplete;
    expect(list.querySelector('.conv-item[title="Old chat"]')).toBeTruthy();
    expect(loadingIndicator()).toBeNull();
  });
});

describe('conversation-list sidebar navigation on selection (#2358)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  /** @param {object} [storeOverrides] */
  async function mountNav(storeOverrides = {}) {
    const mounted = await mountSessionList(storeOverrides);
    list = mounted.list;
    return mounted;
  }

  it('navigates to the selected conversation parent folder', async () => {
    const { list, store } = await mountNav({ folders: [{ name: 'Work', path: 'Work' }] });
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-r1', folder: 'Work', section: '' },
    }));
    await list.updateComplete;
    expect(list._chatFolder).toBe('Work');
    expect(list._chatSection).toBe('');
    // Navigation goes through the store's folder-navigation entry point, which
    // clears stale rows and refetches the active listing and its hierarchy
    // (#2321), instead of calling the listing methods directly.
    expect(store.navigateToFolder).toHaveBeenCalledWith('', 'Work');
  });

  it('does not refetch when the selected conversation is already in view', async () => {
    const { list, store } = await mountNav();
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-r1', folder: '', section: '' },
    }));
    await list.updateComplete;
    expect(list._chatFolder).toBe('');
    expect(store.navigateToFolder).not.toHaveBeenCalled();
  });

  it('navigates to the archived section when the selection is archived', async () => {
    const { list, store } = await mountNav({ archivedConversations: [] });
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-r1', folder: '', section: '_archived' },
    }));
    await list.updateComplete;
    expect(list._chatSection).toBe('_archived');
    expect(store.navigateToFolder).toHaveBeenCalledWith('_archived', '');
  });

  it('navigates to the system section folder when the selection is a system chat', async () => {
    const { list, store } = await mountNav({ systemConversations: [] });
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-r1', folder: 'delegated', section: '_system' },
    }));
    await list.updateComplete;
    expect(list._chatSection).toBe('_system');
    expect(list._chatFolder).toBe('delegated');
    expect(store.navigateToFolder).toHaveBeenCalledWith('_system', 'delegated');
  });

  it('ignores a folder announcement for a conversation that is not selected', async () => {
    const { list, store } = await mountNav();
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-other', folder: 'Work', section: '' },
    }));
    await list.updateComplete;
    expect(list._chatFolder).toBe('');
    expect(store.navigateToFolder).not.toHaveBeenCalled();
  });

  it('renders the breadcrumbs for the folder it navigated to', async () => {
    const { list, store } = await mountNav({ folders: [{ name: 'Work', path: 'Work' }] });
    store.dispatchEvent(new CustomEvent('conv-folder', {
      detail: { convId: 'web-alice-r1', folder: 'Work', section: '' },
    }));
    await list.updateComplete;
    expect(list.querySelector('.vault-breadcrumbs')?.textContent).toContain('Work');
  });
});

// #2339/#2519/#2622 — the Chats action row's two create controls: the
// new-session menu (ordinary Chat first, then a single Specialist row whose
// flyout lists the standalone specialist profiles from GET /api/agents) and
// + Folder. The menu portals to a body-level mount and anchors to its
// trigger with `--nsm-*` variables, flipping above it when the space below is
// too small; the Specialist flyout anchors beside the popup with `--sfly-*`
// variables; specialist rows still badge their profile.
describe('new-session menu (#2519)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  const agents = [
    { name: 'worker', description: 'generic worker' },
    { name: 'auditor', description: '' },
  ];

  /** Open the menu from its trigger and return the portaled menu element. */
  async function openMenu() {
    /** @type {HTMLElement} */ (list.querySelector('.new-session-menu-btn')).click();
    await list.updateComplete;
    return /** @type {HTMLElement} */ (document.querySelector('.new-session-menu-mount .new-session-menu'));
  }

  /** Top-level popup item names; the flyout's rows are a sibling (#2622). */
  const menuItems = () => [...document.querySelectorAll('.new-session-menu-mount .new-session-menu:not(.new-session-submenu) .new-session-menu-item')]
    .map((b) => b.querySelector('.new-session-menu-item-name')?.textContent);

  /** Specialist flyout item names (#2622). */
  const specialistItems = () => [...document.querySelectorAll('.new-session-submenu .new-session-menu-item')]
    .map((b) => b.querySelector('.new-session-menu-item-name')?.textContent);

  /** The open popup's Specialist row, or null when it is absent (#2622). */
  const specialistRow = () => document.querySelector('#new-session-specialist-row');

  /**
   * Stubs the trigger's viewport rect so anchoring tests control what the
   * component measures (jsdom reports zero rects on its own).
   * @param {Partial<DOMRect>} rect
   */
  function stubTriggerRect(rect) {
    const trigger = /** @type {HTMLElement} */ (list.querySelector('.new-session-menu-btn'));
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
      left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
      toJSON: () => ({}),
      ...rect,
    }));
    return trigger;
  }

  it('always renders the + New trigger, even with no specialist profiles', async () => {
    const mounted = await mountSessionList({ agents: [] });
    list = mounted.list;
    const trigger = list.querySelector('.new-session-menu-btn');
    expect(trigger?.textContent).toContain('+ New');
    expect(trigger?.getAttribute('aria-haspopup')).toBe('menu');
    // The standalone + Chat / + Specialist buttons are gone (#2519).
    expect(list.querySelector('.new-conv-btn')).toBeFalsy();
    expect(list.querySelector('.specialist-launcher')).toBeFalsy();
    // With no agents the menu still opens — Chat is always offered.
    const menu = await openMenu();
    expect(menu).toBeTruthy();
    // Chat first, then Temporary chat (#2799); the order is the contract.
    expect(menuItems()).toEqual(['Chat', 'Temporary chat']);
    // With no profiles there is no Specialist row and no flyout (#2622).
    expect(specialistRow()).toBeNull();
    expect(document.querySelector('.new-session-submenu')).toBeNull();
  });

  it('lists Chat, Temporary chat, and a Specialist row at the top level, profiles in the flyout', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    const menu = await openMenu();
    expect(menu).toBeTruthy();
    // The top level holds Chat, Temporary chat (#2799), and the single
    // Specialist entry — the flat per-profile list is gone (#2622).
    expect(menuItems()).toEqual(['Chat', 'Temporary chat', 'Specialist']);
    expect(document.querySelector('.new-session-submenu')).toBeNull();
    // Descriptions render when present and stay out of the way when empty.
    expect(menu.querySelector('.new-session-menu-item')?.querySelector('.new-session-menu-item-desc')?.textContent)
      .toBe('A new ordinary chat');
    // Opening the Specialist row reveals the flyout with one row per profile,
    // keeping the per-profile name and description (#2339, #2622).
    /** @type {HTMLElement} */ (specialistRow()).click();
    await list.updateComplete;
    expect(specialistItems()).toEqual(['worker', 'auditor']);
    const flyoutDescs = [...document.querySelectorAll('.new-session-submenu .new-session-menu-item-desc')]
      .map((el) => el.textContent);
    expect(flyoutDescs).toEqual(['generic worker']);
    // The row announces its expanded state and submenu (#2622).
    expect(specialistRow()?.getAttribute('aria-expanded')).toBe('true');
    expect(specialistRow()?.getAttribute('aria-haspopup')).toBe('menu');
  });

  it('selecting a specialist creates the session in the current folder on the active model', async () => {
    const createConversation = vi.fn();
    const mounted = await mountSessionList({
      agents,
      createConversation,
      activeModel: 'm1',
      defaultModel: 'm2',
    });
    list = mounted.list;
    await openMenu();
    // The profile lives behind the Specialist row's flyout (#2622).
    /** @type {HTMLElement} */ (specialistRow()).click();
    await list.updateComplete;
    const item = [...document.querySelectorAll('.new-session-submenu .new-session-menu-item')]
      .find((b) => b.textContent.includes('worker'));
    /** @type {HTMLElement} */ (item).click();
    await list.updateComplete;
    expect(createConversation).toHaveBeenCalledWith('', 'm1', '', 'worker');
    // Choosing an item closes the menu — both levels (#2622).
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
    expect(document.querySelector('.new-session-submenu')).toBeNull();
  });

  it('selecting Chat creates an ordinary session with no agent', async () => {
    const createConversation = vi.fn();
    const mounted = await mountSessionList({ agents, createConversation, activeModel: 'm1', defaultModel: '' });
    list = mounted.list;
    const menu = await openMenu();
    menu.querySelector('.new-session-menu-item').click();
    await list.updateComplete;
    // Exactly the ordinary-chat signature: no agent argument at all.
    expect(createConversation).toHaveBeenCalledWith('', 'm1', '');
    expect(createConversation.mock.calls[0]).toHaveLength(3);
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
  });

  it('selecting Temporary chat creates an ephemeral session (#2799)', async () => {
    const createConversation = vi.fn();
    const mounted = await mountSessionList({ agents, createConversation, activeModel: 'm1', defaultModel: '' });
    list = mounted.list;
    const menu = await openMenu();
    const item = [...menu.querySelectorAll('.new-session-menu-item')]
      .find((b) => b.querySelector('.new-session-menu-item-name')?.textContent === 'Temporary chat');
    /** @type {HTMLElement} */ (item).click();
    await list.updateComplete;
    // The ephemeral flag rides the existing create path: no agent, no folder
    // (a throwaway chat must not touch folder state), current model.
    expect(createConversation).toHaveBeenCalledWith('', 'm1', '', '', true);
    expect(createConversation.mock.calls[0]).toHaveLength(5);
    // Choosing the item closes the menu, like every other entry.
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
  });

  it('anchors the menu above a trigger near the viewport bottom', async () => {
    // The action row hugs the viewport bottom: a trigger at (700, 620) in
    // jsdom's 1024x768 viewport leaves 96px below — too little for the menu —
    // so it flips above the trigger like the MCP panel anchors its own (#2351).
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    stubTriggerRect({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44 });
    const menu = await openMenu();
    const style = /** @type {HTMLElement} */ (menu)?.style;
    // The 384px menu no longer fits right of a trigger at x=700 in jsdom's
    // 1024px viewport, so the anchor clamps left to 1024 - 384 - 8 = 632px
    // (#2557, "still clamped to the viewport width").
    expect(style?.getPropertyValue('--nsm-left')).toBe('632px');
    expect(style?.getPropertyValue('--nsm-top')).toBe('auto');
    expect(style?.getPropertyValue('--nsm-bottom')).toBe('152px');
    // #2557 — the anchored menu is 384px (24rem) wide, up from 240px.
    expect(style?.getPropertyValue('--nsm-width')).toBe('384px');
    expect(style?.getPropertyValue('--nsm-max')).toBe('320px');
  });

  it('gives rows compact padding so the wider menu stays dense (#2557)', async () => {
    // The 24rem menu would grow tall with roomy rows, so item padding halves
    // (#2557). Load the real stylesheet so the computed values come from
    // sidebar.css, matching subagent-panel's #2292 padding test.
    const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../styles');
    const styleEl = document.createElement('style');
    styleEl.textContent = fs.readFileSync(path.join(stylesDir, 'sidebar.css'), 'utf8');
    document.head.append(styleEl);
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      const menu = await openMenu();
      const itemStyle = getComputedStyle(menu?.querySelector('.new-session-menu-item'));
      expect(itemStyle.paddingTop).toBe('0.25rem');
      expect(itemStyle.paddingBottom).toBe('0.25rem');
      // Horizontal padding and the name/description typography stay put.
      expect(itemStyle.paddingLeft).toBe('0.5rem');
      expect(itemStyle.fontSize).toBe('0.85rem');
    } finally {
      styleEl.remove();
    }
  });

  it('anchors the menu below a trigger with room underneath', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    const menu = await openMenu();
    const style = /** @type {HTMLElement} */ (menu)?.style;
    expect(style?.getPropertyValue('--nsm-left')).toBe('100px');
    expect(style?.getPropertyValue('--nsm-top')).toBe('148px');
    expect(style?.getPropertyValue('--nsm-bottom')).toBe('auto');
  });

  it('keeps the default placement when no trigger is in view', async () => {
    // jsdom reports zero rects: the component publishes no anchor variables
    // and the menu keeps its CSS default bottom-right placement.
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    const menu = await openMenu();
    const style = /** @type {HTMLElement} */ (menu)?.style;
    expect(style?.getPropertyValue('--nsm-left')).toBe('');
    expect(style?.getPropertyValue('--nsm-top')).toBe('');
  });

  it('closes on an outside click', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    const menu = await openMenu();
    expect(menu).toBeTruthy();
    document.body.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    await list.updateComplete;
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    const trigger = /** @type {HTMLElement} */ (list.querySelector('.new-session-menu-btn'));
    trigger.focus();
    await openMenu();
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await list.updateComplete;
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('closes when the sidebar leaves the Chats section', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    await openMenu();
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeTruthy();
    list.active = false;
    await list.updateComplete;
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeNull();
  });

  it('opens the specialist flyout on click and closes it again (#2622)', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    await openMenu();
    expect(document.querySelector('.new-session-submenu')).toBeNull();
    /** @type {HTMLElement} */ (specialistRow()).click();
    await list.updateComplete;
    expect(specialistItems()).toEqual(['worker', 'auditor']);
    expect(specialistRow()?.getAttribute('aria-expanded')).toBe('true');
    // Clicking the row again closes only the flyout; the popup stays open.
    /** @type {HTMLElement} */ (specialistRow()).click();
    await list.updateComplete;
    expect(document.querySelector('.new-session-submenu')).toBeNull();
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeTruthy();
  });

  it('opens the specialist flyout after the 150 ms hover delay (#2622)', async () => {
    vi.useFakeTimers();
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      await openMenu();
      /** @type {HTMLElement} */ (specialistRow()).dispatchEvent(new PointerEvent('pointerenter'));
      vi.advanceTimersByTime(149);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeNull();
      vi.advanceTimersByTime(1);
      await list.updateComplete;
      expect(specialistItems()).toEqual(['worker', 'auditor']);
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the flyout 250 ms after the pointer leaves the row (#2622)', async () => {
    vi.useFakeTimers();
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      await openMenu();
      /** @type {HTMLElement} */ (specialistRow()).dispatchEvent(new PointerEvent('pointerenter'));
      vi.advanceTimersByTime(150);
      await list.updateComplete;
      expect(specialistItems()).toEqual(['worker', 'auditor']);
      // Leaving the row starts the close delay; the flyout survives it…
      /** @type {HTMLElement} */ (specialistRow()).dispatchEvent(new PointerEvent('pointerleave'));
      vi.advanceTimersByTime(249);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeTruthy();
      // …and closes when the delay elapses. The popup stays open (#2622).
      vi.advanceTimersByTime(1);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeNull();
      expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('cancels a pending hover-open when the pointer leaves the row early (#2729)', async () => {
    vi.useFakeTimers();
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      await openMenu();
      // A sweep across the row: leave before the 150 ms hover delay elapses.
      const row = /** @type {HTMLElement} */ (specialistRow());
      row.dispatchEvent(new PointerEvent('pointerenter'));
      vi.advanceTimersByTime(100);
      row.dispatchEvent(new PointerEvent('pointerleave'));
      vi.advanceTimersByTime(100);
      await list.updateComplete;
      // The pending open was cancelled, so no flyout appears behind the
      // pointer that already moved on…
      expect(document.querySelector('.new-session-submenu')).toBeNull();
      // …and nothing re-opens it later either.
      vi.advanceTimersByTime(1000);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the flyout when the pointer enters the safe-travel corridor and then leaves it (#2729)', async () => {
    vi.useFakeTimers();
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      await openMenu();
      // Open by hover, then leave the row: the close delay starts.
      const row = /** @type {HTMLElement} */ (specialistRow());
      row.dispatchEvent(new PointerEvent('pointerenter'));
      vi.advanceTimersByTime(150);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeTruthy();
      // jsdom reports zero rects; stub the row and flyout boxes with a gap
      // between them so the corridor check has geometry to work with.
      const stubRect = (/** @type {HTMLElement} */ el, /** @type {Partial<DOMRect>} */ rect) => {
        vi.spyOn(el, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
          left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
          toJSON: () => ({}),
          ...rect,
        }));
      };
      stubRect(row, { left: 0, top: 0, right: 200, bottom: 30, width: 200, height: 30 });
      const flyout = /** @type {HTMLElement} */ (document.querySelector('.new-session-submenu'));
      stubRect(flyout, { left: 208, top: 0, right: 408, bottom: 100, width: 200, height: 100 });
      row.dispatchEvent(new PointerEvent('pointerleave'));
      vi.advanceTimersByTime(100);
      // The pointer is in the gap: the countdown is held, not dropped.
      document.dispatchEvent(new PointerEvent('pointermove', { clientX: 204, clientY: 10 }));
      vi.advanceTimersByTime(100);
      // Then it leaves the corridor entirely without entering the flyout.
      document.dispatchEvent(new PointerEvent('pointermove', { clientX: 900, clientY: 700 }));
      vi.advanceTimersByTime(1000);
      await list.updateComplete;
      // The flyout closes instead of staying sticky forever (#2729).
      expect(document.querySelector('.new-session-submenu')).toBeNull();
      // The top-level popup is unaffected.
      expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens on ArrowRight and focuses the first specialist (#2622)', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    await openMenu();
    /** @type {HTMLElement} */ (specialistRow()).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }),
    );
    await list.updateComplete;
    expect(specialistItems()).toEqual(['worker', 'auditor']);
    await vi.waitFor(() => {
      expect(document.activeElement?.textContent).toContain('worker');
    });
  });

  it('Escape from the flyout returns focus to the Specialist row and keeps the popup open (#2622)', async () => {
    const mounted = await mountSessionList({ agents });
    list = mounted.list;
    await openMenu();
    /** @type {HTMLElement} */ (specialistRow()).click();
    await list.updateComplete;
    expect(document.querySelector('.new-session-submenu')).toBeTruthy();
    // Escape originates inside the flyout, so only that level closes…
    /** @type {HTMLElement} */ (document.querySelector('.new-session-submenu .new-session-menu-item'))
      .dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await list.updateComplete;
    expect(document.querySelector('.new-session-submenu')).toBeNull();
    expect(document.activeElement).toBe(specialistRow());
    // …while the top-level popup stays open (#2622).
    expect(document.querySelector('.new-session-menu-mount .new-session-menu')).toBeTruthy();
  });

  it('keeps the flyout open while the pointer travels from the row into it (#2622)', async () => {
    vi.useFakeTimers();
    try {
      const mounted = await mountSessionList({ agents });
      list = mounted.list;
      await openMenu();
      // Open via hover, then leave the row: the close delay starts…
      const row = /** @type {HTMLElement} */ (specialistRow());
      row.dispatchEvent(new PointerEvent('pointerenter'));
      vi.advanceTimersByTime(150);
      await list.updateComplete;
      expect(document.querySelector('.new-session-submenu')).toBeTruthy();
      // jsdom reports zero rects; stub the row and flyout boxes with a gap
      // between them so the corridor check has geometry to work with.
      const stubRect = (/** @type {HTMLElement} */ el, /** @type {Partial<DOMRect>} */ rect) => {
        vi.spyOn(el, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
          left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
          toJSON: () => ({}),
          ...rect,
        }));
      };
      stubRect(row, { left: 0, top: 0, right: 200, bottom: 30, width: 200, height: 30 });
      const flyout = /** @type {HTMLElement} */ (document.querySelector('.new-session-submenu'));
      stubRect(flyout, { left: 208, top: 0, right: 408, bottom: 100, width: 200, height: 100 });
      row.dispatchEvent(new PointerEvent('pointerleave'));
      vi.advanceTimersByTime(200);
      // The pointer is in the gap between the boxes — inside both rects grown
      // by 8px — so the safe-travel corridor cancels the pending close…
      document.dispatchEvent(new PointerEvent('pointermove', { clientX: 204, clientY: 10 }));
      vi.advanceTimersByTime(300);
      await list.updateComplete;
      // …and the flyout survives the whole travel (#2622).
      expect(document.querySelector('.new-session-submenu')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('badges specialist session rows with their profile', async () => {
    const specialist = { conv_id: 'web-alice-r9', title: 'Audit session', updated_at: '2026-01-04T00:00:00+00:00', agent_profile: 'worker', status: 'idle' };
    const mounted = await mountSessionList({
      conversations: [specialist],
      sessions: [
        {
          session_id: 'web-alice-r9',
          title: 'Audit session',
          updated_at: '2026-01-04T00:00:00+00:00',
          status: 'idle',
          conversations: [{ ...specialist, kind: 'parent' }],
        },
      ],
    });
    list = mounted.list;
    const row = list.querySelector('.conv-session .conv-item');
    expect(row.textContent).toContain('Audit session');
    expect(row.querySelector('.conv-type-badge')?.textContent).toBe('worker');
  });

  it('does not badge ordinary session rows', async () => {
    const mounted = await mountSessionList();
    list = mounted.list;
    const row = list.querySelector('.conv-session .conv-item');
    expect(row.querySelector('.conv-type-badge')).toBeFalsy();
  });
});

// #2520 — creating a specialist session from the new-session menu left the
// new session idle: nothing ever kicked it off. The menu now sends one
// visible kickoff user turn once the conversation is created and selected,
// so the normal agent loop produces the specialist's introduction. Ordinary
// Chat creation sends no kickoff. The real store on a fake socket observes
// the SEND frame the kickoff rides.
describe('specialist kickoff (#2520)', () => {
  /** @type {any} */
  let list;
  /** @type {FakeWS} */
  let ws;
  /** @type {import('../lib/conversation-store.js').ConversationStore} */
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /** When true, POST /api/conversations fails like a server error. */
  let failCreate = false;

  /** The kickoff text the specialist menu sends, verbatim. */
  const KICKOFF = 'Introduce yourself, explain what you can do, and tell me what information you need to get started.';

  const jsonResponse = (body) => new Response(JSON.stringify(body), {
    headers: { 'Content-Type': 'application/json' },
  });

  beforeEach(() => {
    failCreate = false;
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn((url, options) => {
      const href = String(url);
      if (href === '/api/agents') {
        return Promise.resolve(jsonResponse({ agents: [{ name: 'worker', description: 'generic worker' }] }));
      }
      if (href === '/api/conversations' && options?.method === 'POST') {
        if (failCreate) return Promise.resolve(new Response('boom', { status: 500 }));
        const body = JSON.parse(options.body || '{}');
        return Promise.resolve(jsonResponse({
          conv_id: 'web-alice-r9', title: body.title || '', agent_profile: body.agent || '',
        }));
      }
      if (href.startsWith('/api/sessions')) return Promise.resolve(jsonResponse({ folder: '', sessions: [] }));
      return Promise.resolve(jsonResponse({ folder: '', folders: [], conversations: [] }));
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  async function mountList() {
    await store.fetchAgents();
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    await list.updateComplete;
    return list;
  }

  /**
   * Open the new-session menu and click the item whose label is included in
   * `label`. Top-level items (Chat) click directly; specialist profiles live
   * in the Specialist row's flyout now (#2622), so that path opens it first.
   */
  async function pickMenuItem(label) {
    /** @type {HTMLElement} */ (list.querySelector('.new-session-menu-btn')).click();
    await list.updateComplete;
    const topItem = [...document.querySelectorAll('.new-session-menu-mount .new-session-menu:not(.new-session-submenu) .new-session-menu-item')]
      .find((b) => b.textContent.includes(label));
    if (topItem) {
      topItem.click();
      await list.updateComplete;
      return;
    }
    const row = /** @type {HTMLElement} */ (document.querySelector('#new-session-specialist-row'));
    expect(row, 'the Specialist row').toBeTruthy();
    row.click();
    await list.updateComplete;
    const item = [...document.querySelectorAll('.new-session-submenu .new-session-menu-item')]
      .find((b) => b.textContent.includes(label));
    expect(item, `menu item ${label}`).toBeTruthy();
    /** @type {HTMLElement} */ (item).click();
    await list.updateComplete;
  }

  const sendFrames = () => ws.sent.filter((m) => m.type === MESSAGE_TYPES.SEND);

  it('creating from the specialist menu sends exactly one kickoff message', async () => {
    await mountList();
    await pickMenuItem('worker');
    await vi.waitFor(() => expect(store.currentConvId).toBe('web-alice-r9'));
    await flush();
    expect(sendFrames()).toHaveLength(1);
    expect(sendFrames()[0]).toMatchObject({ conv_id: 'web-alice-r9', text: KICKOFF });
  });

  it('creating an ordinary chat sends no kickoff', async () => {
    await mountList();
    await pickMenuItem('Chat');
    await vi.waitFor(() => expect(store.currentConvId).toBe('web-alice-r9'));
    await flush();
    expect(sendFrames()).toHaveLength(0);
  });

  it('sends no kickoff when the create fails', async () => {
    failCreate = true;
    await mountList();
    await pickMenuItem('worker');
    await flush();
    expect(sendFrames()).toHaveLength(0);
    expect(store.currentConvId).not.toBe('web-alice-r9');
  });
});

// #2519 — Home is no longer a sidebar button. On the first Chats render of a
// page load the list makes sure the store's listing includes the Home
// conversation: when the store holds none, it fetches (or lazily creates) it
// through GET /api/conversations/home and refreshes the session list so the
// row appears like any other. Session tools and notification links keep
// creating Home on their own.
describe('conversation-list Home row (#2519)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  /** @param {object} [overrides] */
  function makeStore(overrides = {}) {
    return Object.assign(new EventTarget(), {
      currentConvId: '',
      conversations: [{ conv_id: 'web-alice-r1', title: 'Root chat' }],
      sessions: [],
      pinnedSessions: [],
      folders: [],
      activeModel: '',
      defaultModel: '',
      currentFolder: '',
      selectConversation: vi.fn(),
      listConversations: vi.fn(),
      listSessions: vi.fn(),
      ...overrides,
    });
  }

  /** @param {object} store */
  async function mountList(store) {
    list = /** @type {any} */ (document.createElement('conversation-list'));
    document.body.append(list);
    list.store = store;
    list.active = true;
    await list.updateComplete;
    return list;
  }

  /** Let the fire-and-forget home fetch chain settle. */
  const settle = () => new Promise((r) => setTimeout(r, 0));

  it('fetches Home and refreshes the session list when the store holds none', async () => {
    const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
    getHome.mockResolvedValue({ conv_id: 'web-testuser-home' });
    const store = makeStore();
    await mountList(store);
    await vi.waitFor(() => expect(store.listSessions).toHaveBeenCalledWith(''));
    expect(getHome).toHaveBeenCalledTimes(1);
  });

  it('does not fetch when the flat listing already includes Home', async () => {
    const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
    const store = makeStore({
      conversations: [
        { conv_id: 'web-alice-r1', title: 'Root chat' },
        { conv_id: 'web-testuser-home', title: 'Home' },
      ],
    });
    await mountList(store);
    await settle();
    expect(getHome).not.toHaveBeenCalled();
  });

  it('recognizes Home inside the session hierarchy', async () => {
    const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
    const store = makeStore({
      conversations: [],
      sessions: [{
        session_id: 'web-testuser-home',
        title: 'Home',
        conversations: [{ conv_id: 'web-testuser-home', title: 'Home', kind: 'parent' }],
      }],
    });
    await mountList(store);
    await settle();
    expect(getHome).not.toHaveBeenCalled();
  });

  it('fetches only once per page load', async () => {
    const getHome = vi.spyOn(DefaultService, 'getHomeConversationApiConversationsHomeGet');
    getHome.mockResolvedValue({ conv_id: 'web-testuser-home' });
    const store = makeStore();
    await mountList(store);
    await vi.waitFor(() => expect(getHome).toHaveBeenCalledTimes(1));
    // Later renders (store changes, folder refreshes) never refetch Home.
    store.dispatchEvent(new Event('change'));
    store.dispatchEvent(new Event('change'));
    await list.updateComplete;
    await settle();
    expect(getHome).toHaveBeenCalledTimes(1);
  });

  it('renders no Home button anywhere in the sidebar', async () => {
    const store = makeStore();
    await mountList(store);
    expect(list.querySelector('.home-lobby-btn')).toBeFalsy();
    expect(list.textContent).not.toContain('⌂ Home');
  });
});

// Temporary chat (#2799): an ephemeral conversation created in this tab is
// tracked client-side in memory only. The sidebar lists it in its own group
// while the tab is open, excludes it from the ordinary session groups (it
// must never render twice), and drops it on close or reload — a fresh store
// starts empty, which is the reload half of the lifecycle.
describe('temporary chat section (#2799)', () => {
  /** @type {any} */
  let list;

  afterEach(() => {
    list?.remove();
    document.body.replaceChildren();
    vi.clearAllMocks();
  });

  const tempMeta = { conv_id: 'web-alice-temp1', title: 'Scratch question', updated_at: '2026-01-03T00:00:00+00:00' };

  it('lists active ephemeral conversations in their own group', async () => {
    const mounted = await mountSessionList({ ephemeralConversations: [tempMeta] });
    list = mounted.list;
    const group = list.querySelector('.conv-ephemeral');
    expect(group).toBeTruthy();
    expect(group?.querySelector('.conv-ephemeral-heading')?.textContent).toBe('Temporary');
    const row = group?.querySelector('.conv-item');
    expect(row?.querySelector('.conv-title')?.textContent).toBe('Scratch question');
    // No per-row kebab: an ephemeral conversation is not persisted, so its
    // row offers no archive/pin/move/rename action — and no "restore"
    // affordance (#2799).
    expect(row?.querySelector('details.conv-menu')).toBeFalsy();
  });

  it('marks the active ephemeral row', async () => {
    const mounted = await mountSessionList({
      ephemeralConversations: [tempMeta],
      currentConvId: tempMeta.conv_id,
    });
    list = mounted.list;
    const row = list.querySelector('.conv-ephemeral .conv-item');
    expect(row?.classList.contains('active')).toBe(true);
  });

  it('excludes ephemeral conversations from the ordinary session groups', async () => {
    // The server listing still carries the created conversation (the backend
    // lifecycle is sibling #2798), so the sidebar must render it exactly
    // once — inside the Temporary group, never duplicated in the hierarchy.
    const mounted = await mountSessionList({
      ephemeralConversations: [tempMeta],
      sessions: [{
        session_id: tempMeta.conv_id,
        title: tempMeta.title,
        updated_at: tempMeta.updated_at,
        status: 'idle',
        conversations: [{ ...tempMeta, kind: 'parent' }],
      }],
    });
    list = mounted.list;
    const rows = [...list.querySelectorAll('.conv-item')]
      .filter((el) => el.querySelector('.conv-title')?.textContent === 'Scratch question');
    expect(rows).toHaveLength(1);
    expect(rows[0].closest('.conv-ephemeral')).toBeTruthy();
  });

  it('keeps the listing usable when only a temporary chat exists', async () => {
    // With no ordinary rows, the Temporary group replaces the empty-state
    // placeholder: "No conversations" must not render above it.
    const mounted = await mountSessionList({
      ephemeralConversations: [tempMeta],
      conversations: [],
      sessions: [],
    });
    list = mounted.list;
    expect(list.querySelector('.conv-ephemeral .conv-item')).toBeTruthy();
    expect(list.textContent).not.toContain('No conversations');
  });
});
