## Summary

Adds native inline playback for audio and video media in the web UI, closing #143.

- **Assistant markdown** (`lib/markdown.js`): `workspace://` URLs whose path ends in an audio (`.mp3`, `.wav`, `.ogg`, `.m4a`, …) or video (`.mp4`, `.webm`, `.ogv`, `.mov`, …) extension now render as `<audio controls>` / `<video controls>` instead of broken image or link output. DOMPurify now permits `audio`/`video`/`source` tags and the `controls`/`preload`/`aria-label` attributes, still stripping event handlers and other dangerous markup.
- **User message attachments** (`components/messages/user-message.js`): `audio/*` and `video/*` attachments render native players with the workspace `src`; images and other files keep their existing `<img>` / download-chip behavior.
- **Styling** (`styles/chat.css`, `styles/chat-input.css`): width/height constraints so inline players do not distort the layout.
- **Tests**: added markdown renderer cases (all listed audio/video extensions, plain-link forms, non-media fallback, sanitization) and a new `user-message.test.js` covering audio, video, image, and fallback attachments. `make check-js` and `make test-js` pass.
