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
    return html`
      <div class="message user ${this.failed ? 'msg-failed' : ''}">
        <div class="role">user</div>
        ${this.content ? html`<div class="content">${this.content}</div>` : nothing}
        ${atts?.length ? html`
          <div class="attachment-list">
            ${atts.map(a => this.#renderAttachment(a))}
          </div>
        ` : nothing}
        ${this.failed ? html`<div class="msg-failed-note">⚠️ Not sent</div>` : nothing}
        ${this.timestamp ? html`<div class="msg-time">${formatTime(this.timestamp)}</div>` : nothing}
      </div>
    `;
  }
}

customElements.define('user-message', UserMessage);
