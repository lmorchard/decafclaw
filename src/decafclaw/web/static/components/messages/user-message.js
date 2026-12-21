import { LitElement, html, nothing } from 'lit';
import { formatTime } from '../../lib/utils.js';
import { buildNativeWorkspaceUrl } from '../../lib/api-client/index.js';
/** @typedef {import('../../lib/api-client/index.js').AttachmentResponse} AttachmentResponse */

/** User message — plain text with optional attachments, right-aligned. */
export class UserMessage extends LitElement {
  static properties = {
    content: { type: String },
    timestamp: { type: String },
    attachments: { type: Array },
    failed: { type: Boolean, attribute: false },
    /** Inline edit mode (#2735): the content swaps for a draft textarea. */
    editing: { type: Boolean, attribute: false },
    /** Draft text while editing; reactive so seeding re-renders the textarea. */
    _draft: { state: true },
  };
  createRenderRoot() { return this; }
  constructor() {
    super();
    this.content = '';
    this.timestamp = '';
    /** @type {AttachmentResponse[] | null} */
    this.attachments = null;
    /** The message could not be sent over the WebSocket (#1416). */
    this.failed = false;
    this.editing = false;
    /** @type {string} */
    this._draft = '';
  }

  willUpdate(changed) {
    if (changed.has('editing') && this.editing) {
      // Seed the draft from the archived content each time edit mode opens,
      // so the edit starts as a revision of the original text (#2735).
      this._draft = this.content;
    }
  }

  updated(changed) {
    if (changed.has('editing') && this.editing) {
      this.updateComplete.then(() => {
        this.querySelector('textarea')?.focus();
      });
    }
  }

  /** @param {Event} ev */
  #onDraftInput(ev) {
    this._draft = /** @type {HTMLTextAreaElement} */ (ev.target).value;
  }

  #onSubmit() {
    const text = (this._draft || '').trim();
    if (!text) return; // An empty revision would be refused server-side; keep editing.
    this.dispatchEvent(new CustomEvent('message-edit-submit', { detail: { text }, bubbles: true, composed: true }));
  }

  #onCancel() {
    this.dispatchEvent(new CustomEvent('message-edit-cancel', { bubbles: true, composed: true }));
  }

  /** @param {KeyboardEvent} ev */
  #onKeydown(ev) {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      this.#onCancel();
    } else if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey)) {
      ev.preventDefault();
      this.#onSubmit();
    }
  }

  /** @param {AttachmentResponse} att */
  #renderAttachment(att) {
    const mime = att.mime_type || '';
    const isImage = mime.startsWith('image/');
    const url = buildNativeWorkspaceUrl(att.path);
    if (isImage) {
      return html`
        <a href=${url} target="_blank" rel="noopener noreferrer" class="attachment-image-link">
          <img src=${url} alt=${att.filename} class="attachment-image">
        </a>
      `;
    }
    if (mime.startsWith('audio/')) {
      return html`
        <audio controls preload="metadata" src=${url} aria-label=${att.filename} class="attachment-audio"></audio>
      `;
    }
    if (mime.startsWith('video/')) {
      return html`
        <video controls preload="metadata" src=${url} aria-label=${att.filename} class="attachment-video"></video>
      `;
    }
    return html`
      <a href=${url} target="_blank" rel="noopener noreferrer" download=${att.filename} class="attachment-file-link">
        <span class="attachment-file-chip">${att.filename}</span>
      </a>
    `;
  }

  render() {
    const atts = this.attachments;
    const attachmentList = atts?.length
      ? html`
        <div class="attachment-list">
          ${atts.map(a => this.#renderAttachment(a))}
        </div>
      `
      : nothing;
    if (this.editing) {
      // Inline edit-and-resend (#2735): the draft replaces the content;
      // attachments stay visible because the resent turn keeps their
      // references intact.
      return html`
        <div class="message user msg-editing">
          <div class="role">user</div>
          <textarea
            class="edit-textarea"
            .value=${this._draft}
            @input=${this.#onDraftInput}
            @keydown=${this.#onKeydown}
            aria-label="Edit message"
            rows="3"
          ></textarea>
          <div class="edit-actions">
            <button class="edit-send" type="button" title="Send the revised message (Cmd/Ctrl+Enter)" @click=${this.#onSubmit}>Send</button>
            <button class="edit-cancel" type="button" title="Discard the edit (Escape)" @click=${this.#onCancel}>Cancel</button>
          </div>
          ${attachmentList}
        </div>
      `;
    }
    return html`
      <div class="message user ${this.failed ? 'msg-failed' : ''}">
        <div class="role">user</div>
        ${this.content ? html`<div class="content">${this.content}</div>` : nothing}
        ${attachmentList}
        ${this.failed ? html`<div class="msg-failed-note">⚠️ Not sent</div>` : nothing}
        ${this.timestamp ? html`<div class="msg-time">${formatTime(this.timestamp)}</div>` : nothing}
      </div>
    `;
  }
}

customElements.define('user-message', UserMessage);
