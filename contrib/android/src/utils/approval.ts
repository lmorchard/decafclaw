/**
 * Client state for a pending server confirmation (#1675).
 *
 * The pocket client only announces and hands off: it parses the
 * confirm_request payload down to the fields needed to cue the user, and
 * deliberately never carries `command`, `action_data`, or the label texts
 * into client state — the phone is not the place for a diff. Approve/deny
 * happen in the web UI after a one-tap handoff.
 */

export interface PendingApproval {
  confirmationId: string;
  tool: string;
  actionType: string;
  message: string;
  /** Server-side confirmation timeout in seconds; absent when unset. */
  timeoutSec?: number;
}

export interface ConfirmRequestEvent {
  confirmation_id?: unknown;
  tool?: unknown;
  action_type?: unknown;
  message?: unknown;
  timeout?: unknown;
  // Wire payloads carry more fields (command, action_data, labels…); the
  // parser deliberately ignores them.
  [key: string]: unknown;
}

function str(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

/**
 * Parses a `confirm_request` WebSocket payload into the minimal client
 * state used for the audible/visual cue and the web handoff.
 */
export function parseConfirmRequest(event: ConfirmRequestEvent): PendingApproval {
  const timeout = event.timeout;
  const timeoutSec =
    typeof timeout === 'number' && Number.isFinite(timeout) && timeout > 0
      ? timeout
      : undefined;
  const approval: PendingApproval = {
    confirmationId: str(event.confirmation_id),
    tool: str(event.tool),
    actionType: str(event.action_type),
    message: str(event.message),
  };
  if (timeoutSec !== undefined) {
    approval.timeoutSec = timeoutSec;
  }
  return approval;
}