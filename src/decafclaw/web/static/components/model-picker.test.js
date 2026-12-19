import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, describe, expect, it, vi } from 'vitest';

import './model-picker.js';

const GROUPS = [
  { name: 'Anthropic', models: ['anthropic/claude', 'anthropic/haiku'] },
  { name: 'Local', models: ['local/llama'] },
];

/** @param {object} [props] */
async function mount(props = {}) {
  const el = /** @type {any} */ (document.createElement('model-picker'));
  el.groups = GROUPS;
  el.activeModel = 'anthropic/claude';
  el.defaultModel = 'anthropic/claude';
  Object.assign(el, props);
  document.body.append(el);
  await el.updateComplete;
  await popupOf(el).updateComplete;
  return el;
}

/** The nested popup this consumer renders. @param {any} el */
function popupOf(el) {
  return /** @type {any} */ (el.querySelector('picker-popup'));
}

/**
 * Scope holding the open panel's chrome (#2649): the popup's body-level
 * portal mount, which escapes transformed ancestors. Falls back to the
 * element when no panel is portaled (closed or inline mode).
 * @param {any} [el]
 */
function panelRoot(el) {
  const popup = popupOf(el);
  return popup?._panelMount?.querySelector('.picker-popup-panel') ? popup._panelMount : el;
}

/** @param {any} el */
async function open(el) {
  el.querySelector('.picker-popup-trigger').click();
  await el.updateComplete;
  await popupOf(el).updateComplete;
  return panelRoot(el).querySelector('.picker-popup-panel');
}

/** @param {any} el */
function models(el) {
  return [...panelRoot(el).querySelectorAll('.picker-popup-option')].map((row) => row.dataset.value);
}

/**
 * Inject the two popup stylesheets so computed-style assertions see the real
 * cascade. @returns {() => void} cleanup that removes the injected styles.
 */
function installPopupStyles() {
  const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../styles');
  const styleEl = document.createElement('style');
  styleEl.textContent = [
    fs.readFileSync(path.join(stylesDir, 'picker-popup.css'), 'utf8'),
    fs.readFileSync(path.join(stylesDir, 'model-picker.css'), 'utf8'),
  ].join('\n');
  document.head.append(styleEl);
  return () => styleEl.remove();
}

/** @param {any} el @param {string} value */
async function type(el, value) {
  const input = /** @type {HTMLInputElement} */ (panelRoot(el).querySelector('.picker-popup-search'));
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await el.updateComplete;
  await popupOf(el).updateComplete;
  return input;
}

afterEach(() => {
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

describe('model-picker (conversation consumer)', () => {
  it('renders provider groups and marks the default model', async () => {
    const el = await mount();
    const trigger = el.querySelector('.picker-popup-trigger');
    expect(trigger.textContent).toContain('anthropic/claude');
    expect(trigger.textContent).toContain('default');

    await open(el);
    const names = [...panelRoot(el).querySelectorAll('.picker-popup-group-name')].map((n) => n.textContent.trim());
    expect(names).toEqual(['Anthropic', 'Local']);
    expect(models(el)).toEqual(['anthropic/claude', 'anthropic/haiku', 'local/llama']);

    const selected = panelRoot(el).querySelector('.picker-popup-option.selected');
    expect(selected.dataset.value).toBe('anthropic/claude');
    expect(selected.querySelector('.picker-popup-badge').textContent).toBe('default');
  });

  it('flags an unconfigured active model and keeps it selectable', async () => {
    const el = await mount({ activeModel: 'legacy-model-v1' });
    expect(el.querySelector('.picker-popup-trigger').textContent).toContain('not configured');

    await open(el);
    expect(panelRoot(el).querySelector('.picker-popup-group-name').textContent.trim()).toBe('Current');
    const current = panelRoot(el).querySelector('.picker-popup-option.selected');
    expect(current.dataset.value).toBe('legacy-model-v1');
    expect(current.textContent).toContain('not configured');

    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    current.click();
    await el.updateComplete;
    document.removeEventListener('set-model', handler);
    expect(handler).not.toHaveBeenCalled();
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
  });

  it('filters by model key and by provider name', async () => {
    const el = await mount();
    await open(el);

    await type(el, 'claude');
    expect(models(el)).toEqual(['anthropic/claude']);

    await type(el, 'LOCAL');
    expect(models(el)).toEqual(['local/llama']);

    await type(el, 'zzz');
    expect(models(el)).toEqual([]);
    expect(panelRoot(el).querySelector('.picker-popup-no-match').textContent).toContain('No matches');
  });

  it('dispatches one set-model for a new choice and none for the current one', async () => {
    const el = await mount();
    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    await open(el);

    const current = [...panelRoot(el).querySelectorAll('.picker-popup-option')]
      .find((row) => row.dataset.value === 'anthropic/claude');
    current.click();
    await el.updateComplete;
    expect(handler).not.toHaveBeenCalled();
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();

    await open(el);
    const other = [...panelRoot(el).querySelectorAll('.picker-popup-option')]
      .find((row) => row.dataset.value === 'local/llama');
    other.click();
    await el.updateComplete;

    document.removeEventListener('set-model', handler);
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ model: 'local/llama' });
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    const el = await mount();
    await open(el);
    const search = /** @type {HTMLInputElement} */ (panelRoot(el).querySelector('.picker-popup-search'));
    search.focus();
    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await el.updateComplete;

    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
    expect(document.activeElement).toBe(el.querySelector('.picker-popup-trigger'));
  });

  it('closes on a click outside the picker', async () => {
    const el = await mount();
    await open(el);
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeTruthy();

    document.body.click();
    await el.updateComplete;
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
  });

  it('moves the active row with Arrow keys and selects it with Enter', async () => {
    const el = await mount();
    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    await open(el);
    const search = /** @type {HTMLInputElement} */ (panelRoot(el).querySelector('.picker-popup-search'));

    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    await el.updateComplete;
    expect(panelRoot(el).querySelector('.picker-popup-option.highlighted').dataset.value).toBe('anthropic/haiku');

    search.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    await el.updateComplete;
    document.removeEventListener('set-model', handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ model: 'anthropic/haiku' });
  });

  it('closes the panel when convId changes', async () => {
    const el = await mount({ convId: 'c1' });
    await open(el);
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeTruthy();

    el.convId = 'c2';
    await el.updateComplete;
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
  });

  it('renders inline without a trigger or panel', async () => {
    const el = await mount({ inline: true });
    expect(el.querySelector('.picker-popup-trigger')).toBeNull();
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
    expect(el.querySelector('.picker-popup-search')).toBeTruthy();
    expect(models(el)).toEqual(['anthropic/claude', 'anthropic/haiku', 'local/llama']);

    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    panelRoot(el).querySelector('[data-value="local/llama"]').click();
    await el.updateComplete;
    document.removeEventListener('set-model', handler);
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('widens the trigger beyond the generic popup cap (#2145)', async () => {
    const removeStyles = installPopupStyles();
    try {
      const el = await mount();
      const root = /** @type {HTMLElement} */ (popupOf(el).querySelector('.picker-popup-root'));
      // picker-popup.css caps the generic root at 240px; the conversation
      // consumer raises that so provider-prefixed ids stay readable.
      expect(getComputedStyle(root).maxWidth).toBe('20rem');
    } finally {
      removeStyles();
    }
  });

  it('keeps the trigger a consistent width regardless of the selection (#2293)', async () => {
    const removeStyles = installPopupStyles();
    try {
      const el = await mount();
      const popup = popupOf(el);
      const root = /** @type {HTMLElement} */ (popup.querySelector('.picker-popup-root'));
      const trigger = /** @type {HTMLElement} */ (popup.querySelector('button.picker-popup-trigger'));
      const value = /** @type {HTMLElement} */ (popup.querySelector('.picker-popup-value'));

      // The root carries a fixed 20rem budget, so the control keeps one size
      // across sessions instead of shrink-wrapping the selected model name,
      // badge, and warning. The #2145 cap still bounds it.
      expect(getComputedStyle(root).width).toBe('20rem');
      expect(getComputedStyle(root).maxWidth).toBe('20rem');

      // The trigger fills the fixed-width root.
      expect(getComputedStyle(trigger).width).toBe('100%');

      // The value flexes and ellipsizes within that width, keeping the
      // badge, warning, and caret right-aligned and unclipped.
      const valueStyle = getComputedStyle(value);
      expect(valueStyle.flexGrow).toBe('1');
      expect(valueStyle.flexShrink).toBe('1');
      expect(valueStyle.flexBasis).toBe('auto');
      expect(valueStyle.minWidth).toBe('0px');
      expect(valueStyle.textAlign).toBe('left');
      expect(valueStyle.overflow).toBe('hidden');
      expect(valueStyle.textOverflow).toBe('ellipsis');
      expect(valueStyle.whiteSpace).toBe('nowrap');
    } finally {
      removeStyles();
    }
  });

  it('disables the trigger', async () => {
    const el = await mount({ disabled: true });
    const trigger = el.querySelector('.picker-popup-trigger');
    expect(trigger.disabled).toBe(true);
    trigger.click();
    await el.updateComplete;
    expect(panelRoot(el).querySelector('.picker-popup-panel')).toBeNull();
  });

  it('never offers an inherit row and ignores an empty pick', async () => {
    // #2011: `""` is a settings concept. A conversation has no "unset model",
    // so the consumer must not render one and must not forward one.
    const el = await mount();
    await open(el);
    expect(models(el)).not.toContain('');

    const handler = vi.fn();
    document.addEventListener('set-model', handler);
    await open(el);
    const popup = popupOf(el);
    popup.dispatchEvent(new CustomEvent('pick', { detail: { value: '', item: { value: '' } }, bubbles: true }));
    await el.updateComplete;
    document.removeEventListener('set-model', handler);
    expect(handler).not.toHaveBeenCalled();
  });
});
