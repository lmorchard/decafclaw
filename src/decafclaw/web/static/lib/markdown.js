/**
 * Shared markdown rendering — used by assistant messages, wiki pages, etc.
 *
 * Handles workspace:// and vault:// link rewriting, [[wiki-link]] detection,
 * and the data attributes that route link clicks inside the current session.
 */

import { marked } from 'marked';
import DOMPurify from 'dompurify';
import { buildNativeWorkspaceUrl } from './api-client/index.js';

// -- Custom renderer: rewrite workspace:// URLs --

const renderer = new marked.Renderer();

const AUDIO_EXTENSIONS = new Set(['mp3', 'wav', 'ogg', 'm4a', 'oga', 'opus', 'flac', 'aac']);
const VIDEO_EXTENSIONS = new Set(['mp4', 'webm', 'ogv', 'mov', 'm4v']);

/**
 * Lowercased file extension from a URL path, ignoring query and fragment.
 * @param {string} url
 * @returns {string}
 */
function fileExtension(url) {
  const path = url.split(/[?#]/, 1)[0];
  const match = /\.([^./]+)$/.exec(path);
  return match ? match[1].toLowerCase() : '';
}

/**
 * Native player tag for a media URL, or null for non-media files.
 * @param {string} url
 * @returns {'audio' | 'video' | null}
 */
function mediaTag(url) {
  const ext = fileExtension(url);
  if (AUDIO_EXTENSIONS.has(ext)) return 'audio';
  if (VIDEO_EXTENSIONS.has(ext)) return 'video';
  return null;
}

/**
 * Render a `workspace://` audio or video file as a native player element.
 * @param {'audio' | 'video'} tag
 * @param {string} path Workspace path without the `workspace://` scheme.
 * @param {string} [title] Markdown title, used as the accessible label.
 * @returns {string}
 */
function renderWorkspaceMedia(tag, path, title) {
  const src = buildNativeWorkspaceUrl(path, 'raw');
  const label = title ? ` aria-label="${escapeAttr(title)}"` : '';
  const element = `<${tag} controls preload="metadata" src="${escapeAttr(src)}"${label}></${tag}>`;
  return `<div class="workspace-media">${element}</div>`;
}

const originalImage = renderer.image.bind(renderer);
/** @type {(token: {href: string, title: string|null, text: string}) => string} */
renderer.image = function(token) {
  let href = token.href || '';
  if (href.startsWith('workspace://')) {
    const path = href.slice('workspace://'.length);
    const tag = mediaTag(path);
    if (tag) {
      return renderWorkspaceMedia(tag, path, token.title || token.text);
    }
    href = buildNativeWorkspaceUrl(path, 'raw');
    token = { ...token, href };
  }
  return originalImage(token);
};

/** Escape a value for a double-quoted HTML attribute. */
function escapeAttr(/** @type {string} */ value) {
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/** Site path for a vault page, encoding each path segment. */
function vaultHref(/** @type {string} */ page) {
  return '/vault/' + page.split('/').map(encodeURIComponent).join('/');
}

/** Decode a percent-encoded vault path, tolerating literal percent signs. */
function decodeVaultPage(/** @type {string} */ page) {
  try {
    return decodeURIComponent(page);
  } catch {
    return page;
  }
}

const originalLink = renderer.link.bind(renderer);
/** @type {(token: {href: string, title?: string|null, tokens: object[]}) => string} */
renderer.link = function(token) {
  const href = token.href || '';
  // The raw /api/workspace href stays as the fallback for modified clicks,
  // which open the file in a new tab. The data attribute lets app.js route an
  // ordinary click to the in-session file editor instead (#1485).
  if (href.startsWith('workspace://')) {
    const path = href.slice('workspace://'.length);
    const tag = mediaTag(path);
    if (tag) {
      return renderWorkspaceMedia(tag, path, token.title || undefined);
    }
    const html = originalLink({
      ...token,
      href: buildNativeWorkspaceUrl(path, 'raw'),
    });
    return html.replace(
      '<a ',
      `<a class="workspace-link" data-workspace-path="${escapeAttr(path)}" `,
    );
  }
  if (href.startsWith('vault://')) {
    const page = decodeVaultPage(href.slice('vault://'.length));
    const html = originalLink({ ...token, href: vaultHref(page) });
    return html.replace(
      '<a ',
      `<a class="wiki-link" data-wiki-page="${escapeAttr(page)}" `,
    );
  }
  return originalLink(token);
};

// -- Wiki link extension: [[Page Name]] --

const wikiLinkExtension = {
  name: 'wikiLink',
  level: /** @type {const} */ ('inline'),
  start(/** @type {string} */ src) {
    return src.indexOf('[[');
  },
  tokenizer(/** @type {string} */ src) {
    const match = /^\[\[([^\]]+)\]\]/.exec(src);
    if (match) {
      const inner = match[1].trim();
      const pipeIdx = inner.indexOf('|');
      const page = pipeIdx >= 0 ? inner.slice(0, pipeIdx).trim() : inner;
      const display = pipeIdx >= 0 ? inner.slice(pipeIdx + 1).trim() : inner;
      return {
        type: 'wikiLink',
        raw: match[0],
        page,
        display,
      };
    }
    return undefined;
  },
  renderer(/** @type {{page: string, display: string}} */ token) {
    const page = token.page;
    const display = token.display || page;
    const href = vaultHref(page);
    return `<a href="${escapeAttr(href)}" class="wiki-link" data-wiki-page="${escapeAttr(page)}">${display}</a>`;
  },
};

marked.use({ extensions: [wikiLinkExtension] });

/**
 * Render markdown to sanitized HTML.
 * @param {string} text
 * @returns {string}
 */
export function renderMarkdown(text) {
  if (!text) return '';
  const raw = /** @type {string} */ (marked.parse(text, {
    breaks: true,
    async: false,
    renderer,
  }));
  return DOMPurify.sanitize(raw, {
    ADD_ATTR: ['target', 'data-wiki-page', 'data-workspace-path', 'controls', 'preload', 'aria-label'],
    ADD_TAGS: ['img', 'audio', 'video', 'source'],
    ADD_DATA_URI_TAGS: ['img', 'audio', 'video'],
  });
}

/**
 * Where a streaming document may be split without changing how it renders
 * (#2862).
 *
 * A blank line ends a paragraph, list, or block quote, and a following
 * unindented line starts a new block. The constructs that could reach back
 * across a blank line need adjacency that a blank line removes: a setext
 * underline and a table header must be on the line right after their text.
 * So a blank line followed by an unindented line is a block boundary.
 *
 * Three things a blank line does not end, and which therefore suppress a
 * boundary found after them:
 *
 * - a fenced code block, where a blank line is content;
 * - an indented code block or list-item continuation, both of which are
 *   indented and so are rejected by the indentation check;
 * - an HTML comment, which no blank line terminates.
 */
class BlockBoundaryScanner {
  /** Index of the first character not yet scanned. @type {number} */
  scanned = 0;

  /** End of the last blank line seen, or 0 when none is pending. @type {number} */
  pendingBlank = 0;

  /** Last position safe to split at, or 0. @type {number} */
  boundary = 0;

  /** Open fence marker, or null outside a fenced block. @type {null | {char: string, length: number}} */
  fence = null;

  /** True inside an unterminated HTML comment. @type {boolean} */
  htmlComment = false;

  /**
   * Reference-definition lines seen so far, in order. marked resolves a
   * `[label][ref]` against definitions anywhere in the document, so these are
   * hoisted into every fragment render rather than cached as ordinary blocks.
   * @type {string[]}
   */
  definitions = [];

  /** Return to the start of the document. */
  reset() {
    this.scanned = 0;
    this.pendingBlank = 0;
    this.boundary = 0;
    this.fence = null;
    this.htmlComment = false;
    this.definitions = [];
  }

  /**
   * Scan forward over the part of `text` not seen yet, then report the last
   * boundary found. Complete lines only: a partly-received line is rescanned
   * on the next call, so a construct cannot be classified from half of it.
   * @param {string} text
   * @returns {number} boundary index
   */
  scan(text) {
    const n = text.length;
    let i = this.scanned;
    while (i < n) {
      const newline = text.indexOf('\n', i);
      if (newline === -1) break;
      const line = text.slice(i, newline);
      const blank = line.trim() === '';

      if (this.fence) {
        const close = /^\s{0,3}(`{3,}|~{3,})\s*$/.exec(line);
        if (close && close[1][0] === this.fence.char && close[1].length >= this.fence.length) {
          this.fence = null;
        }
      } else if (this.htmlComment) {
        if (line.includes('-->')) this.htmlComment = false;
      } else if (blank) {
        this.pendingBlank = newline + 1;
        } else {
          // A reference definition is document-wide state, not an ordinary
          // block: record it so the renderer can hoist it into every fragment.
          if (/^\s{0,3}\[[^\]]+\]:/.test(line)) this.definitions.push(line);
          if (this.pendingBlank) {
            // A list item on the line after a blank continues the same list, and
            // makes it loose, so that blank line is not a boundary.
            const continuesList = /^[-*+]/.test(line) || /^\d+[.)]\s/.test(line);
            if (!/^[ \t]/.test(line) && !continuesList) this.boundary = this.pendingBlank;
            this.pendingBlank = 0;
          }
        const fenceOpen = /^\s{0,3}(`{3,}|~{3,})/.exec(line);
        if (fenceOpen) {
          this.fence = { char: fenceOpen[1][0], length: fenceOpen[1].length };
        } else if (/^\s*<!--/.test(line) && !line.includes('-->')) {
          this.htmlComment = true;
        }
      }
      i = newline + 1;
    }
    this.scanned = i;
    return this.boundary;
  }
}

/**
 * A renderer that remembers the sanitized HTML of the document's settled
 * blocks, so a streaming message parses only its new tail instead of its whole
 * text on every chunk (#2862).
 *
 * The cached prefix advances only to a boundary the scanner accepted, and
 * sanitizing each fragment separately composes because a boundary cannot fall
 * inside a tag, an inline construct, or a block. Each fragment is rendered with
 * `renderMarkdown` and the results concatenated, which is what one call over
 * the whole text yields for the same split.
 *
 * Content that does not extend the cached prefix — a rewound or replaced
 * message — drops the cache and renders in full.
 *
 * @returns {(text: string) => string}
 */
export function createIncrementalMarkdownRenderer() {
  const scanner = new BlockBoundaryScanner();
  let cachedText = '';
  let cachedHtml = '';
  let cachedDefCount = 0;

  const dropCache = () => {
    cachedText = '';
    cachedHtml = '';
  };

  return function renderIncremental(text) {
    if (!text) {
      scanner.reset();
      dropCache();
      cachedDefCount = 0;
      return '';
    }
    if (!text.startsWith(cachedText) || text.length < scanner.scanned) {
      scanner.reset();
      dropCache();
      cachedDefCount = 0;
    }
    const boundary = scanner.scan(text);
    // A reference definition resolves document-wide, so a fragment cached
    // before its definition arrived would render the reference literally.
    // A new definition invalidates the cache; the next render hoists it.
    if (scanner.definitions.length !== cachedDefCount) {
      cachedDefCount = scanner.definitions.length;
      dropCache();
    }
    const defs = scanner.definitions.length ? scanner.definitions.join('\n') + '\n\n' : '';
    if (boundary > cachedText.length) {
      cachedHtml += renderMarkdown(defs + text.slice(cachedText.length, boundary));
      cachedText = text.slice(0, boundary);
    }
    if (cachedText.length === text.length) return cachedHtml;
    return cachedHtml + renderMarkdown(defs + text.slice(cachedText.length));
  };
}
