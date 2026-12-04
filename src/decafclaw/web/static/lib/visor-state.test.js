import { afterEach, describe, expect, it } from 'vitest';
import {
  VISOR_POSITION_STORAGE_KEY,
  isVisorToggleShortcut,
  loadVisorPosition,
  saveVisorPosition,
} from './visor-state.js';

describe('visor position preference', () => {
  afterEach(() => {
    localStorage.clear();
  });

  it('defaults to top when nothing is stored', () => {
    expect(loadVisorPosition()).toBe('top');
  });

  it('round-trips a saved bottom position', () => {
    saveVisorPosition('bottom');
    expect(loadVisorPosition()).toBe('bottom');
    expect(localStorage.getItem(VISOR_POSITION_STORAGE_KEY)).toBe('bottom');
  });

  it('falls back to top for a corrupted stored value', () => {
    localStorage.setItem(VISOR_POSITION_STORAGE_KEY, 'sideways');
    expect(loadVisorPosition()).toBe('top');
  });

  it('refuses to persist a value outside the supported positions', () => {
    saveVisorPosition('middle');
    expect(localStorage.getItem(VISOR_POSITION_STORAGE_KEY)).toBeNull();
  });
});

describe('isVisorToggleShortcut', () => {
  it('matches Ctrl+` by key value', () => {
    expect(isVisorToggleShortcut({ ctrlKey: true, key: '`' })).toBe(true);
  });

  it('matches Ctrl+` by physical code so non-US layouts work', () => {
    expect(isVisorToggleShortcut({ ctrlKey: true, code: 'Backquote' })).toBe(true);
  });

  it('matches F12 without modifiers', () => {
    expect(isVisorToggleShortcut({ key: 'F12' })).toBe(true);
  });

  it('does not match a bare backquote or unrelated chords', () => {
    expect(isVisorToggleShortcut({ key: '`' })).toBe(false);
    expect(isVisorToggleShortcut({ ctrlKey: true, key: 'k' })).toBe(false);
    expect(isVisorToggleShortcut({ code: 'Backquote' })).toBe(false);
  });

  it('tolerates a missing event', () => {
    expect(isVisorToggleShortcut(null)).toBe(false);
    expect(isVisorToggleShortcut(undefined)).toBe(false);
  });
});
