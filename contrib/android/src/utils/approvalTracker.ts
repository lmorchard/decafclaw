/**
 * Pending-approval state machine for the pocket client (#1675).
 *
 * The server owns the confirmation deadline: it waits, then emits a
 * `confirmation_response` tagged `timed_out` when its own timeout expires.
 * The local timer is only a fallback for a socket that dies silently, so a
 * server timeout must still cue the user even though it arrives before the
 * fallback timer would have fired.
 *
 * State here is deliberately outside React: the hook mirrors it into
 * component state through `onChange`, and tests drive it with fake timers.
 */

import { parseConfirmRequest, PendingApproval, ConfirmRequestEvent } from './approval';

export type ConfirmationOutcome = 'timeout' | 'resolved' | 'ignored';

export interface ConfirmationTrackerOptions {
  /** The tracked approval became pending or was cleared. */
  onChange: (approval: PendingApproval | null) => void;
  /** The approval elapsed without a decision; cue the user once. */
  onTimeout: () => void;
}

export interface ConfirmationTracker {
  pending(): PendingApproval | null;
  /**
   * A live `confirm_request` arrived.
   */
  request(event: ConfirmRequestEvent): PendingApproval;
  /**
   * Apply an authoritative `conv_selected`/`conv_history` snapshot. A
   * repeated request keeps its running countdown; an absent or different
   * request clears whatever was tracked.
   */
  restore(payload: unknown): PendingApproval | null;
  /** A `confirmation_response` arrived; reports how it resolved. */
  respond(event: { confirmation_id?: unknown; timed_out?: unknown }): ConfirmationOutcome;
  clear(): void;
  /** Unmount: drop the timer without emitting a state change. */
  dispose(): void;
}

export function createConfirmationTracker(
  options: ConfirmationTrackerOptions
): ConfirmationTracker {
  let pending: PendingApproval | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  // Bumping the sequence invalidates any armed timer, so a timer from a
  // superseded or resolved confirmation can never fire.
  let seq = 0;

  function cancelTimer() {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
    seq += 1;
  }

  function setPending(approval: PendingApproval | null) {
    pending = approval;
    options.onChange(approval);
  }

  function arm(approval: PendingApproval) {
    cancelTimer();
    if (approval.timeoutSec === undefined) {
      return;
    }
    const token = seq;
    timer = setTimeout(() => {
      timer = null;
      if (seq !== token) {
        return;
      }
      setPending(null);
      options.onTimeout();
    }, approval.timeoutSec * 1000);
  }

  return {
    pending: () => pending,

    request(event) {
      const approval = parseConfirmRequest(event);
      setPending(approval);
      arm(approval);
      return approval;
    },

    restore(payload) {
      // These replies are authoritative for the conversation: the server
      // reports whatever confirmation is live for it. Treat a payload without
      // an id as "nothing pending" so a confirmation resolved while the socket
      // was down cannot survive as a stale banner or a fallback timeout.
      if (!payload || typeof payload !== 'object') {
        if (pending) {
          cancelTimer();
          setPending(null);
        }
        return null;
      }
      const approval = parseConfirmRequest(payload as ConfirmRequestEvent);
      if (!approval.confirmationId) {
        if (pending) {
          cancelTimer();
          setPending(null);
        }
        return null;
      }
      // A re-select or reconnect reply repeats the request we already track;
      // keep the countdown that is already running instead of restarting it.
      if (pending && pending.confirmationId === approval.confirmationId) {
        return null;
      }
      // A different live confirmation supersedes the tracked one outright.
      setPending(approval);
      arm(approval);
      return approval;
    },

    respond(event) {
      if (!pending) {
        return 'ignored';
      }
      const id = typeof event.confirmation_id === 'string' ? event.confirmation_id : '';
      if (id && pending.confirmationId && id !== pending.confirmationId) {
        return 'ignored';
      }
      const timedOut = event.timed_out === true;
      cancelTimer();
      setPending(null);
      if (timedOut) {
        options.onTimeout();
      }
      return timedOut ? 'timeout' : 'resolved';
    },

    clear() {
      cancelTimer();
      setPending(null);
    },

    dispose() {
      cancelTimer();
      pending = null;
    },
  };
}
