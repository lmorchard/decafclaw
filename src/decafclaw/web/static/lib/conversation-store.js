import { MESSAGE_TYPES } from './message-types.js';
import {
  CHILD_ID_SEPARATOR,
  isSideEffectCommand,
  SIDE_EFFECT_COMMANDS,
} from './constants.js';

import { ApiError, DefaultService } from './api-client/index.js';
import { apiCall, apiErrorMessage } from './api.js';
import { BoundedMap } from './bounded-map.js';

/** @typedef {import('./api-client/index.js').ConversationListingItem} ConversationMeta */
/** @typedef {import('./api-client/index.js').SystemConversationListingItem} SystemConversationMeta */
/** @typedef {import('./api-client/index.js').ConversationListingResponse['folders'][number]} FolderEntry */
/** @typedef {import('./api-client/index.js').SessionEntry} SessionEntry */
/** @typedef {import('./api-client/index.js').SessionConversationItem} SessionConversationItem */
/** @typedef {import('./api-client/index.js').AgentProfileEntry} AgentProfileEntry */

/**
 * @typedef {object} ChatMessage
 * @property {string} role
 * @property {string} [content]
 * @property {string} [thinking]
 * @property {object} [provenance]
 * @property {string[]} [recalled_facts]
 * @property {string} [timestamp]
 * @property {string} [tool]
 * @property {string} [command]
 * @property {string} [tool_call_id]
 * @property {string} [display_short_text]
 * @property {object} [details]
 * @property {Array<{kind: string, path?: string, page?: string, label?: string}>} [links]
 * @property {Array<{type: string, filename: string, content_type: string, path: string, size: number}>} [media] in-place media render descriptors (#2044)
 * @property {object[]} [tool_calls]
 * @property {boolean} [_merged]
 * @property {Array<{text: string, timestamp: string}>} [statusHistory]
 * @property {{prompt_tokens: number, completion_tokens: number, total_tokens: number}|null} [usage]
 * @property {{ttft_ms: number|null, completion_tps: number|null, model: string, fallback?: boolean}|null} [last_call] last LLM call performance for the turn (#2253); `fallback` marks a reply produced by a fallback model (#2737)
 * @property {Array<{uri: string, title: string}>} [citations] grounded-answer sources (#2255)
 * @property {object} [record]
 * @property {object} [data]
 * @property {{widget_type: string, target: string, data: object}|null} [widget]
 * @property {boolean} [submitted]
 * @property {object} [response]
 * @property {boolean} [is_error]
 * @property {boolean} [timed_out]
 * @property {number|null} [timeout_sec]
 * @property {boolean} [failed] user message that could not be sent over the WebSocket (#1416)
 * @property {boolean} [suppress_user_message] silent wake assistant row (#1852)
 * @property {string} [wake_trigger_text] why a silent wake fired, joined from the hidden wake_trigger row (#2342)
 * @property {number} [wake_tool_call_count] tool calls a silent wake turn ran (#2342)
 * @property {string} [source] runtime provenance, e.g. 'session_note' (#2213)
 * @property {string} [source_conv_id] sender conversation for a session note (#2213)
 * @property {string} [source_title] sender title for a session note (#2213)
 * @property {string} [parent_conv_id] parent conversation for a side-question spawn provenance note (#2318)
 * @property {boolean} [cross_session] note dispatched outside this session tree (#2213)
 * @property {AttachmentResponse[]} [attachments]
 */

/**
 * @typedef {object} PendingConfirm
 * @property {string} context_id
 * @property {string} confirmation_id
 * @property {string} conv_id
 * @property {string} tool
 * @property {string} tool_call_id
 * @property {string} command
 * @property {string} suggested_pattern
 * @property {string} [decline_reason]
 * @property {string} [reason]
 * @property {string} message
 * @property {string} approve_label
 * @property {string} deny_label
 * @property {string} action_type
 * @property {object} action_data
 * @property {number|null} [timeout]
 * @property {string} [timestamp]
 */

import { uploadFile } from './upload-client.js';
/** @typedef {import('./api-client/index.js').AttachmentResponse} AttachmentResponse */
/** @typedef {{file: File}} PendingAttachment */
import { MessageStore } from './message-store.js';
import { ToolStatusStore } from './tool-status-store.js';
import { WebSocketClient } from './websocket-client.js';
import { showToast } from './toast.js';

/**
 * Parent conversation id for delegated children (`{root}--child-{hex}`,
 * #1112/#1115 session layout), or '' for standalone conversations.
 * @param {string} convId
 * @returns {string}
 */
export function parentConvIdOf(convId) {
  const id = String(convId || '');
  const idx = id.indexOf(CHILD_ID_SEPARATOR);
  return idx > 0 ? id.slice(0, idx) : '';
}

/**
 * Central state store for conversations.
 * Conversation management (list, create, rename, archive, folders) uses REST.
 * Real-time chat streaming uses WebSocket.
 *
 * @fires ConversationStore#change
 */
export class ConversationStore extends EventTarget {
  /** @type {WebSocketClient} */
  #ws;
  /** True while a coalesced chunk notification is pending (#2862). */
  #streamChangePending = false;
  /** @type {MessageStore} */
  #messageStore;
  /** @type {ToolStatusStore} */
  #toolStatusStore;

  // -- Active conversations state --
  /** @type {ConversationMeta[]} */
  #conversations = [];
  /** @type {FolderEntry[]} */
  #folders = [];
  /** @type {string} */
  #currentFolder = '';

  // -- Archived conversations state --
  /** @type {ConversationMeta[]} */
  #archivedConversations = [];
  /** @type {FolderEntry[]} */
  #archivedFolders = [];
  /** @type {string} */
  #archivedCurrentFolder = '';

  // -- System conversations state --
  /** @type {SystemConversationMeta[]} */
  #systemConversations = [];
  /** @type {FolderEntry[]} */
  #systemFolders = [];
  /** @type {string} */
  #systemCurrentFolder = '';

  // -- Session hierarchy state (#1115) --
  /** @type {SessionEntry[]} */
  #sessions = [];
  // -- Pinned sessions (#2144) --
  /** @type {SessionEntry[]} */
  #pinnedSessions = [];
  /**
   * Last resolved session's delegated children, kept across folder-scoped
   * listings so the subagent indicator does not vanish while children exist
   * (#2033 review). `ids` are every conversation id that resolves to it.
   * @type {{ ids: Set<string>, items: SessionConversationItem[] } | null}
   */
  #lastSubagents = null;
  /** Debounce handle for the pushed-event hierarchy refresh (#1115 follow-up). */
  #sessionsRefreshTimer = 0;

  // -- Specialist profiles for standalone sessions (#2339) --
  /**
   * Discovered agent profiles eligible for standalone sessions
   * (`GET /api/agents`). Empty until fetched; the sidebar launcher hides
   * itself while it stays empty.
   * @type {AgentProfileEntry[]}
   */
  #agents = [];

  // -- Temporary (ephemeral) chats (#2799) --
  /**
   * Conversations created through the "+ New → Temporary chat" entry: the
   * client tracks them in memory only, so the sidebar lists them while the
   * tab is open and drops them on close or reload — matching the backend's
   * ephemeral lifecycle (sibling #2798). Never persisted client-side, and
   * there is no "restore" affordance.
   * @type {Map<string, ConversationMeta>}
   */
  #ephemeralConversations = new Map();

  // -- Listing request ordering (#1443) --
  // Each listing can have several requests in flight (folder clicks, mutation
  // refreshes, reconnect). Only the newest request may apply its response.
  #conversationsSeq = 0;
  #archivedSeq = 0;
  #systemSeq = 0;
  #sessionsSeq = 0;

  // -- REST error policy (#1415) --
  // Last failure text per listing ('' when healthy). The sidebar renders an
  // error node from these when a section has nothing else to show, so a 500
  // is not silently empty. A failed refresh keeps the previous data; only an
  // error with nothing to render is visible.
  /** @type {string} */
  #conversationsError = '';
  /** @type {string} */
  #archivedConversationsError = '';
  /** @type {string} */
  #systemConversationsError = '';
  /** @type {string} */
  #sessionsError = '';

  // -- Folder navigation loading state (#2321) --
  // True while a folder-navigation request for the section is in flight.
  // Set by navigateToFolder() only: same-folder background refreshes never
  // set it, and a superseded response never clears it (the seq check below
  // gates every clear), so the sidebar's loading indicator stays up until
  // the latest request resolves.
  /** @type {boolean} */
  #conversationsLoading = false;
  /** @type {boolean} */
  #sessionsLoading = false;
  /** @type {boolean} */
  #archivedLoading = false;
  /** @type {boolean} */
  #systemLoading = false;

  // -- Activity status state --
  // Both maps are bounded (#2708): past MAX_RETAINED_CONVS conversations the
  // least-recently-used entry is evicted; the selected conversation is pinned
  // and deleting a conversation releases its entries. Every subagent id the
  // client ever sees no longer adds a permanent entry.
  /** @type {BoundedMap} */
  #conversationStatuses = new BoundedMap();
  /** @type {BoundedMap} monotonic revision counter per conversation */
  #statusRevisions = new BoundedMap();
  #statusSequence = 0;
  // -- Current conversation state --
  /** @type {string|null} */
  #currentConvId = null;
  /** @type {string} last resolved display title of the selected conversation */
  #currentConvTitle = '';
  /** @type {boolean} */
  #busy = false;
  /** @type {number} prompt tokens used in the last completed turn */
  #contextUsage = 0;
  /** @type {number} effective context limit (compaction threshold) */
  #contextLimit = 0;
  /** @type {string} active model config name for the conversation */
  #activeModel = '';
  /** @type {string[]} available model config names from server */
  #availableModels = [];
  /** @type {{name: string, models: string[]}[]} provider-grouped picker models (#1441) */
  #modelGroups = [];
  /** @type {string} default model from server config */
  #defaultModel = '';
  /** @type {{name: string, description: string, argument_hint: string}[]} user-invokable commands from server */
  #commands = [];
  /** @type {boolean} whether the current conversation is read-only */
  #readOnly = false;
  /** @type {string|null} message queued while creating a conversation */
  #pendingMessage = null;
  /** @type {Array<AttachmentResponse | PendingAttachment>} attachments queued with pending message */
  #pendingAttachments = [];
  /** Conv id whose next `conv_selected` reply may navigate the sidebar (#2358):
   * armed by `selectConversation()` (a user/server-initiated selection) and
   * consumed by the reply, so a reconnect resubscribe — which re-sends
   * `select_conv` without a new selection — cannot yank the sidebar back
   * (#1503 lets the user browse another folder while a chat stays open).
   * @type {string|null} */
  #folderNavConvId = null;
  /** Outbound SEND frames buffered by the client while the socket was down,
   * with the text of their optimistic echo (#1416). */
  /** @type {Array<{frame: object, text: string, wasBusy: boolean}>} */
  #pendingSends = [];
  /** Cached Home/Lobby conversation resolution for `sendToHome()` (#2515):
   * the in-flight (or settled) fetch promise, cleared on failure so the next
   * dispatch retries instead of caching the error.
   * @type {Promise<string|null>|null} */
  #homeConvPromise = null;

  /** @param {WebSocketClient} wsClient */
  constructor(wsClient) {
    super();
    this.#ws = wsClient;
    const onChange = () => this.#emitChange();
    this.#messageStore = new MessageStore(onChange);
    this.#toolStatusStore = new ToolStatusStore(onChange, wsClient, this.#messageStore);
    this.#ws.addEventListener('message', (e) => this.#handleMessage(/** @type {CustomEvent} */(e).detail));
    // A queued outbound frame that cannot be delivered is surfaced on its
    // optimistic echo instead of being dropped (#1416).
    this.#ws.addEventListener('send-failed', (e) => this.#handleSendFailed(/** @type {CustomEvent} */(e).detail));
    // Sessions feed the sidebar hierarchy (#1115); refresh alongside the
    // flat list so delegated children appear without a page reload.
    // A reconnect refreshes the folder being viewed, not the top level
    // (#1443): this handler also runs after every server restart, and
    // defaulting to '' here desynced the store from the sidebar's folder.
    // A chat then created in that folder was created there but the sidebar
    // refetched the top level, so its row stayed invisible until a reload.
    this.#ws.addEventListener('open', () => {
      // The client flushed its outbound queue before dispatching `open`: any
      // frame that failed already fired send-failed, and the ones that made it
      // are on the wire. Drop the tracking entries so a later failure cannot
      // mark a stale echo (#1416).
      this.#pendingSends = [];
      this.listConversations(this.#currentFolder);
      this.listSessions(this.#currentFolder);
      // #2339 — specialist profiles are server config, not per-conversation
      // state: one fetch per (re)connect feeds the sidebar's launcher, which
      // hides itself while the list is empty.
      this.fetchAgents();
    });
    // A reconnect gives us a brand-new socket, and the server tracks stream
    // subscriptions per socket — so without this, every per-conversation push
    // (canvas_update, sticky, tool status, streamed output) is delivered to
    // nobody until a full page reload. Deliberately NOT selectConversation():
    // that clears the message store and re-issues LOAD_HISTORY, which would
    // blank the transcript and refetch 50 messages on every transient blip.
    this.#ws.addEventListener('open', () => this.#resubscribe());
  }

  // -- Getters (read by components) -------------------------------------------

  /** @returns {ConversationMeta[]} sorted by updated_at desc */
  get conversations() { return this.#conversations; }
  /** @returns {FolderEntry[]} */
  get folders() { return this.#folders; }
  /** @returns {string} */
  get currentFolder() { return this.#currentFolder; }
  /** @returns {string|null} */
  get currentConvId() { return this.#currentConvId; }
  /** @returns {ChatMessage[]} */
  get currentMessages() { return this.#messageStore.currentMessages; }
  /** @returns {string} */
  get streamingText() { return this.#messageStore.streamingText; }
  /** @returns {string} */
  get streamingThinking() { return this.#messageStore.streamingThinking; }
  /** @returns {Record<string, object[]>} */
  get streamingProvenance() { return this.#messageStore.streamingProvenance; }
  /** @returns {boolean} */
  get isBusy() { return this.#busy; }
  /** @returns {boolean} */
  get hasMore() { return this.#messageStore.hasMore; }
  /** See `MessageStore.historyLoadCount` — the load-more anchor's resolve signal (#2175). */
  get historyLoadCount() { return this.#messageStore.historyLoadCount; }
  /** @returns {PendingConfirm[]} */
  get pendingConfirms() { return this.#toolStatusStore.pendingConfirms; }
  /** @returns {string|null} */
  get toolStatus() { return this.#toolStatusStore.toolStatus; }
  /** @returns {ConversationMeta[]} */
  get archivedConversations() { return this.#archivedConversations; }
  /** @returns {FolderEntry[]} */
  get archivedFolders() { return this.#archivedFolders; }
  /** @returns {string} */
  get archivedCurrentFolder() { return this.#archivedCurrentFolder; }
  /** @returns {number} */
  get contextUsage() { return this.#contextUsage; }
  /** @returns {number} */
  get contextLimit() { return this.#contextLimit; }
  /** @returns {string} */
  get activeModel() { return this.#activeModel; }
  /** @returns {string[]} */
  get availableModels() { return this.#availableModels; }
  /**
   * Provider groups for the conversation model picker (#1441). A payload
   * that predates `model_groups` still yields one usable group from the
   * flat `availableModels` list.
   * @returns {{name: string, models: string[]}[]}
   */
  get modelGroups() {
    if (this.#modelGroups.length > 0) return this.#modelGroups;
    if (this.#availableModels.length === 0) return [];
    return [{ name: 'Models', models: this.#availableModels }];
  }
  /** @returns {string} */
  get defaultModel() { return this.#defaultModel; }
  /** @returns {{name: string, description: string, argument_hint: string}[]} */
  get commands() { return this.#commands; }
  /** @returns {SystemConversationMeta[]} */
  get systemConversations() { return this.#systemConversations; }
  /** @returns {FolderEntry[]} */
  get systemFolders() { return this.#systemFolders; }
  /** @returns {string} */
  get systemCurrentFolder() { return this.#systemCurrentFolder; }
  /** @returns {SessionEntry[]} */
  get sessions() { return this.#sessions; }
  /** @returns {SessionEntry[]} global pinned sessions, in pin order (#2144) */
  get pinnedSessions() { return this.#pinnedSessions; }
  /** @returns {AgentProfileEntry[]} specialist profiles for standalone sessions (#2339) */
  get agents() { return this.#agents; }

  /**
   * Temporary (ephemeral) conversations created in this tab, in creation
   * order (#2799). In-memory only: a reload builds a fresh store and lists
   * nothing, which is the client half of the ephemeral lifecycle.
   * @returns {ConversationMeta[]}
   */
  get ephemeralConversations() { return [...this.#ephemeralConversations.values()]; }

  /**
   * Whether a conversation was created as temporary (#2799).
   * @param {string} convId
   * @returns {boolean}
   */
  isEphemeral(convId) { return this.#ephemeralConversations.has(convId); }
  /** @returns {string} last active-listing failure text ('' when healthy) */
  get conversationsError() { return this.#conversationsError; }
  /** @returns {string} last archived-listing failure text ('' when healthy) */
  get archivedConversationsError() { return this.#archivedConversationsError; }
  /** @returns {string} last system-listing failure text ('' when healthy) */
  get systemConversationsError() { return this.#systemConversationsError; }
  /** @returns {string} last sessions-listing failure text ('' when healthy) */
  get sessionsError() { return this.#sessionsError; }
  /** @returns {boolean} true while a folder-navigation fetch for the active flat listing is in flight (#2321) */
  get conversationsLoading() { return this.#conversationsLoading; }
  /** @returns {boolean} true while a folder-navigation fetch for the session hierarchy is in flight (#2321) */
  get sessionsLoading() { return this.#sessionsLoading; }
  /** @returns {boolean} true while a folder-navigation fetch for the archived section is in flight (#2321) */
  get archivedLoading() { return this.#archivedLoading; }
  /** @returns {boolean} true while a folder-navigation fetch for the system section is in flight (#2321) */
  get systemLoading() { return this.#systemLoading; }
  /** @returns {boolean} */
  get isReadOnly() { return this.#readOnly; }
  /**
   * Live status of a conversation. A caller holding a listing row passes its
   * `status` as `fallback`, so a listing-only `busy`/`waiting` still shows
   * before (or without) a status push for that id. Defaults to `idle` for an
   * id the store has never seen, matching the server's resting state.
   * @param {string} convId
   * @param {'idle' | 'busy' | 'waiting' | 'finished'} [fallback]
   * @returns {'idle' | 'busy' | 'waiting' | 'finished'}
   */
  getConversationStatus(convId, fallback = 'idle') {
    return this.#conversationStatuses.get(convId) ?? fallback;
  }

  /**
   * Conversation ids with retained status state. The observation point for
   * the #2708 bound tests; not part of the UI surface.
   * @returns {string[]}
   */
  retainedStatusConvIds() {
    return this.#conversationStatuses.keys();
  }

  /**
   * Display title for a conversation, from whichever listing holds it: the
   * active, archived, or system flat lists, then the session hierarchy (which
   * is where delegated children appear). Empty for an id the store has never
   * listed, e.g. one created in another tab before the next refresh (#1503).
   * @param {string} convId
   * @returns {string}
   */
  getConversationTitle(convId) {
    if (!convId) return '';
    const flatLists = [this.#conversations, this.#archivedConversations, this.#systemConversations];
    for (const list of flatLists) {
      const match = (list || []).find((c) => c?.conv_id === convId);
      if (match?.title) return match.title;
    }
    for (const session of [...(this.#sessions || []), ...(this.#pinnedSessions || [])]) {
      const match = (session?.conversations || []).find((c) => c?.conv_id === convId);
      if (match?.title) return match.title;
    }
    return '';
  }

  /**
   * Display title of the selected conversation, or ''. Listings are
   * folder-scoped, so the last resolved title is remembered: navigating the
   * sidebar to another folder, or a listing refresh that drops the selected
   * conversation, must not erase the open tab's name (#1503).
   * @returns {string}
   */
  get currentConversationTitle() {
    if (!this.#currentConvId) return '';
    const resolved = this.getConversationTitle(this.#currentConvId);
    if (resolved) this.#currentConvTitle = resolved;
    return this.#currentConvTitle;
  }

  /**
   * Delegated subagent conversations belonging to the session that contains
   * `convId` — the session root or any of its children. Reads the same
   * `GET /api/sessions` payload the sidebar does (#2033), newest first as the
   * server orders them. Empty when the store has never listed that session or
   * the conversation has no children.
   *
   * Listings are folder-scoped, so the last resolved session is remembered the
   * way `#currentConvTitle` is: browsing another sidebar folder, or opening a
   * conversation whose folder the sidebar is not showing, must not make the
   * indicator vanish while children exist (#2033 review).
   * @param {string} convId
   * @returns {SessionConversationItem[]}
   */
  getSubagents(convId) {
    if (!convId) return [];
    const session = [...(this.#sessions || []), ...(this.#pinnedSessions || [])].find(
      (s) => s.session_id === convId || (s.conversations || []).some((c) => c.conv_id === convId),
    );
    if (session) {
      const items = (session.conversations || []).filter((c) => c.kind === 'subagent');
      this.#lastSubagents = {
        ids: new Set([session.session_id, ...(session.conversations || []).map((c) => c.conv_id)]),
        items,
      };
      return items;
    }
    if (this.#lastSubagents?.ids.has(convId)) return this.#lastSubagents.items;
    return [];
  }

  /**
   * The session's root conversation for `convId`, as the session listing
   * item: the parent of a delegated child (`{root}--child-{hex}`), or the
   * conversation itself when it is the root. The subagent panel pins this as
   * its top row (#2292) — clicking the row returns from a subagent to the
   * parent conversation. When the store has not listed the session (e.g. the
   * id belongs to another tab's session, #1503), a minimal item with an empty
   * title keeps the row renderable with clean fallback cells. Null for an
   * empty id.
   * @param {string} convId
   * @returns {SessionConversationItem | null}
   */
  getParentConversation(convId) {
    if (!convId) return null;
    const rootId = parentConvIdOf(convId) || convId;
    const session = [...(this.#sessions || []), ...(this.#pinnedSessions || [])].find(
      (s) => s.session_id === convId || (s.conversations || []).some((c) => c.conv_id === convId),
    );
    const item = (session?.conversations || []).find((c) => c.conv_id === rootId);
    if (item) return item;
    return { conv_id: rootId, title: '' };
  }

  /**
   * @param {string} convId
   * @param {'idle' | 'busy' | 'waiting' | 'finished'} status
   */
  #setConversationStatus(convId, status) {
    this.#statusSequence++;
    this.#statusRevisions.set(convId, this.#statusSequence);
    this.#conversationStatuses.set(convId, status);
  }

  /**
   * @param {Array<{conv_id: string, status?: string}>} items
   * @param {number} reqSeq
   */
  #syncConversationStatuses(items, reqSeq) {
    for (const c of items) {
      if (!c.conv_id) continue;
      // Skip if a newer websocket/local transition occurred since this REST request was issued
      const lastUpdateSeq = this.#statusRevisions.get(c.conv_id) || 0;
      if (lastUpdateSeq > reqSeq) continue;

      const current = this.#conversationStatuses.get(c.conv_id);
      if (c.status === 'busy' || c.status === 'waiting') {
        this.#conversationStatuses.set(c.conv_id, c.status);
        this.#statusRevisions.set(c.conv_id, reqSeq);
      } else if (current !== 'finished') {
        this.#conversationStatuses.set(c.conv_id, /** @type {any} */ (c.status) || 'idle');
        this.#statusRevisions.set(c.conv_id, reqSeq);
      }
    }
  }

  // -- REST-based conversation management ------------------------------------

  /**
   * Navigate the sidebar to a folder or virtual section (#2321). Clears the
   * target section's rows immediately — so the previous folder's contents are
   * not presented as the new folder's — flags the section loading, and fetches
   * the new listing. Pinned sessions (#2144) are global and stay untouched.
   * Same-folder background refreshes (reconnect, turn_end, mutations) keep
   * calling the list* methods directly and never clear, preserving scroll
   * position and #1415 refresh-error resilience.
   * @param {string} section — '' (active), '_archived', '_system'
   * @param {string} folder — folder path within the section
   */
  navigateToFolder(section, folder) {
    if (section === '_archived') {
      this.#archivedConversations = [];
      this.#archivedFolders = [];
      this.#archivedLoading = true;
      void this.listArchivedConversations(folder);
    } else if (section === '_system') {
      this.#systemConversations = [];
      this.#systemFolders = [];
      this.#systemLoading = true;
      void this.listSystemConversations(folder);
    } else {
      this.#conversations = [];
      this.#folders = [];
      this.#sessions = [];
      this.#conversationsLoading = true;
      this.#sessionsLoading = true;
      void this.listConversations(folder);
      void this.listSessions(folder);
    }
    this.#emitChange();
  }

  /** @param {string} [folder] */
  async listConversations(folder = '') {
    const seq = ++this.#conversationsSeq;
    const reqSeq = this.#statusSequence;
    const result = await apiCall(() => DefaultService.listConversationsApiConversationsGet(folder || undefined));
    if (seq !== this.#conversationsSeq) return;
    // The newest request may apply: release the navigation loading flag on
    // every settle path (success, HTTP error, missing body). A superseded
    // request returns above without touching it (#1443/#2321).
    this.#conversationsLoading = false;
    if (!result.ok) {
      // An HTTP error status is expected and surfaced through the listing's
      // error state; only unexpected failures (transport, decode) are logged.
      if (!(result.error instanceof ApiError)) console.error('Failed to list conversations:', result.error);
      this.#conversationsError = apiErrorMessage(result.error);
      this.#emitChange();
      return;
    }
    const data = result.data;
    if (!data) {
      // The transport resolved without a decodable body (a 204, or a response
      // it could not parse); keep the previous listing rather than blanking it.
      console.error('Failed to list conversations:', new Error('response body missing'));
      return;
    }
    this.#conversationsError = '';
    this.#conversations = data.conversations || [];
    this.#folders = data.folders || [];
    this.#currentFolder = data.folder || '';
    // Keep Temporary-chat rows fresh (#2799): the in-memory set stores the
    // creation-time metadata; when a listing carries one of those
    // conversations (auto-titling, renames), replace its entry so the row
    // tracks the server instead of freezing the old title.
    for (const c of this.#conversations) {
      if (this.#ephemeralConversations.has(c.conv_id)) this.#ephemeralConversations.set(c.conv_id, c);
    }
    this.#syncConversationStatuses(this.#conversations, reqSeq);
    this.#emitChange();
  }

  /** @param {string} [folder] */
  async listArchivedConversations(folder = '') {
    const seq = ++this.#archivedSeq;
    const reqSeq = this.#statusSequence;
    const result = await apiCall(() => DefaultService.listArchivedConversationsApiConversationsArchivedGet(folder || undefined));
    if (seq !== this.#archivedSeq) return;
    this.#archivedLoading = false;
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to list archived conversations:', result.error);
      this.#archivedConversationsError = apiErrorMessage(result.error);
      this.#emitChange();
      return;
    }
    const data = result.data;
    if (!data) {
      console.error('Failed to list archived conversations:', new Error('response body missing'));
      return;
    }
    this.#archivedConversationsError = '';
    this.#archivedConversations = data.conversations || [];
    this.#archivedFolders = data.folders || [];
    this.#archivedCurrentFolder = data.folder || '';
    this.#syncConversationStatuses(this.#archivedConversations, reqSeq);
    this.#emitChange();
  }

  /** @param {string} [folder] */
  async listSystemConversations(folder = '') {
    const seq = ++this.#systemSeq;
    const reqSeq = this.#statusSequence;
    const result = await apiCall(() => DefaultService.listSystemConversationsApiConversationsSystemGet(folder || undefined));
    if (seq !== this.#systemSeq) return;
    this.#systemLoading = false;
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to list system conversations:', result.error);
      this.#systemConversationsError = apiErrorMessage(result.error);
      this.#emitChange();
      return;
    }
    const data = result.data;
    if (!data) {
      console.error('Failed to list system conversations:', new Error('response body missing'));
      return;
    }
    this.#systemConversationsError = '';
    this.#systemConversations = data.conversations || [];
    this.#systemFolders = data.folders || [];
    this.#systemCurrentFolder = data.folder || '';
    this.#syncConversationStatuses(this.#systemConversations, reqSeq);
    this.#emitChange();
  }

  /**
   * List sessions (root conversation + delegated subagents) from
   * `GET /api/sessions` (#1115 sidebar hierarchy).
   * @param {string} [folder]
   */
  async listSessions(folder = '') {
    const seq = ++this.#sessionsSeq;
    const reqSeq = this.#statusSequence;
    const result = await apiCall(() => DefaultService.listSessionsApiSessionsGet(folder || undefined));
    if (seq !== this.#sessionsSeq) return;
    this.#sessionsLoading = false;
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to list sessions:', result.error);
      this.#sessionsError = apiErrorMessage(result.error);
      this.#emitChange();
      return;
    }
    const data = result.data;
    if (!data) {
      console.error('Failed to list sessions:', new Error('response body missing'));
      return;
    }
    this.#sessionsError = '';
    this.#sessions = data.sessions || [];
    this.#pinnedSessions = data.pinned || [];
    this.#syncConversationStatuses(
      [...(this.#sessions || []), ...(this.#pinnedSessions || [])].flatMap((s) => s.conversations || []),
      reqSeq,
    );
    this.#emitChange();
  }

  /**
   * Pin a session root to the top of the sidebar (#2144). The server answers
   * with the updated hierarchy; a failure leaves the listing untouched.
   * @param {string} sessionId
   * @returns {Promise<boolean>}
   */
  async pinSession(sessionId) {
    return this.#setSessionPinned(sessionId, true);
  }

  /**
   * Remove a session root from the pinned section (#2144).
   * @param {string} sessionId
   * @returns {Promise<boolean>}
   */
  async unpinSession(sessionId) {
    return this.#setSessionPinned(sessionId, false);
  }

  /**
   * @param {string} sessionId
   * @param {boolean} pinned
   * @returns {Promise<boolean>}
   */
  async #setSessionPinned(sessionId, pinned) {
    const result = await apiCall(() => pinned
      ? DefaultService.pinSessionApiSessionsSessionIdPinPost(sessionId)
      : DefaultService.unpinSessionApiSessionsSessionIdPinDelete(sessionId));
    if (!result.ok) {
      console.error(`Failed to ${pinned ? 'pin' : 'unpin'} session:`, apiErrorMessage(result.error));
      return false;
    }
    await this.listSessions(this.#currentFolder);
    return true;
  }

  /**
   * Every user folder path, at any depth (#1277). Walks the existing
   * one-level `GET /api/conversations?folder=` listings breadth-first
   * instead of adding a route. Virtual folders (`_archived`, `_system`) and
   * any `_`-prefixed path are excluded, since they are not move targets.
   * Reads the endpoint directly so the current listing is left untouched.
   * @returns {Promise<string[]>}
   */
  async listAllFolders() {
    /** @type {string[]} */
    const found = [];
    const seen = new Set();
    const queue = [''];
    while (queue.length > 0) {
      const parent = /** @type {string} */ (queue.shift());
      const result = await apiCall(() => DefaultService.listConversationsApiConversationsGet(parent || undefined));
      if (!result.ok) {
        // The walk stops at the first failure and returns what it has; the
        // move picker shows its (possibly partial) list either way.
        if (!(result.error instanceof ApiError)) console.error('Failed to list folders:', result.error);
        break;
      }
      for (const f of result.data.folders || []) {
        if (/** @type {any} */ (f).virtual) continue;
        const path = f.path || f.name;
        if (!path || path.split('/').some((seg) => seg.startsWith('_'))) continue;
        if (seen.has(path)) continue;
        seen.add(path);
        found.push(path);
        queue.push(path);
      }
    }
    return found.sort();
  }

  /**
   * True when convId is already present in the store's listings — flat,
   * session hierarchy, archived, or system. A pushed status event for an
   * id the store has never seen is a freshly spawned subagent whose row
   * cannot exist yet (#1115 follow-up).
   * @param {string} convId
   */
  #knowsConversation(convId) {
    const inList = (/** @type {Array<any>} */ list) => (list || []).some((c) => c?.conv_id === convId);
    if (inList(this.#conversations) || inList(this.#archivedConversations) || inList(this.#systemConversations)) {
      return true;
    }
    return [...(this.#sessions || []), ...(this.#pinnedSessions || [])].some((s) => inList(s?.conversations));
  }

  /**
   * Debounced hierarchy refetch: a spawn batch fires several pushed events
   * (TURN_START + conversation_status per child) — one refetch covers them.
   * Without this, the hierarchy changes only appear on page reload or when
   * the parent's whole turn finishes (#1115 follow-up).
   */
  #scheduleSessionsRefresh() {
    clearTimeout(this.#sessionsRefreshTimer);
    this.#sessionsRefreshTimer = setTimeout(() => {
      void this.listSessions(this.#currentFolder);
    }, 300);
  }

  /**
   * Cancel an in-flight subagent turn (#1115). Sends the cancel signal for
   * the child conversation; the server routes it through the conversation's
   * turn machinery.
   * @param {string} convId
   */
  cancelSubagent(convId) {
    if (!convId) return;
    this.#ws.send({ type: MESSAGE_TYPES.CANCEL_TURN, conv_id: convId });
  }

  /**
   * Fetch the specialist profiles that can back standalone sessions
   * (#2339). The sidebar launcher renders from `agents` and hides itself
   * while the list is empty. A failed fetch keeps the previous list —
   * the launcher is an enhancement, not a listing the UI must recover.
   */
  async fetchAgents() {
    const result = await apiCall(() => DefaultService.listAgentsApiAgentsGet());
    if (!result.ok) {
      console.error('Failed to fetch agent profiles:', apiErrorMessage(result.error));
      return;
    }
    this.#agents = result.data?.agents || [];
    this.#emitChange();
  }

  /**
   * Create a conversation and select it. The model and folder default to the
   * current ones, so ⌘K matches the new-session menu's Chat item (#1443).
   * `agent` names a specialist profile (``agents/<name>.md``) the new session
   * boots pinned to (#2339); '' keeps the ordinary primary-agent conversation.
   * `ephemeral` asks for a Temporary chat (#2799): the flag rides the same
   * create request, and the conversation is additionally tracked in this
   * tab's in-memory Temporary set so the sidebar lists it while the tab is
   * open. Resolves with the created conversation (null on failure) so a caller
   * can act on the new conversation once it exists and is selected (#2520).
   * @param {string} [title]
   * @param {string} [model]
   * @param {string} [folder]
   * @param {string} [agent]
   * @param {boolean} [ephemeral]
   * @returns {Promise<ConversationMeta|null>}
   */
  async createConversation(title = '', model = this.#activeModel || this.#defaultModel, folder = this.#currentFolder, agent = '', ephemeral = false) {
    const result = await apiCall(() => DefaultService.createConversationApiConversationsPost({
      title, ...(model ? { model } : {}), ...(folder ? { folder } : {}), ...(agent ? { agent } : {}),
      ...(ephemeral ? { ephemeral: true } : {}),
    }));
    if (!result.ok) {
      // A failed create used to vanish silently: the new-session menu's Chat
      // item (or a send with no conversation selected) did nothing at all. Toast UX is out of
      // scope for #1415; the wrapper's wording is the record.
      console.error('Failed to create conversation:', apiErrorMessage(result.error));
      return null;
    }
    const conv = result.data;
    if (!conv) {
      // The transport resolved without a decodable body; keep the previous
      // state rather than inserting an undefined row.
      console.error('Failed to create conversation:', new Error('response body missing'));
      return null;
    }
    // Insert into local list and select
    this.#conversations.unshift(conv);
    // Temporary chats join the in-memory set before the selection emits its
    // change, so the first render already lists the row (#2799).
    if (ephemeral) this.#ephemeralConversations.set(conv.conv_id, conv);
    if (conv.model) this.#activeModel = conv.model;
    this.selectConversation(conv.conv_id);
    // Flush any message queued while the conversation was being created
    if (this.#pendingMessage) {
      const text = this.#pendingMessage;
      const atts = this.#pendingAttachments;
      this.#pendingMessage = null;
      this.#pendingAttachments = [];
      this.#uploadAndSend(conv.conv_id, text, atts);
    }
    // #1443 — the active sidebar renders the session hierarchy when it is
    // non-empty, so a new conversation is invisible until that list is
    // refetched. #1274 covered rename/archive/unarchive/move, not create.
    // Refetch the folder the conversation was created in, not
    // `#currentFolder`: the sidebar passes its rendered folder explicitly,
    // and a stale store folder would otherwise refetch the wrong listing
    // and leave the new row invisible.
    // Refresh after the queued message starts so the extra GET never delays
    // the first turn. A failed refresh surfaces through its own error state;
    // it no longer aborts the create.
    await this.listSessions(folder);
    return conv;
  }

  /**
   * Fork the selected conversation up to the message with `timestamp` (#1581).
   * Creates an independent conversation seeded with the sliced history, then
   * switches to it. Read-only child conversations cannot be forked from the
   * transcript view — the button is hidden for them too.
   * @param {string} timestamp
   * @returns {Promise<ConversationMeta|null>}
   */
  async forkConversation(timestamp) {
    const sourceConvId = this.#currentConvId;
    if (!sourceConvId || !timestamp) return null;
    if (parentConvIdOf(sourceConvId)) return null;
    const result = await apiCall(() => DefaultService.forkConversationApiConversationsIdForkPost(
      sourceConvId, { message_timestamp: timestamp },
    ));
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to fork conversation:', result.error);
      showToast(`Could not branch conversation: ${apiErrorMessage(result.error)}`);
      return null;
    }
    const conv = result.data;
    if (!conv) {
      console.error('Failed to fork conversation:', new Error('response body missing'));
      return null;
    }
    this.#conversations.unshift(conv);
    this.selectConversation(conv.conv_id);
    // The fork inherits the source folder; refresh that listing rather than
    // the store's folder, which can be stale for a deep-linked conversation.
    await this.listSessions(conv.folder ?? this.#currentFolder);
    return conv;
  }

  /**
   * Dissect an errored tool call into a new conversation (#1570): fork the
   * parent at the failing tool result and seed one debugging instruction.
   * @param {string} toolCallId
   * @returns {Promise<ConversationMeta|null>}
   */
  async dissectConversation(toolCallId) {
    const sourceConvId = this.#currentConvId;
    if (!sourceConvId || !toolCallId) return null;
    if (parentConvIdOf(sourceConvId)) return null;
    const result = await apiCall(() => DefaultService.forkConversationApiConversationsIdForkPost(
      sourceConvId,
      /** @type {any} */ ({ tool_call_id: toolCallId, template: 'dissect' }),
    ));
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to dissect conversation:', result.error);
      showToast(`Could not dissect conversation: ${apiErrorMessage(result.error)}`);
      return null;
    }
    const conv = result.data;
    if (!conv) return null;
    this.#conversations.unshift(conv);
    this.selectConversation(conv.conv_id);
    await this.listSessions(conv.folder ?? this.#currentFolder);
    return conv;
  }

  /**
   * Spawn a new top-level conversation seeded with a side-question thread
   * (#2196, #2318): every exchange up to the clicked answer, plus a
   * provenance note citing the parent conversation with a visible return
   * link. `sideHistory` carries the full thread; `question`/`answer` stay
   * backward-compatible for callers with a single exchange. Nothing is
   * copied from the parent — cross-conversation read tools cover further
   * context needs. Selects the new conversation, like create/fork/dissect.
   * @param {{parentConvId: string, question: string, answer?: string, sideHistory?: Array<{role: string, content: string}>|null}} options
   * @returns {Promise<ConversationMeta|null>}
   */
  async spawnFromSideQuestion({ parentConvId, question, answer = '', sideHistory = null }) {
    if (!parentConvId || (!question && !(sideHistory && sideHistory.length))) return null;
    /** @type {Record<string, unknown>} */
    const body = { question, answer };
    if (sideHistory && sideHistory.length) body.side_history = sideHistory;
    const result = await apiCall(() => DefaultService.handleSpawnSideQuestionApiConversationsIdSideQuestionSpawnPost(
      parentConvId,
      /** @type {any} */ (body),
    ));
    if (!result.ok) {
      if (!(result.error instanceof ApiError)) console.error('Failed to spawn conversation:', result.error);
      showToast(`Could not start new conversation: ${apiErrorMessage(result.error)}`);
      return null;
    }
    const conv = result.data;
    if (!conv) {
      console.error('Failed to spawn conversation:', new Error('response body missing'));
      return null;
    }
    this.#conversations.unshift(conv);
    this.selectConversation(conv.conv_id);
    await this.listSessions(conv.folder ?? this.#currentFolder);
    return conv;
  }

  /** @param {string} convId @param {string} title */
  async renameConversation(convId, title) {
    const result = await apiCall(() => DefaultService.renameConversationApiConversationsIdPatch(convId, { title }));
    if (!result.ok) {
      // The rename prompt was accepted; a failure must not vanish silently.
      console.error('Failed to rename conversation:', apiErrorMessage(result.error));
      return;
    }
    const updated = result.data;
    this.#conversations = this.#conversations.map(c =>
      c.conv_id === convId ? { ...c, ...updated } : c
    );
    this.#emitChange();
    // #1274 — the sidebar hierarchy renders from sessions, not the flat list;
    // refresh it so a rename shows without a page reload.
    await this.listSessions(this.#currentFolder);
  }

  /**
   * Request an on-demand title regeneration for a conversation (#1156).
   * Server-side side-effect command handled via websocket like /retitle.
   * @param {string} convId
   */
  retitleConversation(convId) {
    if (!convId) return;
    this.#ws.send({ type: MESSAGE_TYPES.SEND, conv_id: convId, text: SIDE_EFFECT_COMMANDS.RETITLE });
  }

  /**
   * Move a conversation (a session's root) into a folder; '' is the top level.
   * Returns false when the move failed so callers can tell the user (#1277).
   * @param {string} convId @param {string} folder
   * @returns {Promise<boolean>}
   */
  async moveConversation(convId, folder) {
    const result = await apiCall(() => DefaultService.renameConversationApiConversationsIdPatch(convId, { folder }, true));
    if (!result.ok) {
      // The move picker toasts the failure; this method only reports it.
      if (!(result.error instanceof ApiError)) console.error('Failed to move conversation:', result.error);
      return false;
    }
    // Re-fetch current folder listing
    await this.listConversations(this.#currentFolder);
    // #1274 — a folder move changes which session group the conversation
    // belongs to; refresh the hierarchy so it follows. #1277 — the write
    // must update both sources or the Chats listing keeps the stale folder.
    await this.listSessions(this.#currentFolder);
    return true;
  }

  /** @param {string} convId */
  async archiveConversation(convId) {
    const result = await apiCall(() => DefaultService.archiveConversationApiConversationsIdArchivePost(convId, true));
    if (!result.ok) {
      // The row's archive action must not vanish silently.
      console.error('Failed to archive conversation:', apiErrorMessage(result.error));
      return;
    }
    // If we're viewing the archived conversation, deselect it
    if (this.#currentConvId === convId) {
      this.#currentConvId = null;
      this.#messageStore.clear();
    }
    // Re-fetch current folder listing
    await this.listConversations(this.#currentFolder);
    // #1274 — the archived conversation must leave the sidebar hierarchy too;
    // it renders from sessions, which the flat-list refetch above does not touch.
    await this.listSessions(this.#currentFolder);
  }

  /** @param {string} convId */
  async deleteConversation(convId) {
    const result = await apiCall(() => DefaultService.deleteConversationApiConversationsIdDelete(convId, true));
    if (!result.ok) {
      // The row's delete action must not vanish silently.
      console.error('Failed to delete conversation:', apiErrorMessage(result.error));
      return;
    }
    // Release the deleted conversation's retained state (#2708): a closed
    // conversation must not keep occupying a bounded cache slot, and the
    // pin dies with the entry (delete() releases it).
    this.#conversationStatuses.delete(convId);
    this.#statusRevisions.delete(convId);
    // A deleted Temporary chat leaves the in-memory set with it (#2799).
    this.#ephemeralConversations.delete(convId);
    // If we're viewing the deleted conversation, deselect it
    if (this.#currentConvId === convId) {
      this.#currentConvId = null;
      this.#messageStore.clear();
    }
    // Re-fetch archived listing to update folder counts. This is the only
    // refresh delete needs: a deleted conversation was already out of the
    // active hierarchy (it left when archived), so no sessions refetch — and
    // the listArchivedConversations emission above re-renders the section.
    await this.listArchivedConversations(this.#archivedCurrentFolder);
  }

  /** @param {string} convId */
  async unarchiveConversation(convId) {
    const result = await apiCall(() => DefaultService.unarchiveConversationApiConversationsIdUnarchivePost(convId, true));
    if (!result.ok) {
      // The row's unarchive action must not vanish silently.
      console.error('Failed to unarchive conversation:', apiErrorMessage(result.error));
      return;
    }
    // Re-fetch archived listing
    await this.listArchivedConversations(this.#archivedCurrentFolder);
    // #1274 — the restored conversation must reappear in the sidebar hierarchy.
    await this.listSessions(this.#currentFolder);
  }

  // -- Folder management (REST) -----------------------------------------------

  /** @param {string} path */
  async createFolder(path) {
    const result = await apiCall(() => DefaultService.createConvFolderApiConversationsFoldersPost({ path }, true));
    if (!result.ok) {
      // The caller alerts on the returned false; keep the diagnostic log.
      console.error('Failed to create folder:', result.error instanceof ApiError ? result.error.body?.error : result.error);
      return false;
    }
    await this.listConversations(this.#currentFolder);
    return true;
  }

  /** @param {string} path */
  async deleteFolder(path) {
    const result = await apiCall(() => DefaultService.deleteConvFolderApiConversationsFoldersPathDelete(path, true));
    if (!result.ok) {
      console.error('Failed to delete folder:', result.error instanceof ApiError ? result.error.body?.error : result.error);
      return false;
    }
    await this.listConversations(this.#currentFolder);
    return true;
  }

  /** @param {string} oldPath @param {string} newPath */
  async renameFolder(oldPath, newPath) {
    const result = await apiCall(() => DefaultService.renameConvFolderApiConversationsFoldersPathPut(oldPath, { path: newPath }, true));
    if (!result.ok) {
      console.error('Failed to rename folder:', result.error instanceof ApiError ? result.error.body?.error : result.error);
      return false;
    }
    await this.listConversations(this.#currentFolder);
    return true;
  }

  // -- WebSocket-based actions (chat streaming) --------------------------------

  /**
   * @param {string} convId
   * @param {string} [title]
   */
  selectConversation(convId, title = '') {
    // Pin the selected conversation so eviction never takes its status
    // (#2708); switching away releases the previous conversation's pins.
    const prevConvId = this.#currentConvId;
    if (prevConvId && prevConvId !== convId) {
      this.#conversationStatuses.unpin(prevConvId);
      this.#statusRevisions.unpin(prevConvId);
    }
    this.#conversationStatuses.pin(convId);
    this.#statusRevisions.pin(convId);
    this.#currentConvId = convId;
    // Never carry the previous conversation's name into the new tab title.
    this.#currentConvTitle = title || this.getConversationTitle(convId);
    if (this.#conversationStatuses.get(convId) === 'finished') {
      this.#setConversationStatus(convId, 'idle');
    }
    this.#busy = false;
    this.#messageStore.clear();
    this.#toolStatusStore.clear();
    this.#contextUsage = 0;
    this.#contextLimit = 0;
    this.#activeModel = '';
    // Delegated children are viewable read-only (#1115): only the parent
    // conversation can be prompted. Child-shaped ids are gated immediately
    // — don't wait for the server's CONV_SELECTED read_only echo, or the
    // input blinks enabled for the round-trip.
    this.#readOnly = Boolean(parentConvIdOf(convId));
    // #2358 — arm the one-shot sidebar navigation: the next conv_selected for
    // this conversation may move the sidebar to the chat's parent folder.
    this.#folderNavConvId = convId;
    this.#ws.send({ type: MESSAGE_TYPES.SELECT_CONV, conv_id: convId });
    this.#ws.send({ type: MESSAGE_TYPES.LOAD_HISTORY, conv_id: convId, limit: 50 });
    // Not on socket `open`: #704's guard says a reconnect with nothing
    // selected puts nothing on the wire, and this list is not worth weakening
    // it for. The accepted cost is an empty menu until a conversation exists.
    this.#ws.send({ type: MESSAGE_TYPES.LIST_COMMANDS });
    this.#emitChange();
  }

  /**
   * Re-subscribe the (re)connected socket to the current conversation.
   *
   * Reuses `select_conv` rather than a bespoke wire type because
   * `_handle_select_conv` already subscribes the socket (`web/websocket.py:173`)
   * and its `conv_selected` reply is idempotent for the client. Mirrors the
   * TUI's `__reconnected` handler (`tui/src/App.tsx:83`).
   *
   * No-op when nothing is selected: there is no stream to rejoin, and the
   * initial connect is handled by app.js's one-shot open handler.
   */
  #resubscribe() {
    if (!this.#currentConvId) return;
    this.#ws.send({ type: MESSAGE_TYPES.SELECT_CONV, conv_id: this.#currentConvId });
    // Re-ask every time, not once: an MCP server that connected while we were
    // disconnected contributes prompts the cached list has never seen.
    this.#ws.send({ type: MESSAGE_TYPES.LIST_COMMANDS });
    // Full refetch of history for the active conversation
    this.#busy = false;
    this.#messageStore.clear();
    this.#toolStatusStore.clear();
    this.#ws.send({ type: MESSAGE_TYPES.LOAD_HISTORY, conv_id: this.#currentConvId, limit: 50 });
  }

  /**
   * @param {string} text
   * @param {Array<AttachmentResponse | PendingAttachment>} [attachments]
   */
  sendMessage(text, attachments = []) {
    if (!text.trim() && !attachments.length) return;
    if (!this.#currentConvId) {
      // No conversation selected — create one and queue the message
      this.#pendingMessage = text;
      this.#pendingAttachments = attachments;
      this.createConversation();
      return;
    }
    // Delegated children are read-only (#1115): the transcript is inspectable
    // but not promptable. The server refuses sends to child conversations
    // too; this keeps the optimistic local echo from lying about it.
    if (parentConvIdOf(this.#currentConvId)) return;
    // Side-effect commands (terminal, retitle, update — #442, #1156, #981) are
    // human-only: they run NO agent turn, so they must not engage the
    // conversation's busy/turn machinery. Sending them like a normal message
    // would set `#busy` with nothing to clear it (the server sends no
    // MESSAGE_COMPLETE for them) — a perpetual spinner. Fire them off without
    // the busy flag or an optimistic user echo. Mirrors the server-side guards
    // in _handle_send.
    if (isSideEffectCommand(text)) {
      this.#ws.send({ type: MESSAGE_TYPES.SEND, conv_id: this.#currentConvId, text });
      return;
    }
    // Capture the turn's busy state BEFORE the optimistic update below sets
    // `#busy = true` (#1442). A Send while a turn runs steers it; an idle
    // Send omits the flag so the server starts a normal turn. The flag is
    // omitted (not `false`) for idle sends so the frame matches older clients.
    const wasBusy = this.#busy;
    // Optimistically add user message
    const userMsg = { role: 'user', content: text, timestamp: new Date().toISOString() };
    if (attachments.length) userMsg.attachments = attachments;
    this.#messageStore.pushMessage(userMsg);
    this.#busy = true;
    this.#setConversationStatus(this.#currentConvId, 'busy');
    this.#messageStore.clearStreamingText();
    this.#toolStatusStore.clearToolStatus();
    const wsMsg = { type: MESSAGE_TYPES.SEND, conv_id: this.#currentConvId, text };
    if (attachments.length) wsMsg.attachments = attachments;
    if (wasBusy) wsMsg.steering = true;
    const wikiPage = /** @type {any} */ (window).getOpenWikiPage?.();
    if (wikiPage) wsMsg.wiki_page = wikiPage;
    // While the socket is down the client queues the frame instead of dropping
    // it (#1416); track it so a delivery failure can be surfaced on the echo.
    if (this.#ws.send(wsMsg)) {
      this.#pendingSends.push({ frame: wsMsg, text, wasBusy });
    }
    this.#emitChange();
  }

  /**
   * "Talk to Moka" dispatch (#2515): switch the client to the user's
   * Home/Lobby conversation and send `text` there as a user message, so the
   * agent opens the thread with the raw material in hand instead of
   * re-deriving it. Home resolves lazily through
   * `GET /api/conversations/home` (cached for the page load; a failed
   * resolution is not cached, so the next dispatch retries).
   * @param {string} text Structured payload to hand the agent.
   * @returns {Promise<string|null>} The Home conv id, or null when Home
   *   cannot be resolved or the text is blank (the caller toasts).
   */
  async sendToHome(text) {
    if (!text?.trim()) return null;
    let homeId;
    try {
      homeId = await this.#resolveHomeConvId();
    } catch (e) {
      console.warn('sendToHome: failed to resolve Home conversation', e);
      return null;
    }
    if (!homeId) return null;
    this.selectConversation(homeId);
    this.sendMessage(text);
    return homeId;
  }

  /**
   * Resolve (once) the user's Home/Lobby conv id. The promise is cleared on
   * failure so a later dispatch retries rather than replaying the error.
   * @returns {Promise<string|null>}
   */
  #resolveHomeConvId() {
    if (!this.#homeConvPromise) {
      const pending = DefaultService.getHomeConversationApiConversationsHomeGet()
        .then((data) => data?.conv_id || null);
      this.#homeConvPromise = pending;
      pending.catch(() => {
        if (this.#homeConvPromise === pending) this.#homeConvPromise = null;
      });
    }
    return this.#homeConvPromise;
  }

  /**
   * A queued outbound frame could not be delivered (#1416): mark its optimistic
   * echo as failed and release the turn's busy state if this send set it.
   * @param {object} message - The failed frame (send-failed detail)
   */
  #handleSendFailed(message) {
    if (!message || message.type !== MESSAGE_TYPES.SEND) return;
    const idx = this.#pendingSends.findIndex((s) => s.frame === message);
    if (idx < 0) return; // not one of our queued sends, or already resolved
    const { text, wasBusy } = this.#pendingSends[idx];
    this.#pendingSends.splice(idx, 1);
    if (message.conv_id !== this.#currentConvId) return; // echo cleared with the conversation
    const marked = this.#messageStore.markUserMessageFailed(text);
    if (!wasBusy) {
      // This send set the busy flag; release it so the spinner resolves.
      this.#busy = false;
      if (this.#currentConvId) {
        this.#setConversationStatus(this.#currentConvId, 'idle');
      }
    }
    if (marked || !wasBusy) this.#emitChange();
  }

  /**
   * Upload any pending File objects, then send the message.
   * @param {string} convId
   * @param {string} text
   * @param {Array<AttachmentResponse | PendingAttachment>} attachments
   */
  async #uploadAndSend(convId, text, attachments) {
    /** @type {AttachmentResponse[]} */
    const uploaded = [];
    for (const att of attachments) {
      if ('file' in att) {
        try {
          const result = await uploadFile(convId, att.file);
          uploaded.push(result);
        } catch (err) {
          console.warn('Upload failed:', err.message);
        }
      } else {
        uploaded.push(att);
      }
    }
    this.sendMessage(text, uploaded);
  }

  /** @param {string} model */
  setModel(model) {
    this.#activeModel = model;
    if (this.#currentConvId) {
      this.#ws.send({ type: MESSAGE_TYPES.SET_MODEL, conv_id: this.#currentConvId, model });
    }
    this.#emitChange();
  }

  cancelTurn() {
    if (!this.#currentConvId) return;
    this.#ws.send({ type: MESSAGE_TYPES.CANCEL_TURN, conv_id: this.#currentConvId });
  }

  /**
   * In-place edit and resend (#2735): replace a user message — and every
   * turn after it — with `text`, inside this conversation. The server owns
   * the guards (idle turn, user-row anchor, compaction boundary) and the
   * truncate → broadcast → enqueue sequence; a refusal comes back as an
   * `error` frame tagged `edit_rejected`, and the accepted edit arrives as
   * a `conversation_truncated` broadcast that reloads every tab from the
   * truncated archive. No optimistic edit here: the reload is the single
   * source of truth, so nothing local can drift from the server's decision.
   * Attachment references ride along server-side from the archived row.
   * @param {string} timestamp archive timestamp of the user message to edit
   * @param {string} text revised message text
   */
  editMessage(timestamp, text) {
    if (!this.#currentConvId || !timestamp) return;
    // Delegated children are read-only (#1115), same guard as sendMessage
    // and forkConversation: the transcript is inspectable, not promptable.
    if (parentConvIdOf(this.#currentConvId)) return;
    this.#ws.send({
      type: MESSAGE_TYPES.EDIT_MESSAGE,
      conv_id: this.#currentConvId,
      message_timestamp: timestamp,
      text,
    });
  }

  /** @param {string} [before] timestamp cursor */
  loadMoreHistory(before = '') {
    if (!this.#currentConvId) return;
    const cursor = before || (this.#messageStore.currentMessages[0]?.timestamp || '');
    this.#ws.send({ type: MESSAGE_TYPES.LOAD_HISTORY, conv_id: this.#currentConvId, limit: 50, before: cursor });
  }

  /**
   * @param {string} contextId
   * @param {string} tool
   * @param {string} toolCallId
   * @param {boolean} approved
   * @param {object} [extra]
   */
  respondToConfirm(contextId, tool, toolCallId = '', approved = false, extra = {}) {
    this.#toolStatusStore.respondToConfirm(contextId, tool, toolCallId, approved, extra);
  }

  /**
   * Send a widget_response for an input widget submission.
   * @param {string} toolCallId
   * @param {object} data
   */
  respondToWidget(toolCallId, data) {
    this.#toolStatusStore.respondToWidget(toolCallId, data);
  }

  // -- WebSocket message handling (chat streaming) ----------------------------

  /** @param {object} msg */
  #handleMessage(msg) {
    // Delegate to sub-stores first
    if (this.#messageStore.handleMessage(msg, this.#currentConvId)) {
      // Handle side effects that live in ConversationStore
      if (msg.type === MESSAGE_TYPES.CONV_HISTORY && msg.conv_id === this.#currentConvId) {
        if (msg.context_limit) this.#contextLimit = msg.context_limit;
        // Prefer the last turn's recorded usage (#1275); older servers send
        // only the history estimate.
        if (msg.context_usage) this.#contextUsage = msg.context_usage;
        else if (msg.estimated_tokens) this.#contextUsage = msg.estimated_tokens;
        if (msg.active_model) this.#activeModel = msg.active_model;
        if (msg.available_models) this.#availableModels = msg.available_models;
        // Grouped payload (#1441). Older servers omit it: keep whatever flat
        // list arrived and let the getter synthesize a single group.
        if (Array.isArray(msg.model_groups)) this.#modelGroups = msg.model_groups;
        else if ('available_models' in msg) this.#modelGroups = [];
        // `in` (not truthiness): an explicitly cleared default arrives as ''
        // and must clear the stale marker (#1211).
        if ('default_model' in msg) this.#defaultModel = msg.default_model || '';
        if (msg.read_only) this.#readOnly = true;
        if (msg.turn_active) this.#busy = true;
        // Restore pending confirmation from server state (survives reload)
        if (msg.pending_confirmation) {
          this.#toolStatusStore.handleMessage({
            type: MESSAGE_TYPES.CONFIRM_REQUEST,
            conv_id: this.#currentConvId,
            ...msg.pending_confirmation,
          }, this.#currentConvId);
        }
      }
      if (msg.type === MESSAGE_TYPES.MESSAGE_COMPLETE && msg.conv_id === this.#currentConvId) {
        this.#toolStatusStore.clearToolStatus();
        if (msg.final) {
          this.#busy = false;
          this.#setConversationStatus(msg.conv_id, 'idle');
          // #1005 — prefer the explicit context_usage field (the meter's
          // value, which reflects the post-compaction estimate on a
          // compacting turn); fall back to usage.prompt_tokens for older
          // servers that predate the dedicated field. usage.prompt_tokens
          // itself has a different meaning (the last LLM call's actual prompt
          // size) — only the fallback path above treats it as a meter value,
          // matching the historical behavior before #1005.
          const meter = msg.context_usage ?? msg.usage?.prompt_tokens;
          if (meter) this.#contextUsage = meter;
          if (msg.context_limit) this.#contextLimit = msg.context_limit;
          this.listConversations(this.#currentFolder);
          // Refresh the session hierarchy: a finished turn may have spawned
          // subagent children (#1115) that only a refetch will reveal.
          this.listSessions(this.#currentFolder);
        }
      }
      // #2188 review — a failed turn arrives as an ERROR tagged
      // kind=turn_error; the message store renders it as an inline row and
      // claims it here, so the generic ERROR branch below never runs. Wind
      // the turn machinery down explicitly or the composer stays busy after
      // a failed turn.
      if (msg.type === MESSAGE_TYPES.ERROR && msg.kind === 'turn_error') {
        this.#setConversationStatus(msg.conv_id || this.#currentConvId, 'idle');
        this.#busy = false;
        this.#toolStatusStore.clearToolStatus();
      }
      // A streamed chunk coalesces into one notification per frame (#2862);
      // every other delegated message still notifies synchronously.
      if (msg.type === MESSAGE_TYPES.CHUNK) this.#emitChangeSoon();
      else this.#emitChange();
      return;
    }

    if (this.#toolStatusStore.handleMessage(msg, this.#currentConvId)) {
      this.#emitChange();
      return;
    }

    // Messages handled directly by ConversationStore
    switch (msg.type) {
      case MESSAGE_TYPES.CONV_SELECTED:
        if (msg.read_only) this.#readOnly = true;
        // The server names the conversation it just subscribed. Listings are
        // folder-scoped, so for a deep link into another folder this is the
        // only title available (#1503). A late reply for a conversation we
        // already left must not rename the current tab.
        if (msg.title && msg.conv_id === this.#currentConvId) {
          this.#currentConvTitle = msg.title;
        }
        // #2358 — the server names the conversation's sidebar home (folder +
        // section). Announce it so the sidebar navigates to the chat's parent
        // folder on selection, from any avenue (search, notification, deep
        // link, another folder). One-shot per user selection: a reconnect
        // resubscribe re-sends select_conv without a new selection, and its
        // reply must not yank the sidebar the user browsed (#1503).
        if (msg.conv_id && msg.conv_id === this.#folderNavConvId) {
          this.#folderNavConvId = null;
          if (msg.conv_id === this.#currentConvId && ('folder' in msg || 'section' in msg)) {
            this.dispatchEvent(new CustomEvent('conv-folder', {
              detail: { convId: msg.conv_id, folder: msg.folder || '', section: msg.section || '' },
            }));
          }
        }
        // Restore pending confirmation from server state (survives reload)
        if (msg.pending_confirmation) {
          this.#toolStatusStore.handleMessage({
            type: MESSAGE_TYPES.CONFIRM_REQUEST,
            conv_id: msg.conv_id || this.#currentConvId,
            ...msg.pending_confirmation,
          }, this.#currentConvId);
        }
        break;

      case MESSAGE_TYPES.CONVERSATION_STATUS: {
        const convId = msg.conv_id;
        if (convId) {
          if (msg.status === 'finished') {
            if (convId === this.#currentConvId) {
              this.#setConversationStatus(convId, 'idle');
            } else {
              this.#setConversationStatus(convId, 'finished');
            }
          } else {
            this.#setConversationStatus(convId, msg.status || 'idle');
          }
          this.#emitChange();
          // A pushed status for a conversation the store has never seen is
          // a freshly spawned subagent — refetch the hierarchy so its row
          // appears without a page reload (#1115 follow-up).
          if (!this.#knowsConversation(convId)) this.#scheduleSessionsRefresh();
        }
        break;
      }

      case MESSAGE_TYPES.CONV_RENAMED: {
        // #1072 — background auto-titling renamed a conversation; patch the
        // in-memory listing so the sidebar re-renders without a refetch.
        const convId = msg.conv_id;
        const conv = convId ? this.#conversations.find((c) => c.conv_id === convId) : undefined;
        if (conv && msg.title) {
          conv.title = msg.title;
          if (msg.updated_at) {
            conv.updated_at = msg.updated_at;
            this.#conversations.sort((a, b) => (a.updated_at < b.updated_at ? 1 : -1));
          }
        }
        // A rename pushed for the selected conversation updates the tab title
        // even when no listing holds that conversation (#1503).
        if (convId === this.#currentConvId && msg.title) {
          this.#currentConvTitle = msg.title;
        }
        // #1274 — the sidebar hierarchy renders from sessions, which this patch
        // does not touch. Refresh it (debounced) when the renamed conversation is
        // present, so a background title change shows without a page reload. Gated
        // on the hierarchy containing it: an unlisted id needs no refetch.
        if (convId && msg.title && this.#sessions.some(
          (s) => (s?.conversations || []).some((c) => c?.conv_id === convId),
        )) {
          this.#scheduleSessionsRefresh();
        }
        break;
      }

      case MESSAGE_TYPES.TURN_START:
        if (msg.conv_id) {
          this.#setConversationStatus(msg.conv_id, 'busy');
          // Newly spawned subagent mid-parent-turn: its row doesn't exist
          // yet — refetch the hierarchy (debounced) (#1115 follow-up).
          if (!this.#knowsConversation(msg.conv_id)) this.#scheduleSessionsRefresh();
        }
        if (!msg.conv_id || msg.conv_id === this.#currentConvId) {
          this.#busy = true;
          this.#messageStore.clearStreamingText();
          this.#toolStatusStore.clearToolStatus();
        }
        break;

      case MESSAGE_TYPES.STREAM_STATE:
        // #1439 — a full history load carries the unarchived segment, so a
        // client that switched away mid-turn rebuilds what it missed. Apply
        // only for the visible conversation with a live turn; a late frame
        // for a conversation we left must not resurrect streaming text.
        if (msg.conv_id === this.#currentConvId && this.#busy) {
          this.#messageStore.setStreamingState(msg.text || '', msg.thinking || '');
          this.#emitChange();
        }
        break;

      case MESSAGE_TYPES.TURN_COMPLETE:
        // A finished turn leaves no stale streaming block (#1439).
        if (!msg.conv_id || msg.conv_id === this.#currentConvId) {
          this.#messageStore.clearStreamingText();
          this.#emitChange();
        }
        break;

      case MESSAGE_TYPES.CONVERSATION_TRUNCATED:
        // In-place edit and resend (#2735): the server truncated the
        // archive. Clear the transcript and reload from it so this tab —
        // and every other tab subscribed to the conversation — converges
        // on the truncated history before the new turn's events land. The
        // notice says aloud what truncation does not undo: side effects.
        if (msg.conv_id === this.#currentConvId) {
          this.#messageStore.clear();
          this.#toolStatusStore.clearToolStatus();
          this.#ws.send({ type: MESSAGE_TYPES.LOAD_HISTORY, conv_id: this.#currentConvId, limit: 50 });
          if (msg.notice) showToast(msg.notice);
        }
        break;

      case MESSAGE_TYPES.MODEL_CHANGED:
        if (msg.conv_id === this.#currentConvId) {
          this.#activeModel = msg.model || '';
          this.#emitChange();
        }
        break;

      case MESSAGE_TYPES.MODELS_AVAILABLE:
        if (msg.available_models) this.#availableModels = msg.available_models;
        this.#modelGroups = Array.isArray(msg.model_groups) ? msg.model_groups : [];
        // `in` (not truthiness): an explicitly cleared default arrives as ''
        // and must clear the stale marker (#1211).
        if ('default_model' in msg) this.#defaultModel = msg.default_model || '';
        break;

      case MESSAGE_TYPES.COMMAND_LIST:
        if (msg.commands) this.#commands = msg.commands;
        break;

      case MESSAGE_TYPES.SWITCH_CONVERSATION: {
        const targetId = msg.target_conv_id;
        if (targetId && targetId !== this.#currentConvId) {
          this.selectConversation(targetId, msg.title || '');
          if (!this.#knowsConversation(targetId)) {
            this.listConversations(this.#currentFolder);
            this.#scheduleSessionsRefresh();
          }
        }
        break;
      }

      case MESSAGE_TYPES.ERROR:
        console.error('Server error:', msg.message);
        // #2735 — an in-place edit refusal is user-facing: toast the
        // server's reason instead of leaving it in the console only.
        if (msg.kind === 'edit_rejected' && (!msg.conv_id || msg.conv_id === this.#currentConvId)) {
          showToast(msg.message);
        }
        if (msg.conv_id) {
          this.#setConversationStatus(msg.conv_id, 'idle');
        } else if (this.#currentConvId) {
          this.#setConversationStatus(this.#currentConvId, 'idle');
        }
        if (!msg.conv_id || msg.conv_id === this.#currentConvId) {
          this.#busy = false;
          this.#toolStatusStore.clearToolStatus();
        }
        if (this.#currentConvId && this.#messageStore.currentMessages.length === 0) {
          this.#currentConvId = null;
        }
        break;

      default:
        break;
    }
    this.#emitChange();
  }

  #emitChange() {
    this.dispatchEvent(new CustomEvent('change'));
  }

  /**
   * Coalesce a burst of streamed chunks into one change notification per
   * animation frame (#2862). Chunks arrive faster than frames; notifying per
   * chunk renders the streaming row once per chunk, which blocks the main
   * thread in ever-lengthening slices during a long turn. With coalescing,
   * every chunk within a frame produces exactly one render that sees the
   * latest text. Non-chunk events keep their synchronous notification.
   */
  #emitChangeSoon() {
    if (this.#streamChangePending) return;
    this.#streamChangePending = true;
    const schedule = typeof requestAnimationFrame === 'function'
      ? /** @type {(cb: () => void) => void} */ (requestAnimationFrame)
      : /** @type {(cb: () => void) => void} */ ((cb) => setTimeout(cb, 0));
    schedule(() => {
      this.#streamChangePending = false;
      this.#emitChange();
    });
  }
}
