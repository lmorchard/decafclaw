/**
 * BoundedMap — a Map with a fixed entry cap and least-recently-used eviction
 * (#2708).
 *
 * The per-conversation UI caches (canvas tabs, sticky widget, side-question
 * threads, composer state, conversation statuses) each grew one entry per
 * conversation for the lifetime of the page, so a long session accumulated
 * them without bound. BoundedMap caps retention: when an insert pushes the
 * size past `limit`, the least-recently-used entry is evicted — except keys
 * passed to `pin()`, which eviction never touches. Each site pins the entry
 * its user is actively working in (the selected conversation), so the active
 * conversation never loses its state to eviction; entries past the bound are
 * released oldest-use-first.
 *
 * `get` and `set` both count as a use: they refresh the entry's recency.
 * `delete` removes an entry and releases its pin (used when a conversation is
 * deleted, so its state does not linger or stay protected).
 *
 * State shapes and the selection-restore behavior are unchanged: this only
 * decides *how many* entries are kept, not what an entry holds.
 */

/** Default retention cap for per-conversation client state (#2708). */
export const MAX_RETAINED_CONVS = 50;

export class BoundedMap {
  /** @type {Map<string, any>} */
  #map = new Map();
  /** @type {Set<string>} */
  #pinned = new Set();
  /** @type {number} */
  #limit;

  /** @param {number} [limit=MAX_RETAINED_CONVS] */
  constructor(limit = MAX_RETAINED_CONVS) {
    this.#limit = limit;
  }

  /** Number of retained entries. @type {number} */
  get size() { return this.#map.size; }

  /** @param {string} key @returns {boolean} */
  has(key) { return this.#map.has(key); }

  /**
   * @param {string} key
   * @returns {any} the stored value, or undefined when absent
   */
  get(key) {
    const value = this.#map.get(key);
    if (value !== undefined) this.#touch(key);
    return value;
  }

  /**
   * @param {string} key
   * @param {any} value
   */
  set(key, value) {
    this.#map.set(key, value);
    this.#touch(key);
    this.#evict();
    return this;
  }

  /**
   * @param {string} key
   * @returns {boolean} whether the entry existed
   */
  delete(key) {
    this.#pinned.delete(key);
    return this.#map.delete(key);
  }

  /** Retained keys, oldest-use first (Map insertion order, refreshed by use). @returns {string[]} */
  keys() { return [...this.#map.keys()]; }

  /**
   * Pinned keys survive eviction. Pin the entry a site considers active (the
   * selected conversation); unpin it when the user switches away or the
   * conversation is deleted.
   * @param {string} key
   */
  pin(key) { this.#pinned.add(key); }

  /** @param {string} key */
  unpin(key) { this.#pinned.delete(key); }

  /**
   * Refresh a key's recency. Map preserves insertion order, so delete + set
   * moves the key to the most-recently-used position; eviction walks from the
   * oldest.
   * @param {string} key
   */
  #touch(key) {
    if (this.#map.has(key)) {
      const value = this.#map.get(key);
      this.#map.delete(key);
      this.#map.set(key, value);
    }
  }

  /** Drop oldest unpinned entries until the size is within the bound. */
  #evict() {
    while (this.#map.size > this.#limit) {
      let evicted = false;
      for (const key of this.#map.keys()) {
        if (!this.#pinned.has(key)) {
          this.#map.delete(key);
          evicted = true;
          break;
        }
      }
      // Every remaining entry is pinned: the bound is exceeded, but there is
      // nothing evictable — stop rather than loop forever.
      if (!evicted) break;
    }
  }
}
