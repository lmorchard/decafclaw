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
  {
    role: 'tool',
    tool: 'vault_write',
    timestamp: '2026-01-01T00:00:30Z',
    links: [{ kind: 'vault', page: 'Vault/Plans', label: 'Vault/Plans' }],
  },
  {
    role: 'tool',
    tool: 'vault_edit',
    timestamp: '2026-01-01T00:01:30Z',
    links: [{ kind: 'vault', page: 'Vault/Plans', label: 'Vault/Plans' }],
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

  /**
   * Places a control-strip-style trigger button in the document with a
   * fixed viewport rect, so anchoring tests can control what the panel
   * measures. @param {Partial<DOMRect>} rect
   * @returns {HTMLElement}
   */
  function stubTriggerRect(rect) {
    const trigger = document.createElement('button');
    trigger.className = 'modified-files-open-btn';
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
      left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
      toJSON: () => ({}),
      ...rect,
    }));
    document.body.append(trigger);
    return trigger;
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

  it('renders the title and close button in one header row', async () => {
    await mount();
    const header = panel('.modified-files-panel-header');
    expect(header).toBeTruthy();
    const title = /** @type {HTMLElement} */ (header?.querySelector('h3'));
    const close = /** @type {HTMLElement} */ (header?.querySelector('.modified-files-panel-close'));
    expect(title?.textContent?.trim()).toBe('Files modified');
    // The flex row (#2202) keeps title and close button as siblings of one
    // header container, not stacked blocks.
    expect(title?.parentElement).toBe(header);
    expect(close?.parentElement).toBe(header);
  });

  it('anchors the panel above a trigger near the viewport bottom', async () => {
    // The control strip hugs the viewport bottom: a 44px trigger at
    // (700, 620) in jsdom's 1024x768 viewport leaves ~96px below, too
    // little for the list, so the panel flips above the trigger the way
    // <picker-popup> anchors its own panel (#2202).
    stubTriggerRect({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mfp-left')).toBe('416px');
    expect(style?.getPropertyValue('--mfp-top')).toBe('auto');
    expect(style?.getPropertyValue('--mfp-bottom')).toBe('152px');
    expect(style?.getPropertyValue('--mfp-width')).toBe('600px');
    expect(style?.getPropertyValue('--mfp-max')).toBe('460px');
  });

  it('anchors the panel below a trigger with room underneath', async () => {
    stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mfp-left')).toBe('100px');
    expect(style?.getPropertyValue('--mfp-top')).toBe('148px');
    expect(style?.getPropertyValue('--mfp-bottom')).toBe('auto');
  });

  it('keeps the default placement when no trigger is in view', async () => {
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mfp-left')).toBe('');
  });

  it('re-anchors when the viewport changes while open', async () => {
    const trigger = stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    expect(panel()?.style?.getPropertyValue('--mfp-top')).toBe('148px');
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(
      /** @type {DOMRect} */ ({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44, x: 700, y: 620, toJSON: () => ({}) }),
    );
    window.dispatchEvent(new Event('resize'));
    await el.updateComplete;
    expect(panel()?.style?.getPropertyValue('--mfp-bottom')).toBe('152px');
  });

  it('renders one row per unique file with action and last-touch time', async () => {
    await mount();
    const rows = document.querySelectorAll('.modified-files-panel-mount .modified-files-row[data-kind="workspace"]');
    expect(rows).toHaveLength(2);

    const [newest, oldest] = rows;
    expect(newest.querySelector('.modified-files-path')?.textContent?.trim()).toBe('notes/draft.md');
    expect(newest.querySelector('.modified-files-action')?.textContent?.trim()).toBe('modified');
    expect(newest.querySelector('.modified-files-when')?.textContent?.trim())
      .toBe(formatTime('2026-01-01T00:01:00Z'));
    expect(oldest.querySelector('.modified-files-path')?.textContent?.trim()).toBe('reports/q4.md');
    expect(oldest.querySelector('.modified-files-action')?.textContent?.trim()).toBe('created');
  });

  it('renders vault pages as rows with action and last-touch time', async () => {
    await mount();
    const rows = document.querySelectorAll('.modified-files-panel-mount .modified-files-row[data-kind="vault"]');
    expect(rows).toHaveLength(1);
    expect(rows[0].querySelector('.modified-files-path')?.textContent?.trim()).toBe('Vault/Plans');
    // The page was touched twice (write then edit); the row carries the last
    // touch, reported as a modification rather than a second creation.
    expect(rows[0].querySelector('.modified-files-action')?.textContent?.trim()).toBe('modified');
    expect(rows[0].querySelector('.modified-files-when')?.textContent?.trim())
      .toBe(formatTime('2026-01-01T00:01:30Z'));
  });

  it('groups rows under Workspace Files and Vault Pages section headers', async () => {
    await mount();
    const headers = [...document.querySelectorAll('.modified-files-panel-mount .modified-files-section')]
      .map((cell) => cell.textContent?.trim());
    expect(headers).toEqual(['Workspace Files', 'Vault Pages']);
  });

  it('omits a section header when the session touched no resource of that kind', async () => {
    await mount({ messages: MESSAGES.filter((msg) => msg.tool.startsWith('workspace')) });
    const headers = [...document.querySelectorAll('.modified-files-panel-mount .modified-files-section')]
      .map((cell) => cell.textContent?.trim());
    expect(headers).toEqual(['Workspace Files']);
  });

  it('renders rows as conversation links carrying the router attributes', async () => {
    await mount();
    const workspaceLink = /** @type {HTMLAnchorElement} */ (
      panel('.modified-files-row[data-kind="workspace"] .modified-files-path-link')
    );
    const vaultLink = /** @type {HTMLAnchorElement} */ (
      panel('.modified-files-row[data-kind="vault"] .modified-files-path-link')
    );
    // The same classes and data attributes app.js routes conversation links
    // with, so handleConversationLinkClick recognizes panel rows.
    expect(workspaceLink.classList.contains('workspace-link')).toBe(true);
    expect(workspaceLink.getAttribute('data-workspace-path')).toBe('notes/draft.md');
    expect(workspaceLink.getAttribute('href')).toBe('/api/workspace/notes/draft.md');
    expect(vaultLink.classList.contains('wiki-link')).toBe(true);
    expect(vaultLink.getAttribute('data-wiki-page')).toBe('Vault/Plans');
    expect(vaultLink.getAttribute('href')).toBe('/vault/Vault/Plans');
  });

  it('shows an empty state when the session modified no files', async () => {
    await mount({ messages: [] });
    expect(document.querySelectorAll('.modified-files-panel-mount .modified-files-row')).toHaveLength(0);
    expect(panel('.modified-files-empty')?.textContent?.trim())
      .toBe('No files modified in this session');
  });

  it('dispatches file-open and close from a workspace row click', async () => {
    await mount();
    const opened = vi.fn();
    const closed = vi.fn();
    el.addEventListener('file-open', opened);
    el.addEventListener('close', closed);

    /** @type {HTMLElement} */ (panel('.modified-files-row[data-kind="workspace"] .modified-files-path-link')).click();

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail).toEqual({ path: 'notes/draft.md' });
    expect(closed).toHaveBeenCalledTimes(1);
  });

  it('dispatches wiki-open and close from a vault row click', async () => {
    await mount();
    const openedWiki = vi.fn();
    const openedFile = vi.fn();
    const closed = vi.fn();
    el.addEventListener('wiki-open', openedWiki);
    el.addEventListener('file-open', openedFile);
    el.addEventListener('close', closed);

    /** @type {HTMLElement} */ (panel('.modified-files-row[data-kind="vault"] .modified-files-path-link')).click();

    expect(openedWiki).toHaveBeenCalledTimes(1);
    expect(openedWiki.mock.calls[0][0].detail).toEqual({ page: 'Vault/Plans' });
    expect(openedFile).not.toHaveBeenCalled();
    expect(closed).toHaveBeenCalledTimes(1);
  });

  it('leaves modified clicks to the browser', async () => {
    await mount();
    const opened = vi.fn();
    const closed = vi.fn();
    el.addEventListener('file-open', opened);
    el.addEventListener('close', closed);

    const link = /** @type {HTMLAnchorElement} */ (
      panel('.modified-files-row[data-kind="workspace"] .modified-files-path-link')
    );
    // jsdom cannot navigate, and an unprevented click on an href'd anchor
    // logs "Not implemented: navigation"; drop the href so the test observes
    // the panel's behavior (it leaves the click alone) without that noise.
    // The href itself is asserted in the link-attributes test.
    link.removeAttribute('href');
    link.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, metaKey: true }));

    expect(opened).not.toHaveBeenCalled();
    expect(closed).not.toHaveBeenCalled();
  });

  it('routes a click on a non-link row cell through the same handlers', async () => {
    await mount();
    const opened = vi.fn();
    el.addEventListener('file-open', opened);

    // Clicking the action cell carries no anchor target for the router, but
    // the row still opens its resource.
    /** @type {HTMLElement} */ (panel('.modified-files-row[data-kind="workspace"] .modified-files-action')).click();

    expect(opened).toHaveBeenCalledTimes(1);
    expect(opened.mock.calls[0][0].detail).toEqual({ path: 'notes/draft.md' });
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
