import { describe, expect, it } from 'vitest';
import { isLoopbackHttpUrl } from '../lib/validate.js';

describe('isLoopbackHttpUrl', () => {
  it('accepts loopback http(s) URLs', () => {
    expect(isLoopbackHttpUrl('http://127.0.0.1:18880')).toBe(true);
    expect(isLoopbackHttpUrl('http://localhost:8080')).toBe(true);
    expect(isLoopbackHttpUrl('https://127.0.0.1')).toBe(true);
    expect(isLoopbackHttpUrl('http://[::1]:18880')).toBe(true);
  });

  it('rejects non-loopback hosts', () => {
    expect(isLoopbackHttpUrl('http://example.com')).toBe(false);
    expect(isLoopbackHttpUrl('http://192.168.1.10:18880')).toBe(false);
    expect(isLoopbackHttpUrl('http://127.0.0.1.evil.example')).toBe(false);
  });

  it('rejects non-http schemes and malformed values', () => {
    expect(isLoopbackHttpUrl('ftp://127.0.0.1')).toBe(false);
    expect(isLoopbackHttpUrl('file:///etc/passwd')).toBe(false);
    expect(isLoopbackHttpUrl('not a url')).toBe(false);
    expect(isLoopbackHttpUrl('')).toBe(false);
  });
});