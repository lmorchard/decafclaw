import { describe, expect, it } from 'vitest';

import { BoundedMap, MAX_RETAINED_CONVS } from './bounded-map.js';

/**
 * #2708 — per-conversation UI caches grew one entry per conversation for the
 * lifetime of the page. BoundedMap caps retention: past the bound, the
 * least-recently-used entry is evicted on insert, and pinned keys (each
 * site's active conversation) are never evicted.
 */
describe('BoundedMap (#2708)', () => {
  it('keeps the size at the bound when more entries than the bound are added', () => {
    const map = new BoundedMap(10);
    for (let i = 0; i < 40; i++) map.set(`c${i}`, i);
    expect(map.size).toBe(10);
    // The newest entries survive; the oldest are evicted first.
    expect(map.keys().includes('c0')).toBe(false);
    expect(map.keys().includes('c39')).toBe(true);
  });

  it('evicts the least recently used entry first', () => {
    const map = new BoundedMap(2);
    map.set('a', 1);
    map.set('b', 2);
    map.get('a'); // 'a' becomes the most recently used
    map.set('c', 3); // 'b' is now the LRU -> evicted
    expect(map.size).toBe(2);
    expect(map.has('b')).toBe(false);
    expect(map.has('a')).toBe(true);
    expect(map.has('c')).toBe(true);
  });

  it('never evicts a pinned key', () => {
    const map = new BoundedMap(2);
    map.set('active', 1);
    map.pin('active');
    for (let i = 0; i < 20; i++) map.set(`c${i}`, i);
    expect(map.has('active')).toBe(true);
    expect(map.get('active')).toBe(1);
    // Bound still holds for everything else: active + the newest other entry.
    expect(map.size).toBe(2);
  });

  it('unpinning lets a previously protected entry become evictable', () => {
    const map = new BoundedMap(2);
    map.set('a', 1);
    map.pin('a');
    map.set('b', 2);
    map.set('c', 3);
    // Over the bound: 'a' is pinned (skipped), 'b' is the oldest unpinned.
    expect(map.has('b')).toBe(false);
    map.unpin('a');
    map.set('d', 4); // now 'a' is the oldest unpinned -> evicted
    expect(map.has('a')).toBe(false);
    expect(map.has('d')).toBe(true);
  });

  it('does not loop forever when every entry is pinned', () => {
    const map = new BoundedMap(1);
    map.set('a', 1);
    map.pin('a');
    map.pin('b'); // pinned before insert: nothing is evictable
    map.set('b', 2);
    // The bound is exceeded, but eviction stops instead of spinning.
    expect(map.size).toBe(2);
    expect(map.has('a')).toBe(true);
    expect(map.has('b')).toBe(true);
  });

  it('updating an existing key keeps the size', () => {
    const map = new BoundedMap(2);
    map.set('a', 1);
    map.set('a', 2);
    expect(map.size).toBe(1);
    expect(map.get('a')).toBe(2);
  });

  it('delete removes the entry and releases its pin', () => {
    const map = new BoundedMap(2);
    map.set('a', 1);
    map.pin('a');
    expect(map.delete('a')).toBe(true);
    expect(map.has('a')).toBe(false);
    expect(map.size).toBe(0);
    // The released key can be re-added and evicted like any other.
    map.set('a', 3);
    map.set('b', 4);
    map.set('c', 5);
    expect(map.has('a')).toBe(false);
  });

  it('defaults to MAX_RETAINED_CONVS', () => {
    expect(MAX_RETAINED_CONVS).toBeGreaterThan(0);
    const map = new BoundedMap();
    for (let i = 0; i < MAX_RETAINED_CONVS + 5; i++) map.set(`c${i}`, i);
    expect(map.size).toBe(MAX_RETAINED_CONVS);
  });
});
