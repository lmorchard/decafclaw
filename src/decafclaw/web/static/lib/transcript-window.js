/**
 * Windowed transcript rendering helpers (#2711).
 *
 * A long conversation keeps every loaded message in the store but must not
 * keep every row in the DOM. These pure functions compute which rows are
 * mounted (a window around the viewport plus overscan) and how tall the
 * top/bottom spacer elements must be so the browser's scroll geometry —
 * and the #2175 load-more anchor — stays correct while rows come and go.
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

/**
 * Compute the mounted window for a transcript list of `count` rows.
 *
 * Heights come from `heightAt(index)`: a measured height in px, or 0 (or any
 * non-positive value) for a row whose height is unknown, in which case
 * `estimate` stands in. Offsets are the running sums of those heights, so
 * the spacers always agree with the window math: whatever is not mounted is
 * represented by spacer height, and the total stays consistent as the window
 * moves.
 *
 * @param {object} opts
 * @param {number} opts.count Number of rows in the list.
 * @param {(index: number) => number} opts.heightAt Measured height in px; 0 when unknown.
 * @param {number} opts.scrollTop Current scroll offset of the container.
 * @param {number} opts.viewportHeight Container client height; ≤0 disables windowing.
 * @param {number} [opts.overscan] Rows mounted above/below the viewport.
 * @param {number} [opts.estimate] Height assumed for unknown rows.
 * @returns {{start: number, end: number, topHeight: number, bottomHeight: number}}
 *   `start`/`end` are the half-open index range to mount; `topHeight` and
 *   `bottomHeight` are the spacer heights standing in for the unmounted
 *   rows above and below.
 */
export function computeWindow({ count, heightAt, scrollTop, viewportHeight, overscan = OVERSCAN_ROWS, estimate = ESTIMATED_ROW_HEIGHT }) {
  if (count <= 0) return { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };

  /** Height of row i, estimate standing in for unknown rows. @param {number} i */
  const hOf = (i) => {
    const h = heightAt(i);
    return h > 0 ? h : estimate;
  };

  /** @type {number[]} */
  const offsets = new Array(count + 1);
  let total = 0;
  for (let i = 0; i < count; i++) {
    offsets[i] = total;
    total += hOf(i);
  }
  offsets[count] = total;

  // No measurable viewport (hidden element, jsdom): mount everything, exactly
  // the pre-windowing behavior.
  if (viewportHeight <= 0) {
    return { start: 0, end: count, topHeight: 0, bottomHeight: 0 };
  }

  const pad = overscan * estimate;
  const top = Math.max(0, scrollTop || 0);
  const lo = top - pad;
  const hi = top + viewportHeight + pad;

  // Rows are contiguous, so "entirely above lo" is a prefix and "starting at
  // or after hi" is a suffix; both boundaries are found with a linear scan
  // (O(count) integer adds — negligible against the render it gates).
  let start = 0;
  while (start < count && offsets[start] + hOf(start) <= lo) start++;
  let end = start;
  while (end < count && offsets[end] < hi) end++;

  return {
    start,
    end,
    topHeight: offsets[start],
    bottomHeight: total - offsets[end],
  };
}

/**
 * Tail-anchored window for pinning to the true bottom (#2774).
 *
 * `computeWindow` derives the window from the current scrollTop, which is
 * only as accurate as the geometry behind it: unmounted rows stand in at
 * `estimate`, and real rows (assistant answers, tool results) are often much
 * taller. Pinning `scrollTop = scrollHeight` to that geometry lands above
 * the true bottom — the "resets back into history" report. This function
 * instead mounts the last rows, so their real heights enter the measurement
 * cache and the bottom spacer disappears (`end === count`,
 * `bottomHeight: 0`). The caller measures the mounted rows and pins;
 * repeating until scrollHeight stabilizes converges on the real geometry.
 *
 * @param {object} opts
 * @param {number} opts.count Number of rows in the list.
 * @param {(index: number) => number} opts.heightAt Measured height in px; 0 when unknown.
 * @param {number} opts.viewportHeight Container client height; ≤0 disables windowing.
 * @param {number} [opts.overscan] Rows of estimated height to mount above the viewport.
 * @param {number} [opts.estimate] Height assumed for unknown rows.
 * @returns {{start: number, end: number, topHeight: number, bottomHeight: number}}
 *   Window ending at the last row (`end === count`, `bottomHeight: 0`).
 */
export function computeTailWindow({ count, heightAt, viewportHeight, overscan = OVERSCAN_ROWS, estimate = ESTIMATED_ROW_HEIGHT }) {
  if (count <= 0) return { start: 0, end: 0, topHeight: 0, bottomHeight: 0 };

  /** Height of row i, estimate standing in for unknown rows. @param {number} i */
  const hOf = (i) => {
    const h = heightAt(i);
    return h > 0 ? h : estimate;
  };

  /** @type {number[]} */
  const offsets = new Array(count + 1);
  let total = 0;
  for (let i = 0; i < count; i++) {
    offsets[i] = total;
    total += hOf(i);
  }
  offsets[count] = total;

  // No measurable viewport (hidden element, jsdom): mount everything,
  // exactly the pre-windowing behavior.
  if (viewportHeight <= 0) {
    return { start: 0, end: count, topHeight: 0, bottomHeight: 0 };
  }

  // Mount from the tail until the mounted span covers the viewport plus one
  // overscan pad. Measured heights replace estimates as they land, so later
  // passes mount fewer (taller) or more (shorter) rows and converge.
  const target = viewportHeight + overscan * estimate;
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