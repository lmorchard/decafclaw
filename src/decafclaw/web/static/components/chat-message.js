import { LitElement, html, nothing } from 'lit';
import { formatTime } from '../lib/utils.js';
import './messages/user-message.js';
import './messages/assistant-message.js';
import './messages/tool-message.js';
import './messages/tool-call-message.js';
import './messages/thinking-message.js';

export class ChatMessage extends LitElement {
  static properties = {
    role: { type: String },
    content: { type: String },
    provenance: { type: Object, attribute: false },
    streaming: { type: Boolean },
    tool: { type: String },
    command: { type: String },
    display_short_text: { type: String, attribute: false },
    details: { type: Object, attribute: false },
    links: { type: Array, attribute: false },
    /** Render descriptors for media the tool saved in place (#2044) */
    media: { type: Array, attribute: false },
    toolCalls: { type: Array, attribute: false },
    toolCallId: { type: String, attribute: false },
    statusHistory: { type: Array, attribute: false },
    usage: { type: Object, attribute: false },
    /** Last LLM call performance for the turn: {ttft_ms, completion_tps, model} (#2253). */
    lastCall: { type: Object, attribute: false },
    /** Grounded-answer sources for an assistant turn: [{uri, title}] (#2255). */
    citations: { type: Array, attribute: false },
    timestamp: { type: String },
    attachments: { type: Array, attribute: false },
    record: { type: Object, attribute: false },
    widget: { type: Object, attribute: false },
    submitted: { type: Boolean },
    response: { type: Object, attribute: false },
    isError: { type: Boolean, attribute: false },
    timedOut: { type: Boolean, attribute: false },
    timeoutSec: { type: Number, attribute: false },
    failed: { type: Boolean, attribute: false },
    suppressUserMessage: { type: Boolean, attribute: false },
    /** Why a silent wake fired: the hidden wake_trigger row's content, joined
     * onto this row by the server (#2342). */
    wakeTriggerText: { type: String, attribute: false },
    /** Tool calls the silent wake turn ran, when counted (#2342). */
    wakeToolCalls: { type: Number, attribute: false },
    /** Provenance for a runtime-injected peer note (#2213): 'session_note'. */
    source: { type: String, attribute: false },
    sourceConvId: { type: String, attribute: false },
    sourceTitle: { type: String, attribute: false },
    /** Parent conversation id for a side-question spawn provenance note (#2318). */
    parentConvId: { type: String, attribute: false },
    /** Conversation is idle (no turn, no pending confirmation): user rows
     * offer the in-place edit affordance (#2735). chat-view computes it from
     * the store so the button hides the moment a turn starts. */
    canEdit: { type: Boolean, attribute: false },
    /** Internal: this user row is mid-edit (#2735); reactive so opening the
     * editor swaps the bubble for the draft textarea. */
    _editing: { state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.role = 'user';
    this.content = '';
    /** @type {Record<string, object[]>} */
    this.provenance = {};
    this.streaming = false;
    this.tool = '';
    this.command = '';
    this.display_short_text = '';
    /** @type {object|null} */
    this.details = null;
    /** @type {Array|null} */
    this.links = null;
    /** @type {Array<{type: string, filename: string, content_type: string, path: string, size: number}>|null} */
    this.media = null;
    /** @type {Array|null} */
    this.toolCalls = null;
    this.toolCallId = '';
    /** @type {Array<{text: string, timestamp: string}>|null} */
    this.statusHistory = null;
    /** @type {object|null} */
    this.usage = null;
    /** @type {object|null} */
    this.lastCall = null;
    /** @type {Array<{uri: string, title: string}>|null} */
    this.citations = null;
    this.timestamp = '';
    /** @type {Array|null} */
    this.attachments = null;
    /** @type {object|null} */
    this.record = null;
    /** @type {object|null} */
    this.widget = null;
    this.submitted = false;
    /** @type {object|null} */
    this.response = null;
    this.isError = false;
    this.timedOut = false;
    /** @type {number|null} */
    this.timeoutSec = null;
    this.failed = false;
    this.suppressUserMessage = false;
    this.wakeTriggerText = '';
    this.wakeToolCalls = null;
    this.source = '';
    this.sourceConvId = '';
    this.sourceTitle = '';
    this.parentConvId = '';
    this.canEdit = false;
    /** Internal: this user row is mid-edit (#2735). */
    this._editing = false;
  }

  connectedCallback() {
    super.connectedCallback();
    // Input widgets bubble `widget-response` CustomEvents when the user
    // submits. Forward them to the store with our tool_call_id so the
    // store can look up the matching confirmation and send the WS.
    this.addEventListener('widget-response', (ev) => {
      if (this.role !== 'tool' || !this.toolCallId) return;
      const detail = /** @type {CustomEvent} */ (ev).detail || {};
      // Get the store via the chat-view ancestor (keeps chat-message
      // prop-free of the store reference).
      const host = /** @type {any} */ (this.closest('chat-view'));
      const store = host?.store;
      store?.respondToWidget?.(this.toolCallId, detail);
    });
    // In-place edit (#2735): user-message reports the draft decision through
    // bubbling events; this row turns them into a store call (resend) or a
    // plain exit from edit mode (cancel).
    this.addEventListener('message-edit-submit', (ev) => {
      if (this.role !== 'user') return;
      const detail = /** @type {CustomEvent} */ (ev).detail || {};
      const text = typeof detail.text === 'string' ? detail.text : '';
      this._editing = false;
      const host = /** @type {any} */ (this.closest('chat-view'));
      host?.store?.editMessage?.(this.timestamp, text);
    });
    this.addEventListener('message-edit-cancel', () => {
      this._editing = false;
    });
  }

  render() {
    if (this.role === 'background_event') {
      const rec = this.record || {};
      const status = rec.status || 'completed';
      const exitCode = rec.exit_code ?? '';
      const command = rec.command || '';
      const stdoutTail = rec.stdout_tail || '';
      const stderrTail = rec.stderr_tail || '';
      // 'unknown' is a pre-dispatch intent whose outcome was lost to a daemon
      // restart (#2212) — not a failure, so it must not render as ❌.
      const icon = status === 'completed' ? '✅' : status === 'unknown' ? '❓' : '❌';
      const exitLabel = exitCode !== '' ? ` (exit ${exitCode})` : '';
      return html`
        <div class="chat-event background-event">
          <span class="icon">${icon}</span>
          <span class="title">Background job ${status}${exitLabel}</span>
          ${command ? html`<code class="command">${command}</code>` : ''}
          ${stdoutTail ? html`<pre class="stdout">${stdoutTail}</pre>` : ''}
          ${stderrTail ? html`<pre class="stderr">${stderrTail}</pre>` : ''}
        </div>
      `;
    }

    if (this.role === 'command') {
      return html`<tool-message .tool=${this.content} .content=${''} .icon=${'\u{2699}\u{fe0f}'}></tool-message>`;
    }

    if (this.role === 'compaction') {
      const rec = this.record?.data || this.record || {};
      const beforeMsgs = rec.before_messages;
      const afterMsgs = rec.after_messages;
      const beforeTokens = rec.history_tokens_before ?? rec.estimated_tokens_before;
      const afterTokens = rec.history_tokens_after ?? rec.estimated_tokens_after;
      const elapsed = rec.elapsed_sec;
      let tokenReduction = null;
      if (beforeTokens && afterTokens && beforeTokens > afterTokens) {
        tokenReduction = Math.round(((beforeTokens - afterTokens) / beforeTokens) * 100);
      }
      const hasMetrics = beforeMsgs != null || tokenReduction != null || elapsed != null;
      return html`
        <div class="compaction-notice">
          <span class="compaction-icon">📦</span>
          <span class="compaction-text">${this.content}</span>
          ${hasMetrics ? html`
            <div class="compaction-metrics">
              ${beforeMsgs != null && afterMsgs != null ? html`<span class="metric-chip">${beforeMsgs} → ${afterMsgs} msgs</span>` : ''}
              ${tokenReduction != null ? html`<span class="metric-chip">-${tokenReduction}% tokens</span>` : ''}
              ${elapsed != null ? html`<span class="metric-chip">${elapsed}s</span>` : ''}
            </div>
          ` : ''}
        </div>
      `;
    }

    if (this.role === 'cancel_marker') {
      return html`
        <div class="chat-event cancel-marker">
          <span class="icon">🛑</span>
          <span class="title">Turn cancelled</span>
          ${this.content ? html`<span class="detail">${this.content}</span>` : ''}
        </div>
      `;
    }

    if (this.role === 'turn_aborted') {
      return html`
        <div class="chat-event turn-aborted">
          <span class="icon">⚠️</span>
          <span class="title">Turn aborted</span>
          ${this.content ? html`<span class="detail">${this.content}</span>` : ''}
        </div>
      `;
    }

    if (this.role === 'turn_error') {
      // #2188 — persistent inline error for a failed agent turn. The
      // failure message can be long provider JSON, so the body sits in a
      // capped, scrollable box instead of flooding the timeline.
      return html`
        <div class="chat-event turn-error">
          <span class="icon">⛔</span>
          <span class="title">Turn failed</span>
          ${this.content ? html`<pre class="error-body">${this.content}</pre>` : ''}
        </div>
      `;
    }

    if (this.role === 'shell_approval') {
      const isDeclined = this.tool && this.tool.includes('DECLINED');
      const icon = isDeclined ? '\u{1f6d1}' : '\u{1f6e1}\u{fe0f}'; // STOP sign or SHIELD
      return html`<tool-message .tool=${this.tool || 'shell_approval'} .content=${this.content} .icon=${icon}></tool-message>`;
    }

    if (this.role === 'reflection') {
      return html`<tool-message .tool=${this.tool || 'reflection'} .content=${this.content} .icon=${'\u{1f441}'}></tool-message>`;
    }

    if (this.role === 'vault_references') {
      return html`<tool-message .tool=${'vault_references'} .content=${this.content} .icon=${'\u{1f4d6}'}></tool-message>`;
    }

    if (this.role === 'workspace_references') {
      return html`<tool-message .tool=${'workspace_references'} .content=${this.content} .icon=${'📁'}></tool-message>`;
    }

    if (this.role === 'mcp_references') {
      return html`<tool-message .tool=${'mcp_references'} .content=${this.content} .icon=${'🔌'}></tool-message>`;
    }

    if (this.role === 'system' && this.parentConvId) {
      // Spawned from a side question (#2196, #2318): a visible provenance
      // notice with a one-click return path to the parent conversation, so
      // switching into the spawned session never strands the user. The link
      // routes through the shared conversation-link router (app.js selects
      // the parent conversation on a plain click); its href keeps modified
      // clicks working as a deep link.
      return html`
        <div class="chat-event spawn-provenance">
          <span class="icon">↩</span>
          <span class="content">${this.content}</span>
          <a
            class="conversation-link"
            data-conv-id=${this.parentConvId}
            href="?conv=${encodeURIComponent(this.parentConvId)}"
            title="Return to the conversation this one was spawned from"
          >Return to the parent conversation</a>
        </div>
      `;
    }

    if (this.role === 'tool_call') {
      return html`<tool-call-message variant="tool_call" .content=${this.content} .statusHistory=${this.statusHistory}></tool-call-message>`;
    }

    if (this.role === 'tool') {
      return html`<tool-message .tool=${this.tool} .command=${this.command} .content=${this.content} .display_short_text=${this.display_short_text || ''} .details=${this.details} .links=${this.links} .media=${this.media} .statusHistory=${this.statusHistory} .timestamp=${this.timestamp} .widget=${this.widget} .submitted=${this.submitted} .response=${this.response} .isError=${this.isError} .timedOut=${this.timedOut} .timeoutSec=${this.timeoutSec} .toolCallId=${this.toolCallId}></tool-message>`;
    }

    if (this.role === 'thinking') {
      return html`<thinking-message
        .content=${this.content}
        .provenance=${this.provenance}
        .streaming=${this.streaming}
      ></thinking-message>`;
    }

    if (this.role === 'assistant' && this.suppressUserMessage) {
      // A delivered peer message is not housekeeping (#2286). Name the sender
      // and open by default so a user returning to the conversation can see
      // that something arrived; without this the row is indistinguishable from
      // an automated system wake. Genuine silent wakes keep the quiet collapsed
      // chip.
      const peerFrom = this.#peerSourceLabel();
      if (peerFrom) {
        return html`
          <details class="chat-event wake-status peer-wake" open>
            <summary>
              <span class="icon">◇</span>
              <span class="session-note-badge">Message from ${peerFrom}</span>
            </summary>
            ${this.content ? html`<div class="detail">${this.content}</div>` : ''}
          </details>
        `;
      }
      return html`
        <details class="chat-event wake-status">
          <summary>
            <span class="icon">◇</span>
            <span class="title">wake · silent</span>
          </summary>
          ${this.content
            ? html`<div class="detail">${this.content}</div>`
            : this.#wakeMetadata()}
        </details>
      `;
    }

    if (this.role === 'assistant' && this.toolCalls?.length) {
      return html`<tool-call-message
        variant="tool_calls_history"
        .content=${this.content || ''}
        .toolCalls=${this.toolCalls}
      ></tool-call-message>`;
    }

    if (this.role === 'assistant') {
      return html`<div class="message-row assistant-row">
        <assistant-message
          .content=${this.content}
          .provenance=${this.provenance}
          .streaming=${this.streaming}
          .usage=${this.usage}
          .lastCall=${this.lastCall}
          .citations=${this.citations}
          .timestamp=${this.timestamp}
          .isError=${this.isError}
        ></assistant-message>
        ${this.#branchButton()}
      </div>`;
    }

    if (this.source === 'session_note') {
      // A peer session's passive note (#2213). Rendered as a user row —
      // it is a user-role prompt to the model — but labelled with its
      // origin so nobody mistakes it for something they typed, and with
      // the no-turn fact so the silence is explained (#2423).
      const from = this.#peerSourceLabel() || 'another session';
      return html`<div class="message-row user-row session-note-row">
        <div class="session-note-badge">↩ Note from ${from} — no turn started</div>
        <user-message .content=${this.content} .timestamp=${this.timestamp} .attachments=${this.attachments} .failed=${this.failed}></user-message>
      </div>`;
    }

    return html`<div class="message-row user-row">
      <user-message
        .content=${this.content}
        .timestamp=${this.timestamp}
        .attachments=${this.attachments}
        .failed=${this.failed}
        .editing=${this._editing}
      ></user-message>
      <div class="row-actions">
        ${this.#branchButton()}
        ${this.#editButton()}
      </div>
    </div>`;
  }

  /**
   * Sender label for a runtime-injected peer row, or '' when the row has no
   * session-messaging provenance (#2286).
   *
   * Mirrors the note-mode label in the `session_note` branch below so both
   * delivery modes name their origin the same way. The title is preferred
   * because a raw conv id means nothing to a reader; the id is the fallback
   * for a send with no resolvable title.
   * @returns {string}
   */
  #peerSourceLabel() {
    if (!this.sourceConvId) return '';
    return this.sourceTitle
      ? `session “${this.sourceTitle}”`
      : `conversation ${this.sourceConvId}`;
  }

  /**
   * Turn metadata for a silent wake with no delivered text (#2342): why it
   * woke, when, and what it did. The expansion used to be empty whenever the
   * wake produced no text — an accordion that never had contents. Returns
   * nothing when no metadata is available (legacy rows, wakes with no
   * recorded trigger) so the chip keeps its current quiet interior rather
   * than rendering a new empty expansion.
   * @returns {unknown}
   */
  #wakeMetadata() {
    const rows = [];
    if (this.wakeTriggerText) {
      rows.push(html`
        <div class="wake-meta-row">
          <span class="wake-meta-label">why</span>
          <span class="wake-meta-value">${this.wakeTriggerText}</span>
        </div>
      `);
    }
    if (this.timestamp) {
      rows.push(html`
        <div class="wake-meta-row">
          <span class="wake-meta-label">when</span>
          <span class="wake-meta-value">${formatTime(this.timestamp)}</span>
        </div>
      `);
    }
    if (this.wakeToolCalls != null && this.wakeToolCalls > 0) {
      rows.push(html`
        <div class="wake-meta-row">
          <span class="wake-meta-label">did</span>
          <span class="wake-meta-value">${this.wakeToolCalls} tool call${this.wakeToolCalls === 1 ? '' : 's'}</span>
        </div>
      `);
    }
    return rows.length ? html`<div class="wake-meta">${rows}</div>` : nothing;
  }

  /**
   * "Branch from here" (#1581): fork the conversation at this message. Only
   * user and assistant rows anchor a fork; tool rows and event banners are
   * part of a turn, not a boundary. The store is reached through the
   * chat-view ancestor (same pattern as widget responses) so this component
   * stays prop-free.
   * @returns {unknown}
   */
  #branchButton() {
    if (this.role !== 'user' && this.role !== 'assistant') return nothing;
    if (!this.timestamp) return nothing;
    return html`
      <button
        class="branch-btn"
        type="button"
        title="Branch a new conversation from this message"
        @click=${(ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          const host = /** @type {any} */ (this.closest('chat-view'));
          host?.store?.forkConversation?.(this.timestamp);
        }}
      >\u2442 Branch</button>
    `;
  }

  /**
   * "Edit and resend" (#2735): revise this user message in place — the
   * server truncates the archive back to before it and reruns the turn.
   * Only idle user rows offer it: a running turn or a pending confirmation
   * would be truncated out from under, and the server refuses both anyway.
   * The store is reached through the chat-view ancestor (same pattern as
   * Branch and widget responses).
   * @returns {unknown}
   */
  #editButton() {
    if (this.role !== 'user') return nothing;
    if (!this.timestamp) return nothing;
    if (!this.canEdit) return nothing;
    if (this._editing) return nothing;
    return html`
      <button
        class="edit-btn"
        type="button"
        title="Edit and resend this message in place"
        @click=${(ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          this._editing = true;
        }}
      >✎ Edit</button>
    `;
  }
}

customElements.define('chat-message', ChatMessage);
