/**
 * @typedef {import('./conversation-store.js').ChatMessage} ChatMessage
 */

import { MESSAGE_TYPES } from './message-types.js';

/**
 * Sub-store managing message state: history, streaming text, pagination.
 */
export class MessageStore {
  /** @type {ChatMessage[]} */
  #currentMessages = [];
  /** @type {string} */
  #streamingText = '';
  /** @type {string} */
  #streamingThinking = '';
  /** @type {Record<string, object[]>} */
  #streamingProvenance = {};
  /** @type {boolean} */
  #hasMore = false;
  /** Monotonic counter of CONV_HISTORY responses for the current conversation. */
  #historyLoadCount = 0;
  /** @type {() => void} */
  #onChange;

  /** @param {() => void} onChange */
  constructor(onChange) {
    this.#onChange = onChange;
  }

  // -- Getters ----------------------------------------------------------------

  /** @returns {ChatMessage[]} */
  get currentMessages() { return this.#currentMessages; }
  /** @returns {string} */
  get streamingText() { return this.#streamingText; }
  /** @returns {string} */
  get streamingThinking() { return this.#streamingThinking; }
  /** @returns {Record<string, object[]>} */
  get streamingProvenance() { return this.#streamingProvenance; }
  /** @returns {boolean} */
  get hasMore() { return this.#hasMore; }
  /**
   * Advances on every CONV_HISTORY response for the current conversation,
   * including one that dedupes to no new rows. Consumers (the chat-view
   * load-more anchor, #2175) use it to tell "the history request resolved"
   * apart from an unrelated change such as a streaming chunk.
   * @returns {number}
   */
  get historyLoadCount() { return this.#historyLoadCount; }

  // -- Mutations --------------------------------------------------------------

  /** Reset state when switching conversations. */
  clear() {
    this.#currentMessages = [];
    this.#streamingText = '';
    this.#streamingThinking = '';
    this.#streamingProvenance = {};
    this.#hasMore = false;
  }

  /**
   * Copy-on-write primitives: every content change replaces the array (and,
   * for row updates, the row object) so a changed `currentMessages` reference
   * is a sound signal for views — the chat-view listener memoizes its filtered
   * rows on that reference (#2707).
   * @param {ChatMessage} msg
   */
  #appendMessage(msg) {
    this.#currentMessages = [...this.#currentMessages, msg];
  }

  /**
   * @param {number} idx
   * @param {ChatMessage} next
   */
  #replaceMessage(idx, next) {
    this.#currentMessages = [...this.#currentMessages];
    this.#currentMessages[idx] = next;
  }

  /** @param {ChatMessage} msg */
  pushMessage(msg) {
    this.#appendMessage(msg);
  }

  /**
   * Mark the newest user message with `text` as failed to send (#1416): its
   * optimistic echo stays in the transcript with a not-sent indicator instead
   * of silently vanishing. The row is replaced in a fresh array so views that
   * hold the old reference re-render.
   * @param {string} text
   * @returns {boolean} true if a message was marked
   */
  markUserMessageFailed(text) {
    for (let i = this.#currentMessages.length - 1; i >= 0; i--) {
      const m = this.#currentMessages[i];
      if (m.role !== 'user' || m.content !== text) continue;
      this.#currentMessages = [...this.#currentMessages];
      this.#currentMessages[i] = { ...m, failed: true };
      return true;
    }
    return false;
  }

  /** Update a tool_call message by tool_call_id (for status updates).
   * Accumulates a statusHistory array so the UI can show the full progress log.
   */
  updateToolCall(/** @type {string} */ toolCallId, /** @type {string} */ content) {
    if (!toolCallId) {
      // Fallback: update the last tool_call message (legacy behavior)
      const idx = this.#currentMessages.length - 1;
      const last = this.#currentMessages[idx];
      if (last?.role === 'tool_call') {
        this.#replaceMessage(idx, { ...last, content });
      }
      return;
    }
    const idx = this.#currentMessages.findIndex(
      m => m.role === 'tool_call' && m.tool_call_id === toolCallId
    );
    if (idx >= 0) {
      const msg = this.#currentMessages[idx];
      const statusHistory = msg.statusHistory ? [...msg.statusHistory] : [];
      statusHistory.push({ text: content, timestamp: new Date().toISOString() });
      // Cap history to prevent unbounded growth from long-running tools
      const capped = statusHistory.length > 200 ? statusHistory.slice(-200) : statusHistory;
      this.#replaceMessage(idx, { ...msg, content, statusHistory: capped });
    }
  }

  /** Mark a tool message's widget as submitted with the given response
   * data. Used by live confirmation_response events and multi-tab sync:
   * the widget flips to its post-submit state once the backend
   * resolves the pending confirmation.
   * @param {string} toolCallId
   * @param {object} response
   */
  markToolWidgetSubmitted(toolCallId, response) {
    if (!toolCallId) return;
    const idx = this.#currentMessages.findIndex(
      m => m.role === 'tool' && m.tool_call_id === toolCallId
    );
    if (idx >= 0) {
      this.#replaceMessage(idx, {
        ...this.#currentMessages[idx],
        submitted: true,
        response,
      });
    }
  }

  /** Replace a tool_call message by tool_call_id with a completed tool result.
   * Carries over statusHistory from the in-progress message so the UI can still show it.
   */
  replaceToolCall(/** @type {string} */ toolCallId, /** @type {ChatMessage} */ msg) {
    if (!toolCallId) {
      // Fallback: replace the last tool_call (legacy behavior)
      const idx = this.#currentMessages.findLastIndex(m => m.role === 'tool_call');
      if (idx >= 0) {
        const old = this.#currentMessages[idx];
        this.#replaceMessage(idx, { ...msg, command: old.command, statusHistory: old.statusHistory });
      }
      return;
    }
    const idx = this.#currentMessages.findIndex(
      m => m.role === 'tool_call' && m.tool_call_id === toolCallId
    );
    if (idx >= 0) {
      const old = this.#currentMessages[idx];
      if (old.statusHistory?.length) {
        msg.statusHistory = old.statusHistory;
      }
      msg.command = old.command;
      this.#replaceMessage(idx, msg);
    }
  }

  clearStreamingText() {
    this.#streamingText = '';
    this.#streamingThinking = '';
    this.#streamingProvenance = {};
  }

  /** Replace the live buffers with the server's accumulated segment,
   * e.g. after returning to a conversation that streamed while away (#1439).
   * @param {string} text @param {string} thinking
   */
  setStreamingState(text, thinking) {
    this.#streamingText = text;
    this.#streamingThinking = thinking;
  }

  /**
   * Handle a WebSocket message if it's message-related.
   * @param {object} msg
   * @param {string|null} currentConvId
   * @returns {boolean} true if handled
   */
  handleMessage(msg, currentConvId) {
    switch (msg.type) {
      case MESSAGE_TYPES.CONV_HISTORY:
        if (msg.conv_id === currentConvId) {
          // Dedupe by row identity and position, not by timestamp string.
          // Live rows carry client-side millisecond ISO strings while
          // archived rows carry server-side microsecond strings (and a
          // different clock source), so Set.has() never matched and a
          // refetched page was prepended as duplicate bubbles (#1823).
          const incoming = (msg.messages || [])
            .filter(
              /** @param {ChatMessage} m */ (m) => m.role !== 'wake_trigger' // synthetic wake prompts are not user messages
            )
            .map(/** @param {ChatMessage} m */ (m) => {
              // Map background_event archive records to a renderable form
              if (m.role === 'background_event') {
                return { role: 'background_event', record: m, timestamp: m.timestamp };
              }
              if (m.role === 'compaction') {
                return {
                  role: 'compaction',
                  content: m.content,
                  record: m.data || m.record || null,
                  timestamp: m.timestamp,
                };
              }
              return m;
            });
          /** @type {ChatMessage[]} */
          const split = [];
          for (const m of incoming) split.push(...this.#splitThinking(m));
          const rendered = this.#mergeToolMessages(split);
          const overlap = this.#findOverlap(rendered);
          let fresh = rendered;
          if (overlap) {
            // The overlapping rows are already on screen, but the archived
            // copies can be richer: user rows carry attachment metadata and
            // tool rows carry details the live echo never had (#2149,
            // #2127). Merge the archived fields into the rows we keep
            // instead of dropping the incoming copies wholesale.
            const tail = rendered.slice(rendered.length - overlap.length);
            const current = [...this.#currentMessages];
            for (let i = 0; i < overlap.length; i++) {
              const idx = overlap.start + i;
              current[idx] = { ...current[idx], ...tail[i] };
            }
            this.#currentMessages = current;
            fresh = rendered.slice(0, rendered.length - overlap.length);
          }
          this.#currentMessages = [...fresh, ...this.#currentMessages];
          this.#hasMore = msg.has_more;
          this.#historyLoadCount++;
        }
        return true;

      case MESSAGE_TYPES.CHUNK:
        if (msg.conv_id === currentConvId) {
          if (msg.thinking) {
            this.#streamingThinking += msg.thinking;
          }
          if (msg.text) {
            this.#streamingText += msg.text;
          }
        }
        return true;

      case MESSAGE_TYPES.TURN_PROVENANCE:
        if (msg.conv_id === currentConvId) {
          this.#streamingProvenance = msg.provenance && typeof msg.provenance === 'object'
            ? { ...msg.provenance }
            : {};
        }
        return true;

      case MESSAGE_TYPES.MESSAGE_COMPLETE:
        if (msg.conv_id === currentConvId) {
          const thinking = msg.thinking || this.#streamingThinking || '';
          /** @type {ChatMessage} */
          const complete = {
            role: msg.role || 'assistant',
            content: msg.text,
            provenance: msg.provenance || { ...this.#streamingProvenance },
            timestamp: new Date().toISOString(),
            usage: msg.usage || null,
            last_call: msg.last_call || null,
          };
          if (msg.citations?.length) complete.citations = msg.citations;
          if (thinking) complete.thinking = thinking;
          // A suppressed cross-session wake is forwarded live so an open tab
          // shows it without a reload (#2744). Stamp the same fields the
          // replay path attaches (#2286) — the silent-wake flag plus sender
          // attribution — so chat-message renders the identical
          // "Message from <session>" row instead of nothing.
          if (msg.suppress_user_message) {
            complete.suppress_user_message = true;
            if (msg.source) complete.source = msg.source;
            if (msg.source_conv_id) complete.source_conv_id = msg.source_conv_id;
            if (msg.source_title) complete.source_title = msg.source_title;
          }
          for (const row of this.#splitThinking(complete)) {
            this.#appendMessage(row);
          }
          this.#streamingText = '';
          this.#streamingThinking = '';
          this.#streamingProvenance = {};
        }
        return true;

      case MESSAGE_TYPES.SESSION_NOTE:
        // A passive session note landed without a wake turn (#2213). It is
        // already archived; this frame exists so an open tab shows the peer
        // message now instead of nothing until a history reload. The row is
        // stamped `source` so the transcript can tell a note from speech the
        // user typed, and so turn counting ignores it.
        if (msg.conv_id === currentConvId) {
          this.#appendMessage({
            role: 'user',
            content: msg.content,
            timestamp: msg.timestamp || new Date().toISOString(),
            source: 'session_note',
            source_conv_id: msg.source_conv_id,
            source_title: msg.source_title,
            cross_session: msg.cross_session,
          });
        }
        return true;

      case MESSAGE_TYPES.USER_MESSAGE:
        // Multi-tab sync: add user message if not already present
        // (the originating tab adds it locally before the event arrives).
        //
        // Scan backwards past non-user transport/meta messages
        // (role: 'command' from command_ack, 'system' from compaction, etc.)
        // to find the nearest actual user message before deduping. The
        // previous check only looked at the last message, which doubled
        // the echo whenever command_ack or similar landed in between
        // the optimistic add and this event — see !newsletter / any
        // inline command's double-bubble symptom.
        if (msg.conv_id === currentConvId) {
          const attachments = msg.attachments?.length ? msg.attachments : null;
          let dupeIndex = -1;
          for (let i = this.#currentMessages.length - 1; i >= 0; i--) {
            const m = this.#currentMessages[i];
            if (m.role === 'user') {
              if (m.content === msg.text) dupeIndex = i;
              break;
            }
          }
          if (dupeIndex >= 0) {
            // The optimistic echo usually wins, but it may have been rebuilt
            // from an older copy that lacked the upload metadata (#2149).
            const existing = this.#currentMessages[dupeIndex];
            if (attachments && !existing.attachments?.length) {
              this.#replaceMessage(dupeIndex, { ...existing, attachments });
            }
          } else {
            /** @type {ChatMessage} */
            const row = {
              role: 'user',
              content: msg.text,
              timestamp: new Date().toISOString(),
            };
            if (attachments) row.attachments = attachments;
            this.#appendMessage(row);
          }
        }
        return true;

      case MESSAGE_TYPES.COMMAND_ACK:
        if (msg.conv_id === currentConvId) {
          this.#appendMessage({
            role: 'command',
            content: `Running skill: ${msg.skill}`,
            timestamp: new Date().toISOString(),
          });
        }
        return true;

      case MESSAGE_TYPES.COMPACTION_DONE:
        if (msg.conv_id === currentConvId) {
          // #1005 — the event now carries a success flag; a failed compaction
          // leaves history unchanged, so the old unconditional "compacted"
          // notice was misleading (N → N messages).
          // #1094 — match compaction_display.py wording with elapsed duration
          // and token metrics.
          const failed = msg.success === false;
          let detail;
          if (failed) {
            detail = 'Compaction failed — conversation unchanged';
          } else if (msg.elapsed_sec != null || msg.estimated_tokens_before != null) {
            const elapsed = msg.elapsed_sec || 0;
            const duration = elapsed < 60 ? `${Math.round(elapsed)}s` : `${(elapsed / 60).toFixed(1)}m`;
            let parts = duration;
            if (msg.before_messages && msg.after_messages) {
              parts += `, ${msg.before_messages} → ${msg.after_messages} messages`;
            }
            if (msg.estimated_tokens_before) {
              parts += `, ~${msg.estimated_tokens_before.toLocaleString()} tokens compacted`;
            }
            detail = `Conversation compacted (${parts})`;
          } else {
            detail = `Conversation compacted: ${msg.before_messages} → ${msg.after_messages} messages`;
          }
          this.#appendMessage({
            role: 'compaction',
            content: detail,
            record: {
              before_messages: msg.before_messages,
              after_messages: msg.after_messages,
              estimated_tokens_before: msg.estimated_tokens_before,
              estimated_tokens_after: msg.estimated_tokens_after,
              history_tokens_before: msg.history_tokens_before,
              history_tokens_after: msg.history_tokens_after,
              elapsed_sec: msg.elapsed_sec,
              success: msg.success,
            },
            timestamp: new Date().toISOString(),
          });
        }
        return true;

      case MESSAGE_TYPES.BACKGROUND_EVENT:
        if (msg.conv_id === currentConvId) {
          const record = msg.record || {};
          this.#appendMessage({
            role: 'background_event',
            record,
            content: '',
            timestamp: record.timestamp || new Date().toISOString(),
          });
        }
        return true;

      case MESSAGE_TYPES.ERROR:
        // #2188 — a failed agent turn arrives as an error event tagged
        // kind=turn_error. Render it as a persistent inline error row in
        // the timeline (app.js suppresses the toast for this kind); the
        // same record comes back from history on reload.
        if (msg.kind === 'turn_error' && msg.conv_id === currentConvId) {
          this.#appendMessage({
            role: 'turn_error',
            content: msg.message || '',
            timestamp: new Date().toISOString(),
          });
          return true;
        }
        return false;

      default:
        return false;
    }
  }

  /**
   * Render thinking as its own transcript row (#1627). The assistant row keeps
   * its text, tool calls, and usage; the thought row takes provenance so the
   * first element of a turn still shows the context capsules.
   * @param {ChatMessage} msg
   * @returns {ChatMessage[]}
   */
  #splitThinking(msg) {
    if (msg.role !== 'assistant' || !(msg.thinking || '').trim()) return [msg];
    /** @type {ChatMessage} */
    const thought = {
      role: 'thinking',
      content: msg.thinking,
      timestamp: msg.timestamp,
    };
    if (msg.provenance) thought.provenance = msg.provenance;
    if (msg.recalled_facts) thought.recalled_facts = msg.recalled_facts;
    const rest = { ...msg };
    delete rest.thinking;
    delete rest.provenance;
    delete rest.recalled_facts;
    return [thought, rest];
  }

  /**
   * Identity for history dedupe: role + stable tool id + content.
   * Timestamps are deliberately excluded — client milliseconds and server
   * microseconds never compare equal (#1823).
   * @param {ChatMessage} m
   * @returns {string}
   */
  #rowKey(m) {
    return `${m.role}\u0000${m.tool_call_id || ''}\u0000${m.content || ''}`;
  }

  /**
   * Longest suffix of `rendered` already present as a contiguous run in the
   * current transcript. A refetched page repeats the newest archived rows at
   * its tail; removing that suffix before prepending avoids duplicate
   * bubbles. The run must reach the end of the current list or include a
   * stable tool id, so an older page whose last row merely repeats an earlier
   * message is not dropped (#1823).
   * @param {ChatMessage[]} rendered
   * @returns {{start: number, length: number}|null} match in currentMessages
   */
  #findOverlap(rendered) {
    const current = this.#currentMessages;
    if (!rendered.length || !current.length) return null;
    const renderedKeys = rendered.map((m) => this.#rowKey(m));
    const currentKeys = current.map((m) => this.#rowKey(m));
    const max = Math.min(renderedKeys.length, currentKeys.length);
    for (let k = max; k > 0; k -= 1) {
      const suffixStart = renderedKeys.length - k;
      for (let start = 0; start + k <= currentKeys.length; start += 1) {
        let i = 0;
        while (i < k && renderedKeys[suffixStart + i] === currentKeys[start + i]) i += 1;
        if (i !== k) continue;
        const endsAtCurrent = start + k === currentKeys.length;
        const hasStableId = rendered.slice(suffixStart).some((m) => Boolean(m.tool_call_id));
        if (endsAtCurrent || hasStableId) return { start, length: k };
      }
    }
    return null;
  }

  /**
   * Merge adjacent assistant+tool_calls and tool-result messages from history
   * into combined tool messages, so they render as single rows.
   * @param {ChatMessage[]} messages
   * @returns {ChatMessage[]}
   */
  #mergeToolMessages(messages) {
    /** @type {ChatMessage[]} */
    const merged = [];
    for (let i = 0; i < messages.length; i++) {
      const msg = messages[i];

      // Assistant message with tool_calls — look ahead for matching tool results
      if (msg.role === 'assistant' && msg.tool_calls?.length) {
        // If there's text content, emit it as a plain assistant message
        if (msg.content) {
          merged.push({ ...msg, tool_calls: undefined });
        }
        // For each tool call, try to find its result in the following messages
        for (const tc of msg.tool_calls) {
          const toolName = tc.function?.name || 'tool';
          const tcId = tc.id;
          let command = '';
          if (toolName === 'shell') {
            try {
              const args = typeof tc.function?.arguments === 'string'
                ? JSON.parse(tc.function.arguments) : tc.function?.arguments;
              if (typeof args?.command === 'string') command = args.command;
            } catch {
              // Older or malformed arguments must not prevent rendering results.
            }
          }
          // Look ahead for matching tool result
          let resultContent = '';
          let resultShortText = '';
          /** @type {object|null} */
          let resultDetails = null;
          /** @type {object[]|null} */
          let resultLinks = null;
          /** @type {object[]|null} */
          let resultMedia = null;
          /** @type {object|null} */
          let resultWidget = null;
          let resultSubmitted = false;
          /** @type {object|null} */
          let resultResponse = null;
          let resultIsError = false;
          let resultTimedOut = false;
          /** @type {number|null} */
          let resultTimeoutSec = null;
          for (let j = i + 1; j < messages.length; j++) {
            if (messages[j].role === 'tool' && messages[j].tool_call_id === tcId) {
              resultContent = messages[j].content || '';
              resultShortText = messages[j].display_short_text || '';
              resultDetails = messages[j].details || null;
              resultLinks = messages[j].links || null;
              resultMedia = messages[j].media || null;
              resultWidget = messages[j].widget || null;
              resultSubmitted = !!messages[j].submitted;
              resultResponse = messages[j].response || null;
              resultIsError = !!messages[j].is_error;
              resultTimedOut = !!messages[j].timed_out;
              resultTimeoutSec = messages[j].timeout_sec ?? null;
              messages[j]._merged = true; // mark as consumed
              break;
            }
          }
          merged.push({
            role: 'tool',
            tool_call_id: tcId,
            tool: toolName,
            command,
            content: resultContent,
            display_short_text: resultShortText,
            details: resultDetails,
            links: resultLinks,
            media: resultMedia,
            widget: resultWidget,
            submitted: resultSubmitted,
            response: resultResponse,
            is_error: resultIsError,
            timed_out: resultTimedOut,
            timeout_sec: resultTimeoutSec,
            timestamp: msg.timestamp,
          });
        }
        continue;
      }

      // Skip tool results that were already merged
      if (msg._merged) continue;

      merged.push(msg);
    }
    return merged;
  }
}
