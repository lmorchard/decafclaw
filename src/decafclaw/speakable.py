"""Turn agent markdown into natural, speakable prose for TTS engines.

Python parity port of ``cleanMarkdownForSpeech()`` from
``contrib/android/src/utils/speech.ts`` (shipped in #1615). The Android
client keeps its own copy for on-device speech; this module serves
server-side synthesis paths (scheduled spoken briefings, any future TTS
pipeline) so both speak with the same voice.

The two implementations must not drift. ``tests/test_speakable.py`` pins
behaviour two ways: a shared fixture set whose goldens are generated from
the TypeScript implementation (``scripts/gen_speakable_fixtures.mjs``),
and a live parity test that runs the TypeScript implementation through
Node and compares outputs.

Usage::

    from decafclaw.speakable import speakable_prose

    await speech_engine.speak(speakable_prose(agent_reply))
"""

import re

__all__ = ["speakable_prose"]

# Each pattern mirrors one .replace() step of cleanMarkdownForSpeech(), in
# the same order. Ordering matters: markdown links are unwrapped before
# bare URLs are replaced, blockquote/heading markers are stripped before
# emphasis, and horizontal rules disappear before bold markers.

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+)\|([^\]]+)\]\]")
_WIKI_TARGET_RE = re.compile(r"\[\[([^\]]+)\]\]")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BARE_URL_RE = re.compile(r"https?://\S+")
_BLOCKQUOTE_MARKER_RE = re.compile(r"^\s{0,3}>\s?", re.MULTILINE)
_HEADING_MARKER_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_CLOSING_HASHES_RE = re.compile(r"\s+#{1,6}\s*$", re.MULTILINE)
_LIST_MARKER_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?", re.MULTILINE)
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", re.MULTILINE)
_TABLE_PIPE_RE = re.compile(r"\|")
_HORIZONTAL_RULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", re.MULTILINE)
_BOLD_RE = re.compile(r"(\*\*|__)(.+?)\1")
_ITALIC_ASTERISK_RE = re.compile(r"\*([^*\n]+)\*")
# No MULTILINE here, matching the TypeScript original: only underscores
# anchored at the very start/end of the input (or after whitespace/paren)
# are emphasis, so identifiers like snake_case_name survive.
_ITALIC_UNDERSCORE_RE = re.compile(r"(^|[\s(])_([^_\n]+)_(?=$|[\s).,;:!?])")
_WHITESPACE_RE = re.compile(r"\s+")


def speakable_prose(text: str) -> str:
    """Normalize ``text`` into natural spoken prose.

    Strips markdown syntax that TTS engines would read aloud or stumble
    over: code fences become ``[code omitted]``, wiki/markdown links keep
    their display text, images are dropped, bare URLs become the word
    "link", HTML tags vanish, and blockquote/heading/list/table markers
    collapse to plain sentences. Whitespace is collapsed and trimmed.

    Deterministic and side-effect free; safe for scheduled or unattended
    speech paths.
    """
    text = _CODE_FENCE_RE.sub(" [code omitted] ", text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _IMAGE_RE.sub(" ", text)
    text = _WIKI_LINK_RE.sub(r"\2", text)
    text = _WIKI_TARGET_RE.sub(r"\1", text)
    text = _MARKDOWN_LINK_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _BARE_URL_RE.sub(" link ", text)
    text = _BLOCKQUOTE_MARKER_RE.sub("", text)
    text = _HEADING_MARKER_RE.sub("", text)
    text = _CLOSING_HASHES_RE.sub("", text)
    text = _LIST_MARKER_RE.sub("", text)
    text = _TABLE_SEPARATOR_RE.sub(" ", text)
    text = _TABLE_PIPE_RE.sub(" ", text)
    text = _HORIZONTAL_RULE_RE.sub(" ", text)
    text = _BOLD_RE.sub(r"\2", text)
    text = _ITALIC_ASTERISK_RE.sub(r"\1", text)
    text = _ITALIC_UNDERSCORE_RE.sub(r"\1\2", text)
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()
