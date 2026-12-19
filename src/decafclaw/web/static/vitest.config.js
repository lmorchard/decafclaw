import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

/** @param {string} p */
const here = (p) => fileURLToPath(new URL(p, import.meta.url));

export default defineConfig({
  // The browser side-panel extension (#2151) lives outside static/ but its
  // tests run in this project; Vite must be allowed to serve those files.
  server: {
    fs: {
      allow: [here('./'), here('../../../../contrib/browser-extension')],
    },
  },
  resolve: {
    // Mirror the browser import map in index.html: bare specifiers that point
    // at a vendor bundle resolve to that bundle's *entry*, not the npm package
    // root. `@milkdown/kit`'s root export has none of the names the entry
    // re-exports from its subpaths (`$remark`, `commonmark`, …), so without
    // this a component test importing wiki-editor fails at module load.
    // Anchored so only the bare specifier is rewritten — the entry's own
    // `@milkdown/kit/core` etc. must still resolve to the npm package.
    alias: [
      { find: /^@milkdown\/kit$/, replacement: here('./milkdown-entry.js') },
      { find: /^hljs$/, replacement: here('./hljs-entry.js') },
      { find: /^codemirror$/, replacement: here('./codemirror-entry.js') },
      // Widgets are served from /widgets/{tier}/{name}/widget.js, not from
      // /static/, so they import shared modules by absolute URL
      // (`/static/lib/…`) — a relative `../../lib/…` would resolve against
      // the wrong root and 404 in the browser. Map that URL prefix back onto
      // the source tree so the same import resolves under vitest.
      { find: /^\/static\//, replacement: here('./') },
    ],
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./vitest.setup.js'],
    // The browser side-panel extension (#2151) lives outside static/ but
    // shares this vitest project so its pure logic is gated by `make test-js`.
    include: [
      'lib/**/*.test.js',
      'components/**/*.test.js',
      'widgets/**/*.test.js',
      '../../../../contrib/browser-extension/tests/**/*.test.js',
    ],
  },
});
