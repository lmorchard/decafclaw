import { LitElement, html, nothing } from 'lit';

import { buildNativeWorkspaceUrl } from '../../lib/api-client/index.js';
import { copyToClipboard, formatBytes } from '../../lib/utils.js';

import '../widgets/widget-host.js';

/** Tool result message — collapsible row with tool name and truncated preview. */
export class ToolMessage extends LitElement {
  static properties = {
    tool: { type: String },
    command: { type: String },
    content: { type: String },
    icon: { type: String },
    display_short_text: { type: String },
    /** UI-only purpose/approval metadata from ToolResult.details (#1654) */
    details: { type: Object, attribute: false },
    /** In-session file/page links from ToolResult.links (#1829) */
    links: { type: Array, attribute: false },
    /** Render descriptors for media the tool surfaced in place (#2044):
        [{type: 'image'|'audio'|'video'|'file', filename, content_type, path, size}] */
    media: { type: Array, attribute: false },
    /** Array of {text, timestamp} status history entries from the tool_call phase */
    statusHistory: { type: Array, attribute: false },
    /** Optional widget payload: {widget_type, target, data} */
    widget: { type: Object, attribute: false },
    /** True once an input widget has been submitted (live or reloaded) */
    submitted: { type: Boolean },
    /** Response data for a submitted input widget: {selected, ...} */
    response: { type: Object, attribute: false },
    /** Structured failure tag from tool_end/archive (#1569) */
    isError: { type: Boolean, attribute: false },
    toolCallId: { type: String, attribute: false },
    /** Watchdog killed the tool (#1569) */
    timedOut: { type: Boolean, attribute: false },
    /** Watchdog limit in seconds, for the Timed Out pill (#1569) */
    timeoutSec: { type: Number, attribute: false },
    _expanded: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.tool = '';
    this.command = '';
    this.content = '';
    this.icon = '\u{1f527}';
    this.display_short_text = '';
    /** @type {object|null} */
    this.details = null;
    /** @type {Array<{kind: string, path?: string, page?: string, label?: string}>} */
    this.links = [];
    /** @type {Array<{type: string, filename: string, content_type: string, path: string, size: number}>} */
    this.media = [];
    /** @type {Array<{text: string, timestamp: string}>|null} */
    this.statusHistory = null;
    /** @type {{widget_type: string, target: string, data: object}|null} */
    this.widget = null;
    this.submitted = false;
    /** @type {object|null} */
    this.response = null;
    this.isError = false;
    this.toolCallId = '';
    this.timedOut = false;
    /** @type {number|null} */
    this.timeoutSec = null;
    this._expanded = false;
    // Tracks whether we've auto-expanded for this widget yet, so user
    // collapse choices aren't overridden on re-render.
    this._autoExpanded = false;
    // Separate flag so a failure flag arriving later (live tool_end) still
    // auto-expands even after the widget already did.
    this._autoExpandedFailure = false;
  }

  /** @param {Map<string, any>} changed */
  willUpdate(changed) {
    // Auto-expand on the first render that has a widget present — so
    // input widgets are visible without requiring a click. User can
    // still collapse afterward.
    if (changed.has('widget') && this.widget && !this._autoExpanded) {
      this._expanded = true;
      this._autoExpanded = true;
    }
    // Failures are loud: expose the error text without a click (#1569).
    const failed = this.timedOut || this.isError;
    if (failed && (changed.has('isError') || changed.has('timedOut')) && !this._autoExpandedFailure) {
      this._expanded = true;
      this._autoExpandedFailure = true;
    }
  }

  #toggleExpand() {
    this._expanded = !this._expanded;
  }

  /** @param {string} content */
  #truncate(content, maxLen = 100) {
    if (!content || content.length <= maxLen) return content;
    return content.substring(0, maxLen) + '...';
  }

  /** @param {string} isoStr */
  #formatTime(isoStr) {
    try {
      const d = new Date(isoStr);
      return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    } catch {
      return '';
    }
  }

  #copyRaw(event) {
    event.preventDefault();
    event.stopPropagation();
    const btn = event.currentTarget;
    copyToClipboard(this.content || '').then(() => {
      btn.textContent = 'Copied!';
      setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
    }).catch(() => {
      btn.textContent = 'Copy failed';
      setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
    });
  }

  #linkHref(link) {
    if (link.kind === 'vault') {
      return '/vault/' + String(link.page || '').split('/').map(encodeURIComponent).join('/');
    }
    return buildNativeWorkspaceUrl(link.path || '', 'raw');
  }

  /** URL for opening a workspace file in the Files-tab editor. */
  #fileViewHref(path) {
    const params = new URLSearchParams(location.search);
    params.delete('vault');
    params.delete('schedule');
    params.set('file', path);
    return '?' + params.toString();
  }

  /** Open a media item in the Files-tab editor without a full page load. */
  #openFile(event, path) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    this.dispatchEvent(new CustomEvent('file-open', {
      detail: { path },
      bubbles: true,
      composed: true,
    }));
  }

  /**
   * Render one in-place media descriptor (#2044). Images, audio, and video
   * embed; everything else is a download row naming the file and its size.
   * Every item also gets a view link into the workspace file editor and a
   * download link to the raw workspace route.
   * @param {{type: string, filename: string, content_type: string, path: string, size: number}} item
   */
  #renderMedia(item) {
    const path = item.path || '';
    const url = buildNativeWorkspaceUrl(path);
    const view = html`
      <a
        class="tool-media-view"
        href=${this.#fileViewHref(path)}
        data-workspace-path=${path}
        @click=${(/** @type {MouseEvent} */ event) => this.#openFile(event, path)}
      >View</a>
    `;
    const download = html`
      <a class="tool-media-download" href=${url} download=${item.filename} target="_blank" rel="noopener noreferrer">
        Download${item.size != null ? html` <span class="tool-media-file-size">${formatBytes(item.size)}</span>` : nothing}
      </a>
    `;
    const actions = html`<div class="tool-media-actions">${view}${download}</div>`;

    if (item.type === 'image') {
      return html`
        <div class="tool-media-item">
          <a class="tool-media-image-link" href=${url} target="_blank" rel="noopener noreferrer">
            <img class="tool-media-image" src=${url} alt=${item.filename} loading="lazy">
          </a>
          ${actions}
        </div>
      `;
    }
    if (item.type === 'audio') {
      return html`
        <div class="tool-media-item">
          <audio class="tool-media-audio" controls preload="metadata" src=${url}></audio>
          ${actions}
        </div>
      `;
    }
    if (item.type === 'video') {
      return html`
        <div class="tool-media-item">
          <video class="tool-media-video" controls preload="metadata" src=${url}></video>
          ${actions}
        </div>
      `;
    }
    return html`
      <div class="tool-media-item">
        <a class="tool-media-file" href=${url} download=${item.filename} target="_blank" rel="noopener noreferrer">
          <span class="tool-media-file-name">${item.filename}</span>
          ${item.size != null ? html`<span class="tool-media-file-size">${formatBytes(item.size)}</span>` : nothing}
        </a>
        <div class="tool-media-actions">${view}</div>
      </div>
    `;
  }

  /**
   * Open a forked conversation seeded at this failing tool result (#1570).
   * The store is reached through the chat-view ancestor, like the branch button.
   * @param {Event} ev
   */
  #dissect(ev) {
    ev.preventDefault();
    ev.stopPropagation();
    const host = /** @type {any} */ (this.closest('chat-view'));
    host?.store?.dissectConversation?.(this.toolCallId);
  }

  render() {
    const hasContent = this.content && this.content.length > 0;
    const hasHistory = this.statusHistory?.length > 0;
    const hasWidget = !!this.widget;
    const hasLinks = this.links?.length > 0;
    const expandable = hasContent || hasHistory || hasWidget || hasLinks || !!this.command;
    const failed = this.timedOut || this.isError;
    const failureClass = this.timedOut ? 'tool-timeout' : this.isError ? 'tool-error' : '';
    const failureLabel = this.timedOut
      ? `Timed Out (${this.timeoutSec != null ? Math.round(this.timeoutSec) : '?'}s)`
      : this.isError ? 'Error' : '';
    return html`
      <div class="message tool ${failureClass}">
        <div class="tool-result-header" @click=${expandable ? this.#toggleExpand : nothing}>
          <span class="tool-icon">${failed ? '\u26a0\ufe0f' : this.icon}</span>
          <span class="tool-name">${this.tool}</span>
          ${failureLabel ? html`<span class="tool-badge">${failureLabel}</span>` : nothing}
          ${failed && this.toolCallId ? html`
            <button
              class="dissect-btn"
              type="button"
              title="Dissect this failure in a new conversation"
              @click=${this.#dissect}
            >\u{1f52c} Dissect</button>
          ` : nothing}
          ${hasContent ? html`
            <span class="tool-preview">${this.display_short_text || this.#truncate(this.content)}</span>
          ` : nothing}
          ${hasHistory && !hasContent ? html`
            <span class="tool-preview">${this.statusHistory.length} progress updates</span>
          ` : nothing}
          ${expandable ? html`
            ${hasHistory ? html`<span class="status-history-badge">${this.statusHistory.length}</span>` : nothing}
            <span class="expand-toggle">${this._expanded ? '\u25b2' : '\u25bc'}</span>
          ` : nothing}
        </div>
        ${this.media?.length ? html`
          <div class="tool-media">
            ${this.media.map(item => this.#renderMedia(item))}
          </div>
        ` : nothing}
        ${this._expanded ? html`
          ${this.command ? html`
            <div class="tool-result-detail">
              <strong>Command</strong>
              <pre>${this.command}</pre>
            </div>
          ` : nothing}
          ${hasLinks ? html`
            <div class="tool-result-detail tool-links">
              ${this.links.map(link => html`
                <a
                  class=${link.kind === 'vault' ? 'wiki-link' : 'workspace-link'}
                  href=${this.#linkHref(link)}
                  data-workspace-path=${link.kind === 'workspace' ? (link.path || '') : nothing}
                  data-wiki-page=${link.kind === 'vault' ? (link.page || '') : nothing}
                >${link.label || link.path || link.page || ''}</a>
              `)}
            </div>
          ` : nothing}
          ${this.details ? html`
            <div class="tool-result-detail tool-details">
              ${this.details.purpose ? html`
                <div><strong>Purpose</strong> ${this.details.purpose}</div>
              ` : nothing}
              ${this.details.approval ? html`
                <div>
                  <strong>Approval</strong>
                  ${this.details.approval.decision || ''}${this.details.approval.tier ? ` (${this.details.approval.tier})` : ''}
                </div>
                ${this.details.approval.reason ? html`
                  <div class="tool-detail-reason">${this.details.approval.reason}</div>
                ` : nothing}
              ` : nothing}
            </div>
          ` : nothing}
          ${hasHistory ? html`
            <div class="status-history">
              ${this.statusHistory.map(entry => html`
                <div class="status-history-entry">
                  <span class="status-history-time">${this.#formatTime(entry.timestamp)}</span>
                  <span class="status-history-text">${entry.text}</span>
                </div>
              `)}
            </div>
          ` : nothing}
          ${this.widget ? html`
            <div class="tool-result-detail">
              <dc-widget-host
                .widgetType=${this.widget.widget_type}
                .data=${this.widget.data}
                .fallbackText=${this.content}
                .submitted=${this.submitted}
                .response=${this.response}
              ></dc-widget-host>
              ${hasContent ? html`
                <details class="tool-result-raw">
                  <summary>Show raw result</summary>
                  <div class="tool-raw-wrap">
                    <button class="copy-btn" type="button" title="Copy raw result" @click=${this.#copyRaw}>Copy</button>
                    <pre>${this.content}</pre>
                  </div>
                </details>
              ` : nothing}
            </div>
          ` : hasContent ? html`
            <div class="tool-result-detail">
              <div class="tool-raw-wrap">
                <button class="copy-btn" type="button" title="Copy raw result" @click=${this.#copyRaw}>Copy</button>
                <pre>${this.content}</pre>
              </div>
            </div>
          ` : nothing}
        ` : nothing}
      </div>
    `;
  }
}

customElements.define('tool-message', ToolMessage);
