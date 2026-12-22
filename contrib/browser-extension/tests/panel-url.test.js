// Panel iframe URL tests (#2782). The panel frames the configured Web UI
// with the remembered conversation as ?conv= (the UI reads it via
// lib/conversation-url.js) and the auth token as a URL fragment (#token=),
// which browsers never transmit to the server.
import { describe, expect, it } from 'vitest';
import { buildPanelUrl } from '../lib/panel-url.js';

describe('buildPanelUrl', () => {
  it('frames the base URL with the token fragment', () => {
    const url = buildPanelUrl('http://127.0.0.1:18880', 'dfc_test123', null);
    expect(url).toBe('http://127.0.0.1:18880/#token=dfc_test123');
  });

  it('restores the remembered conversation via ?conv=', () => {
    const url = buildPanelUrl('http://127.0.0.1:18880', 'dfc_test123', 'conv-42');
    const parsed = new URL(url);
    expect(parsed.searchParams.get('conv')).toBe('conv-42');
    expect(parsed.hash).toBe('#token=dfc_test123');
  });

  it('percent-encodes tokens with special characters', () => {
    const url = buildPanelUrl('http://127.0.0.1:18880', 'dfc_a=b&c', null);
    expect(url).toBe('http://127.0.0.1:18880/#token=dfc_a%3Db%26c');
  });

  it('frames the origin root, ignoring a path or query on the configured base URL', () => {
    const url = buildPanelUrl('http://127.0.0.1:18880/some/path?x=1', 'dfc_t', 'c1');
    const parsed = new URL(url);
    expect(parsed.pathname).toBe('/');
    expect(parsed.searchParams.get('x')).toBeNull();
    expect(parsed.searchParams.get('conv')).toBe('c1');
  });
});