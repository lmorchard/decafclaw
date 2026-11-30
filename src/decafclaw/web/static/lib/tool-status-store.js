/**
 * @typedef {import('./conversation-store.js').ChatMessage} ChatMessage
 * @typedef {import('./conversation-store.js').PendingConfirm} PendingConfirm
 * @typedef {import('./websocket-client.js').WebSocketClient} WebSocketClient
 * @typedef {import('./message-store.js').MessageStore} MessageStore
 */

import { MESSAGE_TYPES } from './message-types.js';

/**
 * Sub-store managing tool execution status and confirmation requests.
 */
export class ToolStatusStore {
  /** @type {Map<string, string>} tool_call_id → status text */
  #activeTools = new Map();
  /** @type {PendingConfirm[]} */
  #pendingConfirms = [];
  /** @type {() => void} */
  #onChange;
  /** @type {WebSocketClient} */
  #ws;
  /** @type {MessageStore} */
  #messageStore;

  /**
   * @param {() => void} onChange
   * @param {WebSocketClient} ws
   * @param {MessageStore} messageStore
   */
  constructor(onChange, ws, messageStore) {
    this.#onChange = onChange;
    this.#ws = ws;
    this.#messageStore = messageStore;
  }

  // -- Getters ----------------------------------------------------------------

  /** @returns {string|null} Combined status of all active tools, or null if idle. */
  get toolStatus() {
    if (this.#activeTools.size === 0) return null;
    return [...this.#activeTools.values()].join(' | ');
  }
  /** @returns {PendingConfirm[]} */
  get pendingConfirms() { return this.#pendingConfirms; }

  // -- Mutations --------------------------------------------------------------

  /** Reset state when switching conversations. */
  clear() {
    this.#activeTools.clear();
    this.#pendingConfirms = [];
  }

  clearToolStatus() {
    this.#activeTools.clear();
  }

  /**
   * @param {string} contextId
   * @param {string} tool
   * @param {string} toolCallId
   * @param {boolean} approved
   * @param {object} [extra]
   */
  respondToConfirm(contextId, tool, toolCallId = '', approved = false, extra = {}) {
    // Find the confirm to get its confirmation_id and conv_id
    const confirm = this.#pendingConfirms.find(c => {
      if (toolCallId) return c.tool_call_id === toolCallId;
      return c.context_id === contextId && c.tool === tool;
    });

    this.#ws.send({
      type: MESSAGE_TYPES.CONFIRM_RESPONSE,
      context_id: contextId,
      tool,
      approved,
      // Include confirmation_id and conv_id for manager-based routing
      ...(confirm?.confirmation_id ? { confirmation_id: confirm.confirmation_id } : {}),
      ...(confirm?.conv_id ? { conv_id: confirm.conv_id } : {}),
      ...(toolCallId ? { tool_call_id: toolCallId } : {}),
      ...extra,
    });
    // Remove only this specific confirm
    if (confirm?.confirmation_id) {
      this.#pendingConfirms = this.#pendingConfirms.filter(c => c.confirmation_id !== confirm.confirmation_id);
    } else if (toolCallId) {
      this.#pendingConfirms = this.#pendingConfirms.filter(c => c.tool_call_id !== toolCallId);
    } else {
      this.#pendingConfirms = this.#pendingConfirms.filter(c => !(c.context_id === contextId && c.tool === tool));
    }
    this.#onChange();
  }

  /**
   * Send a widget_response for an input widget submission. Looks up
   * the matching confirmation_id from pendingConfirms (seeded by the
   * confirmation_request event fired when the agent paused).
   * @param {string} toolCallId
   * @param {object} data
   */
  respondToWidget(toolCallId = '', data = {}) {
    const confirm = this.#pendingConfirms.find(
      c => c.tool_call_id === toolCallId);
    if (!confirm?.confirmation_id || !confirm?.conv_id) {
      console.warn(
        '[widget] respondToWidget: no pending widget confirm for',
        toolCallId);
      return;
    }
    this.#ws.send({
      type: MESSAGE_TYPES.WIDGET_RESPONSE,
      conv_id: confirm.conv_id,
      confirmation_id: confirm.confirmation_id,
      tool_call_id: toolCallId,
      data,
    });
    // Flip the local widget to its post-submit state immediately. The
    // backend will broadcast confirmation_response which the
    // CONFIRMATION_RESPONSE handler uses to flip OTHER tabs (their
    // pendingConfirms still has this entry). On this tab the broadcast
    // lookup misses (we pop below), so without this direct call the
    // submitting widget would stay live until reload.
    this.#messageStore.markToolWidgetSubmitted(toolCallId, data);
    this.#pendingConfirms = this.#pendingConfirms.filter(
      c => c.confirmation_id !== confirm.confirmation_id);
    this.#onChange();
  }

  /**
   * Handle a WebSocket message if it's tool-related.
   * @param {object} msg
   * @param {string|null} currentConvId
   * @returns {boolean} true if handled
   */
  handleMessage(msg, currentConvId) {
    switch (msg.type) {
      case MESSAGE_TYPES.TOOL_START: {
        const tcId = msg.tool_call_id || '';
        this.#activeTools.set(tcId, `Running ${msg.tool}...`);
        if (msg.conv_id === currentConvId) {
          this.#messageStore.pushMessage({
            role: 'tool_call',
            content: msg.command ? `Running ${msg.tool}: ${msg.command}` : `Running ${msg.tool}...`,
            command: msg.command || '',
            tool: msg.tool,
            tool_call_id: tcId,
            timestamp: new Date().toISOString(),
          });
        }
        return true;
      }

      case MESSAGE_TYPES.TOOL_STATUS: {
        const tcId = msg.tool_call_id || '';
        this.#activeTools.set(tcId, `${msg.tool}: ${msg.message}`);
        if (msg.conv_id === currentConvId) {
          this.#messageStore.updateToolCall(tcId, `${msg.tool}: ${msg.message}`);
        }
        return true;
      }

      case MESSAGE_TYPES.TOOL_END: {
        const tcId = msg.tool_call_id || '';
        this.#activeTools.delete(tcId);
        if (msg.conv_id === currentConvId) {
          this.#messageStore.replaceToolCall(tcId, {
            role: 'tool',
            tool_call_id: tcId,
            content: msg.result_text || '',
            tool: msg.tool,
            display_short_text: msg.display_short_text || '',
            details: msg.details || null,
            links: msg.links || null,
            media: msg.media || null,
            widget: msg.widget || null,
            is_error: Boolean(msg.is_error),
            timed_out: Boolean(msg.timed_out),
            timeout_sec: msg.timeout_sec ?? null,
            timestamp: new Date().toISOString(),
          });
        }
        return true;
      }

      case MESSAGE_TYPES.CONFIRM_REQUEST: {
        // Only show confirmations for the active conversation (#235)
        if (msg.conv_id && msg.conv_id !== currentConvId) return true;
        // Deduplicate by confirmation_id (can arrive via both conv_history and live event)
        const cid = msg.confirmation_id || '';
        if (cid && this.#pendingConfirms.some(c => c.confirmation_id === cid)) {
          return true; // already have this one
        }
        this.#pendingConfirms = [...this.#pendingConfirms, {
          context_id: msg.context_id || '',
          confirmation_id: msg.confirmation_id || '',
          conv_id: msg.conv_id || '',
          tool: msg.tool || '',
          tool_call_id: msg.tool_call_id || '',
          command: msg.command || '',
          suggested_pattern: msg.suggested_pattern || '',
          decline_reason: msg.decline_reason || msg.action_data?.decline_reason || msg.action_data?.reason || '',
          reason: msg.reason || msg.action_data?.reason || msg.decline_reason || msg.action_data?.decline_reason || '',
          message: msg.message || '',
          approve_label: msg.approve_label || '',
          deny_label: msg.deny_label || '',
          action_type: msg.action_type || '',
          action_data: msg.action_data || {},
          timeout: msg.timeout != null ? msg.timeout : null,
          timestamp: msg.timestamp || new Date().toISOString(),
        }];
        if (typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'granted') {
          try {
            const title = msg.tool ? `DecafClaw: Approval for ${msg.tool}` : 'DecafClaw: Approval needed';
            const notif = new Notification(title, {
              body: msg.message || msg.command || 'Approval requested by agent.',
              icon: '/static/icons/favicon-128.png',
            });
            notif.onclick = () => {
              window.focus();
              notif.close();
            };
          } catch (_) {
            // Best-effort notification
          }
        }
        return true;
      }

      case MESSAGE_TYPES.CONFIRMATION_RESPONSE: {
        // Multi-tab sync: remove the resolved confirmation widget.
        // For widget responses, also flip the matching tool message to
        // submitted + carry the response data so the widget UI
        // transitions even on tabs other than the one that submitted.
        const resolvedId = msg.confirmation_id || '';
        if (resolvedId) {
          const resolved = this.#pendingConfirms.find(
            c => c.confirmation_id === resolvedId);
          if (resolved?.action_type === 'widget_response'
              && resolved.tool_call_id) {
            // The response event is the submit signal — empty data
            // still means the widget was submitted (tabs need to
            // transition to the post-submit state).
            this.#messageStore.markToolWidgetSubmitted(
              resolved.tool_call_id, msg.data || {});
          }
          this.#pendingConfirms = this.#pendingConfirms.filter(
            c => c.confirmation_id !== resolvedId);
        }
        return true;
      }

      case MESSAGE_TYPES.SHELL_APPROVAL:
        if (msg.conv_id === currentConvId) {
          const statusLabel = msg.approved ? 'ALLOWED' : 'DECLINED';
          const detail = `Risk: ${msg.risk}\nReason: ${msg.reason}`;
          this.#messageStore.pushMessage({
            role: 'shell_approval',
            tool: `shell auto-approval: ${statusLabel}`,
            content: `Command: ${msg.command}\n${detail}`,
            timestamp: new Date().toISOString(),
          });
        }
        return true;

      case MESSAGE_TYPES.REFLECTION_RESULT:
        if (msg.conv_id === currentConvId) {
          const passed = msg.passed;
          const critique = msg.critique || '';
          const raw = msg.raw_response || '';
          const retryNum = msg.retry_number || 0;
          const detail = raw || critique || (passed ? 'Response passed evaluation' : 'No details');
          this.#messageStore.pushMessage({
            role: 'reflection',
            tool: passed ? 'reflection: PASS' : `reflection: retry ${retryNum}`,
            content: detail,
            timestamp: new Date().toISOString(),
          });
        }
        return true;

      default:
        return false;
    }
  }
}
