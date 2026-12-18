/**
 * Cross-surface regression guard for issue #1414 ([12.9] dedupe model/mode
 * `<select>` rendering).
 *
 * The two conversation surfaces that host the model selector —
 * `conversation-sidebar` (the mobile deck's dock footer, #2609) and
 * `chat-controls` — once each rendered their own native `<select>` with
 * diverging "not configured"/"Custom"/"(default)" adornments, and one bound
 * both `?selected` and `.selected`. #1441 replaced them with the shared
 * `<model-picker>` (the conversation consumer of `<picker-popup>`, #2011),
 * and #1684 retired session modes, so no mode select remains. The sidebar's
 * old copy was deleted in #1407; #2609 moved the picker into the deck's
 * dock footer when the composer's menu popover was retired.
 *
 * These cases pin that dedup: every remaining surface must render the model
 * selector through the one shared element with identical adornment text, and
 * none may fall back to a per-surface native `<select>`. One case exercises the
 * unconfigured-active-model warning; the other the clean configured state, so
 * "one consistent behavior" is pinned in both.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

import './chat-controls.js';
import './conversation-sidebar.js';

vi.mock('../lib/toast.js', () => ({ showToast: vi.fn() }));

/** The surfaces that host the conversation model selector. */
const SURFACES = ['conversation-sidebar', 'chat-controls'];

/** An active model the catalog does not configure — exercises the warning. */
const UNCONFIGURED_MODEL = 'legacy-model-v1';
/** The configured default model — earns the `default` badge on its row. */
const DEFAULT_MODEL = 'vertex-gemini-flash-3.8';

/**
 * One store shape every surface reads from: an unconfigured active model plus
 * a single configured default. Mirrors the per-surface test mounts (plain
 * EventTarget, fields assigned directly). `overrides` swaps in a configured
 * active model for the clean-state case.
 * @param {Record<string, unknown>} [overrides]
 */
function makeStore(/** @type {Record<string, unknown>} */ overrides = {}) {
  return Object.assign(new EventTarget(), {
    currentConvId: 'c1',
    conversations: [{ conv_id: 'c1', title: 'Trip planning' }],
    folders: [],
    archivedConversations: [],
    archivedFolders: [],
    systemConversations: [],
    systemFolders: [],
    contextUsage: 0,
    contextLimit: 100000,
    activeModel: UNCONFIGURED_MODEL,
    availableModels: [DEFAULT_MODEL],
    modelGroups: [{ name: 'Vertex', models: [DEFAULT_MODEL] }],
    defaultModel: DEFAULT_MODEL,
    isBusy: false,
    isReadOnly: false,
    selectConversation: vi.fn(),
    listConversations: vi.fn(),
    listSessions: vi.fn(),
    listArchivedConversations: vi.fn(),
    listSystemConversations: vi.fn(),
    createConversation: vi.fn(),
  }, overrides);
}

/** @param {HTMLElement|null} node */
function textOf(node) {
  return node ? node.textContent : null;
}

/**
 * Mount one surface with the shared store, assert the structural dedup (the
 * shared `<model-picker>`, no native select), and open its panel so the rows
 * render. The body is emptied first so no previous surface's DOM leaks in.
 * @param {string} tag
 * @param {Record<string, unknown>} [storeOverrides]
 */
async function mountSurface(/** @type {string} */ tag, /** @type {Record<string, unknown>} */ storeOverrides = {}) {
  document.body.innerHTML = '';
  const el = /** @type {any} */ (document.createElement(tag));
  document.body.append(el);
  el.store = makeStore(storeOverrides);
  await el.updateComplete;
  // The surfaces mirror store fields into reactive state (or call
  // requestUpdate) from updated(), which schedules a follow-up update that the
  // first updateComplete does not cover. Flush it so the DOM is stable.
  await el.updateComplete;

  // conversation-sidebar hosts the picker in the mobile deck's dock footer
  // (#2609), which mounts only while the sheet is open on a phone-width
  // viewport — the flag the real browser sets from the 639px breakpoint.
  if (tag === 'conversation-sidebar') {
    el._isMobileViewport = true;
    el.openMobile();
    await el.updateComplete;
  }

  const picker = /** @type {any} */ (el.querySelector('model-picker'));
  expect(picker).toBeTruthy(); // the shared element, not a per-surface select
  expect(el.querySelectorAll('model-picker')).toHaveLength(1);

  // #1414/#1684: no native <select> may render the model list (or a mode) —
  // that is what the shared <model-picker> owns. Unrelated selects (the
  // sidebar section switcher, the calendar view) are fine as long as they
  // carry no model options.
  for (const select of [...el.querySelectorAll('select')]) {
    const optionValues = [.../** @type {HTMLSelectElement} */ (select).querySelectorAll('option')]
      .map((option) => option.value);
    const name = /** @type {HTMLSelectElement} */ (select).className || 'unnamed';
    expect(optionValues, `native select "${name}" must not render model options`)
      .not.toContain(UNCONFIGURED_MODEL);
    expect(optionValues, `native select "${name}" must not render model options`)
      .not.toContain(DEFAULT_MODEL);
  }

  // #2011: the trigger and rows live in the nested <picker-popup>, which has
  // its own update cycle. Non-inline pickers hide their rows until the
  // trigger opens the panel, so open it to make the row adornments visible.
  await picker.updateComplete;
  const popup = /** @type {any} */ (picker.querySelector('picker-popup'));
  await popup?.updateComplete;
  const trigger = /** @type {HTMLElement|null} */ (popup?.querySelector('.picker-popup-trigger'));
  if (trigger) {
    trigger.click();
    await popup.updateComplete;
  }

  return el;
}

/**
 * Scope holding the open panel's chrome (#2649): the popup's body-level
 * portal mount, which escapes transformed ancestors. Falls back to the popup
 * itself when no panel is portaled.
 * @param {any} popup
 */
function panelRoot(popup) {
  return popup?._panelMount?.querySelector('.picker-popup-panel') ? popup._panelMount : popup;
}

/**
 * The adornment text a surface actually renders for the shared store: what the
 * selected (unconfigured) row and the default model's row carry, plus the
 * trigger's warning and badge when the surface has one.
 * @param {any} surfaceEl
 */
async function adornmentSignature(surfaceEl) {
  const picker = /** @type {any} */ (surfaceEl.querySelector('model-picker'));
  await picker.updateComplete;
  const popup = /** @type {any} */ (picker.querySelector('picker-popup'));
  await popup?.updateComplete;

  const trigger = /** @type {HTMLElement|null} */ (popup?.querySelector('.picker-popup-trigger'));
  const selected = /** @type {HTMLElement|null} */ (panelRoot(popup).querySelector('.picker-popup-option.selected'));
  expect(selected).toBeTruthy(); // the active model stays visible and selected

  const defaultRow = [...panelRoot(popup).querySelectorAll('.picker-popup-option')]
    .find((row) => row.dataset.value === DEFAULT_MODEL);

  return {
    triggerWarning: textOf(trigger?.querySelector('.picker-popup-warning')),
    triggerBadge: textOf(trigger?.querySelector('.picker-popup-badge')),
    selectedValue: selected?.dataset.value ?? null,
    selectedWarning: textOf(selected?.querySelector('.picker-popup-warning')),
    defaultBadge: textOf(defaultRow?.querySelector('.picker-popup-badge')),
  };
}

describe('model/mode select rendering across surfaces (#1414)', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('renders the same adornments on both surfaces', async () => {
    const signatures = [];
    for (const tag of SURFACES) {
      const el = await mountSurface(tag);
      signatures.push(await adornmentSignature(el));
    }

    // One shared element, one consistent behavior: the rendered adornment text
    // must be identical on every surface.
    for (let i = 0; i < SURFACES.length; i++) {
      const tag = SURFACES[i];
      const sig = signatures[i];
      expect(sig.selectedValue, `${tag} selected row`).toBe(UNCONFIGURED_MODEL);
      expect(sig.selectedWarning, `${tag} selected-row warning`).toBe('⚠ not configured');
      expect(sig.defaultBadge, `${tag} default badge`).toBe('default');
    }

    // Both surfaces host the non-inline picker: the unconfigured model
    // earns a warning on the trigger, never the default badge.
    expect(signatures[0].triggerWarning, 'deck trigger').toBe('⚠ not configured');
    expect(signatures[1].triggerWarning, 'chat-controls trigger').toBe('⚠ not configured');
    for (let i = 0; i < SURFACES.length; i++) {
      expect(signatures[i].triggerBadge, `${SURFACES[i]} trigger badge`).toBeNull();
    }
  });

  it('renders the same clean adornments when the active model is configured', async () => {
    const signatures = [];
    for (const tag of SURFACES) {
      const el = await mountSurface(tag, { activeModel: DEFAULT_MODEL });
      signatures.push(await adornmentSignature(el));
    }

    // Configured: no warning anywhere, and the default badge rides on both
    // surfaces' triggers.
    for (let i = 0; i < SURFACES.length; i++) {
      const tag = SURFACES[i];
      const sig = signatures[i];
      expect(sig.selectedValue, `${tag} selected row`).toBe(DEFAULT_MODEL);
      expect(sig.selectedWarning, `${tag} selected-row warning`).toBeNull();
      expect(sig.defaultBadge, `${tag} default badge`).toBe('default');
    }

    expect(signatures[0].triggerBadge, 'deck trigger').toBe('default');
    expect(signatures[1].triggerBadge, 'chat-controls trigger').toBe('default');
  });
});
