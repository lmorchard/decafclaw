import { describe, expect, it } from 'vitest';
import { writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import './chat-view.js';

/**
 * Per-chunk main-thread work benchmark for #2707: how long one streamed
 * chunk's update cycle costs, and how that scales from 50 to 500 messages.
 *
 * Gated behind CHAT_VIEW_BENCH=1 so CI never gates on timings:
 *   CHAT_VIEW_BENCH=1 npx vitest run components/chat-view-chunk-bench.test.js
 *
 * Each chunk appends 80 bytes (the shape of the measured run in #2707:
 * 900 chunks x 80 bytes). Timed work is one update cycle per chunk:
 * dispatch `change`, flush chat-view, flush the streaming row.
 */
describe.runIf(process.env.CHAT_VIEW_BENCH === '1')(
  'chat-view streamed-chunk benchmark (#2707)',
  () => {
    /** @param {number} count */
    function makeStore(count) {
      const currentMessages = [];
      for (let i = 0; i < count; i++) {
        currentMessages.push(i % 2 === 0
          ? { role: 'user', content: `user ${i}`, timestamp: `t${i}` }
          : { role: 'assistant', content: `assistant ${i}`, timestamp: `t${i}` });
      }
      return Object.assign(new EventTarget(), {
        currentConvId: 'conv-1',
        currentMessages,
        streamingText: '',
        streamingThinking: '',
        streamingProvenance: {},
        isBusy: true,
        toolStatus: null,
        pendingConfirms: [],
        hasMore: false,
      });
    }

    it('records per-chunk time at 50 and 500 messages', async () => {
      const results = [];
      for (const count of [50, 500]) {
        const store = makeStore(count);
        const el = /** @type {any} */ (document.createElement('chat-view'));
        el.store = store;
        document.body.appendChild(el);
        await el.updateComplete;

        // One warm-up cycle so first-render costs stay out of the loop.
        store.streamingText = 'warmup';
        store.dispatchEvent(new Event('change'));
        await el.updateComplete;
        const rows = [...el.querySelectorAll('chat-message')];
        const streaming = /** @type {any} */ (rows[rows.length - 1]);
        await streaming.updateComplete;

        const chunks = 300;
        const t0 = performance.now();
        for (let i = 0; i < chunks; i++) {
          store.streamingText += 'x'.repeat(80);
          store.dispatchEvent(new Event('change'));
          await el.updateComplete;
          await streaming.updateComplete;
        }
        const t1 = performance.now();
        const perChunk = (t1 - t0) / chunks;
        results.push({ count, perChunk });
        writeFileSync(
          join(tmpdir(), 'chat-view-bench.txt'),
          `#2707 messages=${count}: ${perChunk.toFixed(3)} ms/chunk (${chunks} chunks x 80 B)\n`,
          { flag: 'a' },
        );
        el.remove();
      }
      expect(results).toHaveLength(2);
      expect(results[0].count).toBe(50);
      expect(results[1].count).toBe(500);
    });
  },
);
