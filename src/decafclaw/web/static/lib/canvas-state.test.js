import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  applyEvent, closeTabById, closeTabFromUi, currentSnapshot, deleteArtifact, dismiss, retainedConvIds, resummon, setActiveConv, switchToTab,
} from './canvas-state.js';
import { MAX_RETAINED_CONVS } from './bounded-map.js';

/**
 * `closeTabById` must remove the tab from local state on its own.
 *
 * The server confirms a close by broadcasting `canvas_update` over /ws/chat,
 * but the terminal widget calls this when it discovers the server restarted —
 * exactly when that socket is least able to deliver. The reconnect path does
 * re-send SELECT_CONV now (#704), so the broadcast eventually reaches a
 * subscribed socket, but only once the reconnect backoff has elapsed — long
 * after this close completed. Relying on the push left dead tabs on screen
 * until a full page reload.
 */
describe('closeTabById', () => {
  beforeEach(async () => {
    // setActiveConv fetches; stub it so state comes from applyEvent below.
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    await setActiveConv('c1');
    // The store is module-level and survives between cases; the stubbed fetch
    // above means setActiveConv won't overwrite it. Reset explicitly.
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'One', widget_type: 'terminal', data: {} },
    });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't2',
      tab: { id: 't2', label: 'Two', widget_type: 'terminal', data: {} },
    });
  });

  it('removes the tab locally without waiting for the server broadcast', async () => {
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1', 't2']);

    await closeTabById('c1', 't2');

    // No canvas_update was applied — only the optimistic path ran.
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1']);
    expect(currentSnapshot().activeTabId).toBe('t1');
  });

  it('still POSTs to the server', async () => {
    await closeTabById('c1', 't2');
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    const post = calls.find((/** @type {any[]} */ c) => String(c[0]).includes('close_tab'));
    expect(post).toBeTruthy();
    expect(JSON.parse(post[1].body)).toEqual({ tab_id: 't2' });
    expect(post[1]).toEqual(expect.objectContaining({
      method: 'POST', credentials: 'same-origin',
    }));
  });

  it('is idempotent when the server echo arrives afterwards', async () => {
    await closeTabById('c1', 't2');
    applyEvent({
      conv_id: 'c1', kind: 'close_tab', closed_tab_id: 't2', active_tab: 't1',
    });
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1']);
  });

  it('ignores a tab id it does not know about', async () => {
    await closeTabById('c1', 'nope');
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1', 't2']);
  });

  it('uses the typed active-tab operation without reading its response', async () => {
    await switchToTab('t1');
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    const post = calls.find((/** @type {any[]} */ c) => String(c[0]).includes('active_tab'));
    expect(post[0]).toBe('/api/canvas/c1/active_tab');
    expect(post[1]).toEqual(expect.objectContaining({
      method: 'POST', credentials: 'same-origin',
    }));
    expect(JSON.parse(post[1].body)).toEqual({ tab_id: 't1' });
  });
});

/**
 * #1415 — REST error policy: failed canvas state calls are recorded with the
 * wrapper's wording. Expected HTTP statuses go to debug (no warn noise);
 * transport and decode failures keep the warning.
 */
describe('REST error policy (#1415)', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it.each([401, 500])('records a failed state load at debug on HTTP %s', async (status) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status, headers: { 'Content-Type': 'application/json' } })));
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await setActiveConv('c1');
    expect(debug).toHaveBeenCalledExactlyOnceWith('canvas state load failed', `Request failed (HTTP ${status})`);
    expect(warn).not.toHaveBeenCalled();
  });

  it('warns on a state load transport failure', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    const debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await setActiveConv('c1');
    expect(warn).toHaveBeenCalledExactlyOnceWith('canvas state load failed', expect.any(TypeError));
    expect(debug).not.toHaveBeenCalled();
  });

  it('warns on a failed close_tab POST without touching local state', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await closeTabById('c1', 'tX');
    expect(warn).toHaveBeenCalledExactlyOnceWith('canvas close_tab POST failed', expect.any(TypeError));
  });

  it('warns on a failed active_tab POST without touching local state', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('offline'); }));
    await setActiveConv('c1'); // sets the active conversation; its own failure precedes the spy
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    await switchToTab('t1');
    expect(warn).toHaveBeenCalledExactlyOnceWith('canvas active_tab POST failed', expect.any(TypeError));
  });
});

/**
 * `closeTabFromUi` is the single confirm point for every UI close path (tab
 * [×], Delete key). It must confirm through the branded dialog (#1417) —
 * DOM-assertable, and never the native `window.confirm`.
 */
describe('closeTabFromUi', () => {
  beforeEach(async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    await setActiveConv('c1');
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'One', widget_type: 'terminal', data: {} },
    });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't2',
      tab: { id: 't2', label: 'Two', widget_type: 'code_block', data: {} },
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    document.body.innerHTML = '';
  });

  it('confirms through the branded dialog, not native window.confirm', async () => {
    const nativeConfirm = vi.spyOn(window, 'confirm').mockReturnValue(true);

    // Not awaited: the promise is pending on the dialog answer.
    const closing = closeTabFromUi('t1');

    expect(nativeConfirm).not.toHaveBeenCalled();
    const message = document.querySelector('.dc-confirm-dialog .dc-confirm-message');
    expect(message?.textContent).toBe(
      'Close this terminal? The shell session will be terminated.');

    document.querySelector('.dc-confirm-dialog .dc-confirm-ok')?.click();
    await closing;

    expect(nativeConfirm).not.toHaveBeenCalled();
    // The close proceeded: tab gone, POST issued.
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t2']);
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    expect(calls.some((/** @type {any[]} */ c) => String(c[0]).includes('close_tab'))).toBe(true);
  });

  it('uses the generic prompt for non-terminal tabs', async () => {
    const closing = closeTabFromUi('t2');

    const message = document.querySelector('.dc-confirm-dialog .dc-confirm-message');
    expect(message?.textContent).toBe('Close tab "Two"?');

    document.querySelector('.dc-confirm-dialog .dc-confirm-cancel')?.click();
    await closing;

    // Cancel: no close, tab remains.
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1', 't2']);
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    expect(calls.some((/** @type {any[]} */ c) => String(c[0]).includes('close_tab'))).toBe(false);
  });

  it('cancels on Escape without closing', async () => {
    const closing = closeTabFromUi('t1');

    /** @type {HTMLElement} */ (document.activeElement).dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Escape' }));
    await closing;

    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1', 't2']);
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    expect(calls.some((/** @type {any[]} */ c) => String(c[0]).includes('close_tab'))).toBe(false);
  });
});

/**
 * Background creation (#1024) keeps the reader's view. `background: true` on a
 * `new_tab` event must preserve the active tab and a dismissed panel while
 * still making the new tab discoverable.
 */
describe('background new_tab', () => {
  const tab = (id, label) => ({ id, label, widget_type: 'terminal', data: {} });

  beforeEach(async () => {
    localStorage.clear();
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    await setActiveConv('c1');
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1', background: false, tab: tab('t1', 'One'),
    });
  });

  it('foreground creation still selects the new tab and reveals the panel', () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't2', background: false, tab: tab('t2', 'Two'),
    });
    const snap = currentSnapshot();
    expect(snap.activeTabId).toBe('t2');
    expect(snap.visible).toBe(true);
    expect(localStorage.getItem('canvas-dismissed.c1')).toBeNull();
  });

  it('keeps the existing selection and visible panel', () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1', background: true, tab: tab('t2', 'Two'),
    });
    const snap = currentSnapshot();
    expect(snap.tabs.map(t => t.id)).toEqual(['t1', 't2']);
    expect(snap.activeTabId).toBe('t1');
    expect(snap.visible).toBe(true);
    expect(snap.unreadDot).toBe(false);
    expect(localStorage.getItem('canvas-dismissed.c1')).toBeNull();
  });

  it('does not select a background tab when it is updated', () => {
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1', background: true, tab: tab('t2', 'Two'),
    });
    applyEvent({
      conv_id: 'c1', kind: 'update', active_tab: 't1',
      tab: { ...tab('t2', 'Two'), data: { revised: true } },
    });
    expect(currentSnapshot().activeTabId).toBe('t1');
  });

  it('preserves a dismissed panel and raises the unread dot', () => {
    dismiss();
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1', background: true, tab: tab('t2', 'Two'),
    });
    const snap = currentSnapshot();
    expect(snap.visible).toBe(false);
    expect(snap.activeTabId).toBe('t1');
    expect(snap.unreadDot).toBe(true);
    expect(localStorage.getItem('canvas-dismissed.c1')).toBe('true');
  });

  it('stays hidden on an empty canvas with the new tab as a valid selection', () => {
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 'n1', background: true, tab: tab('n1', 'Prepared'),
    });
    let snap = currentSnapshot();
    expect(snap.visible).toBe(false);
    expect(snap.activeTabId).toBe('n1');
    expect(snap.unreadDot).toBe(true);

    resummon();
    snap = currentSnapshot();
    expect(snap.visible).toBe(true);
    expect(snap.activeTabId).toBe('n1');
    expect(snap.tabs.map(t => t.id)).toEqual(['n1']);
  });

  it('a foreground creation after an empty background reveal clears the hidden state', () => {
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 'n1', background: true, tab: tab('n1', 'Prepared'),
    });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 'n2', background: false, tab: tab('n2', 'Shown'),
    });
    const snap = currentSnapshot();
    expect(snap.visible).toBe(true);
    expect(snap.activeTabId).toBe('n2');
    expect(localStorage.getItem('canvas-dismissed.c1')).toBeNull();
  });
});

/**
 * Deleting an artifact (#2083) must not leave tabs bound to a dead id. The
 * server removes content and closes the views; this path mirrors the close
 * locally and confirms before the destructive call.
 */
describe('deleteArtifact', () => {
  beforeEach(async () => {
    vi.stubGlobal('fetch', vi.fn(async (url) => {
      if (String(url).includes('delete_artifact')) {
        return new Response(JSON.stringify({
          ok: true, closed_tab_ids: ['t1', 't2'], active_tab: null,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response('{}', { status: 500, headers: { 'Content-Type': 'application/json' } });
    }));
    await setActiveConv('c1');
    applyEvent({ conv_id: 'c1', kind: 'clear' });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't1',
      tab: { id: 't1', label: 'Doc', widget_type: 'markdown_document', data: { content: '# D' }, artifact_id: 'artifact_1' },
    });
    applyEvent({
      conv_id: 'c1', kind: 'new_tab', active_tab: 't2',
      tab: { id: 't2', label: 'Doc copy', widget_type: 'markdown_document', data: { content: '# D' }, artifact_id: 'artifact_1' },
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    document.body.innerHTML = '';
  });

  it('confirms, then closes the deleted artifact views locally', async () => {
    const deleting = deleteArtifact('c1', 'artifact_1');
    const message = document.querySelector('.dc-confirm-dialog .dc-confirm-message');
    expect(message?.textContent).toContain('Every open tab showing it will be closed');
    document.querySelector('.dc-confirm-dialog .dc-confirm-ok')?.click();
    await deleting;

    expect(currentSnapshot().tabs.map(t => t.id)).toEqual([]);
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    const post = calls.find((/** @type {any[]} */ c) => String(c[0]).includes('delete_artifact'));
    expect(JSON.parse(post[1].body)).toEqual({ artifact_id: 'artifact_1' });
  });

  it('does nothing when the confirm is cancelled', async () => {
    const deleting = deleteArtifact('c1', 'artifact_1');
    document.querySelector('.dc-confirm-dialog .dc-confirm-cancel')?.click();
    await deleting;

    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1', 't2']);
    const calls = /** @type {any} */ (globalThis.fetch).mock.calls;
    expect(calls.some((/** @type {any[]} */ c) => String(c[0]).includes('delete_artifact'))).toBe(false);
  });
});

/**
 * #2708 — the per-conversation canvas cache is bounded: entries past the
 * bound are evicted least-recently-used, and the active conversation is
 * pinned so it never loses its tabs to eviction.
 */
describe('per-conversation bound (#2708)', () => {
  const tab = (id, label) => ({ id, label, widget_type: 'terminal', data: {} });
  const newTab = (convId, id, label) => ({
    conv_id: convId, kind: 'new_tab', active_tab: id, background: false, tab: tab(id, label),
  });

  beforeEach(() => {
    // setActiveConv fetches; a failing stub keeps the cache as the only
    // source of state, so "restored" below can only mean "survived".
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', {
      status: 500, headers: { 'Content-Type': 'application/json' },
    })));
    vi.spyOn(console, 'debug').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('retains at most MAX_RETAINED_CONVS conversations', () => {
    for (let i = 0; i < MAX_RETAINED_CONVS + 20; i++) {
      applyEvent(newTab(`bound-${i}`, 't1', 'One'));
    }
    expect(retainedConvIds().length).toBeLessThanOrEqual(MAX_RETAINED_CONVS);
    expect(retainedConvIds()).toContain(`bound-${MAX_RETAINED_CONVS + 19}`);
  });

  it('never evicts the active conversation', async () => {
    await setActiveConv('bound-active');
    applyEvent(newTab('bound-active', 't1', 'One'));
    for (let i = 0; i < MAX_RETAINED_CONVS + 10; i++) {
      applyEvent(newTab(`other-${i}`, 't1', 'One'));
    }
    expect(retainedConvIds()).toContain('bound-active');
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1']);
  });

  it('switching away and back restores the state while the entry survives', async () => {
    await setActiveConv('bound-a');
    applyEvent(newTab('bound-a', 't1', 'One'));
    await setActiveConv('bound-b');
    // Churn stays under the bound, so bound-a's entry survives...
    for (let i = 0; i < 5; i++) applyEvent(newTab(`other-${i}`, 't1', 'One'));
    // ...and switching back restores it from the cache (the failing fetch
    // stub above means a refetch could not produce these tabs).
    await setActiveConv('bound-a');
    expect(currentSnapshot().tabs.map(t => t.id)).toEqual(['t1']);
  });
});
