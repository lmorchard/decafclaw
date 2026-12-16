import { beforeEach, describe, expect, it, vi } from 'vitest';

import {
  activateClientTab, clearActive, closeFileTab, closeVaultTab, consumeEditRequest,
  currentSnapshot, hasClientTabs, openFileTab, openVaultTab, requestEdit, subscribe,
} from './right-tabs.js';

/**
 * The right-column client tab store (#2514): Vault pages and workspace files
 * open as tabs beside the canvas artifact tabs. The store is in-memory only —
 * restore and saved width are a separate child of #2514.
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

  it('never touches localStorage — the store is in-memory only', () => {
    const setItem = vi.fn();
    const getItem = vi.fn();
    vi.stubGlobal('localStorage', { getItem, setItem, removeItem: vi.fn(), clear: vi.fn() });
    try {
      openVaultTab('notes/Alpha');
      openFileTab({ path: 'docs/a.md' });
      closeVaultTab('notes/Alpha');
      closeFileTab('docs/a.md');
      expect(setItem).not.toHaveBeenCalled();
      expect(getItem).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});