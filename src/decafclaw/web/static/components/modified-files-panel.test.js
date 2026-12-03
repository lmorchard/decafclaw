import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import './modified-files-panel.js';
import { formatTime } from '../lib/utils.js';

const MESSAGES = [
  {
    role: 'tool',
    tool: 'workspace_write',
    timestamp: '2026-01-01T00:00:00Z',
    links: [{ kind: 'workspace', path: 'reports/q4.md', label: 'reports/q4.md' }],
  },
  {
    role: 'tool',
    tool: 'workspace_edit',
    timestamp: '2026-01-01T00:01:00Z',
    links: [{ kind: 'workspace', path: 'notes/draft.md', label: 'notes/draft.md' }],
  },
];

describe('modified-files-panel (#2112)', () => {
  /** @type {any} */
  let el;

  beforeEach(() => {
    // Freeze only the clock so "today" is deterministic while
    // requestAnimationFrame stays real for the outside-click listener.
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-01-01T00:02:00Z'));
  });

  afterEach(() => {
    el?.remove();
    el = null;
    document.body.replaceChildren();
    vi.useRealTimers();
  });

  /** @param {{open?: boolean, messages?: any[]}} [opts] */
  async function mount({ open = true, messages = MESSAGES } = {}) {
    el = /** @type {any} */ (document.createElement('modified-files-panel'));
    el.convId = 'c1';
    el.messages = messages;
    el.open = open;
    document.body.append(el);
    await el.updateComplete;
    return el;
  }

  /** @param {string} selector */
  function panel(selector = '.modified-files-panel') {
    return document.querySelector(`.modified-files-panel-mount ${selector}`);
  }

  it('renders the panel into a body-level mount', async () => {
    await mount();
    const mountDiv = /** @type {HTMLElement} */ (document.querySelector('.modified-files-panel-mount'));
    expect(mountDiv.parentElement).toBe(document.body);
    expect(panel()).toBeTruthy();
  });

  it('renders nothing while closed', async () => {
    await mount({ open: false });
    expect(panel()).toBeNull();
  });

  it('renders one row per unique file with action and last-touch time', async () => {
    await mount();
    const rows = document.querySelectorAll('.modified-files-panel-mount .modified-files-row');
    expect(rows).toHaveLength(2);

    const [newest, oldest] = rows;
    expect(newest.querySelector('.modified-files-path')?.textContent?.trim()).toBe('notes/draft.md');
    expect(newest.querySelector('.modified-files-action')?.textContent?.trim()).toBe('modified');
    expect(newest.querySelector('.modified-files-when')?.textContent?.trim())
      .toBe(formatTime('2026-01-01T00:01:00Z'));
    expect(oldest.querySelector('.modified-files-path')?.textContent?.trim()).toBe('reports/q4.md');
    expect(oldest.querySelector('.modified-files-action')?.textContent?.trim()).toBe('created');
  });

  it('shows an empty state when the session modified no files', async () => {
    await mount({ messages: [] });
    expect(document.querySelectorAll('.modified-files-panel-mount .modified-files-row')).toHaveLength(0);
    expect(panel('.modified-files-empty')?.textContent?.trim())
      .toBe('No files modified in this session');
  });

  it('dispatches file-open and close from a row click', async () => {
    await mount();
    const opened = vi.fn();
    const closed = vi.fn();
    el.addEventListener('file-open', opened);
    el.addEventListener('close', closed);

    /** @type {HTMLElement} */ (panel('.modified-files-row .modified-files-path-btn')).click();

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail).toEqual({ path: 'notes/draft.md' });
    expect(closed).toHaveBeenCalledTimes(1);
  });

  it('dispatches close from the close button', async () => {
    await mount();
    const handler = vi.fn();
    el.addEventListener('close', handler);
    /** @type {HTMLElement} */ (panel('.modified-files-panel-close')).click();
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('dispatches close when the user clicks outside the panel', async () => {
    await mount();
    const handler = vi.fn();
    el.addEventListener('close', handler);
    await new Promise((resolve) => requestAnimationFrame(resolve));
    document.body.click();
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('keeps the panel open when clicking inside it', async () => {
    await mount();
    const handler = vi.fn();
    el.addEventListener('close', handler);
    await new Promise((resolve) => requestAnimationFrame(resolve));
    panel().click();
    expect(handler).not.toHaveBeenCalled();
  });

  it('removes the body-level mount on disconnect', async () => {
    await mount();
    el.remove();
    expect(document.querySelector('.modified-files-panel-mount')).toBeNull();
  });
});
