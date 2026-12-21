import { describe, expect, it } from 'vitest';
import {
  ESTIMATED_ROW_HEIGHT,
  OVERSCAN_ROWS,
  buildRowKeys,
  computeTailWindow,
  computeWindow,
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

describe('computeWindow', () => {
  it('mounts everything when there is no measurable viewport', () => {
    const w = computeWindow({ count: 100, heightAt: () => 0, scrollTop: 0, viewportHeight: 0 });
    expect(w).toEqual({ start: 0, end: 100, topHeight: 0, bottomHeight: 0 });
  });

  it('mounts everything when the list fits the viewport', () => {
    const w = computeWindow({ count: 3, heightAt: () => 0, scrollTop: 0, viewportHeight: 600 });
    expect(w).toEqual({ start: 0, end: 3, topHeight: 0, bottomHeight: 0 });
  });

  it('uses the estimate for unknown heights and keeps spacers consistent', () => {
    const w = computeWindow({ count: 100, heightAt: () => 0, scrollTop: 0, viewportHeight: 600 });
    expect(w.start).toBe(0);
    // Visible span: 600px viewport + 2×overscan, in 96px rows.
    expect(w.end).toBeGreaterThan(0);
    expect(w.end).toBeLessThan(100);
    expect(w.topHeight).toBe(0);
    expect(w.bottomHeight).toBe((100 - w.end) * ESTIMATED_ROW_HEIGHT);
  });

  it('respects measured heights when choosing the slice', () => {
    // Row 10 is very tall (500px); everything else 50px. With overscan 0 the
    // slice must follow the measured offsets: the 200px viewport covers rows
    // 0-3 exactly, and the tall row 10 is not pulled in by the estimate.
    const heights = new Array(50).fill(50).map((h, i) => (i === 10 ? 500 : h));
    const w = computeWindow({ count: 50, heightAt: (i) => heights[i], scrollTop: 0, viewportHeight: 200, overscan: 0 });
    expect(w.start).toBe(0);
    expect(w.end).toBe(4);
    expect(w.bottomHeight).toBe(
      heights.slice(w.end).reduce((sum, h) => sum + h, 0),
    );
  });

  it('scrolling down unmounts rows above and grows the top spacer', () => {
    const w = computeWindow({ count: 1000, heightAt: () => 0, scrollTop: 48000, viewportHeight: 600 });
    expect(w.start).toBeGreaterThan(0);
    expect(w.topHeight).toBe(w.start * ESTIMATED_ROW_HEIGHT);
    expect(w.bottomHeight).toBe((1000 - w.end) * ESTIMATED_ROW_HEIGHT);
    // The slice covers the viewport: total mounted span ≥ viewport height.
    const mountedSpan = w.end - w.start;
    expect(mountedSpan * ESTIMATED_ROW_HEIGHT).toBeGreaterThanOrEqual(600);
  });

  it('clamps a scrollTop past the end of the list', () => {
    // Nothing is visible past the end: mount no rows and carry the whole
    // height in the top spacer. Browsers clamp scrollTop to the content, so
    // this state is transient; the window must stay consistent regardless.
    const w = computeWindow({ count: 10, heightAt: () => 0, scrollTop: 1e9, viewportHeight: 600 });
    expect(w.start).toBe(10);
    expect(w.end).toBe(10);
    expect(w.topHeight).toBe(10 * ESTIMATED_ROW_HEIGHT);
    expect(w.bottomHeight).toBe(0);
  });

  it('tolerates a negative scrollTop (rubber-band) without losing rows', () => {
    const w = computeWindow({ count: 100, heightAt: () => 0, scrollTop: -250, viewportHeight: 600 });
    expect(w.start).toBe(0);
    expect(w.topHeight).toBe(0);
  });

  it('handles an empty list', () => {
    expect(computeWindow({ count: 0, heightAt: () => 0, scrollTop: 0, viewportHeight: 600 }))
      .toEqual({ start: 0, end: 0, topHeight: 0, bottomHeight: 0 });
  });
});

describe('computeTailWindow (#2774)', () => {
  it('mounts everything when there is no measurable viewport', () => {
    const w = computeTailWindow({ count: 100, heightAt: () => 0, viewportHeight: 0 });
    expect(w).toEqual({ start: 0, end: 100, topHeight: 0, bottomHeight: 0 });
  });

  it('ends at the last row with no bottom spacer', () => {
    const w = computeTailWindow({ count: 1000, heightAt: () => 0, viewportHeight: 600 });
    expect(w.end).toBe(1000);
    expect(w.bottomHeight).toBe(0);
    expect(w.start).toBeGreaterThan(0);
    // The mounted span covers the viewport plus one overscan pad, so the
    // tail is fully measured before the pin lands.
    expect((1000 - w.start) * ESTIMATED_ROW_HEIGHT).toBeGreaterThanOrEqual(600);
    expect(w.topHeight).toBe(w.start * ESTIMATED_ROW_HEIGHT);
  });

  it('uses measured heights to shrink the mounted tail', () => {
    // Rows 990..999 measure 400px; the rest are unknown (estimate). The tail
    // only needs to cover viewport + pad, so few rows are mounted.
    const heights = new Array(1000).fill(0).map((_, i) => (i >= 990 ? 400 : 0));
    const w = computeTailWindow({ count: 1000, heightAt: (i) => heights[i], viewportHeight: 600, overscan: 0 });
    expect(w.end).toBe(1000);
    expect(w.bottomHeight).toBe(0);
    // 600px viewport at 400px per row: 2 rows cover it (800 >= 600).
    expect(w.start).toBe(998);
  });

  it('handles an empty list', () => {
    expect(computeTailWindow({ count: 0, heightAt: () => 0, viewportHeight: 600 }))
      .toEqual({ start: 0, end: 0, topHeight: 0, bottomHeight: 0 });
  });

  it('mounts everything when the list fits the viewport', () => {
    const w = computeTailWindow({ count: 3, heightAt: () => 0, viewportHeight: 600 });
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