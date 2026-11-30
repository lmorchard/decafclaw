import { describe, it, expect, vi } from 'vitest';
import { ToolStatusStore } from './tool-status-store.js';
import { MESSAGE_TYPES } from './message-types.js';

describe('ToolStatusStore', () => {
    it('initializes with empty state', () => {
        const store = new ToolStatusStore(() => {}, {}, {});
        expect(store.toolStatus).toBeNull();
        expect(store.pendingConfirms).toEqual([]);
    });

    it('handles TOOL_START, TOOL_STATUS, TOOL_END', () => {
        const ws = {};
        const msgStore = { pushMessage: vi.fn(), updateToolCall: vi.fn(), replaceToolCall: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);
        
        store.handleMessage({ type: MESSAGE_TYPES.TOOL_START, tool_call_id: 'tc1', tool: 'test', conv_id: '1' }, '1');
        expect(store.toolStatus).toBe('Running test...');
        expect(msgStore.pushMessage).toHaveBeenCalled();

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_STATUS, tool_call_id: 'tc1', tool: 'test', message: 'status update', conv_id: '1' }, '1');
        expect(store.toolStatus).toBe('test: status update');
        expect(msgStore.updateToolCall).toHaveBeenCalledWith('tc1', 'test: status update');

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_END, tool_call_id: 'tc1', tool: 'test', result_text: 'done', conv_id: '1' }, '1');
        expect(store.toolStatus).toBeNull();
        expect(msgStore.replaceToolCall).toHaveBeenCalled();
    });

    it('handles CONFIRM_REQUEST and deduplicates', () => {
        const ws = {};
        const msgStore = {};
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        // Wrong conv_id
        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '2', confirmation_id: 'c1' }, '1');
        expect(store.pendingConfirms.length).toBe(0);

        // Correct conv_id
        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '1', confirmation_id: 'c1' }, '1');
        expect(store.pendingConfirms.length).toBe(1);

        // Deduplicate
        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '1', confirmation_id: 'c1' }, '1');
        expect(store.pendingConfirms.length).toBe(1);
    });

    it('maps decline_reason without retaining suggested_rule (#1684)', () => {
        const ws = {};
        const msgStore = {};
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        // Top-level fields
        store.handleMessage({
            type: MESSAGE_TYPES.CONFIRM_REQUEST,
            conv_id: '1',
            confirmation_id: 'c1',
            tool: 'shell',
            command: 'gh pr create',
            decline_reason: 'Creating PR modifies state',
            suggested_rule: 'Auto-approve gh pr create',
        }, '1');
        expect(store.pendingConfirms.length).toBe(1);
        expect(store.pendingConfirms[0].decline_reason).toBe('Creating PR modifies state');
        expect(store.pendingConfirms[0].suggested_rule).toBeUndefined();

        // action_data fallback
        store.handleMessage({
            type: MESSAGE_TYPES.CONFIRM_REQUEST,
            conv_id: '1',
            confirmation_id: 'c2',
            tool: 'shell',
            command: 'git push',
            action_data: {
                decline_reason: 'Pushing to remote',
                suggested_rule: 'Auto-approve push to origin topic branches',
            },
        }, '1');
        expect(store.pendingConfirms.length).toBe(2);
        expect(store.pendingConfirms[1].decline_reason).toBe('Pushing to remote');
        expect(store.pendingConfirms[1].suggested_rule).toBeUndefined();
    });

    it('handles CONFIRMATION_RESPONSE', () => {
        const ws = {};
        const msgStore = { markToolWidgetSubmitted: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '1', confirmation_id: 'c1', action_type: 'widget_response', tool_call_id: 'tc1' }, '1');
        expect(store.pendingConfirms.length).toBe(1);

        store.handleMessage({ type: MESSAGE_TYPES.CONFIRMATION_RESPONSE, confirmation_id: 'c1', data: { ok: true } }, '1');
        expect(store.pendingConfirms.length).toBe(0);
        expect(msgStore.markToolWidgetSubmitted).toHaveBeenCalledWith('tc1', { ok: true });
    });

    it('handles respondToConfirm', () => {
        let sent = null;
        const ws = { send: vi.fn((data) => sent = data) };
        let onChangeCalled = false;
        const store = new ToolStatusStore(() => { onChangeCalled = true; }, ws, {});

        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '1', confirmation_id: 'c1', tool_call_id: 'tc1', context_id: 'ctx1', tool: 'test' }, '1');
        
        store.respondToConfirm('ctx1', 'test', 'tc1', true, { extra: 'data' });
        
        expect(sent.type).toBe(MESSAGE_TYPES.CONFIRM_RESPONSE);
        expect(sent.approved).toBe(true);
        expect(sent.extra).toBe('data');
        expect(store.pendingConfirms.length).toBe(0);
        expect(onChangeCalled).toBe(true);
    });

    it('handles respondToWidget', () => {
        let sent = null;
        const ws = { send: vi.fn((data) => sent = data) };
        const msgStore = { markToolWidgetSubmitted: vi.fn() };
        let onChangeCalled = false;
        const store = new ToolStatusStore(() => { onChangeCalled = true; }, ws, msgStore);

        store.handleMessage({ type: MESSAGE_TYPES.CONFIRM_REQUEST, conv_id: '1', confirmation_id: 'c1', tool_call_id: 'tc1' }, '1');
        
        store.respondToWidget('tc1', { input: 'value' });
        
        expect(sent.type).toBe(MESSAGE_TYPES.WIDGET_RESPONSE);
        expect(sent.data).toEqual({ input: 'value' });
        expect(msgStore.markToolWidgetSubmitted).toHaveBeenCalledWith('tc1', { input: 'value' });
        expect(store.pendingConfirms.length).toBe(0);
        expect(onChangeCalled).toBe(true);
    });

    describe('browser notification for confirm_request', () => {
        it('triggers desktop notification when permission is granted and sets onclick handler', () => {
            const originalNotification = globalThis.Notification;
            const notificationInstances = [];
            const mockNotification = vi.fn(function(title, options) {
                this.title = title;
                this.options = options;
                this.close = vi.fn();
                notificationInstances.push(this);
            });
            mockNotification.permission = 'granted';
            globalThis.Notification = /** @type {any} */ (mockNotification);

            const originalFocus = globalThis.window.focus;
            globalThis.window.focus = vi.fn();

            try {
                const store = new ToolStatusStore(() => {}, {}, {});
                store.handleMessage({
                    type: MESSAGE_TYPES.CONFIRM_REQUEST,
                    conv_id: '1',
                    confirmation_id: 'c1',
                    tool: 'shell',
                    command: 'git status',
                    message: 'Run git status?',
                }, '1');

                expect(mockNotification).toHaveBeenCalledTimes(1);
                expect(mockNotification).toHaveBeenCalledWith('DecafClaw: Approval for shell', {
                    body: 'Run git status?',
                    icon: '/static/icons/favicon-128.png',
                });
                expect(notificationInstances.length).toBe(1);

                // Test click handler
                notificationInstances[0].onclick();
                expect(globalThis.window.focus).toHaveBeenCalledTimes(1);
                expect(notificationInstances[0].close).toHaveBeenCalledTimes(1);

                // Deduplicate check: duplicate message must not trigger another notification
                store.handleMessage({
                    type: MESSAGE_TYPES.CONFIRM_REQUEST,
                    conv_id: '1',
                    confirmation_id: 'c1',
                    tool: 'shell',
                }, '1');
                expect(mockNotification).toHaveBeenCalledTimes(1);
            } finally {
                globalThis.Notification = originalNotification;
                globalThis.window.focus = originalFocus;
            }
        });

        it('does not trigger notification when permission is denied', () => {
            const originalNotification = globalThis.Notification;
            const mockNotification = vi.fn();
            mockNotification.permission = 'denied';
            globalThis.Notification = /** @type {any} */ (mockNotification);

            try {
                const store = new ToolStatusStore(() => {}, {}, {});
                store.handleMessage({
                    type: MESSAGE_TYPES.CONFIRM_REQUEST,
                    conv_id: '1',
                    confirmation_id: 'c1',
                    tool: 'shell',
                }, '1');

                expect(mockNotification).not.toHaveBeenCalled();
            } finally {
                globalThis.Notification = originalNotification;
            }
        });
    });
});

describe('ToolStatusStore outcome tags (#1569)', () => {
    it('forwards is_error/timed_out/timeout_sec from TOOL_END', () => {
        const ws = {};
        const msgStore = { pushMessage: vi.fn(), updateToolCall: vi.fn(), replaceToolCall: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_START, tool_call_id: 'tc9', tool: 'slow', conv_id: '1' }, '1');
        store.handleMessage({
            type: MESSAGE_TYPES.TOOL_END,
            tool_call_id: 'tc9',
            tool: 'slow',
            result_text: '[error: tool slow timed out after 180s]',
            conv_id: '1',
            is_error: true,
            timed_out: true,
            timeout_sec: 180,
            links: [{ kind: 'workspace', path: 'notes.md', label: 'notes.md' }],
        }, '1');

        const msg = msgStore.replaceToolCall.mock.calls[0][1];
        expect(msg.links).toEqual([{ kind: 'workspace', path: 'notes.md', label: 'notes.md' }]);
        expect(msg.is_error).toBe(true);
        expect(msg.timed_out).toBe(true);
        expect(msg.timeout_sec).toBe(180);
    });

    it('forwards media render descriptors from TOOL_END (#2044)', () => {
        const ws = {};
        const msgStore = { pushMessage: vi.fn(), updateToolCall: vi.fn(), replaceToolCall: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);
        const media = [
            {
                type: 'image',
                filename: 'chart.png',
                content_type: 'image/png',
                path: 'sessions/conv1/uploads/chart-20260327.png',
                size: 2048,
            },
        ];

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_START, tool_call_id: 'tc11', tool: 'file_share', conv_id: '1' }, '1');
        store.handleMessage({
            type: MESSAGE_TYPES.TOOL_END,
            tool_call_id: 'tc11',
            tool: 'file_share',
            result_text: 'Sharing chart.png',
            conv_id: '1',
            media,
        }, '1');

        const msg = msgStore.replaceToolCall.mock.calls[0][1];
        expect(msg.media).toEqual(media);
    });

    it('defaults media to null when TOOL_END carries none', () => {
        const ws = {};
        const msgStore = { pushMessage: vi.fn(), updateToolCall: vi.fn(), replaceToolCall: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_START, tool_call_id: 'tc12', tool: 'fast', conv_id: '1' }, '1');
        store.handleMessage({ type: MESSAGE_TYPES.TOOL_END, tool_call_id: 'tc12', tool: 'fast', result_text: 'ok', conv_id: '1' }, '1');

        const msg = msgStore.replaceToolCall.mock.calls[0][1];
        expect(msg.media).toBeNull();
    });

    it('defaults outcome tags to false for a successful tool', () => {
        const ws = {};
        const msgStore = { pushMessage: vi.fn(), updateToolCall: vi.fn(), replaceToolCall: vi.fn() };
        const store = new ToolStatusStore(() => {}, ws, msgStore);

        store.handleMessage({ type: MESSAGE_TYPES.TOOL_START, tool_call_id: 'tc10', tool: 'fast', conv_id: '1' }, '1');
        store.handleMessage({ type: MESSAGE_TYPES.TOOL_END, tool_call_id: 'tc10', tool: 'fast', result_text: 'ok', conv_id: '1' }, '1');

        const msg = msgStore.replaceToolCall.mock.calls[0][1];
        expect(msg.is_error).toBe(false);
        expect(msg.timed_out).toBe(false);
        expect(msg.timeout_sec).toBeNull();
    });
});
