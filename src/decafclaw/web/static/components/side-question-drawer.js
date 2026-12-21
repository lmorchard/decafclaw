import { LitElement, html, nothing } from 'lit';
import { unsafeHTML } from 'lit/directives/unsafe-html.js';
import { renderMarkdown } from '../lib/markdown.js';
import { DefaultService } from '../lib/api-client/index.js';
import { BoundedMap } from '../lib/bounded-map.js';

function sideQuestionUrl(convId) {
  return `/api/conversations/${encodeURIComponent(convId)}/side-question`;
}


/**
 * Side Question Drawer (issue #1141).
 *
 * Out-of-band ephemeral explanation thread against the current conversation snapshot.
 * Strips tools, does not touch conversation history or agent loop state, and allows
 * copying explanations into the main chat composer without auto-submitting.
 */
export class SideQuestionDrawer extends LitElement {
  static properties = {
    open: { type: Boolean, reflect: true },
    convId: { type: String, attribute: 'conv-id' },
    _thread: { state: true },
    _generating: { state: true },
    _streamingText: { state: true },
    _error: { state: true },
    _statusFeedback: { state: true },
    _spawning: { state: true },
  };

  createRenderRoot() {
    return this;
  }

  constructor() {
    super();
    this.open = false;
    this.convId = '';
    /** @type {Array<{role: 'user'|'assistant', content: string}>} */
    this._thread = [];
    this._generating = false;
    this._streamingText = '';
    this._error = '';
    this._statusFeedback = '';
    this._spawning = false;
    /** @type {AbortController|null} */
    this._abortController = null;
    /**
     * Bounded (#2708): past MAX_RETAINED_CONVS conversations the
     * least-recently-used thread is evicted; the active conversation is
     * pinned so it never loses its exchange history.
     * @type {BoundedMap}
     */
    this._threadsByConv = new BoundedMap();
    this._currentRequestId = 0;
    this._activeGeneratingConvId = '';
    /**
     * ConversationStore wired by app.js (setupSideQuestion); used to spawn a
     * new conversation from a side exchange (#2196). Not a reactive property:
     * it is a service reference, like the stores on the other components.
     * @type {any}
     */
    this.store = null;
  }

  connectedCallback() {
    super.connectedCallback();
    this.setAttribute('role', 'region');
    this.setAttribute('aria-label', 'Side question explanation drawer');
  }

  updated(changedProperties) {
    super.updated(changedProperties);
    if (changedProperties.has('convId')) {
      const prev = changedProperties.get('convId');
      if (prev && prev !== this.convId) {
        if (this._generating) {
          this.stopGeneration();
        }
        this._threadsByConv.set(prev, this._thread);
        // Switching away releases the pin (#2708); the conversation being
        // entered is pinned below so eviction never takes its thread.
        this._threadsByConv.unpin(prev);
      }
      if (this.convId) this._threadsByConv.pin(this.convId);
      this._thread = this._threadsByConv.get(this.convId) || [];
      this._error = '';
      this._streamingText = '';
    }
  }

  openDrawer() {
    this.open = true;
    setTimeout(() => {
      const ta = this.querySelector('textarea');
      if (ta) ta.focus();
    }, 50);
  }

  closeDrawer() {
    this.open = false;
  }

  toggle() {
    if (this.open) {
      this.closeDrawer();
    } else {
      this.openDrawer();
    }
  }

  clearThread() {
    this._thread = [];
    if (this.convId) {
      this._threadsByConv.set(this.convId, []);
    }
    this._error = '';
    this._streamingText = '';
  }

  /**
   * @param {string} text
   */
  async sendQuestion(text) {
    const question = (text || '').trim();
    if (!question || this._generating) return;

    const convId = this.convId || this.#resolveActiveConvId();
    if (!convId) {
      this._error = 'No active conversation selected.';
      return;
    }

    const sideHistory = this._thread.map(m => ({
      role: m.role,
      content: m.content,
    }));

    const targetConvId = convId;
    // Pin the conversation being answered (#2708): it is the active one even
    // when reached through the #resolveActiveConvId fallback, and eviction
    // must never take its thread mid-generation.
    this._threadsByConv.pin(targetConvId);
    const reqId = ++this._currentRequestId;
    this._activeGeneratingConvId = targetConvId;

    let targetThread = [...this._thread, { role: /** @type {const} */ ('user'), content: question }];
    this._thread = targetThread;
    this._generating = true;
    this._streamingText = '';
    this._error = '';
    this._statusFeedback = '';
    this._abortController = new AbortController();

    const textarea = this.querySelector('textarea');
    if (textarea) textarea.value = '';

    this.#scrollToBottom();

    try {
      const url = sideQuestionUrl(targetConvId);
      const resp = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          question,
          side_history: sideHistory,
        }),
        signal: this._abortController.signal,
      });

      if (!resp.ok) {
        let errMessage = `Request failed (${resp.status})`;
        try {
          const errData = await resp.json();
          if (errData?.error) errMessage = errData.error;
        } catch {
          // Keep default message
        }
        throw new Error(errMessage);
      }

      if (!resp.body) {
        throw new Error('Response has no stream body');
      }

      const reader = resp.body.getReader();
      const signal = this._abortController.signal;
      const abortHandler = () => {
        reader.cancel().catch(() => {});
      };
      signal.addEventListener('abort', abortHandler, { once: true });
      const decoder = new TextDecoder();
      let buffer = '';
      let fullAssistantText = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        let currentEvent = '';
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed) continue;
          if (trimmed.startsWith('event:')) {
            currentEvent = trimmed.slice(6).trim();
          } else if (trimmed.startsWith('data:')) {
            const dataStr = trimmed.slice(5).trim();
            try {
              const data = JSON.parse(dataStr);
              const eventType = data.type || currentEvent;
              if (eventType === 'chunk') {
                const chunkText = data.text || '';
                fullAssistantText += chunkText;
                if (this._currentRequestId === reqId) {
                  this._streamingText = fullAssistantText;
                  this.#scrollToBottom();
                }
              } else if (eventType === 'done') {
                if (data.text) fullAssistantText = data.text;
              } else if (eventType === 'error') {
                if (this._currentRequestId === reqId) {
                  this._error = data.error || 'Side question failed';
                }
              }
            } catch {
              // Ignore non-json lines
            }
          }
        }
      }
      signal.removeEventListener('abort', abortHandler);
      if (signal.aborted) {
        throw new DOMException('The operation was aborted', 'AbortError');
      }

      if (fullAssistantText.trim()) {
        targetThread = [...targetThread, { role: /** @type {const} */ ('assistant'), content: fullAssistantText.trim() }];
        if (this._currentRequestId === reqId) {
          this._thread = targetThread;
        }
      }
      if (this._currentRequestId === reqId) {
        this._streamingText = '';
      }
    } catch (err) {
      if (/** @type {any} */ (err).name === 'AbortError') {
        if (this._streamingText.trim()) {
          targetThread = [
            ...targetThread,
            { role: /** @type {const} */ ('assistant'), content: this._streamingText.trim() + ' [cancelled]' },
          ];
          if (this._currentRequestId === reqId) {
            this._thread = targetThread;
          }
        }
        if (this._currentRequestId === reqId) {
          this._streamingText = '';
        }
      } else if (this._currentRequestId === reqId) {
        this._error = /** @type {Error} */ (err).message || 'Request failed';
      }
    } finally {
      this._threadsByConv.set(targetConvId, targetThread);
      if (this._currentRequestId === reqId) {
        this._generating = false;
        this._abortController = null;
        this._activeGeneratingConvId = '';
        this.#scrollToBottom();
      }
    }
  }

  stopGeneration(convIdToCancel = null) {
    if (this._abortController) {
      this._abortController.abort();
    }
    const convId = convIdToCancel || this._activeGeneratingConvId || this.convId || this.#resolveActiveConvId();
    if (convId) {
      DefaultService.handleCancelSideQuestionApiConversationsIdSideQuestionCancelPost(convId).catch(() => {});
    }
  }

  /**
   * Copy the explanation text to the main chat composer without auto-submitting (criterion C5).
   * @param {string} text
   */
  sendToMain(text) {
    if (!text) return;
    const chatInput = /** @type {any} */ (document.querySelector('chat-input'));
    if (chatInput && typeof chatInput.setText === 'function') {
      chatInput.setText(text);
    }
    this.dispatchEvent(
      new CustomEvent('send-to-main', {
        bubbles: true,
        composed: true,
        detail: { text },
      })
    );
    this._statusFeedback = 'Copied to chat composer!';
    setTimeout(() => {
      this._statusFeedback = '';
    }, 2000);
  }

  /**
   * Start a new top-level conversation seeded with this side thread
   * (#2196, #2318): every exchange up to and including the given answer,
   * plus a provenance note citing the parent conversation with a visible
   * return link. The store (wired by app.js) creates and selects the new
   * conversation; nothing is copied from the parent beyond the side thread
   * itself.
   * @param {string} answer the assistant answer the user clicked
   * @param {number} messageIndex index of that answer in the side thread
   */
  async startNewConversation(answer, messageIndex) {
    if (this._spawning) return;
    const question = this.#questionBefore(messageIndex);
    if (!question) {
      this._error = 'No question to seed the new conversation.';
      return;
    }
    const parentConvId = this.convId || this.#resolveActiveConvId();
    if (!parentConvId) {
      this._error = 'No active conversation selected.';
      return;
    }
    if (typeof this.store?.spawnFromSideQuestion !== 'function') {
      this._error = 'Conversation store is unavailable.';
      return;
    }
    // Seed the whole thread up to the clicked answer (#2318), not just the
    // last exchange: earlier side questions are part of the context the
    // user is promoting.
    const sideHistory = this._thread
      .slice(0, messageIndex + 1)
      .map((m) => ({ role: m.role, content: m.content }));
    this._spawning = true;
    this._error = '';
    this._statusFeedback = 'Starting new conversation…';
    let conv = null;
    try {
      conv = await this.store.spawnFromSideQuestion({ parentConvId, question, answer: answer || '', sideHistory });
    } catch (err) {
      // The store toasts API failures and returns null; a thrown error is
      // unexpected, so log it and fall through to the failure feedback.
      console.error('Failed to spawn conversation:', err);
      conv = null;
    } finally {
      this._spawning = false;
    }
    if (conv) {
      this._statusFeedback = 'New conversation started!';
      setTimeout(() => {
        this._statusFeedback = '';
      }, 2000);
    } else {
      // The store already toasts the failure reason.
      this._statusFeedback = '';
    }
  }

  /**
   * The most recent non-empty user question before `messageIndex` — the
   * question the assistant message at that index answered.
   * @param {number} messageIndex
   * @returns {string}
   */
  #questionBefore(messageIndex) {
    for (let i = Math.min(messageIndex, this._thread.length) - 1; i >= 0; i--) {
      const msg = this._thread[i];
      if (msg.role === 'user' && (msg.content || '').trim()) return msg.content.trim();
    }
    return '';
  }

  #resolveActiveConvId() {
    const chatView = /** @type {any} */ (document.querySelector('chat-view'));
    if (chatView?._convId) return chatView._convId;
    const sidebar = /** @type {any} */ (document.querySelector('conversation-sidebar'));
    // The sidebar no longer mirrors the selection into local state (#1408);
    // its store is the source of truth.
    if (sidebar?.store?.currentConvId) return sidebar.store.currentConvId;
    return '';
  }

  #scrollToBottom() {
    setTimeout(() => {
      const body = this.querySelector('.drawer-body');
      if (body) body.scrollTop = body.scrollHeight;
    }, 20);
  }

  #handleKeydown(e) {
    // A composing IME (Gboard Rambler dictation, CJK conversion) owns Enter:
    // it accepts the composition, not the composer. keyCode 229 is the
    // legacy Process-key signal for the same state (#2567).
    if (e.isComposing || e.keyCode === 229) return;

    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      const ta = this.querySelector('textarea');
      if (ta && ta.value.trim()) {
        this.sendQuestion(ta.value);
      }
    }
  }

  #handleAskClick() {
    const ta = this.querySelector('textarea');
    if (ta && ta.value.trim()) {
      this.sendQuestion(ta.value);
    }
  }

  render() {
    if (!this.open) return nothing;

    return html`
      <div class="drawer-header dc-overlay-header">
        <div class="drawer-title">
          <span>&#x2753; Side Question</span>
          <span class="drawer-badge">explanation only</span>
        </div>
        <div class="drawer-header-actions">
          ${this._statusFeedback ? html`<small class="drawer-feedback">${this._statusFeedback}</small>` : nothing}
          ${this._thread.length > 0 ? html`
            <button
              type="button"
              class="drawer-clear-btn"
              ?disabled=${this._generating}
              @click=${() => this.clearThread()}
              title="Clear thread"
              aria-label="Clear thread"
            >Clear</button>
          ` : nothing}
          <button
            type="button"
            class="dc-overlay-close-x"
            @click=${() => this.closeDrawer()}
            title="Close drawer"
            aria-label="Close drawer"
          >&times;</button>
        </div>
      </div>

      <div class="drawer-body">
        ${this._thread.length === 0 && !this._generating ? html`
          <div class="empty-hint">
            Ask questions about ongoing tasks, tool outputs, or code explanations without interrupting or steering the main agent.
          </div>
        ` : nothing}

        ${this._thread.map((msg, msgIndex) => html`
          ${msg.role === 'user' ? html`
            <div class="side-user-msg">${msg.content}</div>
          ` : html`
            <div class="side-assistant-msg">
              <div class="side-content">${unsafeHTML(renderMarkdown(msg.content))}</div>
              <div class="side-actions">
                <button
                  type="button"
                  class="send-to-main-btn outline"
                  @click=${() => this.sendToMain(msg.content)}
                  title="Copy to main chat composer"
                  aria-label="Send to main conversation"
                >&#x21B3; Send to main conversation</button>
                <button
                  type="button"
                  class="spawn-conversation-btn outline"
                  ?disabled=${this._spawning}
                  @click=${() => this.startNewConversation(msg.content, msgIndex)}
                  title="Start a new conversation seeded with this exchange"
                  aria-label="Start new conversation from this side exchange"
                >&#x2197; Start new conversation</button>
              </div>
            </div>
          `}
        `)}

        ${this._streamingText ? html`
          <div class="side-assistant-msg streaming">
            <div class="side-content">${unsafeHTML(renderMarkdown(this._streamingText))}</div>
          </div>
        ` : nothing}

        ${this._generating && !this._streamingText ? html`
          <div class="side-assistant-msg thinking">
            <small>Thinking...</small>
          </div>
        ` : nothing}

        ${this._error ? html`
          <div class="side-error">${this._error}</div>
        ` : nothing}
      </div>

      <div class="drawer-footer">
        <textarea
          placeholder="Ask an explanation question..."
          rows="2"
          ?disabled=${this._generating}
          @keydown=${this.#handleKeydown}
        ></textarea>
        <div class="drawer-footer-actions">
          ${this._generating ? html`
            <button
              type="button"
              class="stop-btn"
              @click=${() => this.stopGeneration()}
              aria-label="Stop generation"
            >&#9632; Stop</button>
          ` : nothing}
          <button
            type="button"
            class="ask-btn"
            ?disabled=${this._generating}
            @click=${this.#handleAskClick}
            aria-label="Ask side question"
          >Ask</button>
        </div>
      </div>
    `;
  }
}

customElements.define('side-question-drawer', SideQuestionDrawer);
