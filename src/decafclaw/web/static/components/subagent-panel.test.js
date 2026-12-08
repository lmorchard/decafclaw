import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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

  /** @param {{open?: boolean, subagents?: any[]}} [opts] */
  async function mount({ open = true, subagents = [BUSY_CHILD] } = {}) {
    el = /** @type {any} */ (document.createElement('subagent-panel'));
    el.convId = 'c1';
    el.subagents = subagents;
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
});
