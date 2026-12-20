import { describe, it, expect, vi } from 'vitest';
import { MessageStore } from './message-store.js';
import { MESSAGE_TYPES } from './message-types.js';

describe('MessageStore', () => {
    it('initializes with empty state', () => {
        const store = new MessageStore(() => {});
        expect(store.currentMessages).toEqual([]);
        expect(store.streamingText).toBe('');
        expect(store.hasMore).toBe(false);
    });

    it('handles pushMessage', () => {
        const store = new MessageStore(() => {});
        store.pushMessage({ role: 'user', content: 'hello' });
        expect(store.currentMessages.length).toBe(1);
        expect(store.currentMessages[0].content).toBe('hello');
    });

    it('handles clear', () => {
        const store = new MessageStore(() => {});
        store.pushMessage({ role: 'user', content: 'hello' });
        store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', text: 'chunk' }, '1');
        store.clear();
        expect(store.currentMessages.length).toBe(0);
        expect(store.streamingText).toBe('');
        expect(store.hasMore).toBe(false);
    });

    it('handles updateToolCall', () => {
        const store = new MessageStore(() => {});
        store.pushMessage({ role: 'tool_call', tool_call_id: 'tc1', content: 'initial' });
        store.updateToolCall('tc1', 'new content');
        
        const msg = store.currentMessages[0];
        expect(msg.content).toBe('new content');
        expect(msg.statusHistory).toBeDefined();
        expect(msg.statusHistory.length).toBe(1);
        expect(msg.statusHistory[0].text).toBe('new content');
    });

    it('handles replaceToolCall', () => {
        const store = new MessageStore(() => {});
        store.pushMessage({ role: 'tool_call', tool_call_id: 'tc1', content: 'initial', statusHistory: [{ text: 'history' }] });
        store.replaceToolCall('tc1', { role: 'tool', tool_call_id: 'tc1', content: 'done' });
        
        const msg = store.currentMessages[0];
        expect(msg.role).toBe('tool');
        expect(msg.content).toBe('done');
        expect(msg.statusHistory).toBeDefined();
        expect(msg.statusHistory[0].text).toBe('history');
    });

    it('handles markToolWidgetSubmitted', () => {
        const store = new MessageStore(() => {});
        store.pushMessage({ role: 'tool', tool_call_id: 'tc1', content: 'done' });
        store.markToolWidgetSubmitted('tc1', { some: 'data' });
        
        const msg = store.currentMessages[0];
        expect(msg.submitted).toBe(true);
        expect(msg.response).toEqual({ some: 'data' });
    });

    describe('handleMessage', () => {
        it('handles CONV_HISTORY and merges tool messages', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: true,
                messages: [
                    { role: 'assistant', content: 'msg', tool_calls: [{ id: 'tc1', function: { name: 'tool_1' } }], timestamp: 't1' },
                    { role: 'tool', tool_call_id: 'tc1', content: 'result', links: [{ kind: 'workspace', path: 'a.txt', label: 'a.txt' }], timestamp: 't2' }
                ]
            }, '1');
            
            expect(store.currentMessages.length).toBe(2);
            expect(store.currentMessages[0].role).toBe('assistant');
            expect(store.currentMessages[1].role).toBe('tool');
            expect(store.currentMessages[1].content).toBe('result');
            expect(store.currentMessages[1].links).toEqual([{ kind: 'workspace', path: 'a.txt', label: 'a.txt' }]);
            expect(store.hasMore).toBe(true);
        });

        it('dedupes a refetched page despite timestamp precision mismatch (#1823)', () => {
            const store = new MessageStore(() => {});
            store.pushMessage({ role: 'user', content: 'hi', timestamp: '2026-11-24T20:00:00.123Z' });
            store.pushMessage({
                role: 'tool', tool_call_id: 'tc1', tool: 'shell', content: 'ok', timestamp: '2026-11-24T20:00:00.456Z',
            });
            store.pushMessage({ role: 'assistant', content: 'done', timestamp: '2026-11-24T20:00:00.789Z' });

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'user', content: 'hi', timestamp: '2026-11-24T12:00:00.123456' },
                    {
                        role: 'assistant', content: null,
                        tool_calls: [{ id: 'tc1', function: { name: 'shell' } }],
                        timestamp: '2026-11-24T12:00:00.456789',
                    },
                    { role: 'tool', tool_call_id: 'tc1', content: 'ok', timestamp: '2026-11-24T12:00:00.456999' },
                    { role: 'assistant', content: 'done', timestamp: '2026-11-24T12:00:00.789123' },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.role)).toEqual(['user', 'tool', 'assistant']);
            expect(store.currentMessages.map(m => m.content)).toEqual(['hi', 'ok', 'done']);
        });

        it('advances historyLoadCount for the current conversation only', () => {
            const store = new MessageStore(() => {});
            expect(store.historyLoadCount).toBe(0);

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: 'other',
                has_more: false,
                messages: [{ role: 'user', content: 'hi', timestamp: 't1' }],
            }, '1');
            expect(store.historyLoadCount).toBe(0);

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [{ role: 'user', content: 'hi', timestamp: 't1' }],
            }, '1');
            expect(store.historyLoadCount).toBe(1);

            // A refetched page that dedupes to no new rows still counts:
            // the history request resolved either way.
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [{ role: 'user', content: 'hi', timestamp: 't1' }],
            }, '1');
            expect(store.historyLoadCount).toBe(2);
        });

        it('prepends an older page that does not overlap (#1823)', () => {
            const store = new MessageStore(() => {});
            store.pushMessage({ role: 'user', content: 'newest', timestamp: 't2' });

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'user', content: 'older', timestamp: 't0' },
                    { role: 'assistant', content: 'reply', timestamp: 't1' },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.content)).toEqual(['older', 'reply', 'newest']);
        });

        it('does not drop an older row that merely repeats current content (#1823)', () => {
            const store = new MessageStore(() => {});
            store.pushMessage({ role: 'assistant', content: 'Done.', timestamp: 't2' });
            store.pushMessage({ role: 'assistant', content: 'Later.', timestamp: 't3' });

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'user', content: 'older', timestamp: 't0' },
                    { role: 'assistant', content: 'Done.', timestamp: 't1' },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.content)).toEqual(['older', 'Done.', 'Done.', 'Later.']);
        });

        it('keeps outcome tags when merging archived tool messages (#1569)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'assistant', content: '', tool_calls: [{ id: 'tc1', function: { name: 'wait' } }], timestamp: 't1' },
                    {
                        role: 'tool',
                        tool_call_id: 'tc1',
                        content: '[error: tool wait timed out after 180s]',
                        is_error: true,
                        timed_out: true,
                        timeout_sec: 180,
                        timestamp: 't2',
                    },
                ],
            }, '1');

            const toolMsg = store.currentMessages[0];
            expect(toolMsg.is_error).toBe(true);
            expect(toolMsg.timed_out).toBe(true);
            expect(toolMsg.timeout_sec).toBe(180);
        });

        it('keeps media descriptors when merging archived tool messages (#2127)', () => {
            const media = [
                {
                    type: 'file',
                    filename: 'report.csv',
                    content_type: 'text/csv',
                    path: 'uploads/report.csv',
                    size: 2048,
                },
            ];
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'assistant', content: '', tool_calls: [{ id: 'tc1', function: { name: 'file_share' } }], timestamp: 't1' },
                    {
                        role: 'tool',
                        tool_call_id: 'tc1',
                        content: 'Shared report.csv',
                        media,
                        timestamp: 't2',
                    },
                ],
            }, '1');

            const toolMsg = store.currentMessages[0];
            expect(toolMsg.role).toBe('tool');
            expect(toolMsg.media).toEqual(media);
        });

        it('handles CHUNK and clearStreamingText', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', text: 'part1 ' }, '1');
            store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', text: 'part2' }, '1');
            expect(store.streamingText).toBe('part1 part2');
            
            store.clearStreamingText();
            expect(store.streamingText).toBe('');
        });

        it('handles MESSAGE_COMPLETE', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', text: 'part1 ' }, '1');
            store.handleMessage({ type: MESSAGE_TYPES.MESSAGE_COMPLETE, conv_id: '1', role: 'assistant', text: 'part1 part2' }, '1');
            
            expect(store.streamingText).toBe('');
            expect(store.currentMessages.length).toBe(1);
            expect(store.currentMessages[0].content).toBe('part1 part2');
        });

        it('splits thinking from the assistant message on MESSAGE_COMPLETE (#1627)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', thinking: 'think 1 ' }, '1');
            store.handleMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: '1', thinking: 'think 2', text: 'answer' }, '1');
            expect(store.streamingThinking).toBe('think 1 think 2');
            expect(store.streamingText).toBe('answer');

            store.handleMessage({ type: MESSAGE_TYPES.MESSAGE_COMPLETE, conv_id: '1', role: 'assistant', text: 'answer' }, '1');
            expect(store.streamingThinking).toBe('');
            expect(store.streamingText).toBe('');
            expect(store.currentMessages.map(m => m.role)).toEqual(['thinking', 'assistant']);
            expect(store.currentMessages[0].content).toBe('think 1 think 2');
            expect(store.currentMessages[1].content).toBe('answer');
            expect(store.currentMessages[1]).not.toHaveProperty('thinking');
        });

        it('renders a suppressed peer wake from the live frame (#2744)', () => {
            // The observable outcome: an open tab shows the delivered wake
            // without a reload, attributed to the sender — the same row a
            // replay builds (#2286). Without the live frame there was nothing.
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.MESSAGE_COMPLETE,
                conv_id: '1',
                role: 'assistant',
                text: '',
                final: true,
                suppress_user_message: true,
                source: 'session_wake',
                source_conv_id: 'web-sender-abcdef',
                source_title: 'Sender Session',
            }, '1');

            expect(store.currentMessages.length).toBe(1);
            const row = store.currentMessages[0];
            expect(row.suppress_user_message).toBe(true);
            expect(row.source).toBe('session_wake');
            expect(row.source_conv_id).toBe('web-sender-abcdef');
            expect(row.source_title).toBe('Sender Session');
        });

        it('keeps a bare silent wake unattributed (#2744)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.MESSAGE_COMPLETE,
                conv_id: '1',
                role: 'assistant',
                text: '',
                final: true,
                suppress_user_message: true,
            }, '1');

            const row = store.currentMessages[0];
            expect(row.suppress_user_message).toBe(true);
            expect(row).not.toHaveProperty('source_conv_id');
        });

        it('keeps a thinking-only tool-call segment on reload (#1627)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    {
                        role: 'assistant',
                        content: '',
                        thinking: 'Need to inspect the directory first.',
                        tool_calls: [{ id: 'tc1', function: { name: 'workspace_list' } }],
                        timestamp: 't1',
                    },
                    { role: 'tool', tool_call_id: 'tc1', content: 'a.txt', timestamp: 't2' },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.role)).toEqual(['thinking', 'tool']);
            expect(store.currentMessages[0].content).toBe('Need to inspect the directory first.');
            expect(store.currentMessages[0].timestamp).toBe('t1');
            expect(store.currentMessages[1].tool).toBe('workspace_list');
            expect(store.currentMessages[1].content).toBe('a.txt');
        });

        it('splits thinking out of a plain assistant history row (#1627)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    {
                        role: 'assistant',
                        content: 'Here is the answer.',
                        thinking: 'Consider the options.',
                        provenance: { facts: [{ fact: 'User prefers espresso.' }] },
                        timestamp: 't1',
                    },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.role)).toEqual(['thinking', 'assistant']);
            expect(store.currentMessages[0].content).toBe('Consider the options.');
            expect(store.currentMessages[0].provenance).toEqual({ facts: [{ fact: 'User prefers espresso.' }] });
            expect(store.currentMessages[1].content).toBe('Here is the answer.');
            expect(store.currentMessages[1].provenance).toBeUndefined();
        });

        it('handles USER_MESSAGE and dedups', () => {
            const store = new MessageStore(() => {});
            store.pushMessage({ role: 'user', content: 'hello' });
            
            // Should dedupe
            store.handleMessage({ type: MESSAGE_TYPES.USER_MESSAGE, conv_id: '1', text: 'hello' }, '1');
            expect(store.currentMessages.length).toBe(1);
            
            // Should add
            store.handleMessage({ type: MESSAGE_TYPES.USER_MESSAGE, conv_id: '1', text: 'world' }, '1');
            expect(store.currentMessages.length).toBe(2);
            expect(store.currentMessages[1].content).toBe('world');
        });

        it('renders a passive SESSION_NOTE as a sourced user row (#2213)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.SESSION_NOTE,
                conv_id: '1',
                content: 'peer findings',
                source_conv_id: 'conv-a',
                source_title: 'Other Session',
                cross_session: true,
                timestamp: '2026-12-05T05:51:35+00:00',
            }, '1');

            expect(store.currentMessages.length).toBe(1);
            const row = store.currentMessages[0];
            expect(row.role).toBe('user');
            expect(row.content).toBe('peer findings');
            // The source stamp is what keeps the transcript from rendering a
            // peer's note as speech the user typed (#2213).
            expect(row.source).toBe('session_note');
            expect(row.source_conv_id).toBe('conv-a');
            expect(row.source_title).toBe('Other Session');
        });

        it('ignores a SESSION_NOTE for another conversation (#2213)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.SESSION_NOTE,
                conv_id: 'other',
                content: 'not mine',
            }, '1');

            expect(store.currentMessages.length).toBe(0);
        });

        it('keeps attachments on a live USER_MESSAGE echo (#2149)', () => {
            const attachments = [
                { filename: 'pic.png', path: 'sessions/1/uploads/pic.png', mime_type: 'image/png' },
            ];
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.USER_MESSAGE,
                conv_id: '1',
                text: 'look at this',
                attachments,
            }, '1');

            expect(store.currentMessages.length).toBe(1);
            expect(store.currentMessages[0].attachments).toEqual(attachments);
        });

        it('adds missed attachments to an optimistic row from USER_MESSAGE (#2149)', () => {
            const attachments = [
                { filename: 'pic.png', path: 'sessions/1/uploads/pic.png', mime_type: 'image/png' },
            ];
            const store = new MessageStore(() => {});
            store.pushMessage({ role: 'user', content: 'look at this', timestamp: 'client' });

            store.handleMessage({
                type: MESSAGE_TYPES.USER_MESSAGE,
                conv_id: '1',
                text: 'look at this',
                attachments,
            }, '1');

            expect(store.currentMessages.length).toBe(1);
            expect(store.currentMessages[0].attachments).toEqual(attachments);
        });

        it('merges attachments from an overlapping history row (#2149)', () => {
            const attachments = [
                { filename: 'pic.png', path: 'sessions/1/uploads/pic.png', mime_type: 'image/png' },
            ];
            const store = new MessageStore(() => {});
            // A live echo can reach the store before the archived row does —
            // e.g. while switching away and back during a turn. The archived
            // row then overlaps by role + content but carries the attachment
            // metadata the live row lacks.
            store.pushMessage({ role: 'user', content: 'look at this', timestamp: 'client' });

            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    {
                        role: 'user',
                        content: 'look at this',
                        attachments,
                        timestamp: 'server',
                    },
                ],
            }, '1');

            expect(store.currentMessages.length).toBe(1);
            expect(store.currentMessages[0].attachments).toEqual(attachments);
            expect(store.currentMessages[0].timestamp).toBe('server');
        });

        it('handles COMMAND_ACK, COMPACTION_DONE, BACKGROUND_EVENT', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({ type: MESSAGE_TYPES.COMMAND_ACK, conv_id: '1', skill: 'test_skill' }, '1');
            expect(store.currentMessages[0].role).toBe('command');
            
            store.handleMessage({ type: MESSAGE_TYPES.COMPACTION_DONE, conv_id: '1', success: true, before_messages: 10, after_messages: 5 }, '1');
            expect(store.currentMessages[1].role).toBe('compaction');
            expect(store.currentMessages[1].content).toBe('Conversation compacted: 10 → 5 messages');
            
            store.handleMessage({ type: MESSAGE_TYPES.BACKGROUND_EVENT, conv_id: '1', record: { ts: 123 } }, '1');
            expect(store.currentMessages[2].role).toBe('background_event');
        });

        it('renders a live turn_error event as an inline error row (#2188)', () => {
            const store = new MessageStore(() => {});
            const handled = store.handleMessage({
                type: MESSAGE_TYPES.ERROR,
                conv_id: '1',
                kind: 'turn_error',
                message: 'Agent turn failed: LLM API error (400): context size exceeded',
            }, '1');
            expect(handled).toBe(true);
            expect(store.currentMessages.length).toBe(1);
            expect(store.currentMessages[0].role).toBe('turn_error');
            expect(store.currentMessages[0].content).toBe('Agent turn failed: LLM API error (400): context size exceeded');
        });

        it('ignores error events that are not turn failures', () => {
            const store = new MessageStore(() => {});
            const handled = store.handleMessage({
                type: MESSAGE_TYPES.ERROR,
                conv_id: '1',
                message: 'Conversation not found',
            }, '1');
            expect(handled).toBe(false);
            expect(store.currentMessages.length).toBe(0);
        });

        it('marks a failed compaction as failed, not silently compacted (#1005)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.COMPACTION_DONE,
                conv_id: '1',
                success: false,
                before_messages: 10,
                after_messages: 10,
            }, '1');
            expect(store.currentMessages[0].role).toBe('compaction');
            expect(store.currentMessages[0].content).toBe('Compaction failed — conversation unchanged');
        });

        it('formats COMPACTION_DONE with elapsed duration and token metrics matching compaction_display.py (#1094)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.COMPACTION_DONE,
                conv_id: '1',
                success: true,
                before_messages: 50,
                after_messages: 25,
                elapsed_sec: 12.4,
                estimated_tokens_before: 12345,
                estimated_tokens_after: 6000,
            }, '1');
            expect(store.currentMessages[0].role).toBe('compaction');
            expect(store.currentMessages[0].content).toBe('Conversation compacted (12s, 50 → 25 messages, ~12,345 tokens compacted)');
            expect(store.currentMessages[0].record).toMatchObject({
                before_messages: 50,
                after_messages: 25,
                elapsed_sec: 12.4,
                estimated_tokens_before: 12345,
                estimated_tokens_after: 6000,
                success: true,
            });
        });

        it('retains compaction records and internal context roles in CONV_HISTORY (#1089, #1094)', () => {
            const store = new MessageStore(() => {});
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'user', content: 'hello', timestamp: 't1' },
                    { role: 'conversation_notes', content: 'note 1', timestamp: 't2' },
                    { role: 'recent_journal', content: 'journal 1', timestamp: 't3' },
                    { role: 'workspace_references', content: 'file 1', timestamp: 't4' },
                    { role: 'mcp_references', content: 'mcp 1', timestamp: 't5' },
                    {
                        role: 'compaction',
                        content: 'Conversation compacted (10s, 20 → 10 messages)',
                        data: { before_messages: 20, after_messages: 10, success: true },
                        timestamp: 't6',
                    },
                    { role: 'cancel_marker', content: '[User cancelled]', timestamp: 't7' },
                    { role: 'turn_aborted', content: '[Turn failed]', timestamp: 't8' },
                    { role: 'turn_error', content: 'Agent turn failed: boom', timestamp: 't9' },
                ],
            }, '1');

            expect(store.currentMessages.map(m => m.role)).toEqual([
                'user',
                'conversation_notes',
                'recent_journal',
                'workspace_references',
                'mcp_references',
                'compaction',
                'cancel_marker',
                'turn_aborted',
                'turn_error',
            ]);
            expect(store.currentMessages[5].record).toEqual({
                before_messages: 20,
                after_messages: 10,
                success: true,
            });
        });

        it('preserves queued user messages in CONV_HISTORY and dedupes on USER_MESSAGE', () => {
            const store = new MessageStore(() => {});
            store.clear();
            store.handleMessage({
                type: MESSAGE_TYPES.CONV_HISTORY,
                conv_id: '1',
                has_more: false,
                messages: [
                    { role: 'user', content: 'prior message', timestamp: 't1' },
                    { role: 'assistant', content: 'prior reply', timestamp: 't2' },
                    { role: 'user', content: 'queued user message', timestamp: 't3' },
                ],
            }, '1');

            expect(store.currentMessages.length).toBe(3);
            expect(store.currentMessages[2].content).toBe('queued user message');

            // When USER_MESSAGE arrives later for the queued turn, it should dedupe
            store.handleMessage({ type: MESSAGE_TYPES.USER_MESSAGE, conv_id: '1', text: 'queued user message' }, '1');
            expect(store.currentMessages.length).toBe(3);
        });
    });
});


describe('shell command details', () => {
    it('keeps each live command alongside its result after progress updates', async () => {
        const { ToolStatusStore } = await import('./tool-status-store.js');
        const messages = new MessageStore(() => {});
        const tools = new ToolStatusStore(() => {}, {}, messages);
        for (const id of ['a', 'b']) {
            tools.handleMessage({ type: MESSAGE_TYPES.TOOL_START, conv_id: '1', tool: 'shell', tool_call_id: id, command: `echo ${id}` }, '1');
            tools.handleMessage({ type: MESSAGE_TYPES.TOOL_STATUS, conv_id: '1', tool: 'shell', tool_call_id: id, message: 'Running' }, '1');
        }
        for (const id of ['b', 'a']) {
            tools.handleMessage({ type: MESSAGE_TYPES.TOOL_END, conv_id: '1', tool: 'shell', tool_call_id: id, result_text: id }, '1');
        }
        expect(messages.currentMessages.map(m => [m.command, m.content])).toEqual([['echo a', 'a'], ['echo b', 'b']]);
    });

    it('restores the command from archived arguments', () => {
        const store = new MessageStore(() => {});
        store.handleMessage({ type: MESSAGE_TYPES.CONV_HISTORY, conv_id: '1', messages: [
            { role: 'assistant', tool_calls: [{ id: 'tc1', function: { name: 'shell', arguments: JSON.stringify({ command: 'echo hello' }) } }], timestamp: 't1' },
            { role: 'tool', tool_call_id: 'tc1', content: 'hello', timestamp: 't2' },
        ] }, '1');
        expect(store.currentMessages[0].command).toBe('echo hello');
        expect(store.currentMessages[0].content).toBe('hello');
    });
});

it.each(['not json', undefined, '{}'])('renders shell results with unavailable arguments (%s)', (argumentsValue) => {
    const store = new MessageStore(() => {});
    store.handleMessage({ type: MESSAGE_TYPES.CONV_HISTORY, conv_id: '1', messages: [
        { role: 'assistant', tool_calls: [{ id: 'tc1', function: { name: 'shell', arguments: argumentsValue } }], timestamp: 't1' },
        { role: 'tool', tool_call_id: 'tc1', content: 'output', timestamp: 't2' },
    ] }, '1');
    expect(store.currentMessages[0].command).toBe('');
    expect(store.currentMessages[0].content).toBe('output');
});

describe('streaming turn provenance (#1563)', () => {
    it('records provenance during streaming and attaches it on completion', () => {
        const store = new MessageStore(() => {});
        store.handleMessage({
            type: MESSAGE_TYPES.TURN_PROVENANCE,
            conv_id: '1',
            provenance: {
                facts: [{ fact: 'User prefers espresso.' }],
                scratchpad: [{ timestamp: 't1', text: 'Ship capsules.' }],
            },
        }, '1');

        expect(store.streamingProvenance).toEqual({
            facts: [{ fact: 'User prefers espresso.' }],
            scratchpad: [{ timestamp: 't1', text: 'Ship capsules.' }],
        });

        // Message completes without an explicit provenance field (falls back to streaming).
        store.handleMessage({
            type: MESSAGE_TYPES.MESSAGE_COMPLETE,
            conv_id: '1',
            text: 'Here is your coffee.',
        }, '1');

        expect(store.streamingProvenance).toEqual({});
        expect(store.currentMessages).toHaveLength(1);
        expect(store.currentMessages[0].provenance).toEqual({
            facts: [{ fact: 'User prefers espresso.' }],
            scratchpad: [{ timestamp: 't1', text: 'Ship capsules.' }],
        });
    });

    it('prefers the completion frame provenance over the streaming snapshot', () => {
        const store = new MessageStore(() => {});
        store.handleMessage({
            type: MESSAGE_TYPES.TURN_PROVENANCE,
            conv_id: '1',
            provenance: { facts: [{ fact: 'stale' }] },
        }, '1');
        store.handleMessage({
            type: MESSAGE_TYPES.MESSAGE_COMPLETE,
            conv_id: '1',
            text: 'Done.',
            provenance: { vault: [{ page: 'a.md', score: 0.9 }] },
        }, '1');

        expect(store.currentMessages[0].provenance).toEqual({ vault: [{ page: 'a.md', score: 0.9 }] });
    });

    it('clears streaming provenance on clear() and clearStreamingText()', () => {
        const store = new MessageStore(() => {});
        store.handleMessage({
            type: MESSAGE_TYPES.TURN_PROVENANCE,
            conv_id: '1',
            provenance: { facts: [{ fact: 'Fact A' }] },
        }, '1');
        expect(store.streamingProvenance).toEqual({ facts: [{ fact: 'Fact A' }] });

        store.clearStreamingText();
        expect(store.streamingProvenance).toEqual({});

        store.handleMessage({
            type: MESSAGE_TYPES.TURN_PROVENANCE,
            conv_id: '1',
            provenance: { facts: [{ fact: 'Fact B' }] },
        }, '1');
        store.clear();
        expect(store.streamingProvenance).toEqual({});
    });
});
