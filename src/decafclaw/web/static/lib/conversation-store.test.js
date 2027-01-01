import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// The store toasts a failed fork (pre-existing UX); mock it so tests can
// assert the surfaced message instead of touching a toast container.
vi.mock('./toast.js', () => ({ showToast: vi.fn() }));

import { ConversationStore, parentConvIdOf } from './conversation-store.js';
import { showToast } from './toast.js';
import { CHILD_ID_SEPARATOR, SIDE_EFFECT_COMMANDS } from './constants.js';
import { MESSAGE_TYPES } from './message-types.js';
import { MAX_RETAINED_CONVS } from './bounded-map.js';
// The wire-type manifest, not the generated JS constants: the manifest is the
// only place `direction` is recorded, and reading it directly means a renamed
// or removed type changes this set instead of silently shrinking it (a
// `MESSAGE_TYPES.GONE` reference would just evaluate to `undefined`, and
// tsconfig excludes `**/*.test.js` so nothing would flag it).
import wireManifest from '../../message_types.json';
// Shared socket stand-in, store factory, and settle helper (#1422): one FakeWS
// for every store test instead of a per-file copy.
import { FakeWS, flush, makeStore } from './test-utils.js';

/**
 * Client→server message types that exist today and are NOT subscription
 * requests. A resubscribe must be something *other* than one of these — e.g.
 * a re-sent `select_conv` or a purpose-built `resubscribe` type. Deliberately a
 * deny-list rather than an allow-list so the assertion stays agnostic about
 * which of those two designs the fix picks. `SELECT_CONV` is absent on purpose.
 */
const NON_SUBSCRIBE_TYPES = new Set([
  MESSAGE_TYPES.LOAD_HISTORY,
  MESSAGE_TYPES.SEND,
  MESSAGE_TYPES.CANCEL_TURN,
  MESSAGE_TYPES.SET_MODEL,
  MESSAGE_TYPES.SET_EFFORT,
  MESSAGE_TYPES.WIDGET_RESPONSE,
  MESSAGE_TYPES.CONFIRM_RESPONSE,
]);

/**
 * Every wire type the *server* actually dispatches on, derived from the
 * manifest's `direction`. A resubscribe has to be one of these: an invented
 * type (`{type: 'resubscribe'}` with no manifest entry and no handler), or a
 * missing `type`, or a server→client type echoed back, all reach the server as
 * `ws: unknown inbound message type` and come back as an error frame — the bug
 * unfixed with a green board.
 */
const CLIENT_TO_SERVER_TYPES = new Set(
  Object.entries(wireManifest.messages)
    .filter(([, spec]) => /** @type {any} */ (spec).direction === 'client_to_server')
    .map(([name]) => name),
);

/** Where `listConversations()` (no folder) fetches — conversation-store.js:181. */
const CONVERSATIONS_URL = '/api/conversations';

describe('ConversationStore reconnect handling', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  beforeEach(() => {
    // The `open` handler calls listConversations(), which fetches. Stub it to
    // an empty listing so the handler neither throws nor leaves an unhandled
    // rejection that could be mistaken for the assertion failure below.
    fetchMock = vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    ws = new FakeWS();
  });

  // Harness guard, not a criterion: if the manifest import or its relative
  // path ever breaks, CLIENT_TO_SERVER_TYPES silently empties and C1's
  // membership assertion below starts failing for a reason that has nothing to
  // do with the store. Fail here instead, where the message says so.
  it('reads client→server wire types from the manifest', () => {
    expect(CLIENT_TO_SERVER_TYPES.size).toBeGreaterThan(0);
    expect(CLIENT_TO_SERVER_TYPES).toContain(MESSAGE_TYPES.SELECT_CONV);
    expect(CLIENT_TO_SERVER_TYPES).not.toContain(MESSAGE_TYPES.CONV_SELECTED);
  });

  // C1: a reconnect must re-subscribe the fresh socket to the selected
  // conversation. Without it the server has no record of this socket's
  // interest, so every broadcast for `c1` (canvas updates, turn events) is
  // delivered to nobody until a full page reload.
  it('resubscribes the reopened socket to the selected conversation', async () => {
    const store = makeStore(ws);

    store.selectConversation('c1');
    await flush();

    /**
     * Assert one reconnect's worth of traffic, then reset the recorders so the
     * next reopen is measured on its own. Called twice: a one-shot guard
     * (`if (done) return;`) resubscribes the *first* reconnect and leaves every
     * later one broken, which is exactly the shape of the bug being fixed.
     * @param {number} round
     */
    const expectResubscribed = (round) => {
      const where = `reconnect #${round}`;

      // Checked first, and passing today: the pre-existing `open` handler
      // refreshes the conversation list (conversation-store.js:128). Rewriting
      // that line instead of adding alongside it would green the resubscribe
      // assertions below while silently killing list refresh on every
      // reconnect. Ordering it here also keeps this test's present-day failure
      // message about the missing resubscribe rather than the fetch stub.
      const listCalls = fetchMock.mock.calls.filter(([url]) => url === CONVERSATIONS_URL);
      expect(
        listCalls,
        `${where}: no fetch of ${CONVERSATIONS_URL} — the open handler's `
          + 'listConversations() refresh was replaced rather than added to',
      ).not.toHaveLength(0);

      const forC1 = ws.sent.filter((m) => /** @type {any} */ (m).conv_id === 'c1');
      expect(forC1, `${where}: nothing sent for c1`).not.toHaveLength(0);

      // Not merely a history refetch that happens to mention c1.
      const candidates = forC1.filter(
        (m) => !NON_SUBSCRIBE_TYPES.has(/** @type {any} */ (m).type),
      );
      const sentTypes = JSON.stringify(ws.sent.map((m) => /** @type {any} */ (m).type));
      expect(
        candidates,
        `${where}: sent ${sentTypes} — none is a subscribe (all are known non-subscribe types)`,
      ).not.toHaveLength(0);

      // The subscribing message has to be a type the server dispatches on.
      // Without this, `send({type: 'resubscribe', conv_id})` with no manifest
      // entry and no handler passes while the server answers with an error.
      const registered = candidates.filter(
        (m) => CLIENT_TO_SERVER_TYPES.has(/** @type {any} */ (m).type),
      );
      expect(
        registered.map((m) => /** @type {any} */ (m).type),
        `${where}: candidate types ${JSON.stringify(candidates.map((m) => /** @type {any} */ (m).type))} `
          + `include no registered client→server type (manifest: ${[...CLIENT_TO_SERVER_TYPES].join(', ')})`,
      ).not.toHaveLength(0);

      ws.sent = [];
      fetchMock.mockClear();
    };

    // Only what the reconnect itself sends is under test.
    ws.sent = [];
    fetchMock.mockClear();

    ws.fireOpen();
    await flush();
    expectResubscribed(1);

    ws.fireOpen();
    await flush();
    expectResubscribed(2);
  });

  // G4a: Web UI resync — a reconnect re-sends SELECT_CONV, LIST_COMMANDS, and LOAD_HISTORY
  // to ensure that any changes made during the outage are fully refetched and reconciled.
  it('refetches history and updates the transcript when the socket reopens', async () => {
    const store = makeStore(ws);

    store.selectConversation('c1');
    await flush();

    // Real path: history arrives as a server→client conv_history frame.
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      has_more: false,
      messages: [
        { role: 'user', content: 'hello', timestamp: '2026-01-01T00:00:00Z' },
        { role: 'assistant', content: 'hi there', timestamp: '2026-01-01T00:00:01Z' },
      ],
    });
    expect(store.currentMessages.map((m) => m.content)).toEqual(['hello', 'hi there']);

    // Reopen/Reconnect
    ws.sent = [];
    ws.fireOpen();
    await flush();

    expect(store.currentConvId).toBe('c1');
    const historyRequests = ws.sent.filter(
      (m) => /** @type {any} */ (m).type === MESSAGE_TYPES.LOAD_HISTORY,
    );
    expect(historyRequests).toHaveLength(1);
    expect(/** @type {any} */ (historyRequests[0]).conv_id).toBe('c1');

    // Messages should be cleared to prevent stale rendering
    expect(store.currentMessages).toHaveLength(0);

    // New history arrives (representing what was produced during the outage)
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      has_more: false,
      messages: [
        { role: 'user', content: 'hello', timestamp: '2026-01-01T00:00:00Z' },
        { role: 'assistant', content: 'hi there', timestamp: '2026-01-01T00:00:01Z' },
        { role: 'assistant', content: 'new message', timestamp: '2026-01-01T00:00:02Z' },
      ],
    });

    // The transcript should contain all messages including the new one
    expect(store.currentMessages.map((m) => m.content)).toEqual(['hello', 'hi there', 'new message']);
  });

  // G4b: with nothing selected there is nothing to resubscribe to, so the
  // reconnect must stay silent on the socket.
  it('sends nothing on the socket when no conversation is selected', async () => {
    const store = makeStore(ws);
    expect(store.currentConvId).toBeNull();

    ws.fireOpen();
    await flush();

    expect(ws.sent).toEqual([]);
  });

  // #1443: the open handler also runs after a server restart or a network
  // blip. It must refetch the folder the sidebar is showing; defaulting to the
  // top level desynced the store from the sidebar, so a chat created in that
  // folder was created there but refetched into the top-level hierarchy and
  // stayed invisible until a page reload.
  it('refreshes the viewed folder, not the top level, on reconnect', async () => {
    const store = makeStore(ws);
    fetchMock.mockImplementation(async (url) => {
      const folder = new URL(String(url), 'http://test').searchParams.get('folder') || '';
      return { ok: true, json: async () => ({ conversations: [], folders: [], folder, sessions: [] }) };
    });
    await store.listConversations('Work');
    fetchMock.mockClear();

    ws.fireOpen();
    await flush();

    const urls = fetchMock.mock.calls.map(([url]) => String(url));
    expect(urls).toContain('/api/conversations?folder=Work');
    expect(urls).toContain('/api/sessions?folder=Work');
  });
});


// Exercise the real store and generated transport, never a service mock.
describe.each([
  ['createFolder', 'POST', false],
  ['renameFolder', 'PUT', true],
  ['deleteFolder', 'DELETE', true],
])('folder operation %s', (method, verb, hasPath) => {
  const path = 'Work space/日本語 & plus+ #hash%?';
  const destination = 'Destination/renamed + %';
  const encoded = path.split('/').map(encodeURIComponent).join('/');
  const invoke = (store) => method === 'renameFolder'
    ? store.renameFolder(path, destination) : store[method](path);
  let store;
  let fetchMock;
  let log;
  beforeEach(async () => {
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchMock = vi.fn(async () => new Response(JSON.stringify({
      folder: 'Current folder', folders: [], conversations: [],
    })));
    vi.stubGlobal('fetch', fetchMock);
    store = makeStore(new FakeWS());
    await store.listConversations('Current folder');
    fetchMock.mockClear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it.each(['{"ok":true}', '', 'malformed'])('sends inputs and refreshes after HTTP success (%s)', async (body) => {
    fetchMock.mockResolvedValueOnce(new Response(body));
    expect(await invoke(store)).toBe(true);
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/conversations/folders' + (hasPath ? '/' + encoded : ''));
    expect(options.method).toBe(verb);
    expect(options.credentials).toBe('same-origin');
    if (verb !== 'DELETE') {
      expect(new Headers(options.headers).get('Content-Type')).toBe('application/json');
      expect(JSON.parse(options.body)).toEqual({ path: method === 'renameFolder' ? destination : path });
    } else {
      expect(options.body).toBeUndefined();
    }
    expect(fetchMock.mock.calls[1][0]).toBe('/api/conversations?folder=Current%20folder');
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(log).not.toHaveBeenCalled();
  });

  it.each([400, 401, 404, 409, 500])('returns false and preserves server error (%s)', async (status) => {
    fetchMock.mockResolvedValueOnce(new Response('{"error":"folder problem"}', { status }));
    expect(await invoke(store)).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), 'folder problem');
  });

  it('handles malformed error JSON without refreshing', async () => {
    fetchMock.mockResolvedValueOnce(new Response('broken', { status: 400 }));
    expect(await invoke(store)).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), expect.any(SyntaxError));
  });

  it('handles network rejection without refreshing', async () => {
    const error = new Error('offline');
    fetchMock.mockRejectedValueOnce(error);
    expect(await invoke(store)).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), error);
  });
});

// Lifecycle tests exercise actual store callers through the emitted client.
describe('conversation creation transport', () => {
  let store, ws, fetchMock, log;
  const metadata = { conv_id: 'created', title: '日本語 & + #', created_at: 'then', updated_at: 'now', model: 'chosen' };
  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it.each([false, true])('sends optional inputs (%s), inserts metadata, selects and emits', async (optional) => {
    const existing = { ...metadata, conv_id: 'existing', title: 'Existing' };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ conversations: [existing], folders: [], folder: '' })));
    await store.listConversations();
    store.selectConversation('existing');
    store.sendMessage('old message');
    ws.sent = [];
    fetchMock.mockClear();
    const change = vi.fn();
    store.addEventListener('change', change);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation(metadata.title, optional ? 'chosen' : '', optional ? 'Work/日本語 & + #' : '');
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/conversations');
    expect(options.method).toBe('POST');
    expect(options.credentials).toBe('same-origin');
    expect(new Headers(options.headers).get('content-type')).toBe('application/json');
    expect(JSON.parse(options.body)).toEqual(optional
      ? { title: metadata.title, model: 'chosen', folder: 'Work/日本語 & + #' } : { title: metadata.title });
    expect(store.conversations).toEqual([metadata, existing]);
    expect(store.currentMessages).toEqual([]);
    expect(store.currentConvId).toBe('created');
    // Selection retains the established reset; conv_selected later supplies the model.
    expect(store.activeModel).toBe('');
    // The selection protocol as a set, not an ordered dump: the server-side
    // effects (socket subscription, history load, command list) do not depend
    // on frame order, so the assertion must not either.
    expect(ws.sent.map((m) => /** @type {any} */ (m).type).sort()).toEqual(
      [MESSAGE_TYPES.SELECT_CONV, MESSAGE_TYPES.LOAD_HISTORY, MESSAGE_TYPES.LIST_COMMANDS].sort(),
    );
    // selectConversation + the #1443 hierarchy refresh.
    expect(change).toHaveBeenCalledTimes(2);
    expect(log).not.toHaveBeenCalled();
  });

  it('defaults to the current folder and active model (⌘K parity with the new-session menu)', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ folder: 'Work', folders: [], conversations: [] })));
    await store.listConversations('Work');
    store.setModel('chosen');
    fetchMock.mockClear();
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ folder: 'Work', sessions: [] }), { headers: { 'Content-Type': 'application/json' } }));
    await store.createConversation();
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ title: '', model: 'chosen', folder: 'Work' });
    expect(fetchMock.mock.calls[1][0]).toBe('/api/sessions?folder=Work');
  });

  it('refreshes the folder it created in, even when the store folder is stale (#1443)', async () => {
    // The sidebar passes the folder it is rendering; the store is still at the
    // top level here. Refetching `#currentFolder` would refetch the wrong
    // listing and leave the new row invisible.
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: 'Work', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation('', '', 'Work');
    expect(fetchMock.mock.calls[1][0]).toBe('/api/sessions?folder=Work');
  });

  it('Temporary chat sends the ephemeral flag and tracks the conversation in memory (#2799)', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation('', 'chosen', '', '', true);
    // The flag rides the existing create path's body; the folder stays empty
    // so a throwaway chat never touches folder state.
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ title: '', model: 'chosen', ephemeral: true });
    expect(store.isEphemeral('created')).toBe(true);
    expect(store.isEphemeral('other')).toBe(false);
    expect(store.ephemeralConversations).toEqual([metadata]);
    // The conversation is still selected and listed like any other.
    expect(store.currentConvId).toBe('created');
    expect(store.conversations).toEqual([metadata]);
  });

  it('an ordinary create carries no ephemeral flag and tracks nothing', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation();
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ title: '' });
    expect(store.isEphemeral('created')).toBe(false);
    expect(store.ephemeralConversations).toEqual([]);
  });

  it('a fresh store knows no ephemeral conversations — the reload drops them (#2799)', async () => {
    // The ephemeral set is per page load: a new store (what a reload builds)
    // starts empty, so the sidebar lists nothing until the tab creates one.
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation('', '', '', '', true);
    expect(store.isEphemeral('created')).toBe(true);
    const reloaded = makeStore(new FakeWS());
    expect(reloaded.isEphemeral('created')).toBe(false);
    expect(reloaded.ephemeralConversations).toEqual([]);
  });

  it('keeps ephemeral row metadata fresh when a listing carries an update (#2799)', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation('', '', '', '', true);
    expect(store.ephemeralConversations).toEqual([metadata]);
    // Auto-titling renames the conversation server-side; the next flat-list
    // refresh must update the Temporary row instead of freezing the old meta.
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({
      folder: '', folders: [], conversations: [{ ...metadata, title: 'Renamed scratch' }],
    })));
    await store.listConversations();
    expect(store.ephemeralConversations).toEqual([{ ...metadata, title: 'Renamed scratch' }]);
  });

  it('deleting an ephemeral conversation drops it from the Temporary set (#2799)', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));
    await store.createConversation('', '', '', '', true);
    expect(store.isEphemeral('created')).toBe(true);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ folder: '', folders: [], conversations: [] })));
    await store.deleteConversation('created');
    expect(store.isEphemeral('created')).toBe(false);
    expect(store.ephemeralConversations).toEqual([]);
  });

  it('flushes queued text and uploads attachments after selection, exactly once', async () => {
    store.setModel('chosen');
    const file = new File(['data'], 'note.txt', { type: 'text/plain' });
    const uploaded = { filename: 'note.txt', path: 'uploads/note.txt', mime_type: 'text/plain' };
    const sent = new Promise(resolve => {
      const original = ws.send.bind(ws);
      ws.send = message => { original(message); if (message.type === MESSAGE_TYPES.SEND) resolve(message); };
    });
    fetchMock.mockImplementation(async (url) => {
      const u = String(url);
      if (u === '/api/upload/created') return new Response(JSON.stringify(uploaded), { status: 201 });
      if (u.startsWith('/api/sessions')) {
        return new Response(
          JSON.stringify({ folder: '', sessions: [] }),
          { headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response(JSON.stringify(metadata), { status: 201 });
    });
    store.sendMessage('queued text', [{ file }]);
    // Barrier, not an assertion: wait for the queued message to flush. The
    // optimistic echo below is the observable half; only the frame's conv_id
    // has no store-state counterpart (the echo carries no id).
    await sent;
    const flushed = ws.sent.find((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.SEND);
    expect(/** @type {any} */ (flushed).conv_id, 'queued message must flush for the new conversation').toBe('created');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ title: '', model: 'chosen' });
    expect(fetchMock.mock.calls[1][0]).toBe('/api/upload/created');
    expect(fetchMock.mock.calls[1][1].method).toBe('POST');
    expect(fetchMock.mock.calls[1][1].credentials).toBe('same-origin');
    expect(fetchMock.mock.calls[1][1].body.get('file').name).toBe('note.txt');
    expect(store.currentMessages[0]).toMatchObject({ content: 'queued text', attachments: [uploaded] });
    await store.createConversation();
    expect(ws.sent.filter(m => m.type === MESSAGE_TYPES.SEND)).toHaveLength(1);
    // POST, upload, hierarchy refresh, second POST, second hierarchy refresh.
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it.each(['http', 'network', 'json'])('preserves state on %s failure', async failure => {
    store.selectConversation('existing');
    store.sendMessage('existing message');
    const change = vi.fn();
    store.addEventListener('change', change);
    const messages = store.currentMessages;
    if (failure === 'network') fetchMock.mockRejectedValueOnce(new Error('offline'));
    else fetchMock.mockResolvedValueOnce(new Response('malformed', { status: failure === 'http' ? 403 : 201 }));
    await store.createConversation();
    expect(store.conversations).toEqual([]);
    expect(store.currentConvId).toBe('existing');
    expect(store.currentMessages).toBe(messages);
    expect(change).not.toHaveBeenCalled();
    // #1415 — every failure is recorded with the wrapper's wording; none vanish.
    if (failure === 'http') expect(log).toHaveBeenCalledWith('Failed to create conversation:', 'Request failed (HTTP 403)');
    else if (failure === 'network') expect(log).toHaveBeenCalledWith('Failed to create conversation:', 'offline');
    else expect(log).toHaveBeenCalledWith('Failed to create conversation:', 'Invalid response from server');
  });

  // #2339 — the new-session menu passes `agent` through to
  // createConversation alongside the current model and folder, while the
  // Chat / ⌘K default path stays a single-click ordinary chat with no
  // agent key in the request body.
  it('sends agent only when a specialist was chosen', async () => {
    store.setModel('chosen');
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ folder: '', sessions: [] }), { headers: { 'Content-Type': 'application/json' } }));
    await store.createConversation('', 'chosen', '', 'worker');
    expect(fetchMock.mock.calls[0][0]).toBe('/api/conversations');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ title: '', model: 'chosen', agent: 'worker' });

    // Selection resets the active model (conv_selected re-supplies it), so
    // re-arm it for the default-path call below.
    store.setModel('chosen');
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(metadata), { status: 201 }));
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ folder: '', sessions: [] }), { headers: { 'Content-Type': 'application/json' } }));
    await store.createConversation();
    const body = JSON.parse(fetchMock.mock.calls[2][1].body);
    expect(body).toEqual({ title: '', model: 'chosen' });
    expect('agent' in body).toBe(false);
  });
});

// #2339 — the sidebar's specialist launcher lists the standalone-capable
// profiles from GET /api/agents; an empty (or failed) fetch hides it.
describe('specialist agents fetch (#2339)', () => {
  let store, ws, fetchMock, log;
  /** The generated GET path parses JSON only with an explicit content type. */
  const jsonResponse = (body) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('fetchAgents populates the agents list and emits change', async () => {
    const agents = [{ name: 'worker', description: 'generic worker', model: '', has_initial_prompt: false, trust_tier: 'admin', capability_granted: true }];
    fetchMock.mockResolvedValueOnce(jsonResponse({ agents }));
    const change = vi.fn();
    store.addEventListener('change', change);
    expect(store.agents).toEqual([]);
    await store.fetchAgents();
    expect(fetchMock.mock.calls[0][0]).toBe('/api/agents');
    expect(store.agents).toEqual(agents);
    expect(change).toHaveBeenCalledTimes(1);
  });

  it('fetchAgents keeps the previous list on failure', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ agents: [{ name: 'worker', description: '' }] }));
    await store.fetchAgents();
    expect(store.agents).toHaveLength(1);
    fetchMock.mockResolvedValueOnce(new Response('nope', { status: 500 }));
    await store.fetchAgents();
    expect(store.agents).toHaveLength(1);
    expect(log).toHaveBeenCalledWith('Failed to fetch agent profiles:', 'Request failed (HTTP 500)');
  });

  it('the socket open handler refreshes agents alongside the listings', async () => {
    fetchMock.mockImplementation(async (url) => {
      const href = String(url);
      if (href === '/api/agents') return jsonResponse({ agents: [{ name: 'worker', description: '' }] });
      if (href.startsWith('/api/sessions')) return jsonResponse({ folder: '', sessions: [] });
      return jsonResponse({ folder: '', folders: [], conversations: [] });
    });
    ws.fireOpen();
    await flush();
    await flush();
    expect(store.agents).toHaveLength(1);
  });
});

describe.each([
  // `events` counts emitted change events on success; `fetches` the total fetch
  // calls. #1274 added a session-hierarchy refetch to archive/unarchive (flat-list
  // + sessions → two fetches, two emissions). Delete only re-fetches the archived
  // list: a deleted conversation was already out of the active hierarchy (it left
  // when archived), so it needs no sessions refetch — one fetch, one emission.
  ['archiveConversation', 'POST', '/archive', false, true, 2, 3],
  ['unarchiveConversation', 'POST', '/unarchive', true, false, 2, 3],
  ['deleteConversation', 'DELETE', '', true, true, 1, 2],
])('lifecycle %s transport', (method, verb, suffix, archived, clears, events, fetches) => {
  const id = 'web-user-日本語 & + #%?';
  let store, fetchMock, log, change;
  beforeEach(async () => {
    store = makeStore(new FakeWS());
    fetchMock = vi.fn(async () => new Response(JSON.stringify({ folder: 'Work/Nested', folders: [], conversations: [] })));
    vi.stubGlobal('fetch', fetchMock);
    await store.listConversations('Work/Nested');
    await store.listArchivedConversations('Work/Nested');
    store.selectConversation(id);
    store.sendMessage('existing');
    change = vi.fn();
    store.addEventListener('change', change);
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchMock.mockClear();
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it.each(['{"ok":true}', '', 'malformed'])('ignores success acknowledgement (%s) and refreshes state', async body => {
    fetchMock.mockResolvedValueOnce(new Response(body));
    const refreshed = { folder: 'Work/Nested', folders: [{ name: 'Child', path: 'Work/Nested/Child', count: 2 }], conversations: [] };
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(refreshed)));
    await store[method](id);
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe(`/api/conversations/${encodeURIComponent(id)}${suffix}`);
    expect(options.method).toBe(verb);
    expect(options.credentials).toBe('same-origin');
    expect(options.body).toBeUndefined();
    expect(fetchMock.mock.calls[1][0]).toBe(`/api/conversations${archived ? '/archived' : ''}?folder=Work%2FNested`);
    if (fetches > 2) {
      // #1274 — archive/unarchive also refresh the session hierarchy (sidebar source).
      expect(new URL(fetchMock.mock.calls[2][0], 'http://test').searchParams.get('folder')).toBe('Work/Nested');
      expect(String(fetchMock.mock.calls[2][0])).toContain('/api/sessions');
    }
    expect(fetchMock).toHaveBeenCalledTimes(fetches);
    expect(store.currentConvId).toBe(clears ? null : id);
    expect(store.currentMessages).toHaveLength(clears ? 0 : 1);
    expect(archived ? store.archivedFolders : store.folders).toEqual(refreshed.folders);
    expect(change).toHaveBeenCalledTimes(events);
    expect(log).not.toHaveBeenCalled();
  });

  it('preserves an unrelated selection on success', async () => {
    fetchMock.mockResolvedValueOnce(new Response(''));
    await store[method]('another');
    expect(store.currentConvId).toBe(id);
    expect(store.currentMessages).toHaveLength(1);
  });

  it.each([401, 404, 500, 'network'])('preserves state and refresh count on failure (%s)', async status => {
    const messages = store.currentMessages;
    if (status === 'network') fetchMock.mockRejectedValueOnce(new Error('offline'));
    else fetchMock.mockResolvedValueOnce(new Response('malformed', { status }));
    await store[method](id);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(store.currentConvId).toBe(id);
    expect(store.currentMessages).toBe(messages);
    expect(change).not.toHaveBeenCalled();
    // #1415 — every failure is recorded with the wrapper's wording; none vanish.
    if (status === 'network') expect(log).toHaveBeenCalledWith(`Failed to ${method.replace('Conversation', '')} conversation:`, 'offline');
    else expect(log).toHaveBeenCalledWith(`Failed to ${method.replace('Conversation', '')} conversation:`, `Request failed (HTTP ${status})`);
  });
});

describe('conversation activity status tracking', () => {
  let ws, store, change;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    change = vi.fn();
    store.addEventListener('change', change);
  });

  it('initializes status from REST listing items and defaults to idle', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({
      folder: '',
      folders: [],
      conversations: [
        { conv_id: 'c1', title: 'Chat 1', status: 'busy' },
        { conv_id: 'c2', title: 'Chat 2', status: 'waiting' },
        { conv_id: 'c3', title: 'Chat 3' },
      ],
    })));
    vi.stubGlobal('fetch', fetchMock);

    await store.listConversations();
    expect(store.getConversationStatus('c1')).toBe('busy');
    expect(store.getConversationStatus('c2')).toBe('waiting');
    expect(store.getConversationStatus('c3')).toBe('idle');
    expect(store.getConversationStatus('unknown')).toBe('idle');
    // Callers holding a listing row pass its status as the fallback, so a
    // listing-only busy/waiting is not masked by the 'idle' default.
    expect(store.getConversationStatus('unknown', 'waiting')).toBe('waiting');
    vi.unstubAllGlobals();
  });

  it('updates status on CONVERSATION_STATUS websocket messages', () => {
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c1', status: 'busy' });
    expect(store.getConversationStatus('c1')).toBe('busy');
    expect(change).toHaveBeenCalled();

    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c1', status: 'waiting' });
    expect(store.getConversationStatus('c1')).toBe('waiting');

    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c1', status: 'idle' });
    expect(store.getConversationStatus('c1')).toBe('idle');
  });

  it('marks background conversation as finished, but active conversation as idle', () => {
    store.selectConversation('c-active');

    // Finished in background -> finished
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c-bg', status: 'finished' });
    expect(store.getConversationStatus('c-bg')).toBe('finished');

    // Finished while currently active -> idle (already read)
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c-active', status: 'finished' });
    expect(store.getConversationStatus('c-active')).toBe('idle');
  });

  it('clears finished status when the conversation is selected (read)', () => {
    store.selectConversation('c-other');
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c-bg', status: 'finished' });
    expect(store.getConversationStatus('c-bg')).toBe('finished');

    // Selecting c-bg clears finished to idle
    store.selectConversation('c-bg');
    expect(store.getConversationStatus('c-bg')).toBe('idle');
  });

  it('marks current conversation as busy when sending a message', () => {
    store.selectConversation('c1');
    expect(store.getConversationStatus('c1')).toBe('idle');

    store.sendMessage('hello');
    expect(store.getConversationStatus('c1')).toBe('busy');
  });

  it('omits steering from an idle send', () => {
    store.selectConversation('c1');

    store.sendMessage('hello');
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: 'hello' });
    expect(send).not.toHaveProperty('steering');
  });

  it('steers a second send after turn_start', () => {
    store.selectConversation('c1');
    store.sendMessage('first');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });

    store.sendMessage('second');
    const sends = ws.sent.filter((m) => m.type === MESSAGE_TYPES.SEND);
    expect(sends).toHaveLength(2);
    expect(sends[1]).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: 'second', steering: true });
  });

  it('omits steering after the turn settles', () => {
    store.selectConversation('c1');
    store.sendMessage('first');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'c1',
      text: 'done',
      final: true,
    });

    store.sendMessage('after');
    const send = ws.sent.filter((m) => m.type === MESSAGE_TYPES.SEND).at(-1);
    expect(send).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: 'after' });
    expect(send).not.toHaveProperty('steering');
  });

  it('forwards steering on an attachment send while busy', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });
    const attachment = { filename: 'note.txt', path: 'uploads/note.txt', mime_type: 'text/plain' };

    store.sendMessage('with file', [attachment]);
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).toEqual({
      type: MESSAGE_TYPES.SEND,
      conv_id: 'c1',
      text: 'with file',
      attachments: [attachment],
      steering: true,
    });
  });

  it('sends /retitle without engaging busy state or adding user message', () => {
    store.selectConversation('c1');
    expect(store.getConversationStatus('c1')).toBe('idle');

    store.sendMessage('/retitle');
    expect(store.getConversationStatus('c1')).toBe('idle');
    expect(store.currentMessages).toHaveLength(0);
    expect(ws.sent).toContainEqual({
      type: MESSAGE_TYPES.SEND,
      conv_id: 'c1',
      text: '/retitle',
    });
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).not.toHaveProperty('steering');
  });

  it('never adds steering to /retitle while busy', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });

    store.sendMessage('/retitle');
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: '/retitle' });
  });

  it('retitleConversation sends /retitle for specified conversation', () => {
    store.retitleConversation('c2');
    expect(ws.sent).toContainEqual({
      type: MESSAGE_TYPES.SEND,
      conv_id: 'c2',
      text: '/retitle',
    });
  });

  it('sends /update without engaging busy state or adding user message (#981)', () => {
    store.selectConversation('c1');
    expect(store.getConversationStatus('c1')).toBe('idle');

    store.sendMessage('/update');
    expect(store.getConversationStatus('c1')).toBe('idle');
    expect(store.currentMessages).toHaveLength(0);
    expect(ws.sent).toContainEqual({
      type: MESSAGE_TYPES.SEND,
      conv_id: 'c1',
      text: '/update',
    });
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).not.toHaveProperty('steering');
  });

  it('never adds steering to /update while busy (#981)', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });

    store.sendMessage('/update confirm');
    const send = ws.sent.find((m) => m.type === MESSAGE_TYPES.SEND);
    expect(send).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: '/update confirm' });
  });

  // The guard is built from SIDE_EFFECT_COMMANDS, so every entry — including
  // any added later — must take the side-effect path, with or without
  // arguments. A hardcoded branch would silently start spinning.
  it('treats every SIDE_EFFECT_COMMANDS entry as a side effect', () => {
    store.selectConversation('c1');
    for (const [name, command] of Object.entries(SIDE_EFFECT_COMMANDS)) {
      for (const text of [command, `${command} some argument`]) {
        ws.sent.length = 0;
        store.sendMessage(text);
        expect(store.getConversationStatus('c1'), `${name}: ${text}`).toBe('idle');
        expect(store.currentMessages, `${name}: ${text}`).toHaveLength(0);
        // The side-effect path is a plain send: exactly one frame, no steering.
        const sends = ws.sent.filter((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.SEND);
        expect(sends, `${name}: ${text}`).toHaveLength(1);
        expect(/** @type {any} */ (sends[0]), `${name}: ${text}`).toEqual({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text });
      }
    }
  });

  it('derives parent ids with CHILD_ID_SEPARATOR', () => {
    const root = 'web-alice-1a2b3c4d';
    expect(parentConvIdOf(`${root}${CHILD_ID_SEPARATOR}abcdef12`)).toBe(root);
    expect(parentConvIdOf(root)).toBe('');
  });
  it('does not overwrite newer websocket transition with delayed REST response', async () => {
    let resolveRest;
    const restPromise = new Promise(resolve => { resolveRest = resolve; });
    const fetchMock = vi.fn(async () => {
      await restPromise;
      return new Response(JSON.stringify({
        folder: '',
        folders: [],
        conversations: [{ conv_id: 'c1', title: 'Chat 1', status: 'idle' }],
      }));
    });
    vi.stubGlobal('fetch', fetchMock);

    // Start REST list fetch (snapshots sequence before fetch)
    const listPromise = store.listConversations();

    // While REST fetch is in flight, websocket event arrives
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: 'c1', status: 'busy' });
    expect(store.getConversationStatus('c1')).toBe('busy');

    // REST fetch resolves with stale 'idle'
    resolveRest();
    await listPromise;

    // Must remain 'busy' because websocket transition was newer than REST request start
    expect(store.getConversationStatus('c1')).toBe('busy');
    vi.unstubAllGlobals();
  });

  it('rolls back optimistic busy status on ERROR message', () => {
    store.selectConversation('c1');
    store.sendMessage('hello');
    expect(store.getConversationStatus('c1')).toBe('busy');

    ws.fireMessage({ type: MESSAGE_TYPES.ERROR, conv_id: 'c1', message: 'Send failed' });
    expect(store.getConversationStatus('c1')).toBe('idle');
  });

  it('ignores retired session-mode fields in CONV_HISTORY (#1684)', () => {
    store.selectConversation('c1');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      context_limit: 1000,
      active_mode: 'dev',
      available_modes: [
        { name: 'default', description: 'Default', presets: [], promoted_tools: [] },
        { name: 'dev', description: 'Dev', presets: ['developer'], promoted_tools: ['shell'] },
      ],
    });
    expect(store.activeMode).toBeUndefined();
    expect(store.availableModes).toBeUndefined();
  });
});

describe('failed agent turn releases busy (#2188 review)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(() => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    ws = new FakeWS();
    store = makeStore(ws);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('clears busy and sets the conversation idle on a kind=turn_error ERROR after a send', () => {
    store.selectConversation('c1');
    store.sendMessage('hello');
    expect(store.isBusy).toBe(true);
    expect(store.getConversationStatus('c1')).toBe('busy');

    ws.fireMessage({ type: MESSAGE_TYPES.ERROR, conv_id: 'c1', kind: 'turn_error', message: 'provider exploded' });

    expect(store.isBusy).toBe(false);
    expect(store.getConversationStatus('c1')).toBe('idle');
  });

  it('still renders the inline turn_error row in the timeline', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.ERROR, conv_id: 'c1', kind: 'turn_error', message: 'provider exploded' });
    expect(/** @type {any} */ (store.currentMessages.at(-1)).role).toBe('turn_error');
  });

  it('a send after a failed turn is a fresh turn, not steering', () => {
    store.selectConversation('c1');
    store.sendMessage('hello');
    ws.fireMessage({ type: MESSAGE_TYPES.ERROR, conv_id: 'c1', kind: 'turn_error', message: 'boom' });

    store.sendMessage('again');
    expect(store.isBusy).toBe(true);
    expect(/** @type {any} */ (ws.sent.at(-1)).steering).toBeFalsy();
  });
});

describe('outbound send failures (#1416)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(() => {
    // The `open` handler calls listConversations(), which fetches. Stub it to
    // an empty listing so the handler neither throws nor leaves an unhandled
    // rejection that could be mistaken for the assertion failure below.
    const fetchMock = vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    }));
    vi.stubGlobal('fetch', fetchMock);
    ws = new FakeWS();
    store = makeStore(ws);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('marks the optimistic echo failed and clears busy when a queued send cannot be delivered', () => {
    store.selectConversation('c1');
    ws.connected = false; // the socket is down: send() queues instead of delivering
    store.sendMessage('hello');
    expect(store.isBusy).toBe(true);
    const echo = /** @type {any} */ (store.currentMessages.at(-1));
    expect(echo.role).toBe('user');
    expect(echo.failed).toBeFalsy();

    ws.fireSendFailed(ws.sent.at(-1)); // the queued frame fails to deliver
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBe(true);
    expect(store.isBusy).toBe(false);
  });

  it('leaves the echo and busy state alone when a queued send is delivered', () => {
    store.selectConversation('c1');
    ws.connected = false;
    store.sendMessage('hello');
    // No failure: the frame is flushed on open and delivered.
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBeFalsy();
    expect(store.isBusy).toBe(true);
  });

  it('ignores a failed send for another conversation', () => {
    store.selectConversation('c1');
    ws.connected = false;
    store.sendMessage('hello');
    const frame = /** @type {any} */ (ws.sent.at(-1));
    frame.conv_id = 'c-other'; // the echo was cleared with a conversation switch
    ws.fireSendFailed(frame);
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBeFalsy();
    expect(store.isBusy).toBe(true); // the turn it started is still tracked
  });

  it('ignores send-failed for non-send frames', () => {
    store.selectConversation('c1');
    ws.connected = false;
    store.sendMessage('hello');
    ws.fireSendFailed({ type: MESSAGE_TYPES.CANCEL_TURN, conv_id: 'c1' });
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBeFalsy();
    expect(store.isBusy).toBe(true);
  });

  it('keeps busy for a failed steering send: the running turn is untouched', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });
    ws.connected = false; // the steer is queued while the socket is down
    store.sendMessage('steer');
    expect(store.isBusy).toBe(true);

    ws.fireSendFailed(ws.sent.at(-1));
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBe(true);
    expect(store.isBusy).toBe(true); // the original turn is still running
  });

  it('resolves queued-send tracking on open so a later failure cannot mark a stale echo', () => {
    store.selectConversation('c1');
    ws.connected = false;
    store.sendMessage('hello');
    expect(store.isBusy).toBe(true);

    ws.connected = true; // the socket opens: the queued frame is delivered
    ws.fireOpen();
    // The open handler refetches history; simulate the server's response so
    // the transcript holds a row with the same text as the queued send.
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      has_more: false,
      messages: [{ role: 'user', content: 'hello', timestamp: 't1' }],
    });

    // A failure for a *different* (untracked) frame must not mark the row.
    ws.fireSendFailed({ type: MESSAGE_TYPES.SEND, conv_id: 'c1', text: 'hello' });
    expect(/** @type {any} */ (store.currentMessages.at(-1)).failed).toBeFalsy();
  });
});

// #1005 — the context meter must drop after a successful compaction.
// Previously the store read `msg.usage.prompt_tokens`, which on a compacting
// turn is the pre-compaction prompt (>100%) and nothing corrected it. The
// server now carries a dedicated `context_usage` field: the post-compaction
// estimate when the turn compacted, else the real last_prompt. The meter
// prefers `context_usage`; it only falls back to `usage.prompt_tokens` for
// older servers that predate the field.
describe('ConversationStore context meter after compaction (#1005)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
  });

  it('drops the meter to the post-compaction estimate via context_usage', () => {
    store.selectConversation('c1');
    // Turn's last LLM call reported a prompt size above the threshold
    // (>100% in the meter) — this is what `usage.prompt_tokens` still carries.
    // The server computed the post-compaction estimate and forwarded it as
    // context_usage (well under the limit).
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'c1',
      final: true,
      role: 'assistant',
      text: 'done',
      usage: { prompt_tokens: 50_000, completion_tokens: 100 },
      context_usage: 9_000,
      context_limit: 48_000,
    });
    // The meter must reflect the post-compaction value, not the raw LLM usage.
    expect(store.contextUsage).toBe(9_000);
    // The limit is unchanged — only the usage numerator was corrected.
    expect(store.contextLimit).toBe(48_000);
  });

  it('stays at the true value when the turn did not compact', () => {
    store.selectConversation('c1');
    // No compaction: context_usage is the real last_prompt (same as usage).
    // The meter still correctly tracks the actual prompt size.
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'c1',
      final: true,
      role: 'assistant',
      text: 'done',
      usage: { prompt_tokens: 20_000, completion_tokens: 50 },
      context_usage: 20_000,
      context_limit: 48_000,
    });
    expect(store.contextUsage).toBe(20_000);
  });

  it('ignores an older-server message without context_usage (fallback path)', () => {
    store.selectConversation('c1');
    // Older server: no context_usage field. The meter falls back to the
    // historical behavior of reading usage.prompt_tokens.
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'c1',
      final: true,
      role: 'assistant',
      text: 'done',
      usage: { prompt_tokens: 30_000, completion_tokens: 25 },
      context_limit: 48_000,
    });
    expect(store.contextUsage).toBe(30_000);
  });

  it('leaves the meter alone when the conv id does not match', () => {
    store.selectConversation('c1');
    // First set a baseline value on the active conversation.
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'c1',
      final: true,
      role: 'assistant',
      text: 'baseline',
      usage: { prompt_tokens: 10_000, completion_tokens: 10 },
      context_usage: 10_000,
      context_limit: 48_000,
    });
    expect(store.contextUsage).toBe(10_000);

    // A MESSAGE_COMPLETE for another conversation must not affect c1.
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'other',
      final: true,
      role: 'assistant',
      text: 'other done',
      usage: { prompt_tokens: 50_000, completion_tokens: 100 },
      context_usage: 9_000,
      context_limit: 48_000,
    });
    expect(store.contextUsage).toBe(10_000);
  });
});

// #1072 — background auto-titling renames conversations after the turn that
// triggered them. The sidebar must pick the new title up in real time from
// the `conv_renamed` frame instead of waiting for a page reload or a manual
// refetch.
describe('ConversationStore conv_renamed (#1072)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(async () => {
    ws = new FakeWS();
    store = makeStore(ws);
    const listing = {
      conversations: [
        { conv_id: 'web-alice-1', title: 'Old auto title', created_at: 't0', updated_at: 't1' },
        { conv_id: 'web-alice-2', title: 'Other chat', created_at: 't0', updated_at: 't2' },
      ],
      folders: [],
      folder: '',
    };
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(listing))));
    await store.listConversations();
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  it('applies the new title and re-sorts by updated_at, emitting change', () => {
    const change = vi.fn();
    store.addEventListener('change', change);
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-1',
      title: 'Refined conversation title',
      updated_at: 't3',
    });
    // t3 > t2: the renamed conversation must move to the top.
    expect(store.conversations.map(c => c.conv_id)).toEqual(['web-alice-1', 'web-alice-2']);
    expect(store.conversations[0].title).toBe('Refined conversation title');
    expect(store.conversations[0].updated_at).toBe('t3');
    expect(change).toHaveBeenCalled();
    // The patch is in-memory only — no refetch for a title change.
    expect(store.currentMessages).toEqual([]);
  });

  it('keeps list order when the rename does not bump updated_at past the rest', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-2',
      title: 'Other chat refined',
      updated_at: 't0', // older than web-alice-1's t1
    });
    expect(store.conversations.map(c => c.title)).toEqual(['Old auto title', 'Other chat refined']);
  });

  it('ignores a rename for a conversation not in the listing', () => {
    const change = vi.fn();
    store.addEventListener('change', change);
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-9',
      title: 'Ghost title',
      updated_at: 't9',
    });
    expect(store.conversations.map(c => c.title)).toEqual(['Old auto title', 'Other chat']);
    expect(change).toHaveBeenCalled();
  });

  it('ignores a frame with an empty title', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-1',
      title: '',
      updated_at: 't9',
    });
    expect(store.conversations[0].title).toBe('Old auto title');
    expect(store.conversations[0].updated_at).toBe('t1');
  });
});

// #1115 — delegated children (`{root}--child-{hex}`) are subagent transcripts:
// viewable read-only; only the parent conversation can be prompted.
describe('delegated child conversations are read-only (#1115)', () => {
  let ws, store;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
  });

  it('marks a child-shaped conversation read-only immediately on selection', () => {
    store.selectConversation('web-alice-1a2b3c4d--child-abcdef12');
    expect(store.isReadOnly).toBe(true);
    // Selecting a standalone conversation clears the gate again.
    store.selectConversation('web-alice-1a2b3c4d');
    expect(store.isReadOnly).toBe(false);
  });

  it('does not prompt a delegated child (no SEND frame, no optimistic echo)', () => {
    store.selectConversation('web-alice-1a2b3c4d--child-abcdef12');
    store.sendMessage('hello');
    expect(ws.sent).not.toContainEqual(expect.objectContaining({ type: MESSAGE_TYPES.SEND }));
    expect(store.currentMessages).toHaveLength(0);
    expect(store.isBusy).toBe(false);
  });

  it('still allows cancelling a subagent turn (monitoring, not prompting)', () => {
    store.cancelSubagent('web-alice-1a2b3c4d--child-abcdef12');
    expect(ws.sent).toContainEqual({
      type: MESSAGE_TYPES.CANCEL_TURN,
      conv_id: 'web-alice-1a2b3c4d--child-abcdef12',
    });
  });
});

// #1115 — the sidebar hierarchy renders from `GET /api/sessions`
// (server-grouped sessions, archive-discovered subagent children).
describe('session hierarchy wiring (#1115)', () => {
  let ws, store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  const sessionBody = {
    folder: '',
    sessions: [
      {
        session_id: 'web-alice-r1',
        title: 'Root chat',
        created_at: '2026-01-01T00:00:00+00:00',
        updated_at: '2026-01-02T00:00:00+00:00',
        status: 'idle',
        conversations: [
          { conv_id: 'web-alice-r1', title: 'Root chat', kind: 'parent', status: 'idle' },
          { conv_id: 'web-alice-r1--child-abcdef12', title: 'Subtask abcdef12', kind: 'subagent', status: 'busy' },
        ],
      },
    ],
  };

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn(async (url) =>
      new Response(JSON.stringify(
        String(url).startsWith('/api/sessions')
          ? sessionBody
          : { folder: '', folders: [], conversations: [] }
      ), { headers: { 'Content-Type': 'application/json' } })
    );
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('fetches sessions when the socket opens and syncs subagent statuses', async () => {
    ws.fireOpen();
    await flush();
    expect(fetchMock.mock.calls.some(([u]) => String(u).startsWith('/api/sessions'))).toBe(true);
    expect(store.sessions).toHaveLength(1);
    // Subagent statuses come from the session listing like any conv's.
    expect(store.getConversationStatus('web-alice-r1--child-abcdef12')).toBe('busy');
  });

  it('refetches sessions when a turn completes (children may have spawned)', async () => {
    store.selectConversation('web-alice-r1');
    ws.fireMessage({
      type: MESSAGE_TYPES.MESSAGE_COMPLETE,
      conv_id: 'web-alice-r1',
      final: true,
      role: 'assistant',
      text: 'done',
    });
    await flush();
    expect(fetchMock.mock.calls.some(([u]) => String(u).startsWith('/api/sessions'))).toBe(true);
  });

  it('refetches sessions (debounced) when a pushed status names an unknown conversation', async () => {
    // A subagent spawning mid-parent-turn pushes status for an id the store
    // has never seen — the hierarchy must refetch so its row appears
    // without a page reload (#1115 follow-up).
    vi.useFakeTimers();
    try {
      ws.fireOpen();
      await vi.advanceTimersByTimeAsync(0);
      const sessionsCalls = () => fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/sessions')).length;
      expect(sessionsCalls()).toBe(1);

      ws.fireMessage({
        type: MESSAGE_TYPES.CONVERSATION_STATUS,
        conv_id: 'web-alice-r1--child-fresh999',
        status: 'busy',
      });
      // Debounce: events inside the window coalesce into one refetch.
      ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'web-alice-r1--child-fresh999' });
      await vi.advanceTimersByTimeAsync(300);
      expect(sessionsCalls()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not refetch sessions for pushed statuses on known conversations', async () => {
    vi.useFakeTimers();
    try {
      ws.fireOpen();
      await vi.advanceTimersByTimeAsync(0);
      const sessionsCalls = () => fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/sessions')).length;
      expect(sessionsCalls()).toBe(1);

      // The seeded child (sessionBody) is known — badge updates only.
      ws.fireMessage({
        type: MESSAGE_TYPES.CONVERSATION_STATUS,
        conv_id: 'web-alice-r1--child-abcdef12',
        status: 'finished',
      });
      await vi.advanceTimersByTimeAsync(500);
      expect(sessionsCalls()).toBe(1);
      expect(store.getConversationStatus('web-alice-r1--child-abcdef12')).toBe('finished');
    } finally {
      vi.useRealTimers();
    }
  });

  // #2033 — the subagent panel and chat-controls indicator read the session's
  // delegated children from the store, not a second endpoint.
  it('exposes a session\'s subagents for the root and for a child id', async () => {
    ws.fireOpen();
    await flush();
    const children = store.getSubagents('web-alice-r1');
    expect(children.map((c) => c.conv_id)).toEqual(['web-alice-r1--child-abcdef12']);
    // Opening the panel while viewing a child still describes its session.
    expect(store.getSubagents('web-alice-r1--child-abcdef12').map((c) => c.conv_id)).toEqual([
      'web-alice-r1--child-abcdef12',
    ]);
    // Conversations outside the hierarchy expose nothing.
    expect(store.getSubagents('web-alice-other')).toEqual([]);
    expect(store.getSubagents('')).toEqual([]);
  });

  // #2292 — the subagent panel pins the session's root conversation as its
  // top row; the store resolves that root from either the root or a child id.
  it('exposes a session\'s root conversation for the pinned parent row', async () => {
    ws.fireOpen();
    await flush();
    // Viewing the root: the root itself is the pinned row.
    expect(store.getParentConversation('web-alice-r1')).toMatchObject({
      conv_id: 'web-alice-r1',
      title: 'Root chat',
      kind: 'parent',
    });
    // Viewing a child: its parent is the return path.
    expect(store.getParentConversation('web-alice-r1--child-abcdef12')).toMatchObject({
      conv_id: 'web-alice-r1',
      title: 'Root chat',
    });
    expect(store.getParentConversation('')).toBeNull();
  });

  it('falls back to a bare root item when the session is not in the listing', async () => {
    ws.fireOpen();
    await flush();
    expect(store.getParentConversation('web-alice-r1')).toMatchObject({ conv_id: 'web-alice-r1' });

    // Folder-scoped listings replace #sessions; a child whose session dropped
    // out still gets renderable fallback cells instead of a vanished row
    // (#1503 discipline, #2292).
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ sessions: [] }), {
      headers: { 'Content-Type': 'application/json' },
    }));
    await store.listSessions('projects');
    expect(store.sessions).toEqual([]);
    expect(store.getParentConversation('web-alice-r1--child-abcdef12')).toEqual({
      conv_id: 'web-alice-r1',
      title: '',
    });
  });

  it('keeps the active session\'s subagents when the sidebar lists another folder', async () => {
    ws.fireOpen();
    await flush();
    expect(store.getSubagents('web-alice-r1')).toHaveLength(1);

    // Folder-scoped: the next listing replaces #sessions with another folder's
    // sessions, so the active session is no longer in the hierarchy. The
    // remembered children keep the indicator from vanishing (#2033 review).
    fetchMock.mockImplementation(async () => new Response(JSON.stringify({ sessions: [] }), {
      headers: { 'Content-Type': 'application/json' },
    }));
    await store.listSessions('projects');
    expect(store.sessions).toEqual([]);

    expect(store.getSubagents('web-alice-r1').map((c) => c.conv_id))
      .toEqual(['web-alice-r1--child-abcdef12']);
    expect(store.getSubagents('web-alice-r1--child-abcdef12')).toHaveLength(1);
    // A session the store never resolved still exposes nothing.
    expect(store.getSubagents('web-alice-other')).toEqual([]);
  });
});

// #2144 — pinned sessions arrive alongside every `GET /api/sessions` response
// and the store exposes them separately so the sidebar can render a global
// section above the folder tree.
describe('pinned sessions (#2144)', () => {
  let ws, store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  const pinnedSession = {
    session_id: 'web-alice-r1',
    title: 'Root chat',
    updated_at: 't1',
    status: 'idle',
    conversations: [
      { conv_id: 'web-alice-r1', title: 'Root chat', kind: 'parent', status: 'idle' },
    ],
  };

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn(async (url) => {
      const u = String(url);
      if (u.endsWith('/pin')) {
        return new Response(JSON.stringify({ ok: true, pinned: true }), {
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ folder: '', sessions: [], pinned: [pinnedSession] }), {
        headers: { 'Content-Type': 'application/json' },
      });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  const sessionsCalls = () =>
    fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/sessions') && !String(u).endsWith('/pin')).length;

  it('loads pinned sessions from the session listing', async () => {
    await store.listSessions();
    expect(store.pinnedSessions).toEqual([pinnedSession]);
    expect(store.getConversationTitle('web-alice-r1')).toBe('Root chat');
  });

  it('pins a session and refreshes the hierarchy', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);

    const ok = await store.pinSession('web-alice-r1');
    expect(ok).toBe(true);
    const [url, init] = fetchMock.mock.calls.find(([u]) => String(u).endsWith('/pin'));
    expect(String(url)).toContain('/api/sessions/web-alice-r1/pin');
    expect(init.method).toBe('POST');
    expect(sessionsCalls()).toBe(2);
  });

  it('unpins a session and refreshes the hierarchy', async () => {
    await store.listSessions();
    const ok = await store.unpinSession('web-alice-r1');
    expect(ok).toBe(true);
    const [url, init] = fetchMock.mock.calls.find(([u]) => String(u).endsWith('/pin'));
    expect(String(url)).toContain('/api/sessions/web-alice-r1/pin');
    expect(init.method).toBe('DELETE');
    expect(sessionsCalls()).toBe(2);
  });
});

// #1274 — the sidebar's active section renders from the session hierarchy
// (`GET /api/sessions`), but conversation mutations only refreshed the flat
// listing, so archive/rename/unarchive/move left the hierarchy stale until a
// full page reload. Each of those must refresh the hierarchy too. Delete is the
// exception: it is reachable only from the archived section, where the
// conversation was already out of the active hierarchy (it left when archived),
// so it needs no refresh.
describe('session hierarchy follows conversation mutations (#1274)', () => {
  let ws, store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  // One session containing the conversation under test, so a hierarchy refresh
  // is observable. The mock returns this for every `/api/sessions` call — the
  // assertion is that a refresh *happens* (the server would reflect the change),
  // not that this fixed body models the removal.
  const sessionBody = {
    folder: '',
    sessions: [
      {
        session_id: 'web-alice-r1',
        title: 'Root chat',
        created_at: 't0',
        updated_at: 't1',
        status: 'idle',
        conversations: [
          { conv_id: 'web-alice-r1', title: 'Root chat', kind: 'parent', status: 'idle' },
        ],
      },
    ],
  };

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn(async (url) => {
      const u = String(url);
      let body;
      if (u.startsWith('/api/sessions')) {
        body = sessionBody;
      } else if (u === '/api/conversations') {
        // create — a fresh conversation; creation must also refresh sessions.
        body = { conv_id: 'web-alice-new', title: 'New conversation', created_at: 't3', updated_at: 't3' };
      } else if (u.startsWith('/api/conversations/')) {
        // rename/move/delete/archive/unarchive — a conv-shaped ack.
        body = { conv_id: 'web-alice-r1', title: 'Renamed', created_at: 't0', updated_at: 't2' };
      } else {
        body = { folder: '', folders: [], conversations: [] };
      }
      return new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  const sessionsCalls = () =>
    fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/sessions')).length;

  it('refreshes the session hierarchy after archiving a conversation', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    await store.archiveConversation('web-alice-r1');
    expect(sessionsCalls()).toBe(2);
  });

  it('refreshes the session hierarchy after renaming a conversation', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    await store.renameConversation('web-alice-r1', 'Renamed');
    expect(sessionsCalls()).toBe(2);
  });

  it('refreshes the session hierarchy after unarchiving a conversation', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    await store.unarchiveConversation('web-alice-r1');
    expect(sessionsCalls()).toBe(2);
  });

  it('does not refresh the session hierarchy after deleting a conversation', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    // Delete is reachable only from the archived section; the conversation was
    // already out of the active hierarchy when archived, so no refetch is needed.
    await store.deleteConversation('web-alice-r1');
    expect(sessionsCalls()).toBe(1);
  });

  it('refreshes the session hierarchy after moving a conversation to another folder', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    await store.moveConversation('web-alice-r1', 'Work');
    expect(sessionsCalls()).toBe(2);
  });

  it('refreshes the session hierarchy after creating a conversation', async () => {
    await store.listSessions();
    expect(sessionsCalls()).toBe(1);
    await store.createConversation();
    expect(store.conversations.some((c) => c.conv_id === 'web-alice-new')).toBe(true);
    expect(sessionsCalls()).toBe(2);
  });

  it('schedules a debounced hierarchy refresh on a background rename of a listed conversation', async () => {
    vi.useFakeTimers();
    try {
      ws.fireOpen();
      await vi.advanceTimersByTimeAsync(0);
      expect(sessionsCalls()).toBe(1);

      // A background auto-title (#1072) for a conversation present in the
      // hierarchy must refresh it (debounced) rather than wait for a reload.
      ws.fireMessage({
        type: MESSAGE_TYPES.CONV_RENAMED,
        conv_id: 'web-alice-r1',
        title: 'Refined title',
        updated_at: 't9',
      });
      await vi.advanceTimersByTimeAsync(300);
      expect(sessionsCalls()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not schedule a hierarchy refresh for a background rename of an unlisted conversation', async () => {
    vi.useFakeTimers();
    try {
      ws.fireOpen();
      await vi.advanceTimersByTimeAsync(0);
      expect(sessionsCalls()).toBe(1);

      // A rename for a conversation the store has never loaded is not in the
      // hierarchy — no refetch (avoids a stray request for an unknown id).
      ws.fireMessage({
        type: MESSAGE_TYPES.CONV_RENAMED,
        conv_id: 'web-alice-ghost',
        title: 'Ghost title',
        updated_at: 't9',
      });
      await vi.advanceTimersByTimeAsync(500);
      expect(sessionsCalls()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('conversation model groups (#1441)', () => {
  let ws;
  let store;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    store.selectConversation('c1');
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('stores model_groups from CONV_HISTORY', () => {
    const groups = [
      { name: 'Anthropic', models: ['anthropic/claude'] },
      { name: 'Custom', models: ['legacy'] },
    ];
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      context_limit: 1000,
      available_models: ['anthropic/claude', 'legacy'],
      model_groups: groups,
    });

    expect(store.modelGroups).toEqual(groups);
  });

  it('falls back to one group from available_models when model_groups is absent', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      context_limit: 1000,
      available_models: ['m1', 'm2'],
    });

    expect(store.modelGroups).toEqual([{ name: 'Models', models: ['m1', 'm2'] }]);
  });

  it('stores model_groups from MODELS_AVAILABLE', () => {
    const groups = [{ name: 'Local', models: ['local/llama'] }];
    ws.fireMessage({
      type: MESSAGE_TYPES.MODELS_AVAILABLE,
      available_models: ['local/llama'],
      model_groups: groups,
      default_model: 'local/llama',
    });

    expect(store.modelGroups).toEqual(groups);
  });

  it('falls back when MODELS_AVAILABLE has no model_groups', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.MODELS_AVAILABLE,
      available_models: ['m1'],
      default_model: 'm1',
    });

    expect(store.modelGroups).toEqual([{ name: 'Models', models: ['m1'] }]);
  });
});

describe('stream state on return (#1439)', () => {
  let ws;
  let store;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    store.selectConversation('c1');
  });

  it('leaves streaming cleared after CONV_HISTORY and seeds it from STREAM_STATE', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      turn_active: true,
    });
    expect(store.streamingText).toBe('');
    expect(store.streamingThinking).toBe('');

    ws.fireMessage({
      type: MESSAGE_TYPES.STREAM_STATE,
      conv_id: 'c1',
      text: 'Partial answer ',
      thinking: 'First thought. ',
    });
    expect(store.streamingText).toBe('Partial answer ');
    expect(store.streamingThinking).toBe('First thought. ');

    // New chunks append to the restored segment.
    ws.fireMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: 'c1', text: 'continues.', thinking: 'Second thought.' });
    expect(store.streamingText).toBe('Partial answer continues.');
    expect(store.streamingThinking).toBe('First thought. Second thought.');
  });

  it('ignores STREAM_STATE for another conversation or before a turn is active', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.STREAM_STATE,
      conv_id: 'c1',
      text: 'stale',
      thinking: 'stale',
    });
    expect(store.streamingText).toBe('');
    expect(store.streamingThinking).toBe('');

    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      turn_active: true,
    });
    ws.fireMessage({
      type: MESSAGE_TYPES.STREAM_STATE,
      conv_id: 'c2',
      text: 'other conversation',
      thinking: 'other conversation',
    });
    expect(store.streamingText).toBe('');
    expect(store.streamingThinking).toBe('');
  });

  it('clears streaming buffers on TURN_COMPLETE', () => {
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      messages: [],
      has_more: false,
      turn_active: true,
    });
    ws.fireMessage({
      type: MESSAGE_TYPES.STREAM_STATE,
      conv_id: 'c1',
      text: 'Partial answer ',
      thinking: 'First thought. ',
    });
    expect(store.streamingText).toBe('Partial answer ');

    ws.fireMessage({ type: MESSAGE_TYPES.TURN_COMPLETE, conv_id: 'c1', reason: 'completed' });
    expect(store.streamingText).toBe('');
    expect(store.streamingThinking).toBe('');
  });
});

// A listing response can arrive after a newer one: folder clicks, a mutation
// refresh, and a reconnect each start their own request. Only the last
// requested listing may change state or `#currentFolder`. Otherwise the
// sidebar renders the wrong folder and later mutations refresh that folder.
describe('listing response ordering', () => {
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  beforeEach(() => {
    store = makeStore(new FakeWS());
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  const defer = () => {
    /** @type {(response: Response) => void} */
    let resolve = () => {};
    const promise = new Promise((r) => { resolve = /** @type {any} */ (r); });
    return { promise, resolve };
  };
  const json = (body) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });

  it('keeps the newer conversation listing and folder when an older response resolves last', async () => {
    const older = defer();
    const newer = defer();
    fetchMock.mockImplementationOnce(() => older.promise).mockImplementationOnce(() => newer.promise);
    const first = store.listConversations('First');
    const second = store.listConversations('Second');
    newer.resolve(json({
      folder: 'Second', folders: [], conversations: [{ conv_id: 'b', title: 'B' }],
    }));
    await second;
    older.resolve(json({
      folder: 'First', folders: [], conversations: [{ conv_id: 'a', title: 'A' }],
    }));
    await first;
    expect(store.currentFolder).toBe('Second');
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['b']);
  });

  it('keeps the newer session listing when an older response resolves last', async () => {
    const older = defer();
    const newer = defer();
    fetchMock.mockImplementationOnce(() => older.promise).mockImplementationOnce(() => newer.promise);
    const first = store.listSessions('First');
    const second = store.listSessions('Second');
    newer.resolve(json({
      folder: 'Second',
      sessions: [{ session_id: 'b', conversations: [{ conv_id: 'b' }] }],
    }));
    await second;
    older.resolve(json({
      folder: 'First',
      sessions: [{ session_id: 'a', conversations: [{ conv_id: 'a' }] }],
    }));
    await first;
    expect(store.sessions.map((s) => s.session_id)).toEqual(['b']);
  });
});

// #1415 — REST error policy: a failed listing records an error state the
// sidebar can render, and a failed mutation records with the wrapper's
// wording instead of swallowing (toast UX is out of scope for #1415).
describe('REST error policy (#1415)', () => {
  /** @type {import('./conversation-store.js').ConversationStore} */
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /** @type {import('vitest').Mock} */
  let log;
  /** @type {import('vitest').Mock} */
  let change;

  beforeEach(() => {
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    store = makeStore(new FakeWS());
    change = vi.fn();
    store.addEventListener('change', change);
    /** @type {any} */ (showToast).mockClear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  const json = (body) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
  // The server always sends a JSON content type; the stock transport decodes
  // error bodies only for that type, so failures must carry it too.
  const httpFailure = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  const emptyListing = (folder = '') => json({ folder, folders: [], conversations: [] });

  // The conversation listings ride the custom transport adapter, which
  // discards error bodies (ApiError.body stays undefined), so their message
  // falls back to the status. /api/sessions uses the stock transport, which
  // decodes JSON error bodies and surfaces the server's own message.
  it.each([
    ['listConversations', 'conversationsError', 'Request failed (HTTP 500)'],
    ['listArchivedConversations', 'archivedConversationsError', 'Request failed (HTTP 500)'],
    ['listSystemConversations', 'systemConversationsError', 'Request failed (HTTP 500)'],
    ['listSessions', 'sessionsError', 'Internal Server Error (500)'],
  ])('records an error state and emits on an HTTP failure (%s)', async (method, getter, message) => {
    fetchMock.mockResolvedValueOnce(httpFailure(500, { detail: 'Internal Server Error' }));
    await store[method]();
    expect(store[getter]).toBe(message);
    expect(change).toHaveBeenCalledTimes(1);
    // An HTTP error status is expected and surfaced through state, not the console.
    expect(log).not.toHaveBeenCalled();
  });

  it.each([
    ['listConversations', 'conversationsError'],
    ['listArchivedConversations', 'archivedConversationsError'],
    ['listSystemConversations', 'systemConversationsError'],
    ['listSessions', 'sessionsError'],
  ])('records an error state and logs a transport failure (%s)', async (method, getter) => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await store[method]();
    expect(store[getter]).toBe('Could not reach the server');
    expect(change).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledWith(expect.any(String), expect.any(TypeError));
  });

  it('preserves the previous listing on failure', async () => {
    fetchMock.mockResolvedValueOnce(json({ folder: 'Work', folders: [{ name: 'Work', path: 'Work' }], conversations: [{ conv_id: 'a', title: 'A' }] }));
    await store.listConversations('Work');
    fetchMock.mockResolvedValueOnce(httpFailure(500, { detail: 'boom' }));
    await store.listConversations('Work');
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['a']);
    expect(store.folders).toHaveLength(1);
    // The custom listing adapter discards the error body, so the message is status-based.
    expect(store.conversationsError).toBe('Request failed (HTTP 500)');
  });

  it('clears the error state on a successful refresh', async () => {
    fetchMock.mockResolvedValueOnce(httpFailure(503, { error: 'unavailable' }));
    await store.listConversations();
    expect(store.conversationsError).toBe('Request failed (HTTP 503)');
    fetchMock.mockResolvedValueOnce(emptyListing());
    await store.listConversations();
    expect(store.conversationsError).toBe('');
  });

  it('does not record an error from a superseded listing request', async () => {
    let failOlder;
    fetchMock.mockImplementationOnce(
      () => new Promise((resolve, reject) => { failOlder = () => reject(new Error('offline')); }),
    );
    fetchMock.mockResolvedValueOnce(emptyListing('New'));
    const older = store.listConversations('Old');
    const newer = store.listConversations('New');
    await newer; // the success applies first and clears any error state
    failOlder();
    await older; // its failure is superseded (seq) and must not set an error state
    expect(store.conversationsError).toBe('');
    expect(store.currentFolder).toBe('New');
  });

  it.each([
    ['createConversation', 'Failed to create conversation:'],
    ['renameConversation', 'Failed to rename conversation:'],
    ['archiveConversation', 'Failed to archive conversation:'],
    ['deleteConversation', 'Failed to delete conversation:'],
    ['unarchiveConversation', 'Failed to unarchive conversation:'],
  ])('records a failed %s with the wrapper wording instead of swallowing it', async (method, prefix) => {
    const id = 'c1';
    // rename fails with the server's `error` field; the rest with a FastAPI detail.
    fetchMock.mockResolvedValueOnce(httpFailure(409, method === 'renameConversation' ? { error: 'conflict' } : { detail: 'boom' }));
    await store[method](id);
    // The custom adapter discards these endpoints' error bodies, so the record
    // carries the status rather than a server message.
    expect(log).toHaveBeenCalledWith(prefix, 'Request failed (HTTP 409)');
    // Toast/notification UX is out of scope for #1415; the in-place error
    // state (listings) is the requirement.
    expect(/** @type {any} */ (showToast)).not.toHaveBeenCalled();
    // A failed mutation changes no state and emits nothing.
    expect(change).not.toHaveBeenCalled();
  });

  it('records every failed create, server status and transport alike', async () => {
    fetchMock.mockResolvedValueOnce(httpFailure(500, { detail: 'boom' }));
    await store.createConversation();
    expect(log).toHaveBeenCalledWith('Failed to create conversation:', 'Request failed (HTTP 500)');
    fetchMock.mockRejectedValueOnce(new Error('offline'));
    await store.createConversation();
    expect(log).toHaveBeenCalledWith('Failed to create conversation:', 'offline');
  });

  it('keeps the fork toast on failure', async () => {
    store.selectConversation('c1');
    fetchMock.mockResolvedValueOnce(httpFailure(409, { error: 'cannot fork' }));
    const result = await store.forkConversation('2026-01-01T00:00:00Z');
    expect(result).toBeNull();
    expect(/** @type {any} */ (showToast)).toHaveBeenCalledWith('Could not branch conversation: cannot fork (409)');
  });

  it('returns false from a failed move without an extra toast (the caller toasts)', async () => {
    fetchMock.mockResolvedValueOnce(httpFailure(409, { error: 'conflict' }));
    expect(await store.moveConversation('c1', 'Work')).toBe(false);
    expect(/** @type {any} */ (showToast)).not.toHaveBeenCalled();
  });

  it('returns false from a failed folder operation without an extra toast', async () => {
    fetchMock.mockResolvedValueOnce(httpFailure(409, { error: 'folder problem' }));
    expect(await store.createFolder('Work')).toBe(false);
    expect(/** @type {any} */ (showToast)).not.toHaveBeenCalled();
  });
});

// #1503 — the tab title names the selected conversation, so the store must
// expose that title from whichever listing holds it. Delegated children exist
// only in the session hierarchy; archived conversations only in the archived
// listing.
describe('current conversation title (#1503)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  const json = (body) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    fetchMock = vi.fn(async (url) => {
      const u = String(url);
      if (u.startsWith('/api/sessions')) {
        return json({
          folder: '',
          sessions: [
            {
              session_id: 'web-alice-s2',
              title: 'Session root',
              conversations: [
                { conv_id: 'web-alice-s2', title: 'Session root', kind: 'parent' },
                { conv_id: 'web-alice-s2--child-ab', title: 'Child research', kind: 'child' },
              ],
            },
          ],
        });
      }
      if (u.startsWith('/api/conversations/archived')) {
        return json({
          folder: '',
          folders: [],
          conversations: [{ conv_id: 'web-alice-arch', title: 'Archived chat' }],
        });
      }
      if (u.startsWith('/api/conversations')) {
        return json({
          folder: '',
          folders: [],
          conversations: [{ conv_id: 'web-alice-r1', title: 'Flat chat' }],
        });
      }
      return json({ folder: '', folders: [], conversations: [] });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  it('is empty before a conversation is selected', async () => {
    await store.listConversations();
    expect(store.currentConversationTitle).toBe('');
  });

  it('reads the selected title from the active listing', async () => {
    await store.listConversations();
    store.selectConversation('web-alice-r1');
    expect(store.currentConversationTitle).toBe('Flat chat');
  });

  it('falls back to the session hierarchy for a delegated child', async () => {
    await store.listSessions();
    store.selectConversation('web-alice-s2--child-ab');
    expect(store.currentConversationTitle).toBe('Child research');
  });

  it('falls back to the archived listing', async () => {
    await store.listArchivedConversations();
    store.selectConversation('web-alice-arch');
    expect(store.currentConversationTitle).toBe('Archived chat');
  });

  it('follows a background rename pushed for the selected conversation', async () => {
    await store.listConversations();
    store.selectConversation('web-alice-r1');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-r1',
      title: 'Renamed in the background',
      updated_at: 't9',
    });
    expect(store.currentConversationTitle).toBe('Renamed in the background');
  });

  it('is empty for an id no listing knows', () => {
    store.selectConversation('web-alice-unknown');
    expect(store.currentConversationTitle).toBe('');
  });

  it('takes the title from the server when no listing holds the conversation', () => {
    store.selectConversation('web-alice-deep');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_SELECTED,
      conv_id: 'web-alice-deep',
      title: 'Deep linked chat',
    });
    expect(store.currentConversationTitle).toBe('Deep linked chat');
  });

  it('keeps the remembered title when a folder listing drops the conversation', async () => {
    await store.listConversations();
    store.selectConversation('web-alice-r1');
    expect(store.currentConversationTitle).toBe('Flat chat');
    // The sidebar moved to another folder; the open conversation is not in it.
    fetchMock.mockImplementationOnce(async () => json({ folder: 'Work', folders: [], conversations: [] }));
    await store.listConversations('Work');
    expect(store.currentConversationTitle).toBe('Flat chat');
  });

  it('does not let a late conv_selected for another conversation rename the tab', () => {
    store.selectConversation('web-alice-deep');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_SELECTED,
      conv_id: 'web-alice-r1',
      title: 'Someone else',
    });
    expect(store.currentConversationTitle).toBe('');
  });

  it('applies a pushed rename to the remembered title', () => {
    store.selectConversation('web-alice-deep');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_SELECTED,
      conv_id: 'web-alice-deep',
      title: 'First title',
    });
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_RENAMED,
      conv_id: 'web-alice-deep',
      title: 'Retitled',
      updated_at: 't9',
    });
    expect(store.currentConversationTitle).toBe('Retitled');
  });
});

describe('conversation fork transport (#1581)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /** @type {import('vitest').Mock} */
  let log;
  const forked = {
    conv_id: 'web-testuser-forked1',
    title: 'Fork of Original (turn 2)',
    created_at: 'then',
    updated_at: 'now',
    folder: 'Work',
  };

  beforeEach(() => {
    ws = new FakeWS();
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('posts the anchor timestamp, inserts, selects, and refreshes the fork folder', async () => {
    const store = makeStore(ws);
    store.selectConversation('web-testuser-source1');
    ws.sent = [];
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(forked), {
      status: 201,
      headers: { 'Content-Type': 'application/json' },
    }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: 'Work', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));

    const result = await store.forkConversation('2026-11-20T03:31:22.123456');

    expect(fetchMock.mock.calls[0][0]).toBe('/api/conversations/web-testuser-source1/fork');
    expect(fetchMock.mock.calls[0][1].method).toBe('POST');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      message_timestamp: '2026-11-20T03:31:22.123456',
    });
    expect(fetchMock.mock.calls[1][0]).toBe('/api/sessions?folder=Work');
    expect(result).toEqual(forked);
    expect(store.conversations[0]).toEqual(forked);
    expect(store.currentConvId).toBe(forked.conv_id);
    // The selection protocol as a set, not an ordered dump: the server-side
    // effects (socket subscription, history load, command list) do not depend
    // on frame order, so the assertion must not either.
    expect(ws.sent.map((m) => /** @type {any} */ (m).type).sort()).toEqual(
      [MESSAGE_TYPES.SELECT_CONV, MESSAGE_TYPES.LOAD_HISTORY, MESSAGE_TYPES.LIST_COMMANDS].sort(),
    );
    expect(log).not.toHaveBeenCalled();
  });

  it('does nothing without a selection or an anchor', async () => {
    const store = makeStore(ws);
    expect(await store.forkConversation('t1')).toBeNull();
    store.selectConversation('web-testuser-source1');
    expect(await store.forkConversation('')).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refuses read-only delegated children', async () => {
    const store = makeStore(ws);
    store.selectConversation('web-testuser-source1--child-abcd1234');
    expect(await store.forkConversation('t1')).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('preserves the current conversation on failure', async () => {
    const store = makeStore(ws);
    store.selectConversation('web-testuser-source1');
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ error: 'message not found' }), {
      status: 400,
      headers: { 'Content-Type': 'application/json' },
    }));
    expect(await store.forkConversation('nope')).toBeNull();
    expect(store.currentConvId).toBe('web-testuser-source1');
    expect(store.conversations).toEqual([]);
    expect(log).not.toHaveBeenCalled();
  });

  it('switches conversation when receiving SWITCH_CONVERSATION from server', () => {
    const store = makeStore(ws);
    store.selectConversation('web-alice-c1');
    expect(store.currentConvId).toBe('web-alice-c1');

    ws.fireMessage({
      type: MESSAGE_TYPES.SWITCH_CONVERSATION,
      conv_id: 'web-alice-c1',
      target_conv_id: 'web-alice-c2',
      title: 'Target Conversation',
      reason: 'Switching to c2',
    });

    expect(store.currentConvId).toBe('web-alice-c2');
    expect(store.currentConversationTitle).toBe('Target Conversation');
    expect(ws.sent).toContainEqual({
      type: MESSAGE_TYPES.SELECT_CONV,
      conv_id: 'web-alice-c2',
    });
  });
});

// #2321 — navigating the sidebar to another folder used to leave the previous
// folder's rows on screen until the new listing arrived, presenting old
// contents as the new folder's. Navigation now clears the target section and
// flags it loading; same-folder background refreshes still never clear.
describe('folder navigation clears stale listings (#2321)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /**
   * Resolve functions of the in-flight deferred fetches, in call order per
   * endpoint. Overlapping requests resolve oldest-first to exercise #1443.
   * @type {Record<string, Array<(response: Response) => void>>}
   */
  let pending;

  const jsonResponse = (body) => new Response(JSON.stringify(body), {
    headers: { 'Content-Type': 'application/json' },
  });

  beforeEach(() => {
    ws = new FakeWS();
    pending = {};
    fetchMock = vi.fn((url) => {
      const href = String(url);
      const key = href.includes('/api/sessions')
        ? 'sessions'
        : href.includes('/api/conversations/archived')
          ? 'archived'
          : href.includes('/api/conversations/system')
            ? 'system'
            : 'conversations';
      return new Promise((resolve) => {
        (pending[key] ||= []).push(resolve);
      });
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  /**
   * Resolve the oldest in-flight fetch for `endpoint` with `response`.
   * @param {string} endpoint
   * @param {Response} response
   */
  const resolveOldest = (endpoint, response) => {
    const resolve = pending[endpoint]?.shift();
    expect(resolve, `no in-flight ${endpoint} fetch to resolve`).toBeTruthy();
    resolve(response);
  };

  it('clears the previous folder rows immediately and loads until the fetch resolves', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse({
      folder: '',
      folders: [{ name: 'Work', path: 'Work' }],
      conversations: [{ conv_id: 'c-old', title: 'Old chat' }],
    }));
    fetchMock.mockResolvedValueOnce(jsonResponse({ folder: '', sessions: [] }));
    await store.listConversations();
    await store.listSessions();
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c-old']);

    store.navigateToFolder('', 'Work');
    // Cleared synchronously, before any response arrives.
    expect(store.conversations).toEqual([]);
    expect(store.folders).toEqual([]);
    expect(store.sessions).toEqual([]);
    expect(store.conversationsLoading).toBe(true);
    expect(store.sessionsLoading).toBe(true);

    // The generated client awaits header resolution before fetch, so yield
    // once for the deferred requests to register.
    await flush();
    resolveOldest('conversations', jsonResponse({
      folder: 'Work',
      folders: [],
      conversations: [{ conv_id: 'c-new', title: 'New chat' }],
    }));
    resolveOldest('sessions', jsonResponse({
      folder: 'Work',
      sessions: [{ session_id: 'c-new', title: 'New chat', conversations: [{ conv_id: 'c-new', title: 'New chat', kind: 'parent' }] }],
    }));
    await flush();

    expect(store.conversationsLoading).toBe(false);
    expect(store.sessionsLoading).toBe(false);
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c-new']);
  });

  it('clears archived rows and flags loading while navigating a virtual section', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse({
      folder: '',
      folders: [],
      conversations: [{ conv_id: 'a-old', title: 'Old archived' }],
    }));
    await store.listArchivedConversations();
    expect(store.archivedConversations.map((c) => c.conv_id)).toEqual(['a-old']);

    store.navigateToFolder('_archived', 'Work');
    expect(store.archivedConversations).toEqual([]);
    expect(store.archivedFolders).toEqual([]);
    expect(store.archivedLoading).toBe(true);

    await flush();
    resolveOldest('archived', jsonResponse({
      folder: 'Work',
      folders: [],
      conversations: [{ conv_id: 'a-new', title: 'New archived' }],
    }));
    await flush();

    expect(store.archivedLoading).toBe(false);
    expect(store.archivedConversations.map((c) => c.conv_id)).toEqual(['a-new']);
  });

  it('clears system rows and flags loading while navigating the system section', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse({
      folder: '',
      folders: [],
      conversations: [{ conv_id: 's-old', title: 'Old system chat', conv_type: 'scheduler' }],
    }));
    await store.listSystemConversations();
    expect(store.systemConversations.map((c) => c.conv_id)).toEqual(['s-old']);

    store.navigateToFolder('_system', 'schedule');
    expect(store.systemConversations).toEqual([]);
    expect(store.systemFolders).toEqual([]);
    expect(store.systemLoading).toBe(true);

    await flush();
    resolveOldest('system', jsonResponse({
      folder: 'schedule',
      folders: [],
      conversations: [{ conv_id: 's-new', title: 'New system chat', conv_type: 'scheduler' }],
    }));
    await flush();

    expect(store.systemLoading).toBe(false);
    expect(store.systemConversations.map((c) => c.conv_id)).toEqual(['s-new']);
  });

  it('keeps pinned sessions when switching folders in the active section (#2144)', async () => {
    const store = makeStore(ws);
    const pinned = { session_id: 'p1', title: 'Pinned chat', conversations: [{ conv_id: 'p1', title: 'Pinned chat' }] };
    fetchMock.mockResolvedValueOnce(jsonResponse({ folder: '', sessions: [], pinned: [pinned] }));
    await store.listSessions();
    expect(store.pinnedSessions).toHaveLength(1);

    store.navigateToFolder('', 'Work');
    expect(store.pinnedSessions).toHaveLength(1);
    expect(store.pinnedSessions[0].session_id).toBe('p1');
  });

  it('keeps loading active until the latest overlapping navigation resolves (#1443)', async () => {
    const store = makeStore(ws);
    store.navigateToFolder('', 'Work');
    store.navigateToFolder('', 'Plans');
    expect(store.conversationsLoading).toBe(true);
    await flush();
    expect(pending.conversations).toHaveLength(2);

    // The superseded first response must neither apply rows nor clear loading.
    resolveOldest('conversations', jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c-stale', title: 'Stale chat' }],
    }));
    resolveOldest('sessions', jsonResponse({ folder: 'Work', sessions: [] }));
    await flush();
    expect(store.conversationsLoading).toBe(true);
    expect(store.sessionsLoading).toBe(true);
    expect(store.conversations).toEqual([]);

    resolveOldest('conversations', jsonResponse({
      folder: 'Plans', folders: [], conversations: [{ conv_id: 'c-latest', title: 'Latest chat' }],
    }));
    resolveOldest('sessions', jsonResponse({ folder: 'Plans', sessions: [] }));
    await flush();
    expect(store.conversationsLoading).toBe(false);
    expect(store.sessionsLoading).toBe(false);
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c-latest']);
  });

  it('clears old rows and surfaces the error when navigation fails (#1415)', async () => {
    const log = vi.spyOn(console, 'error').mockImplementation(() => {});
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse({
      folder: '', folders: [], conversations: [{ conv_id: 'c-old', title: 'Old chat' }],
    }));
    await store.listConversations();
    expect(store.conversations).toHaveLength(1);

    store.navigateToFolder('', 'Work');
    expect(store.conversations).toEqual([]);

    await flush();
    resolveOldest('conversations', new Response('{"error":"boom"}', {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    }));
    resolveOldest('sessions', new Response('{"error":"boom"}', {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    }));
    await flush();

    expect(store.conversationsLoading).toBe(false);
    expect(store.sessionsLoading).toBe(false);
    // The generated client does not parse error bodies for listing GETs, so
    // the wrapper's status wording is what surfaces.
    expect(store.conversationsError).toBe('Request failed (HTTP 500)');
    expect(store.conversations).toEqual([]);
    log.mockRestore();
  });

  it('does not clear rows or flag loading on a same-folder background refresh', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c1', title: 'Chat 1' }],
    }));
    await store.listConversations('Work');
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c1']);

    // A background refresh (turn_end, reconnect, mutation) refetches the same
    // folder: rows stay on screen while it is in flight.
    const refresh = store.listConversations('Work');
    await flush();
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c1']);
    expect(store.conversationsLoading).toBe(false);

    resolveOldest('conversations', jsonResponse({
      folder: 'Work', folders: [], conversations: [{ conv_id: 'c1', title: 'Chat 1 renamed' }],
    }));
    await refresh;
    expect(store.conversations.map((c) => c.conv_id)).toEqual(['c1']);
    expect(store.conversations[0].title).toBe('Chat 1 renamed');
  });
});

describe('spawn from a side-question thread (#2318)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /** @type {import('vitest').Mock} */
  let log;
  const spawned = {
    conv_id: 'web-testuser-spawned1',
    title: 'Side Q2',
    created_at: 'then',
    updated_at: 'now',
  };

  beforeEach(() => {
    ws = new FakeWS();
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    log = vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('posts the full side thread as side_history, inserts, and selects it', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(spawned), {
      status: 201,
      headers: { 'Content-Type': 'application/json' },
    }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));

    const result = await store.spawnFromSideQuestion({
      parentConvId: 'web-testuser-parent1',
      question: 'Side Q2',
      answer: 'Side A2',
      sideHistory: [
        { role: 'user', content: 'Side Q1' },
        { role: 'assistant', content: 'Side A1' },
        { role: 'user', content: 'Side Q2' },
        { role: 'assistant', content: 'Side A2' },
      ],
    });

    expect(fetchMock.mock.calls[0][0]).toBe('/api/conversations/web-testuser-parent1/side-question/spawn');
    expect(fetchMock.mock.calls[0][1].method).toBe('POST');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      question: 'Side Q2',
      answer: 'Side A2',
      side_history: [
        { role: 'user', content: 'Side Q1' },
        { role: 'assistant', content: 'Side A1' },
        { role: 'user', content: 'Side Q2' },
        { role: 'assistant', content: 'Side A2' },
      ],
    });
    expect(result).toEqual(spawned);
    expect(store.conversations[0]).toEqual(spawned);
    expect(store.currentConvId).toBe(spawned.conv_id);
    expect(log).not.toHaveBeenCalled();
  });

  it('keeps the legacy question/answer body when no side thread is supplied', async () => {
    const store = makeStore(ws);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(spawned), {
      status: 201,
      headers: { 'Content-Type': 'application/json' },
    }));
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ folder: '', sessions: [] }),
      { headers: { 'Content-Type': 'application/json' } },
    ));

    const result = await store.spawnFromSideQuestion({
      parentConvId: 'web-testuser-parent1',
      question: 'Legacy call',
      answer: 'Legacy answer',
    });

    expect(result).toEqual(spawned);
    const body = JSON.parse(fetchMock.mock.calls[0][1].body);
    expect(body).toEqual({ question: 'Legacy call', answer: 'Legacy answer' });
    expect(body.side_history).toBeUndefined();
  });

  it('does nothing without a parent conversation or seedable content', async () => {
    const store = makeStore(ws);
    expect(await store.spawnFromSideQuestion({ parentConvId: '', question: 'Q' })).toBeNull();
    expect(await store.spawnFromSideQuestion({ parentConvId: 'web-testuser-parent1', question: '' })).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('ConversationStore sidebar-home announcement (#2358)', () => {
  /** @type {FakeWS} */
  let ws;

  beforeEach(() => {
    // The reconnect test fires `open`, whose handler fetches the folder
    // listing; stub it so the handler neither throws nor hits the network.
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    })));
    ws = new FakeWS();
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  /** Collect the `conv-folder` details a store dispatches. @param {ConversationStore} store */
  function announceEvents(store) {
    /** @type {Array<object>} */
    const events = [];
    store.addEventListener('conv-folder', (/** @type {CustomEvent} */ e) => events.push(e.detail));
    return events;
  }

  it('announces the selected conversation folder on conv_selected', () => {
    const store = makeStore(ws);
    store.selectConversation('c1');
    const events = announceEvents(store);
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', title: 'Chat', folder: 'Work', section: '' });
    expect(events).toHaveLength(1);
    expect(events[0]).toEqual({ convId: 'c1', folder: 'Work', section: '' });
  });

  it('does not announce for a late conv_selected of a conversation we left', () => {
    const store = makeStore(ws);
    store.selectConversation('c1');
    store.selectConversation('c2');
    const events = announceEvents(store);
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Work', section: '' });
    expect(events).toHaveLength(0);
  });

  it('stays silent when the server omits folder/section', () => {
    const store = makeStore(ws);
    store.selectConversation('c1');
    const events = announceEvents(store);
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', title: 'Chat' });
    expect(events).toHaveLength(0);
  });

  it('stays quiet on a reconnect resubscribe once the selection was answered', async () => {
    const store = makeStore(ws);
    store.selectConversation('c1');
    const events = announceEvents(store);
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Work', section: '' });
    expect(events).toHaveLength(1);
    // A reconnect re-sends SELECT_CONV; its reply must not move the sidebar
    // (#1503 lets the user browse another folder while a chat stays open).
    ws.fireOpen();
    await flush();
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Work', section: '' });
    expect(events).toHaveLength(1);
  });

  it('announces once per user selection, not once per conv_selected ever', async () => {
    const store = makeStore(ws);
    store.selectConversation('c1');
    const events = announceEvents(store);
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Work', section: '' });
    // A second reply for the same conversation (e.g. a resubscribe) stays quiet.
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Work', section: '' });
    expect(events).toHaveLength(1);
    // A fresh user selection announces again.
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.CONV_SELECTED, conv_id: 'c1', folder: 'Research', section: '' });
    expect(events).toHaveLength(2);
    expect(events[1]).toEqual({ convId: 'c1', folder: 'Research', section: '' });
  });
});

describe('sendToHome — "Talk to Moka" dispatch (#2515)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;
  /** @type {import('vitest').Mock} */
  let fetchMock;

  const jsonResponse = (data) => new Response(JSON.stringify(data), {
    headers: { 'Content-Type': 'application/json' },
  });

  beforeEach(() => {
    fetchMock = vi.fn(async (url) => (
      String(url).includes('/api/conversations/home')
        ? jsonResponse({ conv_id: 'web-lmorchard-home' })
        : jsonResponse({ conversations: [], folders: [], folder: '', sessions: [] })
    ));
    vi.stubGlobal('fetch', fetchMock);
    ws = new FakeWS();
    store = makeStore(ws);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const sentOfType = (type) => ws.sent.filter((m) => m.type === type);

  it('switches to the Home conversation and sends the payload there', async () => {
    const convId = await store.sendToHome('mise-check: schedules\nstatus: fault');
    expect(convId).toBe('web-lmorchard-home');
    // The switch subscribes the socket to Home …
    expect(sentOfType(MESSAGE_TYPES.SELECT_CONV).map((m) => m.conv_id)).toEqual(['web-lmorchard-home']);
    // … and the payload lands as a user message in that conversation.
    expect(sentOfType(MESSAGE_TYPES.SEND).map((m) => [m.conv_id, m.text]))
      .toEqual([['web-lmorchard-home', 'mise-check: schedules\nstatus: fault']]);
  });

  it('resolves Home once and caches it across dispatches', async () => {
    await store.sendToHome('first');
    await store.sendToHome('second');
    const homeCalls = fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/conversations/home'));
    expect(homeCalls).toHaveLength(1);
    expect(sentOfType(MESSAGE_TYPES.SEND).map((m) => m.text)).toEqual(['first', 'second']);
  });

  it('returns null and lets the next dispatch retry when Home cannot be resolved', async () => {
    fetchMock.mockImplementationOnce(async () => {
      throw new Error('offline');
    });
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    expect(await store.sendToHome('payload')).toBeNull();
    // Nothing was sent while Home was unresolved.
    expect(sentOfType(MESSAGE_TYPES.SEND)).toEqual([]);
    // The failure was not cached: a later dispatch resolves and sends.
    expect(await store.sendToHome('payload')).toBe('web-lmorchard-home');
    expect(sentOfType(MESSAGE_TYPES.SEND).map((m) => m.conv_id)).toEqual(['web-lmorchard-home']);
    warn.mockRestore();
  });

  it('sends nothing for blank text', async () => {
    expect(await store.sendToHome('   ')).toBeNull();
    expect(ws.sent).toEqual([]);
  });
});

// #2735 — in-place edit and resend: the store sends the edit frame and, on
// the server's truncation broadcast, clears the transcript and reloads
// history from the truncated archive so every tab converges on it.
describe('ConversationStore in-place edit (#2735)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    })));
    vi.mocked(showToast).mockClear();
  });

  afterEach(() => { vi.unstubAllGlobals(); });

  it('editMessage sends the anchor timestamp and revised text', () => {
    store.selectConversation('c1');
    ws.sent = [];
    store.editMessage('2026-11-20T03:31:22.123456', 'revised text');
    const frames = ws.sent.filter((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.EDIT_MESSAGE);
    expect(frames).toHaveLength(1);
    expect(/** @type {any} */ (frames[0])).toEqual({
      type: MESSAGE_TYPES.EDIT_MESSAGE,
      conv_id: 'c1',
      message_timestamp: '2026-11-20T03:31:22.123456',
      text: 'revised text',
    });
  });

  it('editMessage does nothing without a selection or an anchor', () => {
    store.editMessage('t1', 'revised');
    store.selectConversation('c1');
    store.editMessage('', 'revised');
    expect(ws.sent.filter((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.EDIT_MESSAGE)).toEqual([]);
  });

  it('editMessage refuses read-only delegated children', () => {
    store.selectConversation('web-testuser-c1--child-abcd1234');
    store.editMessage('t1', 'revised');
    expect(ws.sent.filter((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.EDIT_MESSAGE)).toEqual([]);
  });

  it('conversation_truncated clears the transcript, reloads history, and toasts the notice', () => {
    store.selectConversation('c1');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      has_more: false,
      messages: [{ role: 'user', content: 'old', timestamp: '2026-01-01T00:00:00Z' }],
    });
    expect(store.currentMessages.map((m) => m.content)).toEqual(['old']);

    ws.sent = [];
    ws.fireMessage({
      type: MESSAGE_TYPES.CONVERSATION_TRUNCATED,
      conv_id: 'c1',
      notice: 'side effects remain on disk',
    });

    expect(store.currentMessages).toEqual([]);
    const reloads = ws.sent.filter((m) => /** @type {any} */ (m).type === MESSAGE_TYPES.LOAD_HISTORY);
    expect(reloads).toHaveLength(1);
    expect(/** @type {any} */ (reloads[0]).conv_id).toBe('c1');
    expect(showToast).toHaveBeenCalledWith('side effects remain on disk');
  });

  it('conversation_truncated for another conversation is ignored', () => {
    store.selectConversation('c1');
    ws.fireMessage({
      type: MESSAGE_TYPES.CONV_HISTORY,
      conv_id: 'c1',
      has_more: false,
      messages: [{ role: 'user', content: 'old', timestamp: '2026-01-01T00:00:00Z' }],
    });
    ws.sent = [];
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_TRUNCATED, conv_id: 'other', notice: 'x' });
    expect(store.currentMessages.map((m) => m.content)).toEqual(['old']);
    expect(ws.sent).toEqual([]);
    expect(showToast).not.toHaveBeenCalled();
  });

  it('an edit_rejected error toasts the refusal and unwinds busy state', () => {
    store.selectConversation('c1');
    ws.fireMessage({ type: MESSAGE_TYPES.TURN_START, conv_id: 'c1' });
    expect(store.isBusy).toBe(true);
    ws.fireMessage({
      type: MESSAGE_TYPES.ERROR,
      conv_id: 'c1',
      kind: 'edit_rejected',
      message: 'Cannot edit while a turn is active',
    });
    expect(showToast).toHaveBeenCalledWith('Cannot edit while a turn is active');
    expect(store.isBusy).toBe(false);
  });
});

describe('ConversationStore per-conversation status bound (#2708)', () => {
  /** @type {FakeWS} */
  let ws;
  /** @type {ConversationStore} */
  let store;

  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ conversations: [], folders: [], folder: '' }),
    })));
    ws = new FakeWS();
    store = makeStore(ws);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const pushStatus = (convId, status) =>
    ws.fireMessage({ type: MESSAGE_TYPES.CONVERSATION_STATUS, conv_id: convId, status });

  it('retains at most MAX_RETAINED_CONVS conversation statuses', () => {
    for (let i = 0; i < MAX_RETAINED_CONVS + 20; i++) pushStatus(`bound-${i}`, 'busy');
    expect(store.retainedStatusConvIds().length).toBeLessThanOrEqual(MAX_RETAINED_CONVS);
    expect(store.retainedStatusConvIds()).toContain(`bound-${MAX_RETAINED_CONVS + 19}`);
  });

  it('never evicts the selected conversation', () => {
    store.selectConversation('bound-active');
    pushStatus('bound-active', 'busy');
    for (let i = 0; i < MAX_RETAINED_CONVS + 10; i++) pushStatus(`other-${i}`, 'busy');
    expect(store.retainedStatusConvIds()).toContain('bound-active');
    expect(store.getConversationStatus('bound-active')).toBe('busy');
  });

  it('releases the conversation state when the conversation is deleted', async () => {
    store.selectConversation('bound-gone');
    pushStatus('bound-gone', 'busy');
    await store.deleteConversation('bound-gone');
    expect(store.retainedStatusConvIds()).not.toContain('bound-gone');
    expect(store.getConversationStatus('bound-gone')).toBe('idle');
  });
});

describe('streamed chunk coalescing (#2862)', () => {
  let ws;
  let store;
  let changes;

  beforeEach(() => {
    ws = new FakeWS();
    store = makeStore(ws);
    store.selectConversation('c1');
    changes = 0;
    store.addEventListener('change', () => { changes++; });
  });

  it('coalesces a burst of chunks into one change per frame', async () => {
    for (let i = 0; i < 20; i++) {
      ws.fireMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: 'c1', text: `chunk ${i} ` });
    }
    // The text is readable immediately; the notification is not.
    expect(store.streamingText).toBe('chunk 0 chunk 1 chunk 2 chunk 3 chunk 4 chunk 5 chunk 6 chunk 7 chunk 8 chunk 9 chunk 10 chunk 11 chunk 12 chunk 13 chunk 14 chunk 15 chunk 16 chunk 17 chunk 18 chunk 19 ');
    expect(changes).toBe(0);

    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
    expect(changes).toBe(1);

    // The next burst coalesces separately.
    ws.fireMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: 'c1', text: 'tail' });
    expect(changes).toBe(1);
    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
    expect(changes).toBe(2);
  });

  it('still notifies synchronously for non-chunk messages', () => {
    // MODELS_AVAILABLE is handled by the switch without an internal emit,
    // so exactly one synchronous notification arrives.
    ws.fireMessage({ type: MESSAGE_TYPES.MODELS_AVAILABLE, available_models: ['m1'] });
    expect(changes).toBe(1);
    expect(store.availableModels).toEqual(['m1']);
  });

  it('renders the latest text once after a burst (one render per frame)', async () => {
    // The coalesced notification must see the final text, not a middle
    // chunk: streamingText is read when the change handler runs.
    let seen = null;
    const observer = () => { seen = store.streamingText; };
    store.addEventListener('change', observer);
    for (let i = 0; i < 5; i++) {
      ws.fireMessage({ type: MESSAGE_TYPES.CHUNK, conv_id: 'c1', text: `t${i}` });
    }
    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
    store.removeEventListener('change', observer);
    expect(seen).toBe('t0t1t2t3t4');
  });
});
