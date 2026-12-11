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
      if (u.pathname === '/api/conversations/c1/mcp/servers/big' && method === 'PATCH') {
        const body = JSON.parse(String(options?.body));
        return jsonResponse({ ...ROWS[1], suppressed: body.suppressed });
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

  /** @param {string} [selector] */
  function panel(selector = '.mcp-panel') {
    return document.querySelector(`.mcp-panel-mount ${selector}`);
  }

  /**
   * Places a control-strip-style trigger button in the document with a
   * fixed viewport rect, so anchoring tests can control what the panel
   * measures. @param {Partial<DOMRect>} rect
   * @returns {HTMLElement}
   */
  function stubTriggerRect(rect) {
    const trigger = document.createElement('button');
    trigger.className = 'mcp-open-btn';
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(/** @type {DOMRect} */ ({
      left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0, x: 0, y: 0,
      toJSON: () => ({}),
      ...rect,
    }));
    document.body.append(trigger);
    return trigger;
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

  it('marks conversation-suppressed rows with an unchecked availability toggle', async () => {
    await mount();
    // "This chat" is an availability toggle (#2351): checked means the
    // server's tools are usable here, unchecked means suppressed.
    const big = document.querySelector('.mcp-panel-mount tr[data-server="big"]');
    expect(big?.getAttribute('data-suppressed')).toBe('true');
    const toggle = /** @type {HTMLInputElement} */ (big?.querySelector('.mcp-chat-toggle'));
    expect(toggle.checked).toBe(false);
    expect(toggle.getAttribute('aria-label')).toBe('Use big in this chat');
    const docs = document.querySelector('.mcp-panel-mount tr[data-server="docs"]');
    const docsToggle = /** @type {HTMLInputElement} */ (docs?.querySelector('.mcp-chat-toggle'));
    expect(docsToggle.checked).toBe(true);
  });

  it('has no global toggle column (#2351)', async () => {
    await mount();
    // Global enable/disable moved to the settings surface (config panel's
    // MCP tab); the popover is conversation-scoped only.
    expect(panel('.mcp-global-toggle')).toBeNull();
    const headers = [...document.querySelectorAll('.mcp-panel-mount .mcp-table thead th')]
      .map((th) => th.textContent?.trim());
    expect(headers).toEqual(['Server', 'Status', 'Tools', 'Payload', 'This chat']);
  });

  it('toggles conversation availability for the current conversation', async () => {
    await mount();
    const big = document.querySelector('.mcp-panel-mount tr[data-server="big"]');
    const toggle = /** @type {HTMLInputElement} */ (big?.querySelector('.mcp-chat-toggle'));
    // Unchecking suppresses the server for this conversation...
    toggle.checked = false;
    toggle.dispatchEvent(new Event('change'));
    const call = await vi.waitFor(() => {
      const found = fetchMock.mock.calls.find(
        ([url, opts]) => String(url).endsWith('/api/conversations/c1/mcp/servers/big') && opts?.method === 'PATCH',
      );
      expect(found).toBeTruthy();
      return found;
    });
    expect(JSON.parse(String(call?.[1]?.body))).toEqual({ suppressed: true });
    // ...and re-checking restores it.
    fetchMock.mockClear();
    toggle.checked = true;
    toggle.dispatchEvent(new Event('change'));
    const restore = await vi.waitFor(() => {
      const found = fetchMock.mock.calls.find(
        ([url, opts]) => String(url).endsWith('/api/conversations/c1/mcp/servers/big') && opts?.method === 'PATCH',
      );
      expect(found).toBeTruthy();
      return found;
    });
    expect(JSON.parse(String(restore?.[1]?.body))).toEqual({ suppressed: false });
  });

  it('anchors the panel above a trigger near the viewport bottom', async () => {
    // The control strip hugs the viewport bottom: a 44px trigger at
    // (700, 620) in jsdom's 1024x768 viewport leaves ~96px below, too
    // little for the table, so the panel flips above the trigger the way
    // the files-modified panel anchors its own (#2202).
    stubTriggerRect({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mcp-left')).toBe('336px');
    expect(style?.getPropertyValue('--mcp-top')).toBe('auto');
    expect(style?.getPropertyValue('--mcp-bottom')).toBe('152px');
    expect(style?.getPropertyValue('--mcp-width')).toBe('680px');
    expect(style?.getPropertyValue('--mcp-max')).toBe('460px');
  });

  it('anchors the panel below a trigger with room underneath', async () => {
    stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mcp-left')).toBe('100px');
    expect(style?.getPropertyValue('--mcp-top')).toBe('148px');
    expect(style?.getPropertyValue('--mcp-bottom')).toBe('auto');
  });

  it('keeps the default placement when no trigger is in view', async () => {
    await mount();
    const style = /** @type {HTMLElement} */ (panel())?.style;
    expect(style?.getPropertyValue('--mcp-left')).toBe('');
  });

  it('re-anchors when the viewport changes while open', async () => {
    const trigger = stubTriggerRect({ left: 100, top: 100, right: 144, bottom: 144, width: 44, height: 44 });
    await mount();
    expect(panel()?.style?.getPropertyValue('--mcp-top')).toBe('148px');
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue(
      /** @type {DOMRect} */ ({ left: 700, top: 620, right: 744, bottom: 664, width: 44, height: 44, x: 700, y: 620, toJSON: () => ({}) }),
    );
    window.dispatchEvent(new Event('resize'));
    await el.updateComplete;
    expect(panel()?.style?.getPropertyValue('--mcp-bottom')).toBe('152px');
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