// Keyboard access for the code-block Copy button (#948). The button is hidden
// with opacity: 0 until the block is hovered, so a keyboard user who Tabs onto
// it cannot see it. Focus inside the block must show it too, the way PR #945
// did for sidebar row buttons. Load the real stylesheet so the computed
// opacity comes from chat.css, not a test-only rule.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { afterEach, describe, expect, it, vi } from 'vitest';

import './chat-message.js';

const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../styles');

describe('code-block Copy button keyboard focus', () => {
  /** @type {HTMLStyleElement} */
  let styleEl;

  afterEach(() => {
    styleEl?.remove();
    document.body.replaceChildren();
  });

  /**
   * Mount an assistant chat row with the given markdown content, styled by
   * the real chat.css.
   * @param {string} content
   */
  async function mountStyled(content) {
    styleEl = document.createElement('style');
    styleEl.textContent = fs.readFileSync(path.join(stylesDir, 'chat.css'), 'utf8');
    document.head.append(styleEl);
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = content;
    document.body.append(el);
    return el;
  }

  /**
   * jsdom caches computed styles and drops the cache on attribute changes,
   * not on focus changes. Touch an attribute so each read sees current focus.
   * @param {Element} el
   */
  function opacity(el) {
    el.toggleAttribute('data-style-read');
    return getComputedStyle(el).opacity;
  }

  it('shows the button while focus is on it, and hides it again on blur', async () => {
    const el = await mountStyled('```js\nconst x = 1;\n```\nDone.');
    await vi.waitFor(() => expect(el.querySelector('pre .copy-btn')).toBeTruthy());
    const btn = /** @type {HTMLElement} */ (el.querySelector('pre .copy-btn'));

    // Hidden while nothing in the block has focus.
    expect(opacity(btn)).toBe('0');

    // Tabbing onto the button shows it. (jsdom has no Tab order; the PR's
    // manual check covers real Tab.)
    btn.focus();
    expect(document.activeElement).toBe(btn);
    expect(opacity(btn)).toBe('1');

    // Tabbing away hides it again.
    btn.blur();
    expect(opacity(btn)).toBe('0');
  });

  it('keeps the raw tool-result copy button always visible', async () => {
    // Regression guard: the focus rule must not disturb the always-visible
    // copy button in .tool-raw-wrap (chat.css keeps it at opacity: 1).
    const el = await mountStyled('plain text');
    const pre = document.createElement('pre');
    const btn = document.createElement('button');
    btn.className = 'copy-btn';
    pre.append(btn);
    const raw = document.createElement('div');
    raw.className = 'tool-raw-wrap';
    raw.append(pre);
    el.append(raw);
    expect(opacity(btn)).toBe('1');
  });
});
