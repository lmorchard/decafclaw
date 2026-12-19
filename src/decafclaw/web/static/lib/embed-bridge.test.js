import { describe, expect, it, vi } from 'vitest';
import { announceConversationToParent, extractTokenFromHash, stripTokenFromUrl } from './embed-bridge.js';

describe('extractTokenFromHash', () => {
  it('extracts the token from a #token= fragment', () => {
    expect(extractTokenFromHash('#token=dfc_abc123')).toBe('dfc_abc123');
  });

  it('accepts a fragment without the leading #', () => {
    expect(extractTokenFromHash('token=dfc_abc123')).toBe('dfc_abc123');
  });

  it('finds the token among other fragment params', () => {
    expect(extractTokenFromHash('#conv=c1&token=dfc_abc123')).toBe('dfc_abc123');
  });

  it('returns null for hashes without a token', () => {
    expect(extractTokenFromHash('#conv=c1')).toBeNull();
    expect(extractTokenFromHash('')).toBeNull();
    expect(extractTokenFromHash('#')).toBeNull();
    expect(extractTokenFromHash(undefined)).toBeNull();
  });

  it('returns null for an empty token value', () => {
    expect(extractTokenFromHash('#token=')).toBeNull();
  });
});

describe('stripTokenFromUrl', () => {
  it('removes the token fragment, keeping other params', () => {
    history.replaceState(null, '', '/?conv=c1#token=dfc_abc123');
    stripTokenFromUrl();
    expect(location.hash).toBe('');
    expect(location.search).toBe('?conv=c1');
  });

  it('preserves non-token fragment params', () => {
    history.replaceState(null, '', '/#conv=c1&token=dfc_abc123');
    stripTokenFromUrl();
    expect(location.hash).toBe('#conv=c1');
  });

  it('is a no-op without a token', () => {
    history.replaceState(null, '', '/?conv=c1#conv=c1');
    const before = location.href;
    stripTokenFromUrl();
    expect(location.href).toBe(before);
  });
});

describe('announceConversationToParent', () => {
  it('posts the conversation message to the parent', () => {
    const parent = { postMessage: vi.fn() };
    expect(announceConversationToParent('c1', parent)).toBe(true);
    expect(parent.postMessage).toHaveBeenCalledWith({ type: 'decafclaw:conversation', convId: 'c1' }, '*');
  });

  it('does not post without a conversation id', () => {
    const parent = { postMessage: vi.fn() };
    expect(announceConversationToParent(null, parent)).toBe(false);
    expect(announceConversationToParent('', parent)).toBe(false);
    expect(parent.postMessage).not.toHaveBeenCalled();
  });

  it('does not post without a parent (unframed)', () => {
    expect(announceConversationToParent('c1', null)).toBe(false);
  });

  it('swallows posting failures (detached frame)', () => {
    const parent = {
      postMessage: () => {
        throw new Error('frame detached');
      },
    };
    expect(announceConversationToParent('c1', parent)).toBe(false);
  });
});