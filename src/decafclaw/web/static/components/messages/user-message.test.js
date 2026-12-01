import { afterEach, describe, expect, it } from 'vitest';
import './user-message.js';

describe('user-message attachments (#143)', () => {
  /** @type {HTMLElement | undefined} */
  let el;

  afterEach(() => {
    el?.remove();
    document.body.innerHTML = '';
  });

  /** @param {Array<{filename: string, path: string, mime_type: string}>} attachments */
  async function mount(attachments) {
    el = /** @type {HTMLElement} */ (document.createElement('user-message'));
    // @ts-expect-error test assigns lit properties directly
    el.attachments = attachments;
    document.body.appendChild(el);
    await (/** @type {any} */ (el)).updateComplete;
    return el;
  }

  it('renders <audio controls> for audio/* attachments with the correct src', async () => {
    const msg = await mount([{ filename: 'clip.mp3', path: 'uploads/clip.mp3', mime_type: 'audio/mpeg' }]);
    const audio = msg.querySelector('audio');
    expect(audio).toBeTruthy();
    expect(audio.hasAttribute('controls')).toBe(true);
    expect(audio.getAttribute('src')).toBe('/api/workspace/uploads/clip.mp3');
    expect(msg.querySelector('.attachment-file-chip')).toBeNull();
  });

  it('renders <video controls> for video/* attachments with the correct src', async () => {
    const msg = await mount([{ filename: 'clip.mp4', path: 'uploads/clip.mp4', mime_type: 'video/mp4' }]);
    const video = msg.querySelector('video');
    expect(video).toBeTruthy();
    expect(video.hasAttribute('controls')).toBe(true);
    expect(video.getAttribute('src')).toBe('/api/workspace/uploads/clip.mp4');
    expect(msg.querySelector('.attachment-file-chip')).toBeNull();
  });

  it('keeps rendering images as <img>', async () => {
    const msg = await mount([{ filename: 'pic.png', path: 'uploads/pic.png', mime_type: 'image/png' }]);
    expect(msg.querySelector('img')).toBeTruthy();
    expect(msg.querySelector('audio')).toBeNull();
    expect(msg.querySelector('video')).toBeNull();
  });

  it('falls back to a download chip for other non-image attachments', async () => {
    const msg = await mount([{ filename: 'notes.pdf', path: 'uploads/notes.pdf', mime_type: 'application/pdf' }]);
    expect(msg.querySelector('.attachment-file-chip')).toBeTruthy();
    expect(msg.querySelector('audio')).toBeNull();
    expect(msg.querySelector('video')).toBeNull();
  });
});
