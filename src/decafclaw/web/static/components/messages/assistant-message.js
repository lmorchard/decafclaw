import { LitElement, html, nothing } from 'lit';
import { unsafeHTML } from 'lit/directives/unsafe-html.js';
import { createIncrementalMarkdownRenderer } from '../../lib/markdown.js';
import { formatTime, copyToClipboard } from '../../lib/utils.js';
import hljs from 'hljs';
import '../turn-provenance-row.js';

/** Assistant message — markdown-rendered, with optional streaming indicator and usage info. */
export class AssistantMessage extends LitElement {
  /**
   * Decorated code blocks from prior renders, as `{key, node}` entries
   * (#2709). `unsafeHTML` rebuilds the content's DOM on every chunk, which
   * detaches the decorated `<pre>` nodes; remembering them lets `updated()`
   * reattach a block whose code did not change instead of re-highlighting
   * it and re-adding its copy button. The key is the block's declared
   * language plus its code source, so a block that did change never reuses
   * a stale decoration.
   * @type {Array<{key: string, node: HTMLElement}>}
   */
  #decoratedBlocks = [];

  /**
   * Renders `content` to sanitized HTML, parsing only the part that changed
   * since the last render (#2862). A streaming reply re-rendered per chunk
   * would otherwise parse its whole accumulating text every time, which grows
   * with the reply and blocks the main thread.
   * @type {(text: string) => string}
   */
  #renderContent = createIncrementalMarkdownRenderer();

  static properties = {
    content: { type: String },
    provenance: { type: Object, attribute: false },
    streaming: { type: Boolean },
    usage: { type: Object, attribute: false },
    /** Last LLM call performance for the turn: {ttft_ms, completion_tps, model} (#2253). */
    lastCall: { type: Object, attribute: false },
    /** Grounded-answer sources: [{uri, title}] (#2255). */
    citations: { type: Array, attribute: false },
    timestamp: { type: String },
    /** An archived LLM-failure row, rendered with error emphasis (#2336). */
    isError: { type: Boolean, attribute: false },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.content = '';
    this.streaming = false;
    /** @type {Record<string, object[]>} */
    this.provenance = {};
    /** @type {object|null} */
    this.usage = null;
    /** @type {object|null} */
    this.lastCall = null;
    /** @type {Array<{uri: string, title: string}>|null} */
    this.citations = null;
    this.timestamp = '';
    this.isError = false;
  }

  /**
   * Cache key for a code block: its declared language plus code source. Two
   * blocks may share a decoration only when both parts match, so a language
   * change re-highlights even when the code is identical.
   * @param {HTMLElement} pre
   * @returns {string}
   */
  #codeKey(pre) {
    const code = pre.querySelector('code');
    const language = code ? code.className.match(/language-(\S+)/)?.[1] ?? '' : '';
    return `${language}\u0000${(code ?? pre).textContent}`;
  }

  /** @param {object} usage */
  #formatUsage(usage) {
    if (!usage) return '';
    const prompt = (usage.prompt_tokens || 0).toLocaleString();
    const completion = (usage.completion_tokens || 0).toLocaleString();
    return `${prompt} in / ${completion} out`;
  }

  /**
   * Last-call performance segment for the footer (#2253):
   * `· <ttft> ms ttft · <tok/s> tok/s`. Missing values render `—`:
   * non-streaming calls have no TTFT, and a call that reported no
   * completion tokens has no rate. Returns nothing when the turn has no
   * recorded performance. A `fallback` flag (#2737) appends a visible
   * label naming the model that actually answered, so a reply produced
   * by a fallback model is never mistaken for the selected model's.
   * @param {object|null} lastCall
   */
  #formatLastCall(lastCall) {
    if (!lastCall || typeof lastCall !== 'object') return nothing;
    const ttft = typeof lastCall.ttft_ms === 'number' && Number.isFinite(lastCall.ttft_ms)
      ? `${Math.round(lastCall.ttft_ms)} ms ttft`
      : '— ms ttft';
    const tps = typeof lastCall.completion_tps === 'number' && Number.isFinite(lastCall.completion_tps)
      ? `${lastCall.completion_tps.toFixed(1)} tok/s`
      : '— tok/s';
    const model = typeof lastCall.model === 'string' ? lastCall.model : '';
    const fallback = lastCall.fallback && model
      ? html`<span class="llm-fallback" title="This reply was produced by a fallback model, not the one selected for the conversation">· fallback: ${model}</span>`
      : nothing;
    return html`<span class="llm-perf">· ${ttft} · ${tps}</span>${fallback}`;
  }

  updated() {
    this.querySelectorAll('pre:not(.has-copy)').forEach((node) => {
      // The `:not()` selector defeats the tag-name overload, so re-narrow to
      // HTMLElement once here instead of casting at each use.
      const pre = /** @type {HTMLElement} */ (node);
      // Reuse the decoration for a block whose code did not change (#2709):
      // swap the rebuilt <pre> for the decorated node, which keeps has-copy,
      // hljs's data-highlighted marker, the language label, and the copy
      // button alive across chunks. A node already in the DOM is left alone,
      // so duplicate blocks each get their own decoration.
      const key = this.#codeKey(pre);
      const cached = this.#decoratedBlocks.find(
        (entry) => !entry.node.isConnected && entry.key === key,
      );
      if (cached) {
        pre.replaceWith(cached.node);
        return;
      }

      pre.classList.add('has-copy');

      // Add language label if the code block specifies a language
      const code = pre.querySelector('code[class*="language-"]');
      if (code) {
        const match = code.className.match(/language-(\S+)/);
        if (match) {
          const label = document.createElement('span');
          label.className = 'code-lang-label';
          label.textContent = match[1];
          /** @type {HTMLElement} */ (pre).style.paddingTop = '2rem';
          pre.appendChild(label);
        }
      }

      // Apply hljs syntax highlighting to any <code> in the pre.
      // hljs.highlightElement is a no-op if the code element is already
      // marked as highlighted (data-highlighted attribute).
      const anyCode = pre.querySelector('code');
      if (anyCode) {
        try {
          hljs.highlightElement(/** @type {HTMLElement} */ (anyCode));
        } catch (err) {
          console.warn('hljs failed for code block:', err);
        }
      }

      const btn = document.createElement('button');
      btn.className = 'copy-btn';
      btn.type = 'button';
      btn.textContent = 'Copy';
      // Copy from the <code> element, not <pre> — the <pre> also holds the
      // language label and Copy button, whose text would otherwise leak in.
      const copySource = /** @type {HTMLElement} */ (anyCode ?? pre);
      btn.addEventListener('click', () => {
        copyToClipboard(copySource.innerText).then(() => {
          btn.textContent = 'Copied!';
          setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
        }).catch(() => {
          btn.textContent = 'Copy failed';
          setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
        });
      });
      pre.appendChild(btn);
      this.#decoratedBlocks.push({ key, node: pre });
    });
    // Drop parked entries: a block whose code changed away no longer needs
    // its detached node, and holding it would leak the subtree.
    this.#decoratedBlocks = this.#decoratedBlocks.filter((entry) => entry.node.isConnected);
  }

  /**
   * Grounded-answer sources (#2255). Only http(s) targets render as links, so
   * an unexpected scheme cannot become a clickable `javascript:` URL.
   * @param {Array<{uri: string, title: string}>|null} citations
   */
  #renderCitations(citations) {
    if (!Array.isArray(citations)) return nothing;
    const sources = citations.filter(
      (c) => c && typeof c.uri === 'string' && /^https?:\/\//i.test(c.uri),
    );
    if (!sources.length) return nothing;
    return html`
      <div class="citations">
        <span class="citations-label">Sources</span>
        <ol>
          ${sources.map((c) => html`
            <li><a href=${c.uri} target="_blank" rel="noopener noreferrer">${c.title || c.uri}</a></li>
          `)}
        </ol>
      </div>
    `;
  }

  render() {
    return html`
      <div class="message assistant ${this.isError ? 'error' : ''}">
        <div class="role">assistant</div>
        <turn-provenance-row .provenance=${this.provenance || {}}></turn-provenance-row>
        <div class="content">
          ${unsafeHTML(this.#renderContent(this.content))}
          ${this.streaming ? html`<span class="streaming-indicator"></span>` : nothing}
        </div>
        ${this.#renderCitations(this.citations)}
        ${this.usage || this.lastCall || this.timestamp ? html`
          <div class="usage-info">
            ${this.usage ? this.#formatUsage(this.usage) : nothing}
            ${this.#formatLastCall(this.lastCall)}
            ${this.timestamp ? html`<span class="msg-time">${formatTime(this.timestamp)}</span>` : nothing}
          </div>
        ` : nothing}
      </div>
    `;
  }
}

customElements.define('assistant-message', AssistantMessage);
