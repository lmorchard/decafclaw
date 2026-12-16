import { LitElement, html, nothing } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { uploadFileWithProgress } from '../lib/upload-client.js';
import { deriveModifiedFiles } from '../lib/modified-files.js';
import {
  PREFERENCE_EVENT,
  broadcastShowContextProvenance,
  loadShowContextProvenance,
  storeShowContextProvenance,
} from '../lib/context-provenance-preference.js';
import './model-picker.js';

/** @typedef {import('../lib/api-client/index.js').AutocompleteResponse['results'][number]} Completion */
/** @typedef {{filename: string, mime_type: string, file: File, previewUrl: string | null}} PendingAttachment */
/**
 * A chip in the composer's preview strip: either a local file awaiting a
 * conversation, or an upload in flight (with `uploading`/`progress`), or a
 * server-side attachment (with `path`).
 * @typedef {{id?: number, filename: string, mime_type: string, previewUrl: string | null,
 *            uploading?: boolean, progress?: number, file?: File, path?: string}} AttachmentChip
 */
/** @typedef {{name: string, description: string, argument_hint: string}} Command */

/** A `/` or `!` command token filling the current line up to the caret. */
const TRIGGER_RE = /^([/!])(\S*)$/;

/** An `@` mention token ending at the caret. */
const MENTION_TRIGGER_RE = /(?<!\w)@([a-zA-Z0-9_./+-]*)$/;

/**
 * Score `name` as an ordered-subsequence match for `query`.
 *
 * Returns `null` when the query's characters do not appear in `name` in
 * order — "in order" is the point: every character of `eod` occurs in
 * `mcp__demo__summarize`, but not left to right, so it is not a match.
 * Higher scores rank first; runs of adjacent characters and matches near the
 * start of the name are what earn them.
 *
 * @param {string} query @param {string} name @returns {number|null}
 */
export function commandMatchScore(query, name) {
  const q = query.toLowerCase();
  const n = name.toLowerCase();
  let score = 0;
  let from = 0;
  let prev = -1;
  for (const ch of q) {
    const at = n.indexOf(ch, from);
    if (at === -1) return null;
    if (at === prev + 1) score += 2;   // contiguous run
    if (at === 0) score += 2;          // anchored at the name's start
    score -= at - from;                // how much had to be skipped
    prev = at;
    from = at + 1;
  }
  return score;
}

/**
 * Ignore a completion variant that this generated client does not know how to
 * insert. The `never` parameter makes a server-side variant addition fail the
 * unchanged caller during `check-js` instead of falling through as a file.
 * @param {never} _item
 */
function ignoreUnsupportedCompletion(_item) {}

export class ChatInput extends LitElement {
  static properties = {
    disabled: { type: Boolean },
    busy: { type: Boolean },
    placeholder: { type: String },
    convId: { type: String, attribute: 'conv-id' },
    // {name, description, argument_hint} entries from the server's command_list.
    commands: { type: Array },
    store: { type: Object, attribute: false },
    _activeModel: { type: String, state: true },
    _availableModels: { type: Array, state: true },
    _modelGroups: { type: Array, state: true },
    _defaultModel: { type: String, state: true },
    _isBusy: { type: Boolean, state: true },
    // Whether the textarea holds non-whitespace text. Drives the merged
    // Send/Stop action: while busy, text means the operator has something to
    // steer with, so the button must send rather than cancel (#1666).
    _hasText: { type: Boolean, state: true },
    _pendingAttachments: { type: Array, state: true },
    _dragOver: { type: Boolean, state: true },
    _trigger: { type: Object, state: true },
    _highlight: { type: Number, state: true },
    _mentionMatches: { type: Array, state: true },
    _history: { type: Array, state: true },
    _historyIndex: { type: Number, state: true },
    _draft: { type: String, state: true },
    _conversationMenuOpen: { type: Boolean, state: true },
    _showContextProvenance: { type: Boolean, state: true },
    _subagentCount: { type: Number, state: true },
    _modifiedFileCount: { type: Number, state: true },
  };

  createRenderRoot() { return this; }

  updated(changedProperties) {
    super.updated(changedProperties);
    const triggerOpened = changedProperties.has('_trigger') && !changedProperties.get('_trigger') && Boolean(this._trigger);
    if (changedProperties.has('_highlight') || triggerOpened) {
      const highlighted = this.querySelector('.command-menu-item.highlighted');
      highlighted?.scrollIntoView?.({ block: 'nearest' });
    }
    if (changedProperties.has('store')) {
      const oldStore = changedProperties.get('store');
      if (oldStore) oldStore.removeEventListener('change', this.#onStoreChange);
      if (this.store) {
        this.store.addEventListener('change', this.#onStoreChange);
        this.#syncFromStore();
      }
    }
    if (changedProperties.has('convId')) {
      const prev = changedProperties.get('convId');
      // `undefined` is the initial mount — there is no previous session to
      // save. Any real change swaps the composer's per-session state (#2282):
      // sent history, navigation cursor, draft, and textarea value follow the
      // conversation they belong to.
      if (prev !== undefined && prev !== this.convId) {
        this.#switchComposer(prev);
      }
      if (this.store) {
        // `app.js` sets `convId` inside its own store-change listener, whose
        // order relative to ours is not guaranteed; recompute here so the menu's
        // "Subagents (n)" label never describes the previous conversation.
        this._subagentCount = (this.store.getSubagents?.(this.convId) || []).length;
        this._modifiedFileCount = this.#modifiedFileCount();
      }
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener('click', this.#onDocClick);
    document.removeEventListener(PREFERENCE_EVENT, this._onContextProvenancePreference);
    if (this._fetchTimeout) {
      clearTimeout(this._fetchTimeout);
      this._fetchTimeout = null;
    }
  }

  connectedCallback() {
    super.connectedCallback();
    document.addEventListener('click', this.#onDocClick);
    document.addEventListener(PREFERENCE_EVENT, this._onContextProvenancePreference);
  }

  #onDocClick = (/** @type {MouseEvent} */ e) => {
    if (!this._conversationMenuOpen) return;
    if (e.target instanceof Node && this.contains(e.target)) return;
    this._conversationMenuOpen = false;
  };

  #onStoreChange = () => {
    this.#syncFromStore();
  };

  #syncFromStore() {
    if (!this.store) return;
    this._activeModel = this.store.activeModel || '';
    this._availableModels = this.store.availableModels || [];
    this._modelGroups = this.store.modelGroups || [];
    this._defaultModel = this.store.defaultModel || '';
    this._isBusy = Boolean(this.store.isBusy);
    // The subagent panel is summoned from the strip's indicator on desktop;
    // the strip is hidden on mobile, so the conversation menu carries the
    // same entry (#2033). It stays out of the menu when the session has no
    // delegated children.
    this._subagentCount = (this.store.getSubagents?.(this.convId) || []).length;
    this._modifiedFileCount = this.#modifiedFileCount();
  }

  /** Unique files modified in the active session, from its transcript (#2112). */
  #modifiedFileCount() {
    return deriveModifiedFiles(this.store?.currentMessages || []).length;
  }

  /** Escape keeps the menu shut for the token it dismissed. */
  #dismissed = false;

  /**
   * Set when a send happened while no conversation was selected
   * (`convId === ''`): `ConversationStore.sendMessage()` creates the
   * conversation and switches `convId` asynchronously *after* `#handleSend()`,
   * so the text recorded under `''` belongs to the conversation the send just
   * created. The next transition out of `''` moves that history there instead
   * of stranding it (#2282).
   */
  #pendingFirstSend = false;

  constructor() {
    super();
    this.disabled = false;
    this.busy = false;
    this.placeholder = 'Type a message...';
    this.convId = '';
    /** @type {Command[]} */
    this.commands = [];
    this.store = null;
    this._activeModel = '';
    this._availableModels = [];
    this._modelGroups = [];
    this._defaultModel = '';
    this._isBusy = false;
    this._hasText = false;
    /** @type {AttachmentChip[]} */
    this._pendingAttachments = [];
    /** Monotonic id for uploads that are still in flight. */
    this._uploadSeq = 0;
    this._dragOver = false;
    /** @type {{prefix: string, query: string, start: number}|null} */
    this._trigger = null;
    this._highlight = 0;
    /** @type {Completion[]} */
    this._mentionMatches = [];
    this._history = [];
    this._historyIndex = -1;
    this._draft = '';
    /**
     * Composer state per session, keyed by `convId` (#2282), mirroring
     * `SideQuestionDrawer._threadsByConv`: sent history, the ArrowUp/ArrowDown
     * cursor, the unsubmitted draft, and the textarea's contents all stay with
     * the session they belong to. In-memory only — a page reload starts clean.
     * The live `_history`/`_historyIndex`/`_draft` fields above are the ACTIVE
     * session's state; this Map is consulted on every `convId` switch.
     * @type {Map<string, {history: string[], historyIndex: number, draft: string, value: string}>}
     */
    this._composerByConv = new Map();
    this._lastFetchedQuery = '';
    this._fetchTimeout = null;
    this._conversationMenuOpen = false;
    this._showContextProvenance = loadShowContextProvenance();
    this._subagentCount = 0;
    this._modifiedFileCount = 0;
    this._onContextProvenancePreference = (e) => {
      this._showContextProvenance = Boolean(e.detail?.enabled);
    };
  }

  /** Focus the textarea. */
  focus() {
    this.querySelector('textarea')?.focus();
  }

  /** Add files from an external drop target. @param {FileList|File[]} files */
  addFiles(files) {
    this.#handleFiles(files);
  }

  // -- Command / Mention autocomplete -----------------------------------------------------

  /**
   * The command or mention token the caret sits in, read from the live textarea.
   *
   * Scoped to the current *line* for commands, but anywhere on the line for mentions.
   * Recomputed on demand rather than cached so a commit always rewrites what is actually in the box.
   *
   * @returns {{textarea: HTMLTextAreaElement, caret: number, lineStart: number,
   *            prefix: string, query: string, start: number}|null}
   */
  #triggerContext() {
    const ta = /** @type {HTMLTextAreaElement|null} */ (this.querySelector('textarea'));
    if (!ta) return null;
    const caret = ta.selectionStart ?? ta.value.length;
    const before = ta.value.slice(0, caret);
    const lineStart = before.lastIndexOf('\n') + 1;

    // 1. Command Autocomplete
    const cmdMatch = TRIGGER_RE.exec(before.slice(lineStart));
    if (cmdMatch) {
      return { textarea: ta, caret, lineStart, prefix: cmdMatch[1], query: cmdMatch[2], start: lineStart };
    }

    // 2. Mention Autocomplete
    const mentionMatch = MENTION_TRIGGER_RE.exec(before);
    if (mentionMatch) {
      const query = mentionMatch[1];
      const start = caret - query.length - 1; // start index of '@'
      return { textarea: ta, caret, lineStart, prefix: '@', query, start };
    }

    return null;
  }

  /** @param {string} query */
  async #fetchMentions(query) {
    this._lastFetchedQuery = query;
    try {
      const data = await DefaultService.autocompleteApiAutocompleteGet(query);
      if (this._lastFetchedQuery !== query) return;
      this._mentionMatches = data.results || [];
    } catch (err) {
      if (!(err instanceof ApiError)) console.warn('Autocomplete fetch failed:', err);
      if (this._lastFetchedQuery === query) {
        this._mentionMatches = [];
      }
    }
  }

  /**
   * Recompute the menu's open/closed state from the live caret.
   *
   * Runs on `input` and also on `keyup` / `click`, so a caret moved without
   * typing (arrow keys, a mouse click) closes a menu that no longer belongs to
   * where the caret is. Resets the highlight ONLY when the token actually
   * changed.
   */
  #syncMenu() {
    const ctx = this.#triggerContext();
    if (!ctx) {
      // Left the token entirely — a later `/` gets a fresh menu.
      this.#dismissed = false;
      this._trigger = null;
      this._mentionMatches = [];
      if (this._fetchTimeout) {
        clearTimeout(this._fetchTimeout);
        this._fetchTimeout = null;
      }
      return;
    }
    if (this.#dismissed) return;
    const changed = this._trigger?.prefix !== ctx.prefix
      || this._trigger?.query !== ctx.query;
    this._trigger = { prefix: ctx.prefix, query: ctx.query, start: ctx.start };
    if (changed) {
      this._highlight = 0;
      if (this._fetchTimeout) {
        clearTimeout(this._fetchTimeout);
        this._fetchTimeout = null;
      }
      if (ctx.prefix === '@') {
        this._lastFetchedQuery = ctx.query;
        this._mentionMatches = [];
        this._fetchTimeout = setTimeout(() => {
          this.#fetchMentions(ctx.query);
        }, 150);
      } else {
        this._mentionMatches = [];
      }
    }
  }

  /** Commands matching the open trigger, best first. @returns {Command[]} */
  #matchingCommands() {
    if (!this._trigger) return [];
    const scored = [];
    for (const cmd of this.commands || []) {
      const score = commandMatchScore(this._trigger.query, cmd?.name || '');
      if (score !== null) scored.push({ cmd, score });
    }
    // Array.prototype.sort is stable, so an empty query (every score 0)
    // preserves the server's ordering.
    scored.sort((a, b) => b.score - a.score);
    return scored.map((s) => s.cmd);
  }

  /** Replace the trigger token with the chosen mention. @param {Completion} item */
  #commitCompletion(item) {
    const ctx = this.#triggerContext();
    if (!ctx || ctx.prefix !== '@' || !item) return;
    const { textarea } = ctx;
    let insert = '';
    if (item.type === 'vault') {
      insert = `@[[${item.id}]] `;
    } else if (item.type === 'mcp') {
      insert = `@mcp/${item.id} `;
    } else if (item.type === 'file') {
      insert = `@${item.id} `;
    } else {
      ignoreUnsupportedCompletion(item);
      return;
    }
    this.#replaceTrigger(ctx, insert);
  }

  /** Replace the trigger token with the chosen command. @param {Command} item */
  #commitCommand(item) {
    const ctx = this.#triggerContext();
    if (!ctx || ctx.prefix === '@' || !item) return;
    this.#replaceTrigger(ctx, `${ctx.prefix}${item.name} `);
  }

  /**
   * @param {{textarea: HTMLTextAreaElement, caret: number, start: number}} ctx
   * @param {string} insert
   */
  #replaceTrigger(ctx, insert) {
    const { textarea } = ctx;
    textarea.value = textarea.value.slice(0, ctx.start)
      + insert + textarea.value.slice(ctx.caret);
    const caret = ctx.start + insert.length;
    textarea.selectionStart = textarea.selectionEnd = caret;
    this.#closeMenu();
    textarea.focus();
    // Dispatch input event to let textarea adjust size
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
  }

  #closeMenu() {
    this.#dismissed = false;
    this._trigger = null;
    this._mentionMatches = [];
    if (this._fetchTimeout) {
      clearTimeout(this._fetchTimeout);
      this._fetchTimeout = null;
    }
  }

  // -- Per-session composer state (issue #2282) --------------------------------

  /**
   * Swap the composer's active state when `convId` changes: save the session
   * being left (history, navigation cursor, draft, textarea value) under its
   * key, then restore the session being entered — or empty defaults on a
   * first visit. The initial mount never reaches here (the caller filters it).
   * @param {string} prevId convId the composer is leaving
   */
  #switchComposer(prevId) {
    const textarea = /** @type {HTMLTextAreaElement|null} */ (this.querySelector('textarea'));
    if (this.#pendingFirstSend && prevId === '') {
      this.#pendingFirstSend = false;
      // The send that triggered this transition happened while no conversation
      // was selected; its text belongs to the conversation the store just
      // created. Move the '' session's history into the new session's entry
      // and leave '' clean for the next blank-chat send.
      const entry = this._composerByConv.get(this.convId)
        || { history: [], historyIndex: -1, draft: '', value: '' };
      const history = [...entry.history, ...this._history];
      this._history = history;
      this._historyIndex = -1;
      this._draft = '';
      this._composerByConv.set(this.convId, { history, historyIndex: -1, draft: '', value: '' });
      this._composerByConv.set('', { history: [], historyIndex: -1, draft: '', value: '' });
      if (textarea) {
        textarea.value = '';
        this.#autosizeTextarea(textarea);
      }
      this._hasText = false;
      this.#closeMenu();
      return;
    }
    this.#saveComposerState(prevId, textarea);
    this.#restoreComposerState(textarea);
  }

  /** @param {string} convId @param {HTMLTextAreaElement|null} textarea */
  #saveComposerState(convId, textarea) {
    this._composerByConv.set(convId, {
      history: this._history,
      historyIndex: this._historyIndex,
      draft: this._draft,
      value: textarea ? textarea.value : '',
    });
  }

  /** @param {HTMLTextAreaElement|null} textarea */
  #restoreComposerState(textarea) {
    const entry = this._composerByConv.get(this.convId)
      || { history: [], historyIndex: -1, draft: '', value: '' };
    this._history = entry.history;
    this._historyIndex = entry.historyIndex;
    this._draft = entry.draft;
    if (textarea) {
      textarea.value = entry.value;
      this.#autosizeTextarea(textarea);
    }
    this._hasText = Boolean(entry.value.trim());
    // A session switch must not leave the previous session's autocomplete
    // menu (or its pending mention fetch) hanging over the new composer.
    this.#closeMenu();
  }

  /**
   * Resize `textarea` to its content height, never shorter than the input
   * row. Extracted from `#handleInput` so a restored session gets the same
   * treatment as freshly typed text (#2282).
   * @param {HTMLTextAreaElement} textarea
   */
  #autosizeTextarea(textarea) {
    textarea.style.height = 'auto';
    const row = this.querySelector('.input-row');
    const floor = row ? row.getBoundingClientRect().height : 0;
    textarea.style.height = Math.max(Math.min(textarea.scrollHeight, 128), floor) + 'px';
  }

  // -- Conversation actions menu (issue #1192) ---------------------------------

  /** Toggle the conversation actions menu (the mobile control surface). */
  #toggleConversationMenu(/** @type {Event} */ e) {
    e.stopPropagation();
    this._conversationMenuOpen = !this._conversationMenuOpen;
  }

  /** Close the conversation actions menu on Escape (toggle button focus). */
  #handleConversationKeydown(/** @type {KeyboardEvent} */ e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      this._conversationMenuOpen = false;
    }
  }

  /** Persist and broadcast the context provenance visibility preference (#1563). */
  #handleContextProvenanceChange(/** @type {Event} */ e) {
    const enabled = Boolean(/** @type {HTMLInputElement} */ (e.target).checked);
    this._showContextProvenance = enabled;
    storeShowContextProvenance(enabled);
    broadcastShowContextProvenance(enabled);
  }

  /** Context item: summon the context inspector. */
  #handleMenuContext() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('toggle-context-inspector', {
      detail: { convId: this.convId },
      bubbles: true,
      composed: true,
    }));
  }

  /** Subagents item: summon the subagent panel (#2033). */
  #handleMenuSubagents() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('toggle-subagent-panel', {
      detail: { convId: this.convId },
      bubbles: true,
      composed: true,
    }));
  }

  /** Files modified item: summon the session file panel (#2112). */
  #handleMenuModifiedFiles() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('toggle-modified-files-panel', {
      detail: { convId: this.convId },
      bubbles: true,
      composed: true,
    }));
  }

  /** Canvas item: resummon the canvas for the active conversation. */
  #handleMenuCanvas() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('conversation-action', {
      detail: { action: 'canvas' },
      bubbles: true,
      composed: true,
    }));
  }

  /** Terminal item: open a terminal for the active conversation. */
  #handleMenuTerminal() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('conversation-action', {
      detail: { action: 'terminal' },
      bubbles: true,
      composed: true,
    }));
  }

  /** Visor item: toggle the drop-down shell pane (issue #2172). Same
   *  document event the control-strip button and Ctrl+` shortcut use. */
  #handleMenuVisor() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('toggle-visor', {
      bubbles: true,
      composed: true,
    }));
  }

  /** Side question item: open the side-question drawer. */
  #handleMenuSideQuestion() {
    this._conversationMenuOpen = false;
    this.dispatchEvent(new CustomEvent('open-side-question', { bubbles: true, composed: true }));
  }

  /** Attach lives in the menu on mobile (#1540); the row button stays for desktop. */
  #handleMenuAttach() {
    this._conversationMenuOpen = false;
    this.#openFilePicker();
  }

  /** Deliberate Stop route while the composer holds text (#1666). */
  #handleMenuStop() {
    this._conversationMenuOpen = false;
    this.#handleStop();
  }

  /** @param {KeyboardEvent} e */
  #handleKeydown(e) {
    // A composing IME (Gboard Rambler dictation, CJK conversion) owns Enter:
    // it accepts the composition, not the composer. keyCode 229 is the
    // legacy Process-key signal for the same state (#2567). At the top of
    // the handler so arrow-key menu navigation stays with the IME too.
    if (e.isComposing || e.keyCode === 229) return;

    const ctx = this.#triggerContext();
    const isMention = ctx?.prefix === '@';
    const matches = ctx
      ? (isMention ? (this._mentionMatches || []) : this.#matchingCommands())
      : [];
    if (matches.length) {
      const highlight = Math.min(this._highlight, matches.length - 1);
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        this._highlight = (highlight + 1) % matches.length;
        return;
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault();
        this._highlight = (highlight - 1 + matches.length) % matches.length;
        return;
      }
      if (e.key === 'Tab') {
        e.preventDefault();
        if (isMention) this.#commitCompletion(this._mentionMatches[highlight]);
        else this.#commitCommand(this.#matchingCommands()[highlight]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        this.#dismissed = true;
        this._trigger = null;
        this._mentionMatches = [];
        return;
      }
      // Enter deliberately falls through: it sends, it never commits.
    }

    const textarea = this.querySelector('textarea');
    if (e.key === 'ArrowUp' && this._history.length > 0) {
      const isFirstLine = textarea.selectionStart === textarea.selectionEnd &&
        textarea.value.slice(0, textarea.selectionStart).indexOf('\n') === -1;

      if (isFirstLine) {
        e.preventDefault();
        if (this._historyIndex === -1) {
          this._draft = textarea.value;
        }
        if (this._historyIndex < this._history.length - 1) {
          this._historyIndex++;
          textarea.value = this._history[this._history.length - 1 - this._historyIndex];
          textarea.dispatchEvent(new Event('input', { bubbles: true }));
          textarea.selectionStart = textarea.selectionEnd = textarea.value.length;
        }
        return;
      }
    }

    if (e.key === 'ArrowDown' && this._historyIndex !== -1) {
      const isLastLine = textarea.selectionStart === textarea.selectionEnd &&
        textarea.value.slice(textarea.selectionEnd).indexOf('\n') === -1;

      if (isLastLine) {
        e.preventDefault();
        this._historyIndex--;
        if (this._historyIndex === -1) {
          textarea.value = this._draft;
        } else {
          textarea.value = this._history[this._history.length - 1 - this._historyIndex];
        }
        textarea.dispatchEvent(new Event('input', { bubbles: true }));
        textarea.selectionStart = textarea.selectionEnd = textarea.value.length;
        return;
      }
    }

    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      this.#handleSend();
    } else if (e.key === 'Escape' && this.busy) {
      e.preventDefault();
      this.#handleStop();
    } else if (e.key === 'Escape' && this._conversationMenuOpen) {
      e.preventDefault();
      this._conversationMenuOpen = false;
    }
  }

  /** True while any selected file is still travelling to the server. */
  #isUploading() {
    return this._pendingAttachments.some(a => a.uploading);
  }

  #handleSend() {
    const textarea = this.querySelector('textarea');
    const text = textarea?.value?.trim();
    const hasAttachments = this._pendingAttachments.length > 0;
    // Sending now would post a message without the files still in flight.
    if ((!text && !hasAttachments) || this.disabled || this.#isUploading()) return;

    const attachments = this._pendingAttachments.map(a => {
      if ('path' in a) {
        return { filename: a.filename, path: a.path, mime_type: a.mime_type };
      }
      return { filename: a.filename, mime_type: a.mime_type, file: a.file };
    });

    this.dispatchEvent(new CustomEvent('send', {
      detail: { text: text || '', attachments },
      bubbles: true,
      composed: true,
    }));
    if (text) {
      // Don't record duplicates of the immediate previous message
      if (this._history[this._history.length - 1] !== text) {
        this._history = [...this._history, text];
      }
      if (this.convId === '') {
        // The store creates a conversation on the first send and switches
        // `convId` asynchronously; remember that this send's history belongs
        // to the conversation that is about to appear (#2282).
        this.#pendingFirstSend = true;
      }
    }
    this._historyIndex = -1;
    this._draft = '';
    textarea.value = '';
    textarea.style.height = 'auto';
    this._hasText = false;
    this.#closeMenu();
    this._conversationMenuOpen = false;
    this.#clearAttachments();
  }
  /**
   * Set text in the composer without auto-submitting (issue #1141).
   * @param {string} text
   */
  setText(text) {
    const textarea = this.querySelector('textarea');
    if (textarea) {
      textarea.value = text;
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
      textarea.focus();
    }
  }

  /**
   * Auto-resize textarea and re-evaluate the command menu.
   *
   * The floor is the row's height while the textarea is at its natural size
   * — i.e. the flanking buttons' height. Once this handler sets an explicit
   * height, the row's `align-items: stretch` can no longer grow the textarea
   * to match the buttons, so without the floor a single line of text left
   * the textarea visibly shorter than its buttons (#1073).
   */
  #handleInput(e) {
    const textarea = e.target;
    this.#autosizeTextarea(textarea);
    this._hasText = Boolean(textarea.value.trim());
    // Interim composing text from an IME (Gboard Rambler dictation, CJK
    // conversion) must not strand the menu open mid-composition; the next
    // non-composing input, keyup, or click reopens it if the caret is still
    // on a trigger token (#2567). Autosize and _hasText still update — the
    // box genuinely has text.
    if (e.isComposing) return;
    this.#syncMenu();
  }

  #handleStop() {
    this.dispatchEvent(new CustomEvent('stop', { bubbles: true, composed: true }));
  }

  // -- File handling ----------------------------------------------------------

  /** @param {FileList|File[]} files */
  #handleFiles(files) {
    if (this.disabled) return;
    for (const file of Array.from(files)) {
      const previewUrl = file.type.startsWith('image/') ? URL.createObjectURL(file) : null;
      if (this.convId) {
        // Show the chip immediately with progress; it becomes a normal
        // attachment when the server answers (#136).
        const id = ++this._uploadSeq;
        this._pendingAttachments = [...this._pendingAttachments, {
          id,
          filename: file.name,
          mime_type: file.type || 'application/octet-stream',
          previewUrl,
          uploading: true,
          progress: 0,
        }];
        this.#startUpload(id, file);
      } else {
        // No conversation yet — hold the File object for later upload
        this._pendingAttachments = [...this._pendingAttachments, {
          filename: file.name,
          mime_type: file.type || 'application/octet-stream',
          file,
          previewUrl,
        }];
      }
    }
  }

  /** @param {number} id @param {File} file */
  async #startUpload(id, file) {
    try {
      const result = await uploadFileWithProgress(this.convId, file, (fraction) => {
        this.#updateAttachment(id, { progress: fraction });
      });
      // A chip removed mid-upload takes its result with it.
      if (!this._pendingAttachments.some(a => a.id === id)) return;
      this.#updateAttachment(id, { ...result, uploading: false, progress: 1 });
    } catch (err) {
      console.warn('Upload failed:', err.message);
      const removed = this._pendingAttachments.find(a => a.id === id);
      if (removed?.previewUrl) URL.revokeObjectURL(removed.previewUrl);
      this._pendingAttachments = this._pendingAttachments.filter(a => a.id !== id);
    }
  }

  /** @param {number} id @param {Partial<AttachmentChip>} patch */
  #updateAttachment(id, patch) {
    this._pendingAttachments = this._pendingAttachments.map(
      a => (a.id === id ? { ...a, ...patch } : a),
    );
  }

  /** @param {number} index */
  #removeAttachment(index) {
    const removed = this._pendingAttachments[index];
    if (removed?.previewUrl) URL.revokeObjectURL(removed.previewUrl);
    this._pendingAttachments = this._pendingAttachments.filter((_, i) => i !== index);
  }

  #clearAttachments() {
    for (const a of this._pendingAttachments) {
      if (a.previewUrl) URL.revokeObjectURL(a.previewUrl);
    }
    this._pendingAttachments = [];
  }

  #handleFileInput(e) {
    const input = /** @type {HTMLInputElement} */ (e.target);
    if (input.files?.length) this.#handleFiles(input.files);
    input.value = ''; // reset so re-selecting same file works
  }

  #openFilePicker() {
    /** @type {HTMLInputElement|null} */ (this.querySelector('#file-input'))?.click();
  }

  // -- Drag and drop ----------------------------------------------------------

  /** @param {DragEvent} e */
  #handleDragOver(e) {
    e.preventDefault();
    this._dragOver = true;
  }

  #handleDragLeave() {
    this._dragOver = false;
  }

  /** @param {DragEvent} e */
  #handleDrop(e) {
    e.preventDefault();
    this._dragOver = false;
    if (e.dataTransfer?.files?.length) this.#handleFiles(e.dataTransfer.files);
  }

  // -- Clipboard paste --------------------------------------------------------

  /** @param {ClipboardEvent} e */
  #handlePaste(e) {
    const files = e.clipboardData?.files;
    if (files?.length) {
      e.preventDefault();
      this.#handleFiles(files);
    }
    // Otherwise let normal text paste proceed
  }

  /** @param {Completion[]} matches @param {number} highlight */
  #renderMentionItems(matches, highlight) {
    return matches.map((item, i) => {
      const isHighlighted = i === highlight;
      return html`
        <div class="command-menu-item ${isHighlighted ? 'highlighted' : ''}"
          role="option"
          aria-selected=${isHighlighted}
          data-mention-id=${item.id}
          @mousedown=${(/** @type {MouseEvent} */ e) => {
            e.preventDefault();
            this.#commitCompletion(item);
          }}>
          <span class="command-menu-name">${item.label}</span>
          <span class="command-menu-hint">${item.type}</span>
          ${item.description
            ? html`<span class="command-menu-desc">${item.description}</span>`
            : nothing}
        </div>
      `;
    });
  }

  /** @param {Command[]} matches @param {number} highlight */
  #renderCommandItems(matches, highlight) {
    return matches.map((item, i) => {
      const isHighlighted = i === highlight;
      return html`
        <div class="command-menu-item ${isHighlighted ? 'highlighted' : ''}"
          role="option"
          aria-selected=${isHighlighted}
          data-command=${item.name}
          @mousedown=${(/** @type {MouseEvent} */ e) => {
            e.preventDefault();
            this.#commitCommand(item);
          }}>
          <span class="command-menu-name">${item.name}</span>
          ${item.argument_hint
            ? html`<span class="command-menu-hint">${item.argument_hint}</span>`
            : nothing}
          ${item.description
            ? html`<span class="command-menu-desc">${item.description}</span>`
            : nothing}
        </div>
      `;
    });
  }

  render() {
    const hasAttachments = this._pendingAttachments.length > 0;
    const isUploading = this.#isUploading();
    // While busy, the merged primary action is Stop only when there is
    // nothing to steer with. Text or a ready attachment means the operator has
    // something to say, so the same button sends (#1666); an in-flight upload
    // is neither sendable nor stoppable, so keep Stop (#136).
    const isStop = this.busy && !this._hasText && !this._pendingAttachments.some(a => !a.uploading);
    const isMention = this._trigger?.prefix === '@';
    const matchCount = isMention ? this._mentionMatches.length : this.#matchingCommands().length;
    const highlight = Math.min(this._highlight, matchCount - 1);
    return html`
      ${matchCount ? html`
        <div class="command-menu" role="listbox">
          ${isMention
            ? this.#renderMentionItems(this._mentionMatches, highlight)
            : this.#renderCommandItems(this.#matchingCommands(), highlight)}
        </div>
      ` : nothing}
      ${hasAttachments ? html`
        <div class="attachment-preview-strip">
          ${this._pendingAttachments.map((a, i) => html`
            <div class="attachment-preview ${a.uploading ? 'uploading' : ''}">
              ${a.previewUrl
                ? html`<img src=${a.previewUrl} class="attachment-thumb" alt=${a.filename}>`
                : html`<span class="attachment-file-icon">${a.filename}</span>`
              }
              ${a.uploading ? html`
                <div class="attachment-upload-progress"
                  role="progressbar"
                  aria-label="Uploading ${a.filename}"
                  aria-valuemin="0"
                  aria-valuemax="100"
                  aria-valuenow=${Math.round((a.progress || 0) * 100)}>
                  <span class="attachment-upload-spinner" aria-hidden="true"></span>
                  <span class="attachment-upload-percent">${Math.round((a.progress || 0) * 100)}%</span>
                </div>
              ` : nothing}
              <button class="attachment-remove" @click=${() => this.#removeAttachment(i)}
                title="Remove" aria-label="Remove attachment">&times;</button>
            </div>
          `)}
        </div>
      ` : nothing}
      ${this._conversationMenuOpen ? html`
        <div class="conversation-menu" role="region" aria-label="Conversation actions"
          @keydown=${this.#handleConversationKeydown}>
          <div class="conversation-menu-heading">Conversation</div>
          <div class="conversation-menu-actions">
            ${this.busy ? html`
              <button type="button" class="conversation-menu-item" @click=${this.#handleMenuStop}>
                <span class="conversation-menu-icon" aria-hidden="true">&#x25A0;</span>
                <span class="conversation-menu-label">Stop</span>
              </button>
            ` : nothing}
            ${!this.disabled ? html`
              <button type="button" class="conversation-menu-item" @click=${this.#handleMenuAttach}>
                <span class="conversation-menu-icon" aria-hidden="true">&#128206;</span>
                <span class="conversation-menu-label">Attach file</span>
              </button>
            ` : nothing}
            <button type="button" class="conversation-menu-item" @click=${this.#handleMenuContext}>
              <span class="conversation-menu-icon" aria-hidden="true">&#x1F50D;</span>
              <span class="conversation-menu-label">Context</span>
            </button>
            ${this._subagentCount > 0 ? html`
              <button type="button" class="conversation-menu-item" @click=${this.#handleMenuSubagents}>
                <span class="conversation-menu-icon" aria-hidden="true">&#x1F465;</span>
                <span class="conversation-menu-label">Subagents (${this._subagentCount})</span>
              </button>
            ` : nothing}
            ${this._modifiedFileCount > 0 ? html`
              <button type="button" class="conversation-menu-item modified-files-menu-item"
                @click=${this.#handleMenuModifiedFiles}>
                <span class="conversation-menu-icon" aria-hidden="true">&#x1F4DD;</span>
                <span class="conversation-menu-label">Files modified (${this._modifiedFileCount})</span>
              </button>
            ` : nothing}
            <button type="button" class="conversation-menu-item" @click=${this.#handleMenuCanvas}>
              <span class="conversation-menu-icon" aria-hidden="true">&#x1F4C4;</span>
              <span class="conversation-menu-label">Canvas</span>
            </button>
            <button type="button" class="conversation-menu-item" @click=${this.#handleMenuTerminal}>
              <span class="conversation-menu-icon" aria-hidden="true">&#x1F5A5;</span>
              <span class="conversation-menu-label">Terminal</span>
            </button>
            <button type="button" class="conversation-menu-item" @click=${this.#handleMenuVisor}>
              <span class="conversation-menu-icon" aria-hidden="true">&#x25BE;</span>
              <span class="conversation-menu-label">Visor terminal</span>
            </button>
            <button type="button" class="conversation-menu-item" @click=${this.#handleMenuSideQuestion}>
              <span class="conversation-menu-icon" aria-hidden="true">&#x2753;</span>
              <span class="conversation-menu-label">Side question</span>
            </button>
          </div>
          ${this._availableModels.length ? html`
            <div class="conversation-menu-settings">
              ${this._availableModels.length > 0 ? html`
                <div class="conversation-menu-section">
                  <span class="conversation-menu-field-label">Model</span>
                  <model-picker
                    inline
                    .groups=${this._modelGroups}
                    .activeModel=${this._activeModel}
                    .defaultModel=${this._defaultModel}
                    ?disabled=${this._isBusy || this.disabled}
                    .convId=${this.convId}
                  ></model-picker>
                </div>
              ` : nothing}
            </div>
          ` : nothing}
          <div class="conversation-menu-settings">
            <span class="conversation-menu-field-label">Context</span>
            <label class="conversation-menu-toggle" for="conversation-menu-context-provenance">
              <input
                type="checkbox"
                id="conversation-menu-context-provenance"
                .checked=${this._showContextProvenance}
                @change=${this.#handleContextProvenanceChange}
              >
              <span>Show context capsules</span>
            </label>
          </div>
        </div>
      ` : nothing}
      <div class="input-row ${this._dragOver ? 'drag-over' : ''}"
        @dragover=${this.#handleDragOver}
        @dragleave=${this.#handleDragLeave}
        @drop=${this.#handleDrop}>
        <input type="file" id="file-input" multiple hidden
          @change=${this.#handleFileInput}>
        <button
          type="button"
          class="conversation-actions-btn dc-floating-btn"
          aria-label="Conversation actions"
          aria-expanded=${this._conversationMenuOpen}
          title="Conversation actions"
          @click=${this.#toggleConversationMenu}
          @keydown=${this.#handleConversationKeydown}
        >&#x22EE;</button>
        ${!this.disabled ? html`
          <button type="button" class="attach-btn" @click=${this.#openFilePicker}
            title="Attach file" aria-label="Attach file">&#128206;</button>
        ` : nothing}
        <textarea
          placeholder=${this.placeholder}
          rows="1"
          enterkeyhint="send"
          ?disabled=${this.disabled}
          @keydown=${this.#handleKeydown}
          @input=${this.#handleInput}
          @keyup=${this.#syncMenu}
          @click=${this.#syncMenu}
          @paste=${this.#handlePaste}
        ></textarea>
        <button
          type="button"
          class="composer-primary-btn ${isStop ? 'stop-btn' : ''}"
          @click=${isStop ? this.#handleStop : this.#handleSend}
          ?disabled=${!isStop && (this.disabled || isUploading)}
          aria-label=${isStop ? 'Stop generation' : 'Send message'}
          title=${isStop ? 'Stop generation' : (isUploading ? 'Uploading…' : 'Send message')}
        >
          <span class="composer-primary-icon" aria-hidden="true">${isStop ? '\u25A0' : '\u27A4'}</span>
          <span class="composer-primary-label">${isStop ? 'Stop' : 'Send'}</span>
        </button>
      </div>
    `;
  }
}

customElements.define('chat-input', ChatInput);
