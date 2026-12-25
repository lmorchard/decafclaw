import { describe, expect, it } from 'vitest';
import {
  ESTIMATED_ROW_HEIGHT,
  OVERSCAN_ROWS,
  buildRowKeys,
  anchorIndex,
  rowOffsets,
  windowAt,
  windowTail,
} from './transcript-window.js';

/**
 * Tests for #2711: the pure window math behind the bounded transcript.
 * The component test (chat-view.test.js) covers the mounted-row bound;
 * these cover the slice/spacer arithmetic in isolation.
 */

describe('transcript window constants (#2711)', () => {
  it('pins the overscan and estimate as fixed literals', () => {
    // The bound in chat-view.test.js is only deterministic while these stay
    // fixed; a change here must come with a deliberate bound update.
    expect(OVERSCAN_ROWS).toBe(8);
    expect(ESTIMATED_ROW_HEIGHT).toBe(96);
  });
});

describe('rowOffsets (#2825)', () => {
  it('gives one boundary per row plus the total', () => {
    const { offsets, total } = rowOffsets({ count: 3, heightAt: () => 50 });
    expect(offsets).toEqual([0, 50, 100, 150]);
    expect(total).toBe(150);
  });

  it('stands the estimate in for unknown rows', () => {
    const { offsets, total } = rowOffsets({ count: 2, heightAt: () => 0 });
    expect(offsets).toEqual([0, ESTIMATED_ROW_HEIGHT, 2 * ESTIMATED_ROW_HEIGHT]);
    expect(total).toBe(2 * ESTIMATED_ROW_HEIGHT);
  });

  it('is empty for an empty list', () => {
    expect(rowOffsets({ count: 0, heightAt: () => 0 })).toEqual({ offsets: [0], total: 0 });
  });
});

describe('anchorIndex (#2825)', () => {
  const { offsets } = rowOffsets({ count: 10, heightAt: () => 100 });

  it('finds the row at the viewport top edge', () => {
    expect(anchorIndex(offsets, 0)).toEqual({ index: 0, within: 0 });
    expect(anchorIndex(offsets, 250)).toEqual({ index: 2, within: 50 });
  });

  it('clamps a scrollTop past the end to the last row', () => {
    const { index, within } = anchorIndex(offsets, 1e9);
    expect(index).toBe(9);
    expect(within).toBe(100);
  });

  it('tolerates a negative scrollTop (rubber-band)', () => {
    expect(anchorIndex(offsets, -250)).toEqual({ index: 0, within: 0 });
  });

  it('is zero for an empty list', () => {
    expect(anchorIndex([0], 0)).toEqual({ index: 0, within: 0 });
  });
});

describe('windowAt (#2825)', () => {
  /** Offsets for `count` rows, `heights[i]` measured (0 = unknown). */
  function offsetsFor(count, heights = []) {
    return rowOffsets({ count, heightAt: (i) => heights[i] ?? 0 }).offsets;
  }

  it('mounts everything when there is no measurable viewport', () => {
    const w = windowAt({ offsets: offsetsFor(100), index: 0, within: 0, viewportHeight: 0 });
    expect(w).toEqual({ start: 0, end: 100, topHeight: 0, bottomHeight: 0 });
  });

  it('mounts everything when the list fits the viewport', () => {
    const w = windowAt({ offsets: offsetsFor(3), index: 0, within: 0, viewportHeight: 600 });
    expect(w).toEqual({ start: 0, end: 3, topHeight: 0, bottomHeight: 0 });
  });

  it('uses the estimate for unknown heights and keeps spacers consistent', () => {
    const offsets = offsetsFor(100);
    const w = windowAt({ offsets, index: 0, within: 0, viewportHeight: 600, overscan: 0 });
    expect(w.start).toBe(0);
    // 600px viewport in 96px rows covers 7 rows (672 >= 600).
    expect(w.end).toBe(7);
    expect(w.topHeight).toBe(0);
    expect(w.bottomHeight).toBe((100 - w.end) * ESTIMATED_ROW_HEIGHT);
  });

  it('respects measured heights when choosing the slice', () => {
    // Row 10 is very tall (500px); everything else 50px. From the top with no
    // overscan the 200px viewport covers rows 0-3 exactly, and the tall row
    // 10 is not pulled in by the estimate.
    const heights = new Array(50).fill(50);
    heights[10] = 500;
    const offsets = offsetsFor(50, heights);
    const w = windowAt({ offsets, index: 0, within: 0, viewportHeight: 200, overscan: 0 });
    expect(w.start).toBe(0);
    expect(w.end).toBe(4);
    expect(w.bottomHeight).toBe(heights.slice(w.end).reduce((sum, h) => sum + h, 0));
  });

  it('scrolling down moves the slice and grows the top spacer', () => {
    const offsets = offsetsFor(1000);
    const { index, within } = anchorIndex(offsets, 48000);
    const w = windowAt({ offsets, index, within, viewportHeight: 600 });
    expect(w.start).toBeGreaterThan(0);
    expect(w.topHeight).toBe(w.start * ESTIMATED_ROW_HEIGHT);
    expect(w.bottomHeight).toBe((1000 - w.end) * ESTIMATED_ROW_HEIGHT);
    // The slice covers the viewport: total mounted span ≥ viewport height.
    expect((w.end - w.start) * ESTIMATED_ROW_HEIGHT).toBeGreaterThanOrEqual(600);
  });

  it('is a fixed point: restoring an anchor reproduces it', () => {
    // The property that stops the loop (#2825). Mounting taller rows changes
    // the measured offsets; the pass then restores `offsets[i] + within`. For
    // the next pass to choose the same window, re-anchoring at that offset
    // must resolve to the same row and the same within — otherwise the window
    // would walk one row per frame.
    const unknown = offsetsFor(200);
    const measured = offsetsFor(200, new Array(200).fill(300));
    for (const scrollTop of [0, 500, 5000, 19000]) {
      const a = anchorIndex(unknown, scrollTop);
      const restored = measured[a.index] + a.within;
      expect(anchorIndex(measured, restored)).toEqual(a);
    }
  });
});

describe('windowTail (#2825)', () => {
  function offsetsFor(count, heights = []) {
    return rowOffsets({ count, heightAt: (i) => heights[i] ?? 0 }).offsets;
  }

  it('mounts everything when there is no measurable viewport', () => {
    const w = windowTail({ offsets: offsetsFor(100), viewportHeight: 0 });
    expect(w).toEqual({ start: 0, end: 100, topHeight: 0, bottomHeight: 0 });
  });

  it('ends at the last row with no bottom spacer', () => {
    const offsets = offsetsFor(1000);
    const w = windowTail({ offsets, viewportHeight: 600 });
    expect(w.end).toBe(1000);
    expect(w.bottomHeight).toBe(0);
    expect(w.start).toBeGreaterThan(0);
    // The mounted span covers the viewport plus one overscan pad, so the tail
    // is fully measured before the pin lands.
    expect((1000 - w.start) * ESTIMATED_ROW_HEIGHT).toBeGreaterThanOrEqual(600);
    expect(w.topHeight).toBe(w.start * ESTIMATED_ROW_HEIGHT);
  });

  it('uses measured heights to shrink the mounted tail', () => {
    // Rows 990..999 measure 400px; the rest are unknown (estimate). The tail
    // only needs to cover viewport + pad, so few rows are mounted.
    const heights = new Array(1000).fill(0);
    for (let i = 990; i < 1000; i++) heights[i] = 400;
    const offsets = offsetsFor(1000, heights);
    const w = windowTail({ offsets, viewportHeight: 600, overscan: 0 });
    expect(w.end).toBe(1000);
    expect(w.bottomHeight).toBe(0);
    // 600px viewport at 400px per row: 2 rows cover it (800 >= 600).
    expect(w.start).toBe(998);
  });

  it('handles an empty list', () => {
    expect(windowTail({ offsets: [0], viewportHeight: 600 }))
      .toEqual({ start: 0, end: 0, topHeight: 0, bottomHeight: 0 });
  });

  it('mounts everything when the list fits the viewport', () => {
    const w = windowTail({ offsets: offsetsFor(3), viewportHeight: 600 });
    expect(w).toEqual({ start: 0, end: 3, topHeight: 0, bottomHeight: 0 });
  });
});

describe('buildRowKeys', () => {
  it('produces unique keys for distinct rows', () => {
    const keys = buildRowKeys([
      { role: 'user', content: 'a', timestamp: 't1' },
      { role: 'assistant', content: 'b', timestamp: 't2' },
    ]);
    expect(new Set(keys).size).toBe(2);
  });

  it('keeps keys stable when older rows are prepended', () => {
    const msgs = [
      { role: 'user', content: 'a', timestamp: 't1' },
      { role: 'assistant', content: 'b', timestamp: 't2' },
    ];
    const before = buildRowKeys(msgs);
    const after = buildRowKeys([
      { role: 'user', content: 'older', timestamp: 't0' },
      ...msgs,
    ]);
    expect(after.slice(1)).toEqual(before);
  });

  it('disambiguates rows that share timestamp, role and tool id', () => {
    const keys = buildRowKeys([
      { role: 'tool', content: 'x', timestamp: 't1', tool_call_id: 'c1' },
      { role: 'tool', content: 'y', timestamp: 't1', tool_call_id: 'c1' },
    ]);
    expect(new Set(keys).size).toBe(2);
  });

  it('does not change a row key when its content is replaced in place', () => {
    // markUserMessageFailed swaps in {...m, failed: true}; the row element
    // (and its state) must survive, so the key must not depend on content.
    const before = buildRowKeys([{ role: 'user', content: 'send this', timestamp: 't1' }]);
    const after = buildRowKeys([{ role: 'user', content: 'send this', timestamp: 't1', failed: true }]);
    expect(after).toEqual(before);
  });

  it('omits timestamps and tool ids safely', () => {
    const keys = buildRowKeys([
      { role: 'user', content: 'a' },
      { role: 'user', content: 'b' },
    ]);
    expect(new Set(keys).size).toBe(2);
  });
});