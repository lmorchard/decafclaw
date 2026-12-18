# Speakable Prose (TTS Normalizer)

Status: library shipped, tracked by issue #1285.

`speakable_prose()` in [src/decafclaw/speakable.py](../../src/decafclaw/speakable.py) turns agent markdown into natural spoken prose for text-to-speech engines. It is the Python parity port of `cleanMarkdownForSpeech()` in the Android voice client ([contrib/android/src/utils/speech.ts](../../contrib/android/src/utils/speech.ts), shipped in #1615), so server-side speech paths normalize text exactly like the phone does.

## How it works

Run every text path that reaches a speech engine through the function — scheduled spoken briefings, server-side TTS pipelines — so all of them speak the same normalized prose:

```python
from decafclaw.speakable import speakable_prose

await speech_engine.speak(speakable_prose(agent_reply))
```

The function is deterministic, side-effect free, and dependency-free (stdlib `re` only), which makes it safe in unattended and scheduled contexts. It applies these transformations, in order:

- Code fences become `[code omitted]`; inline backticks are stripped, contents kept.
- Wiki links (`[[Target|Display]]`, `[[Target]]`) and markdown links keep their display text; images are dropped; bare URLs become the word "link".
- HTML tags are stripped.
- Blockquote `>` markers, ATX heading `#` markers (including trailing closing hashes), list bullets, ordered-list markers, and `[ ]` / `[x]` checkboxes are removed.
- Table separator rows and pipe characters collapse to spaces; horizontal rules (`---`, `***`, `___`) are removed.
- `**bold**`, `__bold__`, `*italic*`, and `_italic_` are unwrapped; underscore emphasis is word-boundary careful, so identifiers like `snake_case_name` survive.
- Whitespace is collapsed and the result trimmed.

### Parity guards

The Android client keeps its own TypeScript copy for on-device speech. Two guards in [tests/test_speakable.py](../../tests/test_speakable.py) keep the ports from drifting:

1. **Shared fixture set** — [tests/fixtures/speakable_parity.json](../../tests/fixtures/speakable_parity.json) holds input/expected pairs whose goldens are produced by the TypeScript implementation. Regenerate after changing either implementation (needs Node >= 22.6 for type stripping):

   ```sh
   NODE_NO_WARNINGS=1 node --experimental-strip-types scripts/gen_speakable_fixtures.mjs
   ```

2. **Live parity** — a test executes the TypeScript implementation through Node at test time and compares its outputs with the Python ones, so an edit to either side fails the suite. The test skips when `node` is unavailable or older than 22.6.

## Configuration

None. The normalizer is a pure function with fixed behavior, pinned by the parity fixtures so the Python and TypeScript implementations cannot drift apart. Speech voices, rates, and muting are configured on the client or synthesis engine side, not here.

## See also

- [Voice Self-Hearing (TTS Echo)](voice-self-hearing.md) — the hands-free precondition that governs the Android voice client.
- [Android Voice Transceiver README](../../contrib/android/README.md) — the client that ships the original TypeScript normalizer.
- Issue #1284 (voice-mode prompt profile) shapes prompts so less markdown reaches the speech engine; this normalizer shapes the output for the unavoidable remainder. The two are complementary: prompts reduce how often markdown reaches the engine, the normalizer handles the tail.