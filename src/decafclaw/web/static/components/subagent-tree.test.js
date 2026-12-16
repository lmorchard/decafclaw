import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import './subagent-tree.js';

/**
 * Tests for #2574: the collapsible inline subagent tree that `chat-view`
 * renders under the parent turn.
 */

const BUSY_CHILD = {
  conv_id: 'c1--child-abcdef12',
  title: 'Subtask abcdef12',
  kind: 'subagent',
  status: 'busy',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:01:00Z',
  last_tool: 'shell',
};

const FINISHED_CHILD = {
  conv_id: 'c1--child-99999999',
  title: 'Subtask 99999999',
  kind: 'subagent',
  status: 'finished',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:01:00Z',
  last_tool: '',
};

describe('subagent-tree (#2574)', () => {
  /** @type {any} */
  let el;

  beforeEach(() => {
    // Freeze only the clock: durations are deterministic, while the interval
    // ticker stays real except where a test explicitly advances it.
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-01-01T00:02:00Z'));
  });

  afterEach(() => {
    el?.remove();
    el = null;
    vi.useRealTimers();
  });

  /** @param {{subagents?: any[], expanded?: boolean}} [opts] */
  async function mount({ subagents = [BUSY_CHILD], expanded } = {}) {
    el = /** @type {any} */ (document.createElement('subagent-tree'));
    el.subagents = subagents;
    if (expanded !== undefined) el.expanded = expanded;
    document.body.append(el);
    await el.updateComplete;
    return el;
  }

  /** @returns {NodeListOf<Element>} */
  function rows() {
    return document.querySelectorAll('subagent-tree .subagent-tree-row');
  }

  it('renders one row per subagent with status, title, duration, and latest tool', async () => {
    await mount({ subagents: [BUSY_CHILD, FINISHED_CHILD] });

    expect(rows()).toHaveLength(2);
    const [busyRow, finishedRow] = rows();

    expect(busyRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('Running');
    // The title is the activity summary (#2033's label, reused here).
    expect(busyRow.querySelector('.subagent-tree-title')?.textContent?.trim()).toBe('Subtask abcdef12');
    // Running child: wall time since spawn, two minutes so far.
    expect(busyRow.querySelector('.subagent-tree-duration')?.textContent?.trim()).toBe('2m');
    expect(busyRow.querySelector('.subagent-tree-tool')?.textContent?.trim()).toBe('shell');

    expect(finishedRow.querySelector('.subagent-status')?.textContent?.trim()).toBe('Done');
    // Finished child: the spawn→last-activity span, not wall time.
    expect(finishedRow.querySelector('.subagent-tree-duration')?.textContent?.trim()).toBe('1m');
    expect(finishedRow.querySelector('.subagent-tree-tool')?.textContent?.trim()).toBe('');
  });

  it('dispatches open-subagent from the tree element when a row is clicked', async () => {
    await mount();
    const handler = vi.fn();
    // The owner listens for the same event the panel's rows dispatch (#2033).
    el.addEventListener('open-subagent', handler);
    /** @type {HTMLElement} */ (rows()[0]).click();
    el.removeEventListener('open-subagent', handler);

    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler.mock.calls[0][0].detail).toEqual({ convId: 'c1--child-abcdef12' });
  });

  it('collapses and expands through the header toggle', async () => {
    await mount();
    const toggle = /** @type {HTMLElement} */ (document.querySelector('subagent-tree .subagent-tree-toggle'));
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(rows()).toHaveLength(1);

    toggle.click();
    await el.updateComplete;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(rows()).toHaveLength(0);

    toggle.click();
    await el.updateComplete;
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(rows()).toHaveLength(1);
  });

  it('renders nothing when the session has no subagents', async () => {
    await mount({ subagents: [] });
    expect(document.querySelector('subagent-tree .subagent-tree')).toBeNull();
    expect(rows()).toHaveLength(0);
  });

  it('ticks the duration of a running child while expanded', async () => {
    // Re-mount with the interval faked so the tick is deterministic.
    vi.useFakeTimers({ toFake: ['Date', 'setInterval'] });
    await mount();
    expect(rows()[0].querySelector('.subagent-tree-duration')?.textContent?.trim()).toBe('2m');
    vi.advanceTimersByTime(60_000);
    await el.updateComplete;
    expect(rows()[0].querySelector('.subagent-tree-duration')?.textContent?.trim()).toBe('3m');
  });

  it('stops ticking while collapsed', async () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval'] });
    await mount({ expanded: false });
    // No interval is armed while collapsed.
    expect(vi.getTimerCount()).toBe(0);
    el.expanded = true;
    await el.updateComplete;
    expect(vi.getTimerCount()).toBe(1);
    expect(rows()).toHaveLength(1);
    expect(document.querySelector('subagent-tree .subagent-tree-toggle')).toBeTruthy();
  });
});