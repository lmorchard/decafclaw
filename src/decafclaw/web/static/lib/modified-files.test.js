import { describe, expect, it } from 'vitest';
import { deriveModifiedFiles } from './modified-files.js';

/** @param {string} path */
function workspaceLink(path) {
  return [{ kind: 'workspace', path, label: path }];
}

describe('deriveModifiedFiles (#2112)', () => {
  it('collects workspace write and edit results as file touches', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'workspace_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: workspaceLink('notes/draft.md'),
      },
      {
        role: 'tool',
        tool: 'workspace_edit',
        timestamp: '2026-01-01T00:02:00Z',
        links: workspaceLink('notes/draft.md'),
      },
    ]);

    expect(files).toEqual([
      { kind: 'workspace', path: 'notes/draft.md', action: 'modified', timestamp: '2026-01-01T00:02:00Z' },
    ]);
  });

  it('reports append, insert, and replace_lines as modifications', () => {
    const files = deriveModifiedFiles([
      { role: 'tool', tool: 'workspace_append', timestamp: '2026-01-01T00:01:00Z', links: workspaceLink('log.md') },
      { role: 'tool', tool: 'workspace_insert', timestamp: '2026-01-01T00:02:00Z', links: workspaceLink('notes.md') },
      {
        role: 'tool',
        tool: 'workspace_replace_lines',
        timestamp: '2026-01-01T00:03:00Z',
        links: workspaceLink('outline.md'),
      },
    ]);

    expect(files.map((file) => [file.path, file.action])).toEqual([
      ['outline.md', 'modified'],
      ['notes.md', 'modified'],
      ['log.md', 'modified'],
    ]);
  });

  it('keeps one row per path with the last touch time and action', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'workspace_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: workspaceLink('report.md'),
      },
      {
        role: 'tool',
        tool: 'workspace_edit',
        timestamp: '2026-01-01T00:05:00Z',
        links: workspaceLink('report.md'),
      },
    ]);

    expect(files).toHaveLength(1);
    expect(files[0]).toEqual({
      kind: 'workspace',
      path: 'report.md',
      action: 'modified',
      timestamp: '2026-01-01T00:05:00Z',
    });
  });

  it('does not relabel a rewritten file as created', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'workspace_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: workspaceLink('report.md'),
      },
      {
        role: 'tool',
        tool: 'workspace_write',
        timestamp: '2026-01-01T00:05:00Z',
        links: workspaceLink('report.md'),
      },
    ]);

    expect(files[0].action).toBe('modified');
  });

  it('ignores reads, vault links, unrelated tools, and failed tool rows', () => {
    const files = deriveModifiedFiles([
      { role: 'tool', tool: 'workspace_read', links: workspaceLink('read-only.md') },
      { role: 'tool', tool: 'workspace_write', links: [{ kind: 'vault', page: 'Notes' }] },
      { role: 'tool', tool: 'web_search', links: workspaceLink('search.md') },
      { role: 'tool', tool: 'workspace_write', is_error: true, links: [] },
      { role: 'user', content: 'hello' },
    ]);

    expect(files).toEqual([]);
  });

  it('collects vault write, edit, and append results as page touches', () => {
    /** @param {string} page */
    function vaultLink(page) {
      return [{ kind: 'vault', page, label: page }];
    }
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'vault_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: vaultLink('Notes/Ideas'),
      },
      {
        role: 'tool',
        tool: 'vault_edit',
        timestamp: '2026-01-01T00:02:00Z',
        links: vaultLink('Notes/Ideas'),
      },
      {
        role: 'tool',
        tool: 'vault_append',
        timestamp: '2026-01-01T00:03:00Z',
        links: vaultLink('Journals/2026'),
      },
    ]);

    expect(files).toEqual([
      { kind: 'vault', path: 'Journals/2026', action: 'modified', timestamp: '2026-01-01T00:03:00Z' },
      { kind: 'vault', path: 'Notes/Ideas', action: 'modified', timestamp: '2026-01-01T00:02:00Z' },
    ]);
  });

  it('reports a first vault_write touch as created', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'vault_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: [{ kind: 'vault', page: 'Notes/Ideas', label: 'Notes/Ideas' }],
      },
    ]);

    expect(files).toEqual([
      { kind: 'vault', path: 'Notes/Ideas', action: 'created', timestamp: '2026-01-01T00:01:00Z' },
    ]);
  });

  it('does not relabel a rewritten vault page as created', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'vault_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: [{ kind: 'vault', page: 'Notes', label: 'Notes' }],
      },
      {
        role: 'tool',
        tool: 'vault_write',
        timestamp: '2026-01-01T00:05:00Z',
        links: [{ kind: 'vault', page: 'Notes', label: 'Notes' }],
      },
    ]);

    expect(files[0].action).toBe('modified');
  });

  it('keeps a workspace path and a same-named vault page as distinct rows', () => {
    const files = deriveModifiedFiles([
      {
        role: 'tool',
        tool: 'workspace_write',
        timestamp: '2026-01-01T00:01:00Z',
        links: workspaceLink('notes.md'),
      },
      {
        role: 'tool',
        tool: 'vault_write',
        timestamp: '2026-01-01T00:02:00Z',
        links: [{ kind: 'vault', page: 'notes.md', label: 'notes.md' }],
      },
    ]);

    expect(files).toHaveLength(2);
    expect(files.map((file) => [file.kind, file.path])).toEqual([
      ['vault', 'notes.md'],
      ['workspace', 'notes.md'],
    ]);
  });

  it('sorts by last touch, newest first, with missing timestamps last', () => {
    const files = deriveModifiedFiles([
      { role: 'tool', tool: 'workspace_write', timestamp: '2026-01-01T00:01:00Z', links: workspaceLink('old.md') },
      { role: 'tool', tool: 'workspace_write', timestamp: '2026-01-01T00:03:00Z', links: workspaceLink('new.md') },
      { role: 'tool', tool: 'workspace_write', links: workspaceLink('unknown.md') },
    ]);

    expect(files.map((file) => file.path)).toEqual(['new.md', 'old.md', 'unknown.md']);
  });
});
