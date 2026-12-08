import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

await import('./mcp-panel.js');

const jsonResponse = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Headers({ 'Content-Type': 'application/json' }),
  json: async () => body,
  text: async () => JSON.stringify(body),
});

const ROWS = [
  {
    name: 'docs',
    type: 'stdio',
    enabled: true,
    status: 'connected',
    suppressed: false,
    tool_count: 12,
    schema_bytes: 4096,
  },
  {
    name: 'big',
    type: 'http',
    enabled: true,
    status: 'connected',
    suppressed: true,
    tool_count: 3,
    schema_bytes: 2048,
  },
  {
    name: 'off',
    type: 'stdio',
    enabled: false,
    status: 'disabled',
    suppressed: false,
    tool_count: 0,
    schema_bytes: 0,
  },
];

describe('mcp-panel (#2263)', () => {
  /** @type {any} */
  let el;
  /** @type {any} */
  let fetchMock;

  beforeEach(() => {
    fetchMock = vi.fn(async (url, options) => {
      const u = new URL(url, 'http://test');
      const method = (options?.method || 'GET').toUpperCase();
      if (u.pathname === '/api/conversations/c1/mcp/servers' && method === 'GET') {
        return jsonResponse(ROWS);
      }
      if (u.pathname === '/api/mcp/servers/docs' && method === 'PATCH') {
        return jsonResponse({ ...ROWS[0], enabled: false, status: 'disabled', tool_count: 0 });
      }
      if (u.pathname === '/api/conversations/c1/mcp/servers/big' && method === 'PATCH') {
        return jsonResponse({ ...ROWS[1], suppressed: false });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    el?.remove();
    el = null;
    document.body.replaceChildren();
    vi.unstubAllGlobals();
  });

  /** @param {{convId?: string, open?: boolean}} [opts] */
  async function mount({ convId = 'c1', open = true } = {}) {
    el = /** @type {any} */ (document.createElement('mcp-panel'));
    el.convId = convId;
    el.open = open;
    document.body.append(el);
    await el.updateComplete;
    if (open && convId) {
      // fetchRows resolves through the generated client; wait for the load
      // to settle instead of guessing a microtask count.
      await vi.waitFor(() => expect(el._loading).toBe(false));
      await el.updateComplete;
    }
    return el;
  }

  /** @param {string} selector */
  function panel(selector) {
    return document.querySelector(`.mcp-panel-mount ${selector}`);
  }

  it('renders server status, tool counts, and payload sizes', async () => {
    await mount();
    const rows = [...document.querySelectorAll('.mcp-panel-mount .mcp-table tbody tr')];
    expect(rows).toHaveLength(3);
    const docs = document.querySelector('.mcp-panel-mount tr[data-server="docs"]');
    expect(docs?.getAttribute('data-suppressed')).toBe('false');
    expect(docs?.querySelector('.mcp-status')?.getAttribute('data-status')).toBe('connected');
    expect(docs?.querySelector('.mcp-tool-count')?.textContent).toBe('12');
    expect(docs?.querySelector('.mcp-payload')?.textContent).toBe('4.0 KB');
    const off = document.querySelector('.mcp-panel-mount tr[data-server="off"]');
    expect(off?.querySelector('.mcp-status')?.getAttribute('data-status')).toBe('disabled');
  });

  it('marks conversation-suppressed rows', async () => {
    await mount();
    const big = document.querySelector('.mcp-panel-mount tr[data-server="big"]');
    expect(big?.getAttribute('data-suppressed')).toBe('true');
    const toggle = /** @type {HTMLInputElement} */ (big?.querySelector('.mcp-suppress-toggle'));
    expect(toggle.checked).toBe(true);
  });

  it('persists a global toggle and refreshes', async () => {
    await mount();
    const docs = document.querySelector('.mcp-panel-mount tr[data-server="docs"]');
    const toggle = /** @type {HTMLInputElement} */ (docs?.querySelector('.mcp-global-toggle'));
    toggle.checked = false;
    toggle.dispatchEvent(new Event('change'));
    await vi.waitFor(() => {
      expect(
        fetchMock.mock.calls.some(
          ([url, opts]) => String(url).endsWith('/api/mcp/servers/docs') && opts?.method === 'PATCH',
        ),
      ).toBe(true);
    });
  });

  it('toggles conversation suppression for the current conversation', async () => {
    await mount();
    const big = document.querySelector('.mcp-panel-mount tr[data-server="big"]');
    const toggle = /** @type {HTMLInputElement} */ (big?.querySelector('.mcp-suppress-toggle'));
    toggle.checked = false;
    toggle.dispatchEvent(new Event('change'));
    const call = await vi.waitFor(() => {
      const found = fetchMock.mock.calls.find(
        ([url, opts]) => String(url).endsWith('/api/conversations/c1/mcp/servers/big') && opts?.method === 'PATCH',
      );
      expect(found).toBeTruthy();
      return found;
    });
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ suppressed: false });
  });

  it('does not fetch until open with a conversation id', async () => {
    await mount({ open: false });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(panel('.mcp-panel')).toBeNull();
  });

  it('shows the empty state when no servers are configured', async () => {
    fetchMock.mockImplementation(async () => jsonResponse([]));
    await mount();
    expect(panel('.mcp-panel-empty')?.textContent).toContain('No MCP servers');
  });
});
