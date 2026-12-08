import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import './subagent-panel.js';
import { formatTime } from '../lib/utils.js';

const BUSY_CHILD = {
  conv_id: 'c1--child-abcdef12',
  title: 'Subtask abcdef12',
  kind: 'subagent',
  status: 'busy',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:01:00Z',
};

const FINISHED_CHILD = {
  conv_id: 'c1--child-99999999',
  title: 'Subtask 99999999',
  kind: 'subagent',
  status: 'finished',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:01:00Z',
};

/** The session root as the store resolves it for the pinned row (#2292). */
const PARENT = {
  conv_id: 'c1',
  title: 'Root task',
  kind: 'parent',
  status: 'busy',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:01:30Z',
};

describe('subagent-panel (#2033)', () => {
  /** @type {any} */
  let el;

  beforeEach(() => {
    // Freeze only the clock: spawn time and duration are deterministic, while
    // requestAnimationFrame and the interval ticker stay real so the
    // outside-click listener installs promptly.
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-01-01T00:02:00Z'));
  });

  afterEach(() => {
    el?.remove();
    el = null;
    // Drop any trigger stubs the anchoring tests appended to the body.
    document.body.replaceChildren();
    vi.useRealTimers();
  });

  /**
   * @param {{open?: boolean, convId?: string, subagents?: any[], parent?: any}} [opts]
   */
  async function mount({ open = true, convId = 'c1', subagents = [BUSY_CHILD], parent = null } = {}) {
    el = /** @type {any} */ (document.createElement('subagent-panel'));
    el.convId = convId;
    el.subagents = subagents;
    el.parent = parent;
    el.open = open;
    document.body.append(el);
    await el.updateComplete;
    return el;
  }

  /** @param {string} selector */
  function panel(selector = '.subagent-panel') {
    return document.querySelector(`.subagent-panel-mount ${selector}`);
  }

  /**
   * Places a control-strip-style subagent indicator inside a `chat-controls`
   * host with a fixed viewport rect, so anchoring tests can control what the
   * panel measures. Omitting `rect` leaves jsdom's default empty rect, which
   * mirrors a hidden trigger (`display: none` reports width/height 0).
   * @param {Partial<DOMRect>} [rect]
   * @returns {HTMLElement}
   */
  function stubTriggerRect(rect) {
    const controls = document.createElement('chat-controls');
    const trigger = document.createElement('div');
    trigger.className = 'subagent-indicator';
    if (rect) {
      vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
        left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
        toJSON: () => ({}),
        ...rect,
      }));
    }
    controls.append(trigger);
    document.body.append(controls);
    return trigger;
  }

  it('renders the panel into a body-level mount beside the sidebar', async () => {
    await mount();
    const mountDiv = /** @type {HTMLElement} */ (document.querySelector('.subagent-panel-mount'));
    expect(mountDiv.parentElement).toBe(document.body);
    expect(panel()).toBeTruthy();
  });

  it('renders nothing while closed', async () => {
    await mount({ open: false });
    expect(panel()).toBeNull();
  });

  it('renders one row per subagent with status, spawn time, and duration', async () => {
    await mount({ subagents: [BUSY_CHILD, FINISHED_CHILD] });

    const rows = document.querySelectorAll('.subagent-panel-mount .subagent-row');
    expect(rows).toHaveLength(2);

    const [busyRow, finishedRow] = rows;
    expect(busyRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('Running');
    // Spawned today: clock time alone.
    expect(busyRow.querySelector('.subagent-spawned')?.textContent?.trim()).toBe(formatTime(BUSY_CHILD.created_at));
    // Spawned two minutes ago, still running: active duration so far.
    expect(busyRow.querySelector('.subagent-duration')?.textContent?.trim()).toBe('2m');

    // A finished subagent's duration is its last-activity span, not wall time.
    expect(finishedRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('Done');
    expect(finishedRow.querySelector('.subagent-duration')?.textContent?.trim()).toBe('1m');
  });

  it('dates a spawn that happened before today', async () => {
    // A child spawned before today must not read as if it spawned today. The
    // clock is frozen at 2026-01-01T00:02Z; a day earlier is a different local
    // calendar day in every timezone.
    const old = {
      ...FINISHED_CHILD,
      created_at: '2025-12-31T00:02:00Z',
      updated_at: '2025-12-31T00:03:00Z',
    };
    await mount({ subagents: [old] });
    const spawned = panel('.subagent-spawned')?.textContent?.trim() || '';
    const expectedDate = new Date(old.created_at).toLocaleDateString([], { month: 'short', day: 'numeric' });
    expect(spawned).toContain(formatTime(old.created_at));
    // Clock time plus the day it happened.
    expect(spawned).not.toBe(formatTime(old.created_at));
    expect(spawned).toContain(expectedDate);
  });

  it('uses the title as the one-line activity summary without an LLM call', async () => {
    await mount();
    expect(panel('.subagent-title')?.textContent?.trim()).toBe('Subtask abcdef12');
  });

  it('dispatches open-subagent from the panel element when a row is clicked', async () => {
    await mount();
    const handler = vi.fn();
    // The owner (`conversation-controls`) listens on the element itself, so the
    // event must originate there — not on the <tr> inside the body-level mount,
    // which bubbles to document without passing through this element.
    el.addEventListener('open-subagent', handler);
    /** @type {HTMLElement} */ (panel('.subagent-row')).click();
    el.removeEventListener('open-subagent', handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1--child-abcdef12' });
  });

  it('dispatches close from the close button', async () => {
    await mount();
    const handler = vi.fn();
    el.addEventListener('close', handler);
    /** @type {HTMLElement} */ (panel('.subagent-panel-close')).click();
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it('dispatches close when the user clicks outside the panel', async () => {
    await mount();
    const handler = vi.fn();
    el.addEventListener('close', handler);
    // The outside-click listener is installed on the next animation frame.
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

  it('anchors the panel above a trigger near the viewport bottom', async () => {
    // The control strip hugs the viewport bottom: a 44px indicator at
    // (700, 620) in jsdom's 1024x768 viewport leaves ~96px below, too
    // little for the table, so the panel flips above the trigger the way
    // <picker-popup> and the files-modified panel anchor theirs (#2281).
    stubTriggerRect({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    // Horizontally clamped: the 520px panel cannot extend past the
    // viewport's right edge minus its 8px margin (1024 - 520 - 8).
    expect(style?.getPropertyValue('--sp-left')).toBe('496px');
    expect(style?.getPropertyValue('--sp-right')).toBe('auto');
    expect(style?.getPropertyValue('--sp-top')).toBe('auto');
    expect(style?.getPropertyValue('--sp-bottom')).toBe('152px');
    expect(style?.getPropertyValue('--sp-width')).toBe('520px');
    expect(style?.getPropertyValue('--sp-max')).toBe('460px');
  });

  it('anchors the panel below a trigger with room underneath', async () => {
    stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--sp-left')).toBe('100px');
    expect(style?.getPropertyValue('--sp-top')).toBe('148px');
    expect(style?.getPropertyValue('--sp-bottom')).toBe('auto');
  });

  it('keeps the default placement when no trigger is in view', async () => {
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--sp-left')).toBe('');
  });

  it('keeps the default placement when the trigger is hidden', async () => {
    // Mobile hides `chat-controls` (display: none), whose trigger then
    // reports an empty rect; anchoring to (0, 0) would strand the panel in
    // the top-left corner instead of its bottom-sheet placement.
    stubTriggerRect();
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--sp-left')).toBe('');
  });

  it('re-anchors when the viewport changes while open', async () => {
    const trigger = stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    expect(panel()?.style?.getPropertyValue('--sp-top')).toBe('148px');
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(
      /** @type {DOMRect} */ ({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44, x: 700, y: 620, toJSON: () => ({}) }),
    );
    window.dispatchEvent(new Event('resize'));
    await el.updateComplete;
    expect(panel()?.style?.getPropertyValue('--sp-bottom')).toBe('152px');
  });

  it('re-anchors on scroll while open', async () => {
    const trigger = stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    expect(panel()?.style?.getPropertyValue('--sp-top')).toBe('148px');
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(
      /** @type {DOMRect} */ ({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44, x: 700, y: 620, toJSON: () => ({}) }),
    );
    window.dispatchEvent(new Event('scroll'));
    await el.updateComplete;
    expect(panel()?.style?.getPropertyValue('--sp-bottom')).toBe('152px');
  });

  it('removes the viewport listeners on close', async () => {
    stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    const removeSpy = vi.spyOn(window, 'removeEventListener');
    el.open = false;
    await el.updateComplete;
    expect(removeSpy).toHaveBeenCalledWith('resize', expect.any(Function));
    expect(removeSpy).toHaveBeenCalledWith('scroll', expect.any(Function), true);
    removeSpy.mockRestore();
  });

  it('removes the body-level mount on disconnect', async () => {
    await mount();
    el.remove();
    expect(document.querySelector('.subagent-panel-mount')).toBeNull();
  });

  it('shows an empty state when the session has no subagents', async () => {
    await mount({ subagents: [] });
    expect(document.querySelectorAll('.subagent-panel-mount .subagent-row')).toHaveLength(0);
    expect(panel('.subagent-empty')?.textContent?.trim()).toBe('No subagents');
  });

  it('gives the panel a padded frame and a one-row flex header (#2292)', async () => {
    // The shared `.dc-overlay-header` primitive only goes flex at mobile
    // widths, so without its own row the close button fell onto a second
    // line below the title. Load the real stylesheet so the computed values
    // come from subagent-panel.css (#2292, matching modified-files-panel).
    const stylesDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../styles');
    const styleEl = document.createElement('style');
    styleEl.textContent = fs.readFileSync(path.join(stylesDir, 'subagent-panel.css'), 'utf8');
    document.head.append(styleEl);
    try {
      await mount({ parent: PARENT });
      const panelEl = /** @type {HTMLElement} */ (panel());
      expect(getComputedStyle(panelEl).padding).toBe('0.75rem');
      const header = /** @type {HTMLElement} */ (panel('.subagent-panel-header'));
      const headerStyle = getComputedStyle(header);
      expect(headerStyle.display).toBe('flex');
      expect(headerStyle.alignItems).toBe('center');
      expect(headerStyle.justifyContent).toBe('space-between');
      // Title and close button are siblings of the one header row.
      expect(header.querySelector('h3')?.parentElement).toBe(header);
      expect(header.querySelector('.subagent-panel-close')?.parentElement).toBe(header);
    } finally {
      styleEl.remove();
    }
  });

  it('pins the parent as the table\'s first row when viewing a subagent (#2292)', async () => {
    await mount({ convId: BUSY_CHILD.conv_id, subagents: [BUSY_CHILD], parent: PARENT });
    const tbody = /** @type {HTMLElement} */ (panel('.subagent-table tbody'));
    const firstRow = /** @type {HTMLElement|null} */ (tbody.querySelector('tr'));
    expect(firstRow?.classList.contains('subagent-parent-row')).toBe(true);
    const parentRow = /** @type {HTMLElement} */ (panel('.subagent-parent-row'));
    expect(parentRow.querySelector('.subagent-parent-tag')?.textContent?.trim()).toBe('Parent');
    expect(parentRow.querySelector('.subagent-title')?.textContent?.trim()).toBe('Root task');
    expect(parentRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('Running');
    // Spawned two minutes ago and still running: clock time plus wall time
    // so far, exactly like a running child row.
    expect(parentRow.querySelector('.subagent-spawned')?.textContent?.trim()).toBe(formatTime(PARENT.created_at));
    expect(parentRow.querySelector('.subagent-duration')?.textContent?.trim()).toBe('2m');
    // The child rows follow the pinned parent row.
    expect(document.querySelectorAll('.subagent-panel-mount .subagent-row')).toHaveLength(1);
  });

  it('navigates back to the parent when the pinned row is clicked from a subagent (#2292)', async () => {
    await mount({ convId: BUSY_CHILD.conv_id, subagents: [BUSY_CHILD], parent: PARENT });
    const handler = vi.fn();
    el.addEventListener('open-subagent', handler);
    // The owner's contract (#handleOpenSubagent): selecting the parent and
    // closing the panel. Simulating it here pins the event the panel owes.
    el.addEventListener('open-subagent', () => { el.open = false; });
    /** @type {HTMLElement} */ (panel('.subagent-parent-row')).click();
    el.removeEventListener('open-subagent', handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1' });
    expect(el.open).toBe(false);
  });

  it('marks the pinned row current and stays put when viewing the parent (#2292)', async () => {
    await mount({ convId: 'c1', subagents: [BUSY_CHILD], parent: PARENT });
    const parentRow = /** @type {HTMLElement} */ (panel('.subagent-parent-row'));
    expect(parentRow.classList.contains('subagent-parent-current')).toBe(true);
    expect(parentRow.getAttribute('aria-current')).toBe('true');
    // The current row is inert: no duplicate navigation for the conversation
    // already on screen.
    const handler = vi.fn();
    el.addEventListener('open-subagent', handler);
    parentRow.click();
    parentRow.querySelector('button.subagent-title')?.click();
    expect(handler).not.toHaveBeenCalled();
  });

  it('renders the pinned parent row with fallback cells when metadata has not loaded (#2292)', async () => {
    // A child whose session the store has not listed (folder-scoped listings,
    // #1503) still gets the return path: the row renders with clean cells
    // instead of vanishing or guessing values.
    await mount({
      convId: BUSY_CHILD.conv_id,
      subagents: [],
      parent: { conv_id: 'c1', title: '', status: '', created_at: '', updated_at: '' },
    });
    const parentRow = /** @type {HTMLElement} */ (panel('.subagent-parent-row'));
    expect(parentRow).toBeTruthy();
    expect(parentRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('—');
    expect(parentRow.querySelector('.subagent-title')?.textContent?.trim()).toBe('c1');
    expect(parentRow.querySelector('.subagent-spawned')?.textContent?.trim()).toBe('—');
    expect(parentRow.querySelector('.subagent-duration')?.textContent?.trim()).toBe('—');
    expect(panel('.subagent-empty')).toBeNull();
  });

  it('omits the pinned parent row for a standalone conversation (#2292)', async () => {
    await mount({ convId: 'c1', subagents: [BUSY_CHILD], parent: null });
    expect(panel('.subagent-parent-row')).toBeNull();
  });
});
