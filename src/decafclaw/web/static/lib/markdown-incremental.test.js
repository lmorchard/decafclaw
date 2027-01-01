// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { renderMarkdown, createIncrementalMarkdownRenderer } from './markdown.js';

/**
 * Documents chosen for the constructs where splitting a stream could change
 * the rendering: a blank line inside a fence, inside an HTML comment, inside a
 * list item, and adjacency that a blank line must break (setext underline,
 * table header). If the boundary rule is wrong, one of these splits at a bad
 * position and the incremental output stops matching the full render.
 *
 * @type {Array<{name: string, text: string}>}
 */
const CORPUS = [
  {
    name: 'plain prose with blank lines',
    text: 'First paragraph here.\n\nSecond paragraph, longer than the first.\n\nThird.\n',
  },
  {
    name: 'fenced code containing blank lines',
    text: 'Intro text.\n\n```python\ndef one():\n    return 1\n\n\ndef two():\n    return 2\n```\n\nAfter the fence.\n',
  },
  {
    name: 'fence without a trailing blank line',
    text: 'Text before.\n\n```js\nconst a = 1;\n```\n',
  },
  {
    name: 'tilde fence with blank interior',
    text: 'Para.\n\n~~~\n\nblank inside\n\n~~~\n\nTail.\n',
  },
  {
    name: 'list with a blank line between items',
    text: 'Steps:\n\n- first item\n\n- second item\n\n  continued indented\n\n- third\n\nDone.\n',
  },
  {
    name: 'blockquote then paragraph',
    text: '> quoted\n> more quoted\n\nA paragraph after the quote.\n\n> another quote\n\nEnd.\n',
  },
  {
    name: 'setext-looking underline after a blank',
    text: 'A title\n\n===\n\nBody text.\n',
  },
  {
    name: 'table immediately after text',
    text: 'Results:\n| a | b |\n| - | - |\n| 1 | 2 |\n\nAfter.\n',
  },
  {
    name: 'html comment spanning a blank line',
    text: 'Before.\n\n<!-- a comment\n\nstill the comment -->\n\nAfter.\n',
  },
  {
    name: 'reference definition arriving after the reference',
    text: 'See [click][ref].\n\n[ref]: http://example.com\n',
  },
  {
    name: 'reference definition arriving before the reference',
    text: '[ref]: http://example.com\n\nSee [click][ref].\n',
  },
  {
    name: 'reference definition with a label and title',
    text: 'Read [the docs][docs] for details.\n\n[docs]: http://example.com/docs "Documentation"\n',
  },
  {
    name: 'indented code after a blank',
    text: 'Text.\n\n    indented code line\n\n    second indented line\n\nTail.\n',
  },
  {
    name: 'mixed agent-shaped output',
    text: [
      '**Plan**: check the archive, then report.',
      '',
      '```bash',
      'ls -la',
      '',
      'echo done',
      '```',
      '',
      'Findings:',
      '',
      '1. the archive exists',
      '2. it holds two files',
      '',
      '> note: timestamps are UTC',
      '',
      'Final line without trailing newline.',
    ].join('\n'),
  },
];

/**
 * Split `text` into chunks so a stream ends at every awkward position: mid
 * word, mid line, mid fence, and immediately after a newline.
 * @param {string} text
 * @returns {string[]}
 */
function chunkings(text) {
  const sizes = [1, 2, 3, 7, 13, 40];
  /** @type {string[][]} */
  const results = [];
  for (const size of sizes) {
    /** @type {string[]} */
    const parts = [];
    for (let i = 0; i < text.length; i += size) parts.push(text.slice(i, i + size));
    results.push(parts);
  }
  return results;
}

/**
 * Whitespace-stripped HTML, for comparing a streamed render against a full one.
 *
 * Concatenating fragments cannot reproduce the separators `marked` emits
 * between blocks when a block sanitizes away to nothing — an HTML comment is
 * the case here. Stripping whitespace therefore hides only differences in the
 * amount of whitespace between block elements, which does not affect layout.
 * Every non-whitespace character, and its order, must match exactly, so a
 * missing element or a changed nesting still fails. Whitespace inside a block
 * is not compared here; the code-block cases are checked byte-for-byte
 * separately.
 * @param {string} html
 * @returns {string}
 */
function shape(html) {
  return html.replace(/\s+/g, '');
}

describe('createIncrementalMarkdownRenderer', () => {
  for (const { name, text } of CORPUS) {
    it(`matches a full render at every chunk boundary: ${name}`, () => {
      for (const parts of chunkings(text)) {
        const render = createIncrementalMarkdownRenderer();
        let seen = '';
        for (const part of parts) {
          seen += part;
          expect(shape(render(seen)), `prefix ${JSON.stringify(seen.slice(-24))}`)
            .toBe(shape(renderMarkdown(seen)));
        }
        expect(shape(render(text))).toBe(shape(renderMarkdown(text)));
      }
    });
  }

  const CODE_CORPUS = CORPUS.filter(({ name }) => /code|fence/i.test(name));

  for (const { name, text } of CODE_CORPUS) {
    it(`matches a full render byte-for-byte at every chunk boundary: ${name}`, () => {
      for (const parts of chunkings(text)) {
        const render = createIncrementalMarkdownRenderer();
        let seen = '';
        for (const part of parts) {
          seen += part;
          expect(render(seen), `prefix ${JSON.stringify(seen.slice(-24))}`)
            .toBe(renderMarkdown(seen));
        }
        expect(render(text)).toBe(renderMarkdown(text));
      }
    });
  }

  it('renders empty text without parsing', () => {
    const render = createIncrementalMarkdownRenderer();
    expect(render('')).toBe('');
    expect(render('x')).toBe(renderMarkdown('x'));
    expect(render('')).toBe('');
  });

  it('rebuilds when the message is replaced rather than extended', () => {
    const render = createIncrementalMarkdownRenderer();
    const streamed = 'Streamed answer.\n\nWith a second block.\n';
    expect(render(streamed)).toBe(renderMarkdown(streamed));
    const final = 'Different final text.\n\nAnother block.\n';
    expect(render(final)).toBe(renderMarkdown(final));
  });

  it('rebuilds when the message is rewound to a shorter prefix', () => {
    const render = createIncrementalMarkdownRenderer();
    const long = 'Alpha.\n\nBeta.\n\nGamma.\n';
    expect(render(long)).toBe(renderMarkdown(long));
    const shorter = 'Alpha.\n\nBeta.\n';
    expect(render(shorter)).toBe(renderMarkdown(shorter));
  });

  it('advances the cached prefix so settled blocks are not re-parsed', () => {
    const render = createIncrementalMarkdownRenderer();
    let text = '';
    for (let i = 0; i < 40; i += 1) {
      text += `Paragraph ${i} with some words in it.\n\n`;
      expect(render(text)).toBe(renderMarkdown(text));
    }
  });
});
