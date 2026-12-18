import { LitElement, html, nothing } from 'lit';
import { DefaultService, ApiError } from '../lib/api-client/index.js';

/**
 * Capacity gauges for the VM DecafClaw runs on (VM 302).
 *
 * The agent spawns builds, test suites, and subagent CLIs on the same 4 vCPU
 * box as this process, so the point of this strip is to make host pressure
 * visible before it becomes a lockup. It reads the authenticated `/api/host`
 * snapshot, which is fed by a server-side sampler — never `/proc` directly —
 * because CPU needs a delta between two samples and a browser cannot take one.
 *
 * Deliberately a strip, not a dashboard: a handful of readings, a hover for
 * detail. Two forms share this component: the default six-reading text strip
 * (desktop `chat-controls`) and the #2648 `bars` variant — three horizontal
 * percentage bars (CPU, RAM, DISK) in the mobile deck footer.
 *
 * @typedef {import('../lib/api-client/index.js').HostMetricsResponse} HostGaugeData
 */

const POLL_MS = 5000;
const MIB = 1024 * 1024;

/**
 * Format a byte count compactly. Uses binary units because memory and tmpfs
 * sizes are conventionally read that way, and treats null as unknown rather
 * than zero — a missing gauge must not look like a full disk.
 * @param {number|null|undefined} bytes
 * @returns {string}
 */
function formatBytes(bytes) {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) return '—';
  const gib = bytes / (MIB * 1024);
  if (gib >= 1) return `${gib.toFixed(1)}G`;
  return `${Math.round(bytes / MIB)}M`;
}

export class HostGauges extends LitElement {
  static properties = {
    /**
     * Whether this instance polls `/api/host`. Two strips exist in the DOM
     * (the desktop `chat-controls` one and the mobile deck footer's), and
     * only the visible one may poll — a hidden instance left polling would
     * double the request rate (#2609). Defaults to true so existing mounts
     * keep polling; `chat-controls` binds `!compact` and the deck footer
     * binds true while the sheet is open.
     */
    active: { type: Boolean },
    /**
     * The #2648 bars variant: three horizontal percentage bars (CPU, RAM,
     * DISK) instead of the six text readings. The mobile deck footer binds
     * true; the desktop `chat-controls` mount keeps the default strip.
     */
    bars: { type: Boolean },
    _data: { type: Object, state: true },
    _error: { type: String, state: true },
    _stale: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.active = true;
    this.bars = false;
    /** @type {HostGaugeData|null} */
    this._data = null;
    this._error = '';
    this._stale = false;
    this._timer = null;
    this._inFlight = false;
  }

  connectedCallback() {
    super.connectedCallback();
    if (this.active) {
      this.#poll();
      this._timer = setInterval(() => this.#poll(), POLL_MS);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.#stopTimer();
  }

  /** @param {Map<string, unknown>} changed */
  updated(changed) {
    super.updated?.(changed);
    if (changed.has('active')) {
      if (this.active) {
        if (!this._timer) {
          this.#poll();
          this._timer = setInterval(() => this.#poll(), POLL_MS);
        }
      } else {
        this.#stopTimer();
      }
    }
  }

  #stopTimer() {
    if (this._timer) {
      clearInterval(this._timer);
      this._timer = null;
    }
  }

  async #poll() {
    // Skip a tick rather than stacking requests if the last one is still
    // outstanding — on a loaded host the reply can take longer than POLL_MS.
    if (this._inFlight) return;
    this._inFlight = true;
    try {
      const data = await DefaultService.hostMetricsApiHostGet();
      this._data = data;
      this._error = '';
      this._stale = false;
    } catch (err) {
      // A 401 means the session ended; app.js owns redirecting to login, so
      // leave the strip quiet and drop the stale numbers instead of shouting.
      if (err instanceof ApiError && err.status === 401) {
        this._data = null;
        this._error = '';
        return;
      }
      this._error = err instanceof Error ? err.message : String(err);
      this._stale = true;
    } finally {
      this._inFlight = false;
    }
  }

  /** Threshold band for a percentage: '', 'warn', or 'danger'. */
  #band(pct) {
    if (typeof pct !== 'number') return '';
    if (pct >= 90) return 'danger';
    if (pct >= 75) return 'warn';
    return '';
  }

  /**
   * Load is only meaningful against the core count: 4.0 is saturated on this
   * VM's 4 vCPUs, whereas the same number on a 16-core box is idle.
   */
  #loadBand(load, cpuCount) {
    if (typeof load !== 'number' || !cpuCount) return '';
    const ratio = load / cpuCount;
    if (ratio >= 1) return 'danger';
    if (ratio >= 0.75) return 'warn';
    return '';
  }

  /** Detail text shared by the strip and bars renders (#2648). @param {any} mem */
  #memoryTitle(mem) {
    return [
      `Memory: ${formatBytes(mem.used_bytes)} used of ${formatBytes(mem.total_bytes)}`,
      `${mem.used_percent}% used, ${formatBytes(mem.available_bytes)} available`,
      mem.swap_total_bytes > 0
        ? `Swap: ${formatBytes(mem.swap_used_bytes)} of ${formatBytes(mem.swap_total_bytes)} (${mem.swap_used_percent}%)`
        : 'Swap: none configured',
    ].join('\n');
  }

  /** @param {number} pct @param {number|undefined|null} count */
  #cpuTitle(pct, count) {
    return `CPU: ${pct}% busy across ${count ?? '?'} vCPU`;
  }

  /** @param {any} disk */
  #diskTitle(disk) {
    // Surface free space, not used: the number that predicts a failed build
    // is what is left, not what is spent.
    return [
      `Disk ${disk.path}: ${formatBytes(disk.available_bytes)} free of ${formatBytes(disk.total_bytes)}`,
      `${disk.used_percent}% used`,
    ].join('\n');
  }

  #renderMemory() {
    const mem = this._data?.memory;
    if (!mem) return this.#renderUnknown('MEM', 'Memory unavailable');
    const band = this.#band(mem.used_percent);
    return html`
      <span class="gauge ${band}" title="${this.#memoryTitle(mem)}" aria-label="${this.#memoryTitle(mem)}">
        <span class="gauge-label">MEM</span>
        <span class="gauge-value">${formatBytes(mem.available_bytes)}</span>
      </span>
    `;
  }

  #renderCpu() {
    const pct = this._data?.cpu_percent;
    const count = this._data?.cpu_count;
    if (typeof pct !== 'number') {
      // Honest cold start: the first sampling window has no delta yet.
      return this.#renderUnknown('CPU', 'CPU: waiting for second sample');
    }
    return html`
      <span class="gauge ${this.#band(pct)}" title="${this.#cpuTitle(pct, count)}" aria-label="${this.#cpuTitle(pct, count)}">
        <span class="gauge-label">CPU</span>
        <span class="gauge-value">${Math.round(pct)}%</span>
      </span>
    `;
  }

  #renderLoad() {
    const load = this._data?.load;
    const count = this._data?.cpu_count;
    if (!load) return this.#renderUnknown('LOAD', 'Load average unavailable');
    const title = [
      `Load: ${load.one} (1m) / ${load.five} (5m) / ${load.fifteen} (15m)`,
      count ? `${count} vCPU — ${(load.one / count * 100).toFixed(0)}% of capacity` : '',
      load.running !== null && load.running !== undefined
        ? `${load.running} runnable of ${load.total} tasks`
        : '',
    ].filter(Boolean).join('\n');
    return html`
      <span class="gauge ${this.#loadBand(load.one, count)}" title="${title}" aria-label="${title}">
        <span class="gauge-label">LOAD</span>
        <span class="gauge-value">${load.one.toFixed(2)}</span>
      </span>
    `;
  }

  #renderDisk() {
    const disk = this._data?.disk_root;
    if (!disk) return this.#renderUnknown('DISK', 'Disk unavailable');
    const band = this.#band(disk.used_percent);
    return html`
      <span class="gauge ${band}" title="${this.#diskTitle(disk)}" aria-label="${this.#diskTitle(disk)}">
        <span class="gauge-label">DISK</span>
        <span class="gauge-value">${formatBytes(disk.available_bytes)}</span>
      </span>
    `;
  }

  #renderTmpfs() {
    const tmp = this._data?.disk_tmpfs;
    // /tmp is RAM-backed on this host, so a filling tmpfs is memory pressure
    // wearing a disk costume. Only worth showing when there is one.
    if (!tmp || !tmp.total_bytes) return nothing;
    const band = this.#band(tmp.used_percent);
    const title = [
      `tmpfs ${tmp.path} (RAM-backed): ${formatBytes(tmp.used_bytes)} of ${formatBytes(tmp.total_bytes)}`,
      `${tmp.used_percent}% used — this counts against available memory`,
    ].join('\n');
    return html`
      <span class="gauge ${band}" title="${title}" aria-label="${title}">
        <span class="gauge-label">TMP</span>
        <span class="gauge-value">${formatBytes(tmp.used_bytes)}</span>
      </span>
    `;
  }

  #renderProcs() {
    const count = this._data?.process_count;
    if (typeof count !== 'number') return nothing;
    // Agent litter is visible here: shell jobs, subagent CLIs, language servers.
    const title = `${count} processes on the host`;
    return html`
      <span class="gauge" title="${title}" aria-label="${title}">
        <span class="gauge-label">PROC</span>
        <span class="gauge-value">${count}</span>
      </span>
    `;
  }

  #renderUnknown(label, title) {
    return html`
      <span class="gauge unknown" title="${title}" aria-label="${title}">
        <span class="gauge-label">${label}</span>
        <span class="gauge-value">—</span>
      </span>
    `;
  }

  /**
   * One bar of the #2648 deck-footer variant: label, percentage fill, and a
   * whole-percent value. An unavailable reading renders `—` with an empty
   * fill — the same honesty rule as the strip, never a fake 0%.
   * @param {string} label @param {number|null|undefined} pct
   * @param {string} title @param {string} unknownTitle
   */
  #renderBar(label, pct, title, unknownTitle) {
    if (typeof pct !== 'number') {
      return html`
        <span class="gauge gauge-bar unknown" title="${unknownTitle}" aria-label="${unknownTitle}">
          <span class="gauge-label">${label}</span>
          <span class="gauge-track"><span class="gauge-fill" style="width: 0%"></span></span>
          <span class="gauge-value">—</span>
        </span>
      `;
    }
    // The fill tracks the same whole-percent value the reader sees, so the
    // bar width and the number agree exactly at any track width.
    const value = Math.min(100, Math.max(0, Math.round(pct)));
    return html`
      <span class="gauge gauge-bar ${this.#band(pct)}" title="${title}" aria-label="${title}">
        <span class="gauge-label">${label}</span>
        <span class="gauge-track"><span class="gauge-fill" style="width: ${value}%"></span></span>
        <span class="gauge-value">${value}%</span>
      </span>
    `;
  }

  /** The three-bar deck-footer variant (#2648): CPU, RAM, DISK. */
  #renderBars() {
    const mem = this._data?.memory;
    const disk = this._data?.disk_root;
    return html`
      ${this.#renderBar('CPU', this._data?.cpu_percent, this.#cpuTitle(this._data?.cpu_percent, this._data?.cpu_count), 'CPU: waiting for second sample')}
      ${this.#renderBar('RAM', mem?.used_percent, mem ? this.#memoryTitle(mem) : '', 'Memory unavailable')}
      ${this.#renderBar('DISK', disk?.used_percent, disk ? this.#diskTitle(disk) : '', 'Disk unavailable')}
    `;
  }

  render() {
    if (this._error && !this._data) {
      return html`
        <div class="host-gauges error" title="${this._error}">
          <span class="gauge-label">HOST</span>
          <span class="gauge-value">—</span>
        </div>
      `;
    }
    if (!this._data) {
      return html`<div class="host-gauges loading" aria-hidden="true"></div>`;
    }
    if (this.bars) {
      return html`
        <div class="host-gauges bars ${this._stale ? 'stale' : ''}" role="group" aria-label="Host capacity">
          ${this.#renderBars()}
        </div>
      `;
    }
    return html`
      <div class="host-gauges ${this._stale ? 'stale' : ''}" role="group" aria-label="Host capacity">
        ${this.#renderMemory()}
        ${this.#renderCpu()}
        ${this.#renderLoad()}
        ${this.#renderDisk()}
        ${this.#renderTmpfs()}
        ${this.#renderProcs()}
      </div>
    `;
  }
}

customElements.define('host-gauges', HostGauges);
