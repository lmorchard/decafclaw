import { describe, expect, it } from 'vitest';
import { buildPanelUrl } from '../lib/panel-url.js';

describe('buildPanelUrl', () => {
  it('puts the token in the fragment, never the query', () => {
    const url = new URL(buildPanelUrl('http://127.0.0.1:18880', 'dfc_abc123', null));
    expect(url.hash).toBe('#token=dfc_abc123');
    expect(url.search).toBe('');
  });

  it('restores the remembered conversation via ?conv=', () => {
    const url = new URL(buildPanelUrl('http://127.0.0.1:18880', 'dfc_abc123', 'conv-42'));
    expect(url.searchParams.get('conv')).toBe('conv-42');
    expect(url.hash).toBe('#token=dfc_abc123');
  });

  it('preserves a configured base path', () => {
    const url = new URL(buildPanelUrl('http://127.0.0.1:18880/ui/', 'dfc_abc123', null));
    expect(url.pathname).toBe('/ui/');
  });

  it('percent-encodes tokens containing reserved characters', () => {
    const url = new URL(buildPanelUrl('http://127.0.0.1:18880', 'dfc_a=b&c', null));
    expect(url.hash).toBe('#token=dfc_a%3Db%26c');
    // Round-trips back to the original token.
    expect(new URLSearchParams(url.hash.slice(1)).get('token')).toBe('dfc_a=b&c');
  });
});