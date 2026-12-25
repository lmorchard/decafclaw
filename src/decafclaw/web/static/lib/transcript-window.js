/**
 * Windowed transcript rendering helpers (#2711, reworked #2825).
 *
 * A long conversation keeps every loaded message in the store but must not
 * keep every row in the DOM. These pure functions compute which rows are
 * mounted and how tall the top/bottom spacer elements must be so the
 * browser's scroll geometry — and the #2175 load-more anchor — stays correct
 * while rows come and go.
 *
 * Every function here derives from one array of running offsets
 * ({@link rowOffsets}) and takes a row anchor rather than a pixel offset
 * (#2825). That is deliberate: when the window is chosen from `scrollTop`,
 * mounting a taller row changes `scrollHeight`, which changes the window,
 * which changes the offset — a per-frame feedback loop that made the view
 * oscillate between two positions when a tall approval prompt entered the
 * window. Keyed to a row, mounting cannot change which rows are mounted.
 *
 * No DOM access here: the component feeds measured row heights in through
 * `heightAt` and renders the returned slice with Lit's `repeat` keyed by
 * `buildRowKeys`, so a row that stays in the window keeps its element (and
 * its in-place state, e.g. an expanded tool result).
 */

/** Estimated height (px) of a row whose real height is not yet measured. */
export const ESTIMATED_ROW_HEIGHT = 96;

/** Rows mounted above and below the viewport so fast scrolling never exposes a gap. */
export const OVERSCAN_ROWS = 8;

/** A window with nothing mounted. */
const EMPTY_WINDOW = { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };

/**
 * Running offsets for a transcript list, one entry per row boundary (#2825).
 *
 * `offsets[i]` is the content-space top of row i and `offsets[count]` is the
 * total height, so `offsets[i + 1] - offsets[i]` is row i's height. Unknown
 * rows stand in at `estimate`. The window math and the scroll anchor share
 * this one array: an anchor is a row index plus an offset into it, and
 * restoring it is `offsets[i] + within` from the same computation that chose
 * the window. Deriving both from one array is what keeps the window and the
 * scroll offset from disagreeing (#2825).
 *
 * @param {object} opts
 * @param {number} opts.count Number of rows in the list.
 * @param {(index: number) => number} opts.heightAt Measured height in px; 0 when unknown.
 * @param {number} [opts.estimate] Height assumed for unknown rows.
 * @returns {{offsets: number[], total: number}}
 */
export function rowOffsets({ count, heightAt, estimate = ESTIMATED_ROW_HEIGHT }) {
  /** @type {number[]} */
  const offsets = new Array(count + 1);
  let total = 0;
  for (let i = 0; i < count; i++) {
    offsets[i] = total;
    const h = heightAt(i);
    total += h > 0 ? h : estimate;
  }
  offsets[count] = total;
  return { offsets, total };
}

/**
 * The row at the viewport's top edge, and how far into it the viewport starts
 * (#2825). The window is chosen from this row instead of from `scrollTop`, so
 * mounting a taller row above the viewport cannot change which rows are
 * mounted: the anchor row stays the anchor row and its screen position is
 * restored after the mount.
 *
 * @param {number[]} offsets Offsets from {@link rowOffsets}.
 * @param {number} scrollTop Current scroll offset.
 * @returns {{index: number, within: number}} Row index and the offset into it.
 */
export function anchorIndex(offsets, scrollTop) {
  const count = offsets.length - 1;
  if (count <= 0) return { index: 0, within: 0 };
  const top = Math.max(0, Math.min(scrollTop || 0, offsets[count]));
  let index = 0;
  while (index < count - 1 && offsets[index + 1] <= top) index++;
  return { index, within: top - offsets[index] };
}

/**
 * The window covering an anchored row: from `overscan` rows above it down to
 * the row that reaches the bottom of the viewport, plus `overscan` below
 * (#2825).
 *
 * The spacers come straight from `offsets`, so the mounted slice and the
 * scroll geometry always agree. Because the input is a row index and an
 * offset into it, the same inputs produce the same window no matter how tall
 * the mounted rows turn out to be — the property that stops the window and
 * the scroll offset from chasing each other.
 *
 * @param {object} opts
 * @param {number[]} opts.offsets Offsets from {@link rowOffsets}.
 * @param {number} opts.index Anchor row (the row at the viewport's top edge).
 * @param {number} opts.within Offset into the anchor row.
 * @param {number} opts.viewportHeight Container client height; ≤0 disables windowing.
 * @param {number} [opts.overscan] Rows mounted above/below the viewport.
 * @returns {{start: number, end: number, topHeight: number, bottomHeight: number}}
 */
export function windowAt({ offsets, index, within, viewportHeight, overscan = OVERSCAN_ROWS }) {
  const count = offsets.length - 1;
  if (count <= 0) return EMPTY_WINDOW;

  // No measurable viewport (hidden element, jsdom): mount everything, exactly
  // the pre-windowing behavior.
  if (!(viewportHeight > 0)) return { start: 0, end: count, topHeight: 0, bottomHeight: 0 };

  const anchor = Math.max(0, Math.min(index, count - 1));
  const top = offsets[anchor] + Math.max(0, within);
  const bottom = top + viewportHeight;
  const start = Math.max(0, anchor - overscan);
  let end = anchor;
  while (end < count && offsets[end] < bottom) end++;
  end = Math.min(count, end + overscan);

  return {
    start,
    end,
    topHeight: offsets[start],
    bottomHeight: offsets[count] - offsets[end],
  };
}

/**
 * The tail window: the last rows, covering the viewport plus one overscan
 * pad, with no bottom spacer (#2825).
 *
 * Mounting the tail is what makes a following view's pin exact: every row
 * below the viewport is mounted and measured, so the bottom of the rendered
 * box is the true tail and one pass suffices. The old convergence loop
 * existed only because a window derived from `scrollTop` could leave
 * estimated rows below the viewport.
 *
 * @param {object} opts
 * @param {number[]} opts.offsets Offsets from {@link rowOffsets}.
 * @param {number} opts.viewportHeight Container client height; ≤0 disables windowing.
 * @param {number} [opts.overscan] Rows of estimated height to mount above the viewport.
 * @returns {{start: number, end: number, topHeight: number, bottomHeight: number}}
 *   Window ending at the last row (`end === count`, `bottomHeight: 0`).
 */
export function windowTail({ offsets, viewportHeight, overscan = OVERSCAN_ROWS }) {
  const count = offsets.length - 1;
  if (count <= 0) return EMPTY_WINDOW;
  if (!(viewportHeight > 0)) return { start: 0, end: count, topHeight: 0, bottomHeight: 0 };

  const total = offsets[count];
  const target = viewportHeight + overscan * ESTIMATED_ROW_HEIGHT;
  let start = count - 1;
  while (start > 0 && total - offsets[start] < target) start--;

  return {
    start,
    end: count,
    topHeight: offsets[start],
    bottomHeight: 0,
  };
}

/**
 * Stable per-row identity for the windowed list, used as Lit `repeat` keys.
 *
 * The key combines the fields that make a transcript row: timestamp, role,
 * and tool call id, plus an occurrence counter for rows that share all
 * three (server timestamps are µs-precise, so collisions are pathological,
 * but the counter keeps keys unique regardless). Content is deliberately
 * excluded: a row whose content is replaced in place (e.g. the failed-send
 * marker) keeps its key, and therefore its element and state. Keys are
 * stable across prepends, so load-more does not recreate mounted rows.
 *
 * @param {Array<{role?: string, timestamp?: string, tool_call_id?: string}>} messages
 * @returns {string[]} one key per message, positionally parallel
 */
export function buildRowKeys(messages) {
  /** @type {Map<string, number>} */
  const seen = new Map();
  return messages.map((m) => {
    const base = `${m.timestamp || ''}|${m.role || ''}|${m.tool_call_id || ''}`;
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return `${base}|${n}`;
  });
}
