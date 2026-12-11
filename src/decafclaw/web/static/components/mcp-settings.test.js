import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

await import('./mcp-settings.js');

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
    name: 'off',
    type: 'stdio',
    enabled: false,
    status: 'disabled',
    suppressed: false,
    tool_count: 0,
    schema_bytes: 0,
  },
];

describe('mcp-settings (#2351)', () => {
  /** @type {any} */
  let el;
  /** @type {any} */
  let fetchMock;

  beforeEach(() => {
    fetchMock = vi.fn(async (url, options) => {
      const u = new URL(url, 'http://test');
      const method = (options?.method || 'GET').toUpperCase();
      if (u.pathname === '/api/mcp/servers' && method === 'GET') {
        return jsonResponse(ROWS);
      }
      if (u.pathname === '/api/mcp/servers/docs' && method === 'PATCH') {
        const body = JSON.parse(String(options?.body));
        return jsonResponse({ ...ROWS[0], enabled: body.enabled, status: body.enabled ? 'connected' : 'disabled', tool_count: body.enabled ? 12 : 0 });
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

  async function mount() {
    el = /** @type {any} */ (document.createElement('mcp-settings'));
    document.body.append(el);
    await el.updateComplete;
    await vi.waitFor(() => expect(el._loading).toBe(false));
    await el.updateComplete;
    return el;
  }

  it('lists globally configured servers with status, tools, and payload', async () => {
    await mount();
    const rows = [...document.querySelectorAll('.mcp-settings-row')];
    expect(rows).toHaveLength(2);
    const docs = document.querySelector('.mcp-settings-row[data-server="docs"]');
    expect(docs?.getAttribute('data-enabled')).toBe('true');
    expect(docs?.querySelector('.mcp-settings-status')?.getAttribute('data-status')).toBe('connected');
    expect(docs?.querySelector('.mcp-settings-meta')?.textContent).toContain('12 tools');
    expect(docs?.querySelector('.mcp-settings-meta')?.textContent).toContain('4.0 KB');
    const off = document.querySelector('.mcp-settings-row[data-server="off"]');
    expect(off?.getAttribute('data-enabled')).toBe('false');
  });

  it('toggles a server globally and refreshes', async () => {
    await mount();
    const docs = document.querySelector('.mcp-settings-row[data-server="docs"]');
    const toggle = /** @type {HTMLInputElement} */ (docs?.querySelector('.mcp-global-toggle'));
    expect(toggle.checked).toBe(true);
    expect(toggle.getAttribute('aria-label')).toBe('Enable docs globally');
    toggle.checked = false;
    toggle.dispatchEvent(new Event('change'));
    const call = await vi.waitFor(() => {
      const found = fetchMock.mock.calls.find(
        ([url, opts]) => String(url).endsWith('/api/mcp/servers/docs') && opts?.method === 'PATCH',
      );
      expect(found).toBeTruthy();
      return found;
    });
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ enabled: false });
    // The listing refetches after the toggle so status and counts agree.
    await vi.waitFor(() => {
      expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/api/mcp/servers')).length).toBeGreaterThanOrEqual(2);
    });
  });

  it('shows the empty state when no servers are configured', async () => {
    fetchMock.mockImplementation(async () => jsonResponse([]));
    await mount();
    expect(document.querySelector('.mcp-settings-empty')?.textContent).toContain('No MCP servers');
  });

  it('shows an error when the listing fails', async () => {
    fetchMock.mockImplementation(async () => jsonResponse({ detail: 'boom' }, 500));
    await mount();
    const error = document.querySelector('.mcp-settings-error');
    expect(error?.getAttribute('role')).toBe('alert');
    expect(error?.textContent).toBeTruthy();
  });
});