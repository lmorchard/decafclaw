import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { applyEvent, currentSnapshot as canvasSnapshot, dismiss, resummon, setActiveConv } from '../lib/canvas-state.js';
import { showConfirm } from '../lib/confirm.js';
import {
  closeFileTab, closeVaultTab, currentSnapshot, openFileTab, openVaultTab, requestEdit,
  setActiveConv as setRightActiveConv,
} from '../lib/right-tabs.js';
import './canvas-panel.js';

// canvas-state gates every close path through the branded confirm dialog
// (#1417). Mock it so tests can assert the gate ran without rendering a dialog.
vi.mock('../lib/confirm.js', () => ({ showConfirm: vi.fn(), showPrompt: vi.fn() }));

/**
 * The right column (#2514): one tabbed surface for canvas artifact tabs plus
 * client-owned Vault and File tabs. Every tab's content stays mounted and is
 * hidden when inactive, so widget connections, editor state, scroll positions,
 * and in-flight fetches survive tab switches. The client tabs are per
 * conversation (#2743): each conversation keeps its own list, and switching
 * conversations swaps the strip for the selected conversation's tabs.
 *
 * `<wiki-page>` / `<file-page>` hosts are stubbed here: the real components
 * fetch from the server, while these tests only assert mounting, hiding,
 * activation, and refresh routing.
 */

class StubWikiPage extends HTMLElement {
  constructor() {
    super();
    this.reloads = 0;
    this.startEditingCalls = 0;
    this._page = '';
  }
  get page() { return this._page; }
  set page(v) { this._page = v; }
  reload() { this.reloads++; }
  startEditing() { this.startEditingCalls++; }
}

class StubFilePage extends HTMLElement {
  constructor() {
    super();
    this.reloads = 0;
    this._path = '';
    this.kind = 'text';
    this.readonly = false;
  }
  get path() { return this._path; }
  set path(v) { this._path = v; }
  reload() { this.reloads++; }
}

customElements.define('wiki-page', StubWikiPage);
customElements.define('file-page', StubFilePage);

let el;

async function mount() {
  el = /** @type {any} */ (document.createElement('canvas-panel'));
  document.body.append(el);
  await el.updateComplete;
  return el;
}

/** Tab labels in strip order. */
function labels() {
  return [...el.querySelectorAll('.canvas-tab-label')].map((n) => n.textContent);
}

/** Click the tab itself (not its × / ↗ buttons) in the strip. */
function clickTab(key) {
  // Keys like `vault:notes/Alpha` are safe inside a quoted attribute value.
  const tab = el.querySelector(`[data-tab-key="${key}"]`);
  /** @type {HTMLElement} */ (tab).click();
}

/** The tab-strip close button for the tab whose key matches `key`. */
function closeButton(key) {
  const tab = el.querySelector(`[data-tab-key="${key}"] .canvas-tab-close`);
  return /** @type {HTMLElement} */ (tab);
}

describe('canvas-panel right column', () => {
  beforeEach(async () => {
    // canvas-state fetches on setActiveConv; stub it so state comes only from
    // applyEvent (same pattern as canvas-state.test.js). The widget catalog
    // fetch fails the same way — widget-host degrades to its fallback note.
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    // Reset both module-level stores between cases. Client tabs are per
    // conversation (#2743), so close the tabs the previous case opened in
    // each conversation it may have touched, then select c1 in both stores.
    for (const conv of ['c1', 'c2']) {
      setRightActiveConv(conv);
      const snap = currentSnapshot();
      for (const page of snap.vaultTabs) closeVaultTab(page);
      for (const t of snap.fileTabs) closeFileTab(t.path);
    }
    vi.mocked(showConfirm).mockClear();
    await setActiveConv('c1');
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    setRightActiveConv('c1');
  });

  afterEach(() => {
    el?.remove();
    el = null;
    vi.unstubAllGlobals();
  });

  it('lists canvas artifact tabs first, then Vault tabs, then File tabs', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    openVaultTab('notes/Alpha');
    openVaultTab('notes/Beta');
    openFileTab({ path: 'docs/a.md' });
    await mount();
    expect(labels()).toEqual(['Canvas One', 'Alpha', 'Beta', 'a.md']);
  });

  it('opening a client tab shows the client pane while canvas hosts stay mounted', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    openVaultTab('notes/Alpha');
    await mount();
    const canvasBody = el.querySelector('main.canvas-body');
    const clientBody = el.querySelector('.canvas-client-body');
    expect(canvasBody?.hidden).toBe(true);
    expect(clientBody?.hidden).toBe(false);
    // The canvas widget host is still mounted (hidden), not destroyed.
    expect(el.querySelector('dc-widget-host')).not.toBeNull();
    expect(el.querySelector('canvas-panel wiki-page, wiki-page')).not.toBeNull();
    expect(/** @type {any} */ (el.querySelector('wiki-page')).page).toBe('notes/Alpha');
  });

  it('keeps inactive client hosts mounted and hidden', async () => {
    openVaultTab('notes/Alpha');
    openVaultTab('notes/Beta'); // becomes active
    await mount();
    const hosts = [...el.querySelectorAll('wiki-page')];
    expect(hosts.length).toBe(2);
    const alpha = hosts.find((h) => h.page === 'notes/Alpha');
    const beta = hosts.find((h) => h.page === 'notes/Beta');
    expect(alpha?.hidden).toBe(true);
    expect(beta?.hidden).toBe(false);
  });

  it('clicking a canvas tab hands the column back to the canvas pane', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    openVaultTab('notes/Alpha');
    await mount();
    expect(el.querySelector('main.canvas-body').hidden).toBe(true);
    clickTab('t1');
    await el.updateComplete;
    // Client tab is still open (mounted, hidden); the canvas pane shows again.
    expect(el.querySelector('main.canvas-body').hidden).toBe(false);
    expect(el.querySelector('.canvas-client-body').hidden).toBe(true);
    expect(currentSnapshot().vaultTabs).toEqual(['notes/Alpha']);
    expect(/** @type {any} */ (el.querySelector('wiki-page')).hidden).toBe(true);
  });

  it('re-opening an open tab refreshes the mounted host instead of remounting', async () => {
    openVaultTab('notes/Alpha');
    await mount();
    const host = /** @type {any} */ (el.querySelector('wiki-page'));
    openVaultTab('notes/Alpha'); // rev bump: refresh, not duplicate
    await el.updateComplete;
    expect(el.querySelectorAll('wiki-page').length).toBe(1);
    expect(el.querySelector('wiki-page')).toBe(host);
    expect(host.reloads).toBe(1);
    expect(host.page).toBe('notes/Alpha');
  });

  it('re-opening an open file tab refreshes the mounted host', async () => {
    openFileTab({ path: 'docs/a.md' });
    await mount();
    const host = /** @type {any} */ (el.querySelector('file-page'));
    openFileTab({ path: 'docs/a.md' });
    await el.updateComplete;
    expect(el.querySelectorAll('file-page').length).toBe(1);
    expect(el.querySelector('file-page')).toBe(host);
    expect(host.reloads).toBe(1);
  });

  it('routes the strip close buttons through wiki-close / file-close events', async () => {
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    await mount();
    const events = [];
    const listener = (e) => events.push({ type: e.type, detail: e.detail });
    document.addEventListener('wiki-close', listener);
    document.addEventListener('file-close', listener);
    try {
      closeButton('vault:notes/Alpha').click();
      closeButton('file:docs/a.md').click();
    } finally {
      document.removeEventListener('wiki-close', listener);
      document.removeEventListener('file-close', listener);
    }
    expect(events).toEqual([
      { type: 'wiki-close', detail: { page: 'notes/Alpha' } },
      { type: 'file-close', detail: { path: 'docs/a.md' } },
    ]);
  });

  it('canvas tab closes route through the confirm-gated closeTabFromUi', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    await mount();
    expect(showConfirm).not.toHaveBeenCalled();
    closeButton('t1').click();
    // The confirm gate runs before any close: denied → the tab survives and
    // no close POST is sent (fetch is stubbed, so a direct closeTabById would
    // have removed the tab from local state on a microtask).
    await vi.waitFor(() => expect(showConfirm).toHaveBeenCalledWith('Close tab "Canvas One"?'));
    await Promise.resolve();
    expect(canvasSnapshot().tabs.map((t) => t.id)).toEqual(['t1']);
    const closePosts = /** @type {any} */ (globalThis.fetch).mock.calls
      .filter((c) => String(c[0]).includes('close_tab'));
    expect(closePosts).toEqual([]);
  });

  it('consumes an edit request by starting the page tab in edit mode', async () => {
    openVaultTab('notes/Alpha');
    await mount();
    requestEdit('notes/Alpha');
    await el.updateComplete;
    const host = /** @type {any} */ (el.querySelector('wiki-page'));
    expect(host.startEditingCalls).toBe(1);
    expect(currentSnapshot().editRequest).toBeNull();
  });

  // --- Per-conversation client tabs (#2743) ---------------------------------
  // The client tab list belongs to the selected conversation: switching
  // conversations swaps the merged strip for the new conversation's list and
  // clears the previous conversation's active client tab.

  it('swaps the client tab strip on conversation switch', async () => {
    setRightActiveConv('c1');
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    await mount();
    expect(labels()).toEqual(['Alpha', 'a.md']);

    setRightActiveConv('c2');
    await el.updateComplete;
    // Conversation c2 has no client tabs: A's tabs do not leak into it and
    // its active client tab is cleared.
    expect(labels()).toEqual([]);
    expect(currentSnapshot().active).toBeNull();

    setRightActiveConv('c1');
    await el.updateComplete;
    // Switching back restores A's tabs and the active one.
    expect(labels()).toEqual(['Alpha', 'a.md']);
    expect(currentSnapshot().active).toEqual({ kind: 'file', id: 'docs/a.md' });
  });

  it('prunes the previous conversation client hosts on switch', async () => {
    setRightActiveConv('c1');
    openVaultTab('notes/Alpha');
    await mount();
    expect(el.querySelector('wiki-page')).not.toBeNull();
    setRightActiveConv('c2');
    await el.updateComplete;
    expect(el.querySelector('wiki-page')).toBeNull();
  });

  it('the same path in two conversations gets independent hosts', async () => {
    setRightActiveConv('c1');
    openVaultTab('notes/Alpha');
    await mount();
    const hostA = el.querySelector('wiki-page');
    setRightActiveConv('c2');
    await el.updateComplete;
    openVaultTab('notes/Alpha');
    await el.updateComplete;
    const hostB = el.querySelector('wiki-page');
    expect(hostB).not.toBeNull();
    expect(hostB).not.toBe(hostA);
  });

  // --- Collapse rail (#2571) -------------------------------------------------
  // Dismissing the column collapses it to a ~2rem rail instead of zero width:
  // the rail shows the active-tab label rotated vertically and carries the
  // status dot that holds the unread indicator (moved from the retired
  // chat-controls resummon pill).

  /** The collapse rail button, if rendered. */
  function rail() {
    return /** @type {any} */ (el.querySelector('button.canvas-rail'));
  }

  it('collapsed column renders the rail with the active canvas tab label', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    await mount();
    expect(rail()).toBeNull();
    dismiss();
    await el.updateComplete;
    expect(canvasSnapshot().visible).toBe(false);
    const button = rail();
    expect(button).not.toBeNull();
    expect(button.querySelector('.canvas-rail-label').textContent).toBe('Canvas One');
    // The rail carries the status dot (new home of the unread indicator).
    expect(button.querySelector('.canvas-rail-dot')).not.toBeNull();
    expect(button.dataset.unread).toBe('false');
  });

  it('the rail label works for client Vault and File tabs', async () => {
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    await mount();
    dismiss();
    await el.updateComplete;
    // The File tab is the active one (opened last); its basename is the label.
    expect(rail().querySelector('.canvas-rail-label').textContent).toBe('a.md');
    // Switching to the Vault tab updates the rail label.
    openVaultTab('notes/Alpha');
    await el.updateComplete;
    expect(rail().querySelector('.canvas-rail-label').textContent).toBe('Alpha');
  });

  it('the rail dot reflects pending canvas work while collapsed', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    await mount();
    dismiss();
    await el.updateComplete;
    expect(rail().dataset.unread).toBe('false');
    // An update while dismissed lights the dot — the indicator the old
    // resummon pill used to show.
    applyEvent({ conv_id: 'c1', kind: 'update' });
    await el.updateComplete;
    expect(rail().dataset.unread).toBe('true');
    expect(rail().getAttribute('aria-label')).toBe('Expand panel (unread update)');
    // Expanding clears the unread flag and removes the rail.
    resummon();
    await el.updateComplete;
    expect(rail()).toBeNull();
    expect(canvasSnapshot().unreadDot).toBe(false);
    expect(canvasSnapshot().visible).toBe(true);
  });

  it('clicking the rail expands the column', async () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Canvas One', widget_type: 'code_block', data: {} },
    });
    openVaultTab('notes/Alpha');
    await mount();
    dismiss();
    await el.updateComplete;
    expect(rail()).not.toBeNull();
    rail().click();
    await el.updateComplete;
    expect(canvasSnapshot().visible).toBe(true);
    expect(canvasSnapshot().activeTabId).toBe('t1');
    expect(currentSnapshot().vaultTabs).toEqual(['notes/Alpha']);
    expect(rail()).toBeNull();
    expect(localStorage.getItem('canvas-dismissed.c1')).toBeNull();
  });
});