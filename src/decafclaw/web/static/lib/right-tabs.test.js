import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  activateClientTab, clearActive, closeFileTab, closeVaultTab, consumeEditRequest,
  currentSnapshot, hasClientTabs, openFileTab, openVaultTab, requestEdit, restoreClientTabs,
  subscribe,
} from './right-tabs.js';

/**
 * The right-column client tab store (#2514): Vault pages and workspace files
 * open as tabs beside the canvas artifact tabs. The open list and the active
 * tab persist in localStorage under `right-panel-tabs` (#2572); the saved
 * column width is a separate child of #2514.
 */
describe('right-tabs store', () => {
  beforeEach(() => {
    // The store is module-level and survives between cases; close everything
    // that a previous case opened so each test starts from an empty column.
    const snap = currentSnapshot();
    for (const page of snap.vaultTabs) closeVaultTab(page);
    for (const t of snap.fileTabs) closeFileTab(t.path);
  });

  it('openVaultTab adds a tab and makes it active', () => {
    openVaultTab('notes/Alpha');
    const snap = currentSnapshot();
    expect(snap.vaultTabs).toEqual(['notes/Alpha']);
    expect(snap.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
    expect(hasClientTabs()).toBe(true);
  });

  it('openFileTab adds a tab, defaulting kind to text', () => {
    openFileTab({ path: 'docs/readme.md' });
    const snap = currentSnapshot();
    expect(snap.fileTabs).toEqual([{ path: 'docs/readme.md', kind: 'text', readonly: false }]);
    expect(snap.active).toEqual({ kind: 'file', id: 'docs/readme.md' });
  });

  it('ignores empty paths', () => {
    openVaultTab('');
    openFileTab({ path: '' });
    expect(currentSnapshot().vaultTabs).toEqual([]);
    expect(currentSnapshot().fileTabs).toEqual([]);
    expect(hasClientTabs()).toBe(false);
  });

  it('re-opening an open tab bumps rev instead of duplicating it', () => {
    openVaultTab('notes/Alpha');
    const revBefore = currentSnapshot().rev;
    openVaultTab('notes/Alpha');
    const snap = currentSnapshot();
    expect(snap.vaultTabs).toEqual(['notes/Alpha']);
    expect(snap.rev).toBe(revBefore + 1);
    expect(snap.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
  });

  it('re-opening an open file tab updates kind/readonly and bumps rev', () => {
    openFileTab({ path: 'docs/a.md', kind: 'text' });
    const revBefore = currentSnapshot().rev;
    openFileTab({ path: 'docs/a.md', kind: 'image', readonly: true });
    const snap = currentSnapshot();
    expect(snap.fileTabs).toEqual([{ path: 'docs/a.md', kind: 'image', readonly: true }]);
    expect(snap.rev).toBe(revBefore + 1);
  });

  it('activateClientTab focuses an open tab without bumping rev', () => {
    openVaultTab('notes/Alpha');
    openVaultTab('notes/Beta');
    const revBefore = currentSnapshot().rev;
    activateClientTab('vault', 'notes/Alpha');
    const snap = currentSnapshot();
    expect(snap.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
    expect(snap.rev).toBe(revBefore);
  });

  it('activateClientTab is a no-op for a tab that is not open', () => {
    openVaultTab('notes/Alpha');
    activateClientTab('file', 'docs/missing.md');
    expect(currentSnapshot().active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
  });

  it('closeVaultTab unmounts the tab and falls back to another client tab', () => {
    openVaultTab('notes/Alpha');
    openVaultTab('notes/Beta');
    closeVaultTab('notes/Beta');
    const snap = currentSnapshot();
    expect(snap.vaultTabs).toEqual(['notes/Alpha']);
    // Closing the active tab focuses the last remaining client tab.
    expect(snap.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
  });

  it('closeFileTab with no client tabs left hands the column back to canvas', () => {
    openFileTab({ path: 'docs/a.md' });
    closeFileTab('docs/a.md');
    const snap = currentSnapshot();
    expect(snap.fileTabs).toEqual([]);
    expect(snap.active).toBeNull();
    expect(hasClientTabs()).toBe(false);
  });

  it('closeVaultTab keeps the active tab when it survives', () => {
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    closeVaultTab('notes/Alpha');
    expect(currentSnapshot().active).toEqual({ kind: 'file', id: 'docs/a.md' });
  });

  it('clearActive hands the column back to the canvas pane', () => {
    openVaultTab('notes/Alpha');
    clearActive();
    expect(currentSnapshot().active).toBeNull();
    // The tab list is untouched — only the shown pane changes.
    expect(currentSnapshot().vaultTabs).toEqual(['notes/Alpha']);
  });

  it('snapshots are copies: mutating one does not corrupt the store', () => {
    openVaultTab('notes/Alpha');
    const snap = currentSnapshot();
    snap.vaultTabs.push('notes/Hacked');
    snap.fileTabs.push({ path: 'x', kind: 'text', readonly: false });
    snap.active = null;
    const fresh = currentSnapshot();
    expect(fresh.vaultTabs).toEqual(['notes/Alpha']);
    expect(fresh.fileTabs).toEqual([]);
    expect(fresh.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
  });

  it('subscribe fires on every change and unsubscribe stops it', () => {
    const seen = [];
    const unsubscribe = subscribe((snap) => seen.push(snap));
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    unsubscribe();
    openVaultTab('notes/Beta');
    expect(seen.length).toBe(2);
    expect(seen[1].active).toEqual({ kind: 'file', id: 'docs/a.md' });
    expect(currentSnapshot().vaultTabs).toEqual(['notes/Alpha', 'notes/Beta']);
  });

  it('a throwing subscriber does not break the store or other subscribers', () => {
    const seen = [];
    subscribe(() => { throw new Error('boom'); });
    subscribe((snap) => seen.push(snap.active));
    openVaultTab('notes/Alpha');
    expect(seen).toEqual([{ kind: 'vault', id: 'notes/Alpha' }]);
  });

  it('edit requests are queued and consumed', () => {
    requestEdit('notes/Alpha');
    expect(currentSnapshot().editRequest).toBe('notes/Alpha');
    consumeEditRequest('notes/Alpha');
    expect(currentSnapshot().editRequest).toBeNull();
    // Consuming an unknown request is a no-op.
    consumeEditRequest('notes/Alpha');
    expect(currentSnapshot().editRequest).toBeNull();
  });
});

/**
 * Persistence (#2572): the open client tab list and the active tab survive a
 * reload via localStorage `right-panel-tabs`. Malformed or dangling entries
 * are dropped; unavailable or corrupt storage starts clean.
 */
describe('right-tabs persistence', () => {
  beforeEach(() => {
    // Same hygiene as the in-memory describe above: the store is module-level
    // and survives between cases, so close everything a previous case opened.
    const snap = currentSnapshot();
    for (const page of snap.vaultTabs) closeVaultTab(page);
    for (const t of snap.fileTabs) closeFileTab(t.path);
  });

  /**
   * Stub localStorage with a plain backing object.
   * @param {Record<string, string>} [initial]
   * @returns {Record<string, string>} the backing store
   */
  function stubStorage(initial = {}) {
    const store = { ...initial };
    vi.stubGlobal('localStorage', {
      getItem: (key) => (key in store ? store[key] : null),
      setItem: (key, value) => { store[key] = String(value); },
      removeItem: (key) => { delete store[key]; },
      clear: () => { for (const k of Object.keys(store)) delete store[k]; },
    });
    return store;
  }

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('openVaultTab and openFileTab persist the tab list and the active tab', () => {
    const store = stubStorage();
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md', kind: 'image', readonly: true });
    expect(JSON.parse(store['right-panel-tabs'])).toEqual({
      vaultTabs: ['notes/Alpha'],
      fileTabs: [{ path: 'docs/a.md', kind: 'image', readonly: true }],
      active: { kind: 'file', id: 'docs/a.md' },
    });
  });

  it('focusing a tab updates the stored active tab', () => {
    stubStorage();
    openVaultTab('notes/Alpha');
    openVaultTab('notes/Beta');
    activateClientTab('vault', 'notes/Alpha');
    expect(JSON.parse(localStorage.getItem('right-panel-tabs')).active).toEqual({
      kind: 'vault',
      id: 'notes/Alpha',
    });
  });

  it('closing a tab updates the stored list and active tab', () => {
    stubStorage();
    openVaultTab('notes/Alpha');
    openFileTab({ path: 'docs/a.md' });
    closeFileTab('docs/a.md');
    const data = JSON.parse(localStorage.getItem('right-panel-tabs'));
    expect(data.fileTabs).toEqual([]);
    // Closing the active file tab falls back to the remaining vault tab.
    expect(data.active).toEqual({ kind: 'vault', id: 'notes/Alpha' });
  });

  it('clearActive stores a null active tab and keeps the list', () => {
    stubStorage();
    openVaultTab('notes/Alpha');
    clearActive();
    const data = JSON.parse(localStorage.getItem('right-panel-tabs'));
    expect(data.vaultTabs).toEqual(['notes/Alpha']);
    expect(data.active).toBeNull();
  });

  it('restoreClientTabs restores the stored tabs and active tab', () => {
    stubStorage({
      'right-panel-tabs': JSON.stringify({
        vaultTabs: ['notes/Alpha'],
        fileTabs: [{ path: 'docs/a.md', kind: 'image', readonly: true }],
        active: { kind: 'file', id: 'docs/a.md' },
      }),
    });
    restoreClientTabs();
    const snap = currentSnapshot();
    expect(snap.vaultTabs).toEqual(['notes/Alpha']);
    expect(snap.fileTabs).toEqual([{ path: 'docs/a.md', kind: 'image', readonly: true }]);
    expect(snap.active).toEqual({ kind: 'file', id: 'docs/a.md' });
    expect(hasClientTabs()).toBe(true);
  });

  it('restoreClientTabs notifies subscribers of the restored state', () => {
    stubStorage({
      'right-panel-tabs': JSON.stringify({ vaultTabs: ['notes/Alpha'], fileTabs: [], active: null }),
    });
    const seen = [];
    const unsubscribe = subscribe((snap) => seen.push(snap.vaultTabs));
    restoreClientTabs();
    unsubscribe();
    expect(seen).toEqual([['notes/Alpha']]);
  });

  it('restoreClientTabs drops malformed entries', () => {
    stubStorage({
      'right-panel-tabs': JSON.stringify({
        vaultTabs: ['notes/Alpha', '', 42, null, 'notes/Alpha'],
        fileTabs: [
          { path: 'docs/a.md', kind: 7, readonly: true },
          'docs/b.md',
          null,
          { kind: 'text' },
          { path: '' },
        ],
      }),
    });
    restoreClientTabs();
    const snap = currentSnapshot();
    // Non-string, empty, and duplicate vault entries are dropped.
    expect(snap.vaultTabs).toEqual(['notes/Alpha']);
    // Only objects with a non-empty string path survive; a non-string kind
    // falls back to 'text'.
    expect(snap.fileTabs).toEqual([{ path: 'docs/a.md', kind: 'text', readonly: true }]);
    expect(snap.active).toBeNull();
  });

  it('restoreClientTabs drops an active tab that is not open', () => {
    stubStorage({
      'right-panel-tabs': JSON.stringify({
        vaultTabs: ['notes/Alpha'],
        fileTabs: [],
        active: { kind: 'vault', id: 'notes/Ghost' },
      }),
    });
    restoreClientTabs();
    expect(currentSnapshot().active).toBeNull();
    expect(currentSnapshot().vaultTabs).toEqual(['notes/Alpha']);
  });

  it('restoreClientTabs drops an active tab of an unknown kind', () => {
    stubStorage({
      'right-panel-tabs': JSON.stringify({
        vaultTabs: ['notes/Alpha'],
        fileTabs: [],
        active: { kind: 'canvas', id: 'notes/Alpha' },
      }),
    });
    restoreClientTabs();
    expect(currentSnapshot().active).toBeNull();
  });

  it('corrupt storage starts clean', () => {
    stubStorage({ 'right-panel-tabs': '{{{ not json' });
    restoreClientTabs();
    expect(currentSnapshot().vaultTabs).toEqual([]);
    expect(currentSnapshot().fileTabs).toEqual([]);
    expect(currentSnapshot().active).toBeNull();
    // Valid JSON that is not an object record also starts clean.
    stubStorage({ 'right-panel-tabs': '["not","an","object"]' });
    restoreClientTabs();
    expect(currentSnapshot().vaultTabs).toEqual([]);
    expect(currentSnapshot().active).toBeNull();
  });

  it('unavailable storage starts clean and never throws', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new Error('denied'); },
      setItem: () => { throw new Error('denied'); },
      removeItem: () => { throw new Error('denied'); },
    });
    expect(() => restoreClientTabs()).not.toThrow();
    expect(currentSnapshot().active).toBeNull();
    // Every mutator keeps working in memory despite the denied storage.
    expect(() => {
      openVaultTab('notes/Alpha');
      openFileTab({ path: 'docs/a.md' });
      activateClientTab('vault', 'notes/Alpha');
      clearActive();
      closeVaultTab('notes/Alpha');
      closeFileTab('docs/a.md');
    }).not.toThrow();
    expect(currentSnapshot().vaultTabs).toEqual([]);
    expect(currentSnapshot().fileTabs).toEqual([]);
    expect(currentSnapshot().active).toBeNull();
  });
});