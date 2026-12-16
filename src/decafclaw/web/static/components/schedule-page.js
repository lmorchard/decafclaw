/**
 * Schedule page — side-panel editor for a single scheduled task.
 *
 * Hosted inside #wiki-main alongside config-panel and calendar-page
 * (vault pages and workspace files moved to the tabbed right column, #2514).
 * Dispatches 'close' CustomEvent when the user clicks the back button.
 * Dispatches 'schedule-saved' on window after any successful write.
 */

import { LitElement, html, nothing } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { showConfirm } from '../lib/confirm.js';
import './wiki-editor.js';
import './schedule-metadata.js';
import { responseError } from '../lib/utils.js';

/** @typedef {import('../lib/api-client/index.js').ScheduleResponse} Schedule */
/** @typedef {import('../lib/api-client/index.js').ModelListResponse['models']} ModelChoices */
/** @typedef {Parameters<typeof DefaultService.schedulesUpdateApiSchedulesNamePut>[1]} SchedulePatch */

export class SchedulePage extends LitElement {
  static properties = {
    name: { type: String, reflect: true },
    _data: { state: true },
    _loading: { state: true },
    _runStatus: { state: true },
    _runError: { state: true },
    _models: { state: true },
    _modelsLoaded: { state: true },
    _modelsUnavailable: { state: true },
    _saveError: { state: true },
  };

  createRenderRoot() { return this; }

  /**
   * Counts detail fetches so that only the latest one updates the panel.
   * A selection change starts a new fetch, which makes earlier ones stale.
   */
  #fetchCount = 0;

  /**
   * Counts run-starting events — a "Run now" click or a selection change —
   * the way #fetchCount counts detail fetches. A run result may only be
   * shown while its run is still the latest event: a selection change
   * supersedes an in-flight run, and a second click supersedes the first
   * (#904). The timer that clears "Started ✓" checks the same counter, so
   * an earlier run's timer cannot clear a newer status early.
   */
  #runCount = 0;

  constructor() {
    super();
    this.name = '';
    /** @type {Schedule|null} */
    this._data = null;
    this._loading = false;
    /** @type {''|'running'|'started'|'error'} */
    this._runStatus = '';
    this._runError = '';
    /** @type {ModelChoices} */
    this._models = [];
    /** True once a fetch has succeeded, empty list or not. */
    this._modelsLoaded = false;
    this._modelsUnavailable = false;
    this._saveError = '';
  }

  /** @param {Map<string, unknown>} changedProps */
  updated(changedProps) {
    if (changedProps.has('name') && this.name) {
      // schedule-page is a singleton (app.js reassigns .name rather than
      // recreating the element); a save error from the previous schedule
      // must not linger and get misattributed to the newly selected one.
      this._saveError = '';
      // The run status belongs to the schedule it was started for (#904).
      // Clear it on selection change, and supersede any in-flight run so
      // its late result cannot land on the new schedule's panel.
      this.#runCount += 1;
      this._runStatus = '';
      this._runError = '';
      this.#fetchSchedule();
      // Gate on "did a fetch succeed", not on "is the list non-empty" —
      // no model_configs is a legitimate 200 with an empty list, and
      // keying on length refetched on every schedule selection. A failed
      // fetch leaves this false so the next selection retries.
      if (!this._modelsLoaded) this.#fetchModels();
    }
  }

  async #fetchSchedule() {
    // schedule-page is a singleton that app.js reuses for every schedule,
    // so a response can arrive after the user selected another schedule.
    // Every handler below that assigns _data after an await checks that
    // its schedule is still the selected one (#897).
    const name = this.name;
    const fetchId = ++this.#fetchCount;
    const isLatest = () => fetchId === this.#fetchCount && name === this.name;
    this._loading = true;
    try {
      const data = await DefaultService.schedulesGetApiSchedulesNameGet(name);
      if (isLatest()) this._data = data.schedule;
    } catch {
      if (isLatest()) this._data = null;
    } finally {
      // A newer fetch owns the loading state until it finishes.
      if (fetchId === this.#fetchCount) this._loading = false;
    }
  }

  async #fetchModels() {
    try {
      const data = await DefaultService.modelsListApiModelsGet();
      this._models = data.models;
      // An empty list from a 200 is a real state (no model_configs), so
      // it stays "available" — the panel shows an honest one-entry
      // dropdown rather than the manual-entry fallback.
      this._modelsUnavailable = false;
      this._modelsLoaded = true;
    } catch (e) {
      // Non-fatal: the panel falls back to a free-text model field.
      this._modelsUnavailable = true;
      console.warn('schedule-page: model list fetch failed:', e);
    }
  }

  /**
   * @param {SchedulePatch} fields
   */
  async #patchFields(fields) {
    if (!this._data) return;
    const name = this.name;
    try {
      const data = await DefaultService.schedulesUpdateApiSchedulesNamePut(name, fields);
      if (name === this.name) {
        this._saveError = '';
        this._data = data.schedule;
      }
      // The save completed even if the selection changed, so announce it.
      window.dispatchEvent(new CustomEvent('schedule-saved'));
    } catch (error) {
      if (name !== this.name) {
        console.warn('schedule-page: PUT failed for a deselected schedule:', name, error);
        return;
      }
      if (error instanceof ApiError) {
        /** @type {unknown} */ const body = error.body;
        this._saveError = responseError(body) || `save failed (${error.status})`;
        console.warn('schedule-page: PUT failed:', error.status);
        return;
      }
      // Offline or a restarting server never reaches the HTTP-error
      // path above, so without this the edit vanishes with no feedback
      // at all — the same invisibility the status-code branch fixes.
      this._saveError = 'save failed: could not reach the server';
      console.warn('schedule-page: PUT error:', error);
    }
  }

  /** @param {CustomEvent<{fields: SchedulePatch}>} e */
  async #onMetadataChange(e) {
    const fields = e.detail?.fields ?? {};
    await this.#patchFields(fields);
  }

  async #resetOverlay() {
    const name = this.name;
    if (!(await showConfirm(`Reset "${name}" to its skill default?`))) return;
    try {
      await DefaultService.schedulesResetApiSchedulesNameOverlayDelete(name, true);
      window.dispatchEvent(new CustomEvent('schedule-saved'));
      // Another selection has its own fetch; a reload here would remount
      // its editor and discard unsaved typing.
      if (name !== this.name) return;
      // Re-fetch (not just _data assignment) so the loading swap in
      // render() unmounts + remounts wiki-editor with the bundled body.
      // Milkdown only reads its initial content once in firstUpdated.
      await this.#fetchSchedule();
    } catch (e) {
      if (e instanceof ApiError) return;
      console.warn('schedule-page: reset error:', e);
    }
  }

  #close() {
    this.dispatchEvent(new CustomEvent('close', { bubbles: true, composed: true }));
  }

  async #runNow() {
    // The run belongs to this click (#904): a selection change or a second
    // click supersedes it via #runCount, and a late result — success or
    // error — must not land on the newly selected schedule. The POST
    // itself always uses the name selected at click time.
    const name = this.name;
    const runId = ++this.#runCount;
    this._runStatus = 'running';
    this._runError = '';
    try {
      await DefaultService.schedulesRunApiSchedulesNameRunPost(name, true);
      if (runId !== this.#runCount) return;
      this._runStatus = 'started';
      setTimeout(() => {
        // Only this run's own timer clears its own status: a timer from an
        // earlier run (same or another schedule) must not remove a newer
        // "Started ✓" early.
        if (runId === this.#runCount && this._runStatus === 'started') {
          this._runStatus = '';
        }
      }, 3000);
    } catch (e) {
      if (runId !== this.#runCount) {
        console.warn('schedule-page: run-now error for a superseded request:', name, e);
        return;
      }
      if (e instanceof ApiError) {
        this._runStatus = 'error';
        this._runError = `Failed (${e.status})`;
        return;
      }
      console.warn('schedule-page: run-now error:', e);
      this._runStatus = 'error';
      this._runError = 'Network error';
    }
  }

  /**
   * After wiki-editor saves, refresh metadata (source_tier, has_overlay,
   * etc.) so badges and the reset button update. The existing body is
   * preserved so wiki-editor doesn't see a .content change — we
   * deliberately avoid triggering the loading-swap remount path here
   * because the user is actively editing.
   */
  async #onWikiSaved(/** @type {CustomEvent} */ e) {
    const name = this.name;
    // Every selection starts a fetch, so an unchanged count also rules out
    // A -> B -> A, where the name matches again but newer data has loaded.
    const fetchId = this.#fetchCount;
    // A detached editor can report a save after the user selected another
    // schedule (focus loss saves as the selection click lands). The save
    // completed, so announce it, but leave the new schedule's panel alone.
    if (typeof e.detail?.page === 'string' && e.detail.page !== name) {
      window.dispatchEvent(new CustomEvent('schedule-saved'));
      return;
    }
    if (this._data && typeof e.detail?.modified === 'number') {
      this._data = { ...this._data, modified: e.detail.modified };
    }
    try {
      const data = await DefaultService.schedulesGetApiSchedulesNameGet(name);
      if (name === this.name && fetchId === this.#fetchCount) {
        const preservedBody = this._data?.body ?? data.schedule.body;
        this._data = { ...data.schedule, body: preservedBody };
      }
      window.dispatchEvent(new CustomEvent('schedule-saved'));
    } catch (err) {
      console.warn('schedule-page: post-save metadata refresh failed:', err);
    }
  }

  render() {
    // Loading-swap is load-bearing: rendering a non-editor placeholder
    // while loading causes wiki-editor to unmount + remount when the
    // selected schedule changes. Milkdown only reads its initial content
    // once (firstUpdated) and ignores subsequent .content property
    // changes, so the editor must be torn down to display a different
    // schedule's body.
    if (this._loading || !this._data) {
      return html`<div class="schedule-page-empty">${this._loading ? 'Loading…' : 'Not found.'}</div>`;
    }
    const d = this._data;
    return html`
      <div class="schedule-page">
        <div class="schedule-page-header dc-overlay-header">
          <button class="dc-icon-btn" @click=${this.#close} title="Back" aria-label="Back">&larr;</button>
          <span class="schedule-page-title">${d.name}</span>
          <span class="schedule-tier-badge tier-${d.source_tier}">${d.source_tier}</span>
          ${d.has_overlay ? html`<span class="schedule-overlay-badge">overridden</span>` : nothing}
          <button class="outline schedule-run-btn" @click=${this.#runNow}>Run now</button>
          ${this._runStatus === 'running' ? html`<span class="schedule-run-status">Running…</span>` :
            this._runStatus === 'started' ? html`<span class="schedule-run-status">Started ✓</span>` :
            this._runStatus === 'error' ? html`<span class="schedule-run-status error">${this._runError}</span>` :
            nothing}
          ${d.has_overlay ? html`
            <button class="outline schedule-reset-btn" @click=${this.#resetOverlay}>Reset to default</button>
          ` : nothing}
        </div>
        <schedule-metadata
          .data=${d}
          .models=${this._models}
          .modelsUnavailable=${this._modelsUnavailable}
          .error=${this._saveError}
          @metadata-change=${(/** @type {CustomEvent} */ e) => this.#onMetadataChange(e)}
        ></schedule-metadata>
        <wiki-editor
          .page=${d.name}
          .content=${d.body}
          .modified=${d.modified || 0}
          save-endpoint="/api/schedules/"
          @saved=${(/** @type {CustomEvent} */ e) => this.#onWikiSaved(e)}
        ></wiki-editor>
      </div>
    `;
  }
}

customElements.define('schedule-page', SchedulePage);
