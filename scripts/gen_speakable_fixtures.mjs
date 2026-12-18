#!/usr/bin/env node
/**
 * Regenerates tests/fixtures/speakable_parity.json — the shared parity
 * fixture set between the shipped TypeScript normalizer
 * (contrib/android/src/utils/speech.ts, `cleanMarkdownForSpeech`) and the
 * Python port (src/decafclaw/speakable.py, `speakable_prose`).
 *
 * Goldens are produced by the TypeScript implementation itself, so the
 * fixtures can never encode a Python-side mistake. After changing either
 * implementation, regenerate and review the diff:
 *
 *   NODE_NO_WARNINGS=1 node --experimental-strip-types scripts/gen_speakable_fixtures.mjs
 *
 * Requires Node >= 22.6 (type stripping). tests/test_speakable.py asserts
 * both implementations against these pairs, and re-derives them live from
 * Node when it is available.
 */
import { writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { cleanMarkdownForSpeech } from '../contrib/android/src/utils/speech.ts';

// The corpus. Each entry is one transformation rule or edge case from the
// issue's rule list; keep names stable so test ids stay readable.
const CASES = [
  ['plain prose untouched', 'Pi is 3.14 today.'],
  ['bold and inline code', 'Hello **world**. Use `x + y`.'],
  ['italic asterisks and underscores', 'This is *very* good and _also_ fine.'],
  ['code fence becomes a marker', '```js\nconst a = 1;\n```\nDone.'],
  ['unclosed fence passes through', 'The snippet ```py never closes here.'],
  ['wiki link with display text', 'See [[My Page|the wiki page]].'],
  ['wiki link bare target', 'See [[My Page]].'],
  ['markdown link unwrapped', 'See [the docs](https://example.com) for details.'],
  ['image dropped', '![alt text](photo.png) Picture this.'],
  ['html tags stripped', '<b>Bold</b> and <br/> breaks.'],
  ['bare url becomes link', 'Visit https://example.com/path?q=1 now.'],
  ['blockquote markers removed', '> Quoted line\n> second line'],
  ['atx headings flattened', '# Title\n## Subtitle\n### Deeper'],
  ['closing hashes removed', '## Title ##\n### Another ###'],
  ['list markers removed', '- first\n* second\n+ third\n1. one\n2) two'],
  ['checkbox markers removed', '- [x] done task\n- [ ] open task'],
  ['table flattened', '| Name | Value |\n| --- | --- |\n| a | 1 |'],
  ['table with alignment colons', '| Left | Center | Right |\n|:---|:---:|---:|\n| a | b | c |'],
  ['horizontal rules removed', 'Above\n---\nBelow\n***\nMore\n___\nEnd'],
  ['bold wrapping wiki link', '**[[My Page|the wiki page]]** is linked.'],
  ['snake case identifiers survive', 'Call snake_case_name or my_var today.'],
  ['underscore emphasis at boundaries', 'He said (_aside_) and left.'],
  ['whitespace collapsed', 'Many    spaces\n\nand\n\ttabs.'],
  ['empty string', ''],
  ['emoji preserved', 'Ship it 🚀 **now**.'],
  [
    'mixed realistic briefing',
    '# Morning briefing\n\n- [ ] Standup at 9\n- [x] Review [[PR|pull request]] #42\n\n' +
      'See [logs](https://ci.example.com/run/1) or `build.log`.\n\n' +
      '```text\nERROR: boom\n```\n\n> Stay hydrated.',
  ],
  ['anchor tag stripped', 'Read the <a href="https://example.com/a">terms</a> page.'],
  ['multiple emphasis one line', 'one *two* three **four** five _six_ seven'],
];

const fixtures = CASES.map(([name, input]) => ({
  name,
  input,
  expected: cleanMarkdownForSpeech(input),
}));

const here = dirname(fileURLToPath(import.meta.url));
const dest = resolve(here, '..', 'tests', 'fixtures', 'speakable_parity.json');
writeFileSync(dest, `${JSON.stringify(fixtures, null, 2)}\n`);
console.log(`wrote ${fixtures.length} parity cases to ${dest}`);