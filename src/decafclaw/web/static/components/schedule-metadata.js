/**
 * Schedule metadata panel — every frontmatter field a schedule supports.
 *
 * Presentational: performs no I/O. The host (schedule-page) owns every PUT
 * so metadata writes serialise against wiki-editor's body autosave, the
 * same division of labour wiki-metadata uses for vault pages.
 *
 * Emits `metadata-change` with one patch key per edit. Key names match
 * write_overlay's patch keys exactly.
 *
 * The raw view is read-only, unlike the vault panel's. Schedule
 * frontmatter maps onto a fixed dataclass and serialize_to_markdown
 * writes only recognised fields, so an editable box would accept a key
 * and silently drop it on the next write.
 */

import { LitElement, html, nothing } from 'lit';
import { DefaultService } from '../lib/api-client/index.js';
import './chip-list.js';

/** @typedef {import('../lib/api-client/index.js').ScheduleResponse} Schedule */
/** @typedef {import('../lib/api-client/index.js').ModelListResponse['models']} ModelChoices */
/** @typedef {Parameters<typeof DefaultService.schedulesUpdateApiSchedulesNamePut>[1]} SchedulePatch */
/** @typedef {keyof Pick<SchedulePatch, 'schedule'|'channel'|'model'|'pre_script'>} ScheduleTextField */
/** @typedef {keyof Pick<SchedulePatch, 'allowed_tools'|'disallowed_tools'|'required_skills'|'shell_patterns'|'email_recipients'>} ScheduleListField */

/** Chip-backed fields that pre-approve actions past confirmation.
 *
 * `pre_script` belongs to the same group but is a plain text field, so
 * it is rendered separately at the end of the permissions box rather
 * than through this list. It runs arbitrary Python as the bot process
 * on the next fire — the most powerful control on the panel — and read
 * as an ordinary path field when it sat unmarked in the plain form. */
/** @type {Array<[ScheduleListField, string]>} */
const PERMISSION_LISTS = [
  ['allowed_tools', 'Allowed tools'],
  ['shell_patterns', 'Shell patterns'],
  ['email_recipients', 'Email recipients'],
];

export class ScheduleMetadata extends LitElement {
  static properties = {
    data: { attribute: false },
    models: { attribute: false },
    modelsUnavailable: { type: Boolean },
    readonly: { type: Boolean },
    error: { type: String },
    _rawOpen: { state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    /** @type {Schedule|null} */ this.data = null;
    /** @type {ModelChoices} */ this.models = [];
    /** True only when the `/api/models` fetch failed — not when it
     * succeeded with an empty list. */
    this.modelsUnavailable = false;
    this.readonly = false;
    /** Server message for the last failed write; '' when clear. */
    this.error = '';
    this._rawOpen = false;
  }

  /** @param {SchedulePatch} fields */
  #emit(fields) {
    this.dispatchEvent(new CustomEvent('metadata-change', {
      detail: { fields },
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {ScheduleTextField} field @param {Event} e */
  #onText(field, e) {
    const value = /** @type {HTMLInputElement} */ (e.target).value;
    if (field === 'schedule') this.#emit({ schedule: value });
    else if (field === 'channel') this.#emit({ channel: value });
    else if (field === 'model') this.#emit({ model: value });
    else this.#emit({ pre_script: value });
  }

  /** @param {ScheduleListField} field @param {string[]} items */
  #onChips(field, items) {
    if (field === 'allowed_tools') this.#emit({ allowed_tools: items });
    else if (field === 'disallowed_tools') this.#emit({ disallowed_tools: items });
    else if (field === 'required_skills') this.#emit({ required_skills: items });
    else if (field === 'shell_patterns') this.#emit({ shell_patterns: items });
    else this.#emit({ email_recipients: items });
  }

  /** @param {ScheduleListField} field @returns {string[]} */
  #itemsFor(field) {
    if (!this.data) return [];
    if (field === 'allowed_tools') return this.data.allowed_tools;
    if (field === 'disallowed_tools') return this.data.disallowed_tools;
    if (field === 'required_skills') return this.data.required_skills;
    if (field === 'shell_patterns') return this.data.shell_patterns;
    return this.data.email_recipients;
  }

  /** @param {ScheduleListField} field @param {string} label */
  #renderChips(field, label) {
    return html`
      <label>
        <span>${label}</span>
        <chip-list
          data-field=${field}
          .label=${label}
          .items=${this.#itemsFor(field)}
          ?readonly=${this.readonly}
          @chips-change=${(/** @type {CustomEvent<{items: string[]}>} */ e) =>
            this.#onChips(field, e.detail.items)}
        ></chip-list>
      </label>
    `;
  }

  /**
   * Fallback when `/api/models` could not be reached. Without it an
   * expired session or a 500 leaves the field uneditable and unexplained.
   * Deliberately keyed off an explicit failure flag rather than an empty
   * `models` array: a fresh agent with no `model_configs` is a real
   * state, and it should show an honest one-entry dropdown, not an error.
   * @param {string} current
   */
  #renderModelText(current) {
    return html`
      <label>
        <span>Model</span>
        <input
          class="sched-md-model-text"
          type="text"
          placeholder="(default)"
          ?disabled=${this.readonly}
          .value=${current}
          @change=${(/** @type {Event} */ e) => this.#onText('model', e)}
        />
      </label>
      <div class="sched-md-model-note">
        Model list unavailable — type a model config name.
      </div>
    `;
  }

  #renderModel() {
    const current = this.data?.model ?? '';
    if (this.modelsUnavailable) return this.#renderModelText(current);
    // A stored value absent from model_configs renders as a flagged
    // option rather than a blank field — blank reads as "unset", which
    // is exactly how #729 stayed invisible.
    const unconfigured = current && !this.models.includes(current);
    // Selection is expressed per-option, never via `.value` on the
    // <select>. lit commits parts in tree order, so a `.value` binding
    // lands before the option child part has produced any options:
    // selectedIndex goes to -1, appending options triggers the select
    // reset algorithm, and "(default)" wins. lit then never re-commits
    // the unchanged string, so it cannot self-heal — a configured model
    // would read as unset, which is #729's ambiguity all over again.
    // Same pattern as the model picker in conversation-sidebar.js.
    return html`
      <label>
        <span>Model</span>
        <select
          class="sched-md-model"
          ?disabled=${this.readonly}
          @change=${(/** @type {Event} */ e) =>
            this.#emit({ model: /** @type {HTMLSelectElement} */ (e.target).value })}
        >
          <option value="" ?selected=${!current}>(default)</option>
          ${unconfigured ? html`
            <option value=${current} selected>⚠ ${current} (not configured)</option>
          ` : nothing}
          ${this.models.map(m => html`
            <option value=${m} ?selected=${m === current}>${m}</option>
          `)}
        </select>
      </label>
    `;
  }

  #renderRunMode() {
    // Per-pipeline autonomy trust dial (#2167). Selection is expressed
    // per-option, never via `.value` on the <select> — same pattern (and
    // same hazard) as the model picker above. "" means "inherit the global
    // run_mode"; the effective mode is shown as a hint so the operator can
    // see what the dial resolves to right now.
    const current = this.data?.run_mode ?? '';
    const effective = this.data?.run_mode_effective ?? 'auto';
    return html`
      <label>
        <span>Run mode</span>
        <select
          class="sched-md-run-mode"
          ?disabled=${this.readonly}
          @change=${(/** @type {Event} */ e) =>
            this.#emit({ run_mode: /** @type {HTMLSelectElement} */ (e.target).value })}
        >
          <option value="" ?selected=${!current}>(inherit: ${effective})</option>
          <option value="auto" ?selected=${current === 'auto'}>auto</option>
          <option value="supervised" ?selected=${current === 'supervised'}>supervised</option>
          <option value="manual" ?selected=${current === 'manual'}>manual</option>
        </select>
      </label>
    `;
  }

  #renderUnknown() {
    const keys = this.data?.unknown_keys ?? [];
    if (!keys.length) return nothing;
    const one = keys.length === 1;
    // Not merely "ignored": any field edit rewrites the whole file
    // through serialize_to_markdown, which emits only recognized keys —
    // so these disappear, and so do any YAML comments.
    return html`
      <div class="sched-md-unknown">
        ⚠ ${keys.length} ${one ? 'key is' : 'keys are'} not recognized. Saving any
        field rewrites this file and will remove ${one ? 'it' : 'them'}, along with
        any YAML comments: ${keys.join(', ')}
      </div>
    `;
  }

  /** Fail closed like the runtime gate, not open: name the trusted tiers
   * explicitly and show the note for anything else, including an
   * unrecognized or missing `source_tier` — never key off the untrusted
   * tiers, which would default to "no note" for a value this list
   * doesn't happen to enumerate. Mirrors `_PREAPPROVAL_TIERS` in
   * schedules.py, which stays the source of truth and sole enforcement
   * point; this duplication is a display decision only. */
  #renderPermissionsNote() {
    if (['admin', 'bundled'].includes(this.data?.source_tier)) return nothing;
    return html`
      <div class="sched-md-permissions-note">
        Allowed tools and shell patterns still narrow what this task can
        call, but do not pre-approve past confirmation at this tier.
        This list of email recipients grants nothing here either — though
        <code>send_email</code> still skips confirmation for anyone on the
        agent's global allowlist, at any tier. pre_script will not run at
        all — this schedule is not at admin- or bundled-tier. Pre-approval
        requires that tier.
      </div>
    `;
  }

  #renderRaw() {
    return html`
      <div class="sched-md-raw">
        <button
          type="button"
          class="sched-md-raw-toggle"
          @click=${() => { this._rawOpen = !this._rawOpen; }}
        >${this._rawOpen ? '▾' : '▸'} raw (read-only)</button>
        ${this._rawOpen ? html`
          <pre class="sched-md-raw-body">${this.data?.frontmatter_raw ?? ''}</pre>
        ` : nothing}
        ${this.#renderUnknown()}
      </div>
    `;
  }

  render() {
    if (!this.data) return nothing;
    return html`
      <div class="sched-md">
        ${this.error ? html`
          <div class="sched-md-error" role="alert">${this.error}</div>
        ` : nothing}
        <div class="sched-md-form">
          <label>
            <span>Cron</span>
            <input
              class="sched-md-cron"
              type="text"
              ?disabled=${this.readonly}
              .value=${this.data.schedule ?? ''}
              @change=${(/** @type {Event} */ e) => this.#onText('schedule', e)}
            />
          </label>
          <label>
            <span>Channel</span>
            <input
              class="sched-md-channel"
              type="text"
              placeholder="(default channel)"
              ?disabled=${this.readonly}
              .value=${this.data.channel ?? ''}
              @change=${(/** @type {Event} */ e) => this.#onText('channel', e)}
            />
          </label>
          ${this.#renderModel()}
          ${this.#renderRunMode()}
          <label class="sched-md-inline">
            <span>Enabled</span>
            <input
              class="sched-md-enabled"
              type="checkbox"
              ?disabled=${this.readonly}
              .checked=${Boolean(this.data.enabled)}
              @change=${(/** @type {Event} */ e) =>
                this.#emit({ enabled: /** @type {HTMLInputElement} */ (e.target).checked })}
            />
          </label>
          ${this.#renderChips('required_skills', 'Required skills')}
        </div>

        <div class="sched-md-permissions">
          <div class="sched-md-permissions-title">
            ⚠ Permissions — these bypass confirmation
          </div>
          ${this.#renderPermissionsNote()}
          ${PERMISSION_LISTS.map(([f, l]) => this.#renderChips(f, l))}
          <label>
            <span>Pre-script</span>
            <input
              class="sched-md-pre-script"
              type="text"
              placeholder="(none)"
              ?disabled=${this.readonly}
              .value=${this.data.pre_script ?? ''}
              @change=${(/** @type {Event} */ e) => this.#onText('pre_script', e)}
            />
          </label>
        </div>

        ${this.#renderRaw()}
      </div>
    `;
  }
}

customElements.define('schedule-metadata', ScheduleMetadata);
