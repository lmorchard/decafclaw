import { describe, expect, it } from 'vitest';

import { parseConfirmRequest } from './approval';

describe('parseConfirmRequest', () => {
  it('extracts the approval fields from a confirm_request payload', () => {
    const approval = parseConfirmRequest({
      confirmation_id: 'c-1684',
      tool: 'shell',
      action_type: 'tool_approval',
      message: 'Run gh pr create?',
      timeout: 120,
    });
    expect(approval).toEqual({
      confirmationId: 'c-1684',
      tool: 'shell',
      actionType: 'tool_approval',
      message: 'Run gh pr create?',
      timeoutSec: 120,
    });
  });

  it('never reads command or action_data into client state', () => {
    // The phone announces and hands off; it must not carry the payload's
    // command text or action data around to speak or render.
    const approval = parseConfirmRequest({
      confirmation_id: 'c-1',
      tool: 'shell',
      action_type: 'tool_approval',
      message: 'Run this?',
      command: 'gh pr create --fill',
      action_data: { diff: 'huge patch' },
      approve_label: 'Approve',
      deny_label: 'Deny',
    });
    expect(approval).not.toHaveProperty('command');
    expect(approval).not.toHaveProperty('action_data');
    expect(JSON.stringify(approval)).not.toContain('gh pr create');
    expect(JSON.stringify(approval)).not.toContain('huge patch');
  });

  it('falls back to empty strings for missing or malformed fields', () => {
    const approval = parseConfirmRequest({ confirmation_id: 42, tool: null });
    expect(approval.confirmationId).toBe('');
    expect(approval.tool).toBe('');
    expect(approval.actionType).toBe('');
    expect(approval.message).toBe('');
    expect(approval.timeoutSec).toBeUndefined();
  });

  it('handles a completely empty payload', () => {
    const approval = parseConfirmRequest({});
    expect(approval.confirmationId).toBe('');
    expect(approval.timeoutSec).toBeUndefined();
  });

  it('ignores non-positive, non-finite, and non-numeric timeouts', () => {
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: 0 }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: -5 }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: '30' }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: null }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: NaN }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: Infinity }).timeoutSec).toBeUndefined();
    expect(parseConfirmRequest({ confirmation_id: 'a' }).timeoutSec).toBeUndefined();
  });

  it('keeps fractional timeouts so short waits still announce', () => {
    expect(parseConfirmRequest({ confirmation_id: 'a', timeout: 2.5 }).timeoutSec).toBe(2.5);
  });
});