import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createConfirmationTracker } from './approvalTracker';

function makeTracker() {
  const changes: (string | null)[] = [];
  const timeouts: number[] = [];
  const tracker = createConfirmationTracker({
    onChange: (approval) => changes.push(approval ? approval.confirmationId : null),
    onTimeout: () => timeouts.push(1),
  });
  return { tracker, changes, timeouts };
}

const REQUEST = {
  confirmation_id: 'c1',
  tool: 'shell',
  action_type: 'run_shell_command',
  message: 'Allow?',
  timeout: 60,
};

describe('createConfirmationTracker', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('cues when the server reports its own timeout first', () => {
    const { tracker, timeouts } = makeTracker();
    tracker.request(REQUEST);

    // The server's deadline is earlier than the local fallback timer, so its
    // tagged response always arrives before the timer would fire.
    expect(tracker.respond({ confirmation_id: 'c1', timed_out: true })).toBe('timeout');
    expect(timeouts).toHaveLength(1);
    expect(tracker.pending()).toBeNull();
  });

  it('cues exactly once when the server timeout and the fallback timer race', () => {
    const { tracker, timeouts } = makeTracker();
    tracker.request(REQUEST);

    tracker.respond({ confirmation_id: 'c1', timed_out: true });
    vi.advanceTimersByTime(60_000);

    expect(timeouts).toHaveLength(1);
  });

  it('cues from the fallback timer when the socket dies silently', () => {
    const { tracker, timeouts } = makeTracker();
    tracker.request(REQUEST);

    vi.advanceTimersByTime(59_000);
    expect(timeouts).toHaveLength(0);

    vi.advanceTimersByTime(1_000);
    expect(timeouts).toHaveLength(1);
    expect(tracker.pending()).toBeNull();
  });

  it('clears a human decision without cuing', () => {
    const { tracker, changes, timeouts } = makeTracker();
    tracker.request(REQUEST);

    expect(tracker.respond({ confirmation_id: 'c1' })).toBe('resolved');
    vi.advanceTimersByTime(60_000);

    expect(timeouts).toHaveLength(0);
    expect(tracker.pending()).toBeNull();
    expect(changes).toEqual(['c1', null]);
  });

  it('ignores a response for a different confirmation', () => {
    const { tracker, timeouts } = makeTracker();
    tracker.request(REQUEST);

    expect(tracker.respond({ confirmation_id: 'other', timed_out: true })).toBe('ignored');
    expect(tracker.pending()?.confirmationId).toBe('c1');
    expect(timeouts).toHaveLength(0);
  });

  it('restores a pending confirmation repeated by the server', () => {
    const { tracker, changes, timeouts } = makeTracker();

    const restored = tracker.restore({
      confirmation_id: 'c2',
      tool: 'shell',
      action_type: 'run_shell_command',
      message: 'Allow?',
      timeout: 30,
    });

    expect(restored?.confirmationId).toBe('c2');
    expect(changes).toEqual(['c2']);
    expect(tracker.pending()?.confirmationId).toBe('c2');

    vi.advanceTimersByTime(30_000);
    expect(timeouts).toHaveLength(1);
  });

  it('does not restart the countdown for a repeated live confirmation', () => {
    const { tracker, changes, timeouts } = makeTracker();
    tracker.request(REQUEST);

    vi.advanceTimersByTime(20_000);
    expect(tracker.restore(REQUEST)).toBeNull();
    vi.advanceTimersByTime(40_000);

    expect(changes).toEqual(['c1', null]);
    expect(timeouts).toHaveLength(1);
  });

  it('ignores restore payloads without a confirmation id', () => {
    const { tracker, changes } = makeTracker();

    expect(tracker.restore(undefined)).toBeNull();
    expect(tracker.restore({ tool: 'shell' })).toBeNull();
    expect(changes).toEqual([]);
  });

  it('clear drops the pending approval and its timer', () => {
    const { tracker, changes, timeouts } = makeTracker();
    tracker.request(REQUEST);

    tracker.clear();
    vi.advanceTimersByTime(60_000);

    expect(changes).toEqual(['c1', null]);
    expect(timeouts).toHaveLength(0);
    expect(tracker.pending()).toBeNull();
  });

  it('dispose drops the timer without a state change', () => {
    const { tracker, changes, timeouts } = makeTracker();
    tracker.request(REQUEST);
    changes.length = 0;

    tracker.dispose();
    vi.advanceTimersByTime(60_000);

    expect(changes).toEqual([]);
    expect(timeouts).toHaveLength(0);
  });
});
