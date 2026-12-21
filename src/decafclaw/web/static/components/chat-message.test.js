import { describe, it, expect, vi } from 'vitest';
import './chat-message.js';

describe('chat-message role rendering', () => {
  it('renders workspace_references as a tool message', async () => {
    const el = document.createElement('chat-message');
    el.role = 'workspace_references';
    el.content = 'file content';
    document.body.append(el);
    await el.updateComplete;

    const toolMsg = el.querySelector('tool-message');
    expect(toolMsg).not.toBeNull();
    expect(toolMsg?.tool).toBe('workspace_references');
    expect(toolMsg?.icon).toBe('📁');
    expect(el.querySelector('user-message')).toBeNull();
    el.remove();
  });

  it('renders a side-question spawn provenance note with a visible return link (#2318)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'system';
    el.content = 'This conversation was spawned from a side question asked in conversation conv://conv-parent-1.';
    el.parentConvId = 'conv-parent-1';
    document.body.append(el);
    await el.updateComplete;

    // The provenance note is visible, not a user bubble.
    expect(el.querySelector('user-message')).toBeNull();
    const link = el.querySelector('a.conversation-link');
    expect(link).not.toBeNull();
    expect(link?.getAttribute('data-conv-id')).toBe('conv-parent-1');
    expect(link?.textContent).toContain('parent conversation');
    expect(el.textContent).toContain('conv://conv-parent-1');
    el.remove();
  });

  it('keeps a system row without parent metadata as before (#2318)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'system';
    el.content = 'Some system note';
    document.body.append(el);
    await el.updateComplete;

    expect(el.querySelector('a.conversation-link')).toBeNull();
    el.remove();
  });

  it('renders mcp_references as a tool message', async () => {
    const el = document.createElement('chat-message');
    el.role = 'mcp_references';
    el.content = 'resource text';
    document.body.append(el);
    await el.updateComplete;

    const toolMsg = el.querySelector('tool-message');
    expect(toolMsg).not.toBeNull();
    expect(toolMsg?.tool).toBe('mcp_references');
    expect(toolMsg?.icon).toBe('🔌');
    expect(el.querySelector('user-message')).toBeNull();
    el.remove();
  });

  it('forwards provenance to the assistant message (#1563)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = 'Answer';
    el.provenance = { facts: [{ fact: 'User prefers espresso.' }] };
    document.body.append(el);
    await el.updateComplete;

    const assistant = el.querySelector('assistant-message');
    expect(assistant).not.toBeNull();
    expect(assistant?.provenance).toEqual({ facts: [{ fact: 'User prefers espresso.' }] });
    el.remove();
  });

  it('renders a silent wake as a collapsed status row (#1852)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = 'log rotation completed.';
    el.suppressUserMessage = true;
    document.body.append(el);
    await el.updateComplete;

    const row = el.querySelector('.wake-status');
    expect(row).not.toBeNull();
    expect(row?.tagName).toBe('DETAILS');
    expect(row?.querySelector('summary')?.textContent).toContain('wake · silent');
    expect(row?.querySelector('.detail')?.textContent).toContain('log rotation completed.');
    expect(el.querySelector('assistant-message')).toBeNull();
    el.remove();
  });

  it('attributes a delivered peer wake to its sending session (#2286)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = 'Acknowledged — looking into the debug-build crash.';
    el.suppressUserMessage = true;
    el.source = 'session_wake';
    el.sourceConvId = 'web-lmorchard-09671d1f';
    el.sourceTitle = 'Debugging Stale Container and Log Permissions';
    document.body.append(el);
    await el.updateComplete;

    const row = el.querySelector('.wake-status');
    expect(row).not.toBeNull();
    // Named, not anonymous housekeeping: the sender session is on the row.
    const badge = row?.querySelector('.session-note-badge');
    expect(badge).not.toBeNull();
    expect(badge?.textContent).toContain('Debugging Stale Container and Log Permissions');
    // And it is open, so a returning reader sees the message without a click.
    expect(row?.hasAttribute('open')).toBe(true);
    expect(row?.querySelector('.detail')?.textContent).toContain('looking into the debug-build crash');
    // It is not the silent chip.
    expect(row?.querySelector('.title')).toBeNull();
    el.remove();
  });

  it('falls back to the conversation id when a peer wake has no title (#2286)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = 'handled';
    el.suppressUserMessage = true;
    el.source = 'session_wake';
    el.sourceConvId = 'web-lmorchard-aa097931';
    el.sourceTitle = '';
    document.body.append(el);
    await el.updateComplete;

    const badge = el.querySelector('.wake-status .session-note-badge');
    expect(badge).not.toBeNull();
    expect(badge?.textContent).toContain('conversation web-lmorchard-aa097931');
    el.remove();
  });

  it('labels a peer note row as starting no turn (#2423)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'user';
    el.content = 'Passive status update for you.';
    el.source = 'session_note';
    el.sourceConvId = 'web-lmorchard-09671d1f';
    el.sourceTitle = 'Morning Briefing';
    document.body.append(el);
    await el.updateComplete;

    const badge = el.querySelector('.session-note-row .session-note-badge');
    expect(badge).not.toBeNull();
    // Attribution stays: the sending session is named on the row.
    expect(badge?.textContent).toContain('Morning Briefing');
    // The silence is explained: a note starts no turn.
    expect(badge?.textContent).toContain('no turn started');
    el.remove();
  });

  it('keeps a wake with no provenance as the quiet collapsed chip (#2286)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = '';
    el.suppressUserMessage = true;
    document.body.append(el);
    await el.updateComplete;

    const row = el.querySelector('.wake-status');
    expect(row).not.toBeNull();
    expect(row?.hasAttribute('open')).toBe(false);
    expect(row?.querySelector('.session-note-badge')).toBeNull();
    expect(row?.querySelector('.title')?.textContent).toContain('wake · silent');
    // No metadata is available, so the interior stays as quiet as before:
    // no new empty expansion (#2342).
    expect(row?.querySelector('.wake-meta')).toBeNull();
    el.remove();
  });

  it('renders the wake trigger reason inside the silent chip expansion (#2342)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = '';
    el.suppressUserMessage = true;
    el.wakeTriggerText = 'Scheduled wake triggered: email-ingest. Review history and current status.';
    document.body.append(el);
    await el.updateComplete;

    const row = el.querySelector('.wake-status');
    expect(row).not.toBeNull();
    const meta = row?.querySelector('.wake-meta');
    expect(meta).not.toBeNull();
    expect(meta?.textContent).toContain('email-ingest');
    // The chip itself is unchanged.
    expect(row?.querySelector('summary')?.textContent).toContain('wake · silent');
    el.remove();
  });

  it('renders when and tool-call metadata inside the silent chip expansion (#2342)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = '';
    el.suppressUserMessage = true;
    el.wakeTriggerText = 'heartbeat section: inbox check';
    el.timestamp = '2026-12-12T09:00:00';
    el.wakeToolCalls = 3;
    document.body.append(el);
    await el.updateComplete;

    const meta = el.querySelector('.wake-status .wake-meta');
    expect(meta).not.toBeNull();
    expect(meta?.textContent).toContain('heartbeat section: inbox check');
    expect(meta?.textContent).toContain('09:00');
    expect(meta?.textContent).toContain('3 tool calls');
    el.remove();
  });

  it('renders a single tool call with singular wording (#2342)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = '';
    el.suppressUserMessage = true;
    el.wakeToolCalls = 1;
    document.body.append(el);
    await el.updateComplete;

    const meta = el.querySelector('.wake-status .wake-meta');
    expect(meta?.textContent).toContain('1 tool call');
    expect(meta?.textContent).not.toContain('1 tool calls');
    el.remove();
  });

  it('renders cancel_marker as a distinct event banner', async () => {
    const el = document.createElement('chat-message');
    el.role = 'cancel_marker';
    el.content = '[User cancelled this turn.]';
    document.body.append(el);
    await el.updateComplete;

    const banner = el.querySelector('.chat-event.cancel-marker');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('Turn cancelled');
    expect(el.querySelector('user-message')).toBeNull();
    el.remove();
  });

  it('renders turn_aborted as a distinct event banner', async () => {
    const el = document.createElement('chat-message');
    el.role = 'turn_aborted';
    el.content = '[The previous turn failed unexpectedly.]';
    document.body.append(el);
    await el.updateComplete;

    const banner = el.querySelector('.chat-event.turn-aborted');
    expect(banner).not.toBeNull();
    expect(banner?.textContent).toContain('Turn aborted');
    expect(el.querySelector('user-message')).toBeNull();
    el.remove();
  });

  it('renders turn_error as a persistent inline error widget (#2188)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'turn_error';
    el.content = 'Agent turn failed: LLM API error (400): context size exceeded';
    document.body.append(el);
    await el.updateComplete;

    const widget = el.querySelector('.chat-event.turn-error');
    expect(widget).not.toBeNull();
    expect(widget?.querySelector('.title')?.textContent).toBe('Turn failed');
    // The full provider message stays available in the widget body.
    expect(widget?.querySelector('.error-body')?.textContent).toContain('context size exceeded');
    expect(el.querySelector('user-message')).toBeNull();
    expect(el.querySelector('assistant-message')).toBeNull();
    el.remove();
  });

  it('renders compaction notice with metrics', async () => {
    const el = document.createElement('chat-message');
    el.role = 'compaction';
    el.content = 'Conversation compacted (10s, 50 → 20 messages, ~5,000 tokens compacted)';
    el.record = {
      before_messages: 50,
      after_messages: 20,
      estimated_tokens_before: 10000,
      estimated_tokens_after: 5000,
      elapsed_sec: 10.2,
      success: true,
    };
    document.body.append(el);
    await el.updateComplete;

    const card = el.querySelector('.compaction-notice');
    expect(card).not.toBeNull();
    expect(card?.textContent).toContain('Conversation compacted');
    expect(card?.textContent).toContain('50 → 20 msgs');
    expect(card?.textContent).toContain('-50% tokens');
    expect(card?.textContent).toContain('10.2s');
    el.remove();
  });

  it('computes token reduction using whole-history estimates when present', async () => {
    const el = document.createElement('chat-message');
    el.role = 'compaction';
    el.content = 'Conversation compacted (10s, 50 → 20 messages, ~10,000 tokens compacted)';
    el.record = {
      before_messages: 50,
      after_messages: 20,
      estimated_tokens_before: 10000, // summarizer input
      history_tokens_before: 15000,   // whole history before
      history_tokens_after: 6000,     // whole history after
      elapsed_sec: 10.0,
      success: true,
    };
    document.body.append(el);
    await el.updateComplete;

    const card = el.querySelector('.compaction-notice');
    expect(card).not.toBeNull();
    expect(card?.textContent).toContain('-60% tokens');
    el.remove();
  });

  it('renders thinking rows as their own transcript widget (#1627)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'thinking';
    el.content = 'Reasoning before tool';
    el.provenance = { facts: [{ fact: 'User prefers espresso.' }] };
    el.streaming = true;
    document.body.append(el);
    await el.updateComplete;

    const thinking = el.querySelector('thinking-message');
    expect(thinking).not.toBeNull();
    expect(thinking?.content).toBe('Reasoning before tool');
    expect(thinking?.provenance).toEqual({ facts: [{ fact: 'User prefers espresso.' }] });
    expect(thinking?.streaming).toBe(true);
    expect(el.querySelector('assistant-message')).toBeNull();
    expect(el.querySelector('tool-call-message')).toBeNull();
    el.remove();
  });

  it('renders assistant tool-call history without owning thinking (#1627)', async () => {
    const el = document.createElement('chat-message');
    el.role = 'assistant';
    el.content = 'Calling tool...';
    el.toolCalls = [{ function: { name: 'shell' } }];
    document.body.append(el);
    await el.updateComplete;

    const toolCallMsg = el.querySelector('tool-call-message');
    expect(toolCallMsg).not.toBeNull();
    expect(toolCallMsg?.content).toBe('Calling tool...');
    expect(toolCallMsg?.thinking).toBeUndefined();
    el.remove();
  });
});

describe('chat-message tool failure tags (#1569)', () => {
  it('forwards isError/timedOut/timeoutSec to tool-message', async () => {
    const el = document.createElement('chat-message');
    el.role = 'tool';
    el.tool = 'slow_tool';
    el.content = '[error: tool slow_tool timed out after 180s]';
    el.isError = true;
    el.timedOut = true;
    el.timeoutSec = 180;
    document.body.append(el);
    await el.updateComplete;

    const toolMsg = el.querySelector('tool-message');
    expect(toolMsg.isError).toBe(true);
    expect(toolMsg.timedOut).toBe(true);
    expect(toolMsg.timeoutSec).toBe(180);
    el.remove();
  });
});

describe('chat-message branch affordance (#1581)', () => {
  function mount(role, chatView, props = {}) {
    const el = document.createElement('chat-message');
    el.role = role;
    el.content = 'hello';
    Object.assign(el, props);
    chatView.append(el);
    return el;
  }

  it('branches from the message timestamp via the chat-view store', async () => {
    const store = { forkConversation: vi.fn() };
    const host = document.createElement('chat-view');
    host.store = store;
    document.body.append(host);
    const el = mount('assistant', host, { timestamp: '2026-11-20T03:31:22.123456' });
    await el.updateComplete;

    const button = el.querySelector('button.branch-btn');
    expect(button).not.toBeNull();
    expect(button.textContent).toContain('Branch');
    button.click();
    expect(store.forkConversation).toHaveBeenCalledWith('2026-11-20T03:31:22.123456');
    host.remove();
  });

  it('renders only for user and assistant rows', async () => {
    const host = document.createElement('chat-view');
    host.store = { forkConversation: vi.fn() };
    document.body.append(host);
    const user = mount('user', host, { timestamp: 't1' });
    const tool = mount('tool', host, { timestamp: 't1' });
    const compaction = mount('compaction', host, { timestamp: 't1' });
    await Promise.all([user.updateComplete, tool.updateComplete, compaction.updateComplete]);

    expect(user.querySelector('button.branch-btn')).not.toBeNull();
    expect(tool.querySelector('button.branch-btn')).toBeNull();
    expect(compaction.querySelector('button.branch-btn')).toBeNull();
    host.remove();
  });

  it('omits the button when the message has no archive timestamp', async () => {
    const host = document.createElement('chat-view');
    host.store = { forkConversation: vi.fn() };
    document.body.append(host);
    const el = mount('assistant', host);
    await el.updateComplete;
    expect(el.querySelector('button.branch-btn')).toBeNull();
    host.remove();
  });
});

// #2735 — in-place edit and resend: user rows carry an Edit affordance while
// the conversation is idle; submitting resends through the store, cancelling
// leaves everything untouched.
describe('chat-message in-place edit (#2735)', () => {
  /** @param {string} role @param {HTMLElement} chatView @param {Record<string, unknown>} [props] */
  function mount(role, chatView, props = {}) {
    const el = document.createElement('chat-message');
    el.role = role;
    el.content = 'hello';
    Object.assign(el, props);
    chatView.append(el);
    return el;
  }

  /** @param {Record<string, unknown>} [storeProps] */
  function makeHost(storeProps = {}) {
    const host = document.createElement('chat-view');
    host.store = { forkConversation: vi.fn(), editMessage: vi.fn(), ...storeProps };
    document.body.append(host);
    return host;
  }

  const TS = '2026-11-20T03:31:22.123456';

  it('shows the Edit button on idle user rows only', async () => {
    const host = makeHost();
    const user = mount('user', host, { timestamp: TS, canEdit: true });
    const assistant = mount('assistant', host, { timestamp: TS, canEdit: true });
    const busyUser = mount('user', host, { timestamp: TS, canEdit: false });
    const noStamp = mount('user', host, { canEdit: true });
    await Promise.all([user.updateComplete, assistant.updateComplete, busyUser.updateComplete, noStamp.updateComplete]);

    expect(user.querySelector('button.edit-btn')).not.toBeNull();
    expect(user.querySelector('button.edit-btn').textContent).toContain('Edit');
    expect(assistant.querySelector('button.edit-btn')).toBeNull();
    expect(busyUser.querySelector('button.edit-btn')).toBeNull();
    expect(noStamp.querySelector('button.edit-btn')).toBeNull();
    host.remove();
  });

  it('edit-and-cancel: the row exits edit mode without touching the store', async () => {
    const host = makeHost();
    const el = mount('user', host, { timestamp: TS, canEdit: true });
    await el.updateComplete;

    el.querySelector('button.edit-btn').click();
    await el.updateComplete;
    expect(el.querySelector('user-message').editing).toBe(true);

    el.querySelector('user-message').dispatchEvent(new CustomEvent('message-edit-cancel', { bubbles: true }));
    await el.updateComplete;
    expect(el.querySelector('user-message').editing).toBe(false);
    expect(el.querySelector('textarea')).toBeNull();
    expect(host.store.editMessage).not.toHaveBeenCalled();
    host.remove();
  });

  it('edit-and-resend: submits the revised text through store.editMessage', async () => {
    const host = makeHost();
    const el = mount('user', host, { timestamp: TS, canEdit: true });
    await el.updateComplete;

    el.querySelector('button.edit-btn').click();
    await el.updateComplete;
    expect(el.querySelector('textarea')).not.toBeNull();

    el.querySelector('user-message').dispatchEvent(
      new CustomEvent('message-edit-submit', { bubbles: true, detail: { text: 'revised text' } }),
    );
    await el.updateComplete;
    expect(host.store.editMessage).toHaveBeenCalledWith(TS, 'revised text');
    // The row leaves edit mode once the frame is on its way.
    expect(el.querySelector('user-message').editing).toBe(false);
    host.remove();
  });

  it('the edit button hides while the row is being edited', async () => {
    const host = makeHost();
    const el = mount('user', host, { timestamp: TS, canEdit: true });
    await el.updateComplete;
    el.querySelector('button.edit-btn').click();
    await el.updateComplete;
    expect(el.querySelector('button.edit-btn')).toBeNull();
    expect(el.querySelector('textarea')).not.toBeNull();
    host.remove();
  });
});
