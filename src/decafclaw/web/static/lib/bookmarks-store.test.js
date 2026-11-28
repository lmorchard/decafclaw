import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// #1415 — REST error policy: a failed bookmarks fetch records with the
// wrapper's wording instead of hand-rolled per-class messages, and keeps
// serving the last good snapshot.
describe('bookmarks REST error policy (#1415)', () => {
  /** @type {typeof import('./bookmarks-store.js')} */
  let bookmarks;
  /** @type {import('vitest').Mock} */
  let fetchMock;
  /** @type {import('vitest').Mock} */
  let debug;

  beforeEach(async () => {
    vi.resetModules();
    fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ files: [], vault: [] }), {
      headers: { 'Content-Type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    debug = vi.spyOn(console, 'debug').mockImplementation(() => {});
    bookmarks = await import('./bookmarks-store.js');
  });

  afterEach(() => {
    bookmarks.reset();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('records an HTTP failure at debug with the wrapper wording and keeps serving the snapshot', async () => {
    fetchMock.mockResolvedValueOnce(new Response('not JSON', { status: 500, headers: { 'Content-Type': 'application/json' } }));
    const snap = await bookmarks.load();
    expect(snap).toEqual({ files: [], vault: [] });
    expect(debug).toHaveBeenCalledWith('bookmarks: fetch failed', 'Request failed (HTTP 500)');
  });

  it('records a transport failure at debug with the wrapper wording', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('offline'));
    const snap = await bookmarks.load();
    expect(snap).toEqual({ files: [], vault: [] });
    expect(debug).toHaveBeenCalledWith('bookmarks: fetch failed', 'Could not reach the server');
  });

  it('records a decode failure at debug with the wrapper wording', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{', { headers: { 'Content-Type': 'application/json' } }));
    await bookmarks.load();
    expect(debug).toHaveBeenCalledWith('bookmarks: fetch failed', 'Invalid response from server');
  });

  it('does not record on success and caches the payload', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ files: [{ path: 'a.md' }], vault: [] }), {
      headers: { 'Content-Type': 'application/json' },
    }));
    const snap = await bookmarks.load();
    expect(snap).toEqual({ files: [{ path: 'a.md' }], vault: [] });
    expect(debug).not.toHaveBeenCalled();
  });

  it('clears the in-flight marker on failure so a later load retries', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('offline'));
    await bookmarks.load();
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ files: [], vault: [] }), {
      headers: { 'Content-Type': 'application/json' },
    }));
    await bookmarks.load();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});
