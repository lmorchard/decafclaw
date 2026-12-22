// Loopback URL validation unit tests (#2782). The options page gates every
// stored URL through this validator; a typo'd or hostile value must not be
// able to point the panel (and the stored token) at a remote origin.
import { describe, expect, it } from 'vitest';
import { isLoopbackHttpUrl } from '../lib/validate.js';

describe('isLoopbackHttpUrl', () => {
  it('accepts http://127.0.0.1:8080', () => {
    expect(isLoopbackHttpUrl('http://127.0.0.1:8080')).toBe(true);
  });

  it('refuses https://example.com', () => {
    expect(isLoopbackHttpUrl('https://example.com')).toBe(false);
  });

  it.each([
    ['http://127.0.0.1:18880', true],
    ['http://localhost:18880', true],
    ['https://127.0.0.1', true],
    ['https://example.com', false],
    ['http://127.0.0.1.evil.com', false],
    ['http://evil.com', false],
    ['http://[::1]:18880', false],
    ['ftp://127.0.0.1', false],
    ['javascript:alert(1)', false],
    ['not a url', false],
    ['', false],
    [undefined, false],
  ])('%s -> %s', (value, expected) => {
    expect(isLoopbackHttpUrl(value)).toBe(expected);
  });
});