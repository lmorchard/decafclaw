"""Tests for the server-side speakable prose normalizer (issue #1285).

``decafclaw.speakable.speakable_prose()`` is the Python parity port of
``cleanMarkdownForSpeech()`` in ``contrib/android/src/utils/speech.ts``
(shipped in #1615). Two guards keep the implementations from drifting:

1. **Shared fixture set** — ``tests/fixtures/speakable_parity.json`` holds
   input/expected pairs whose goldens are produced by the TypeScript
   implementation. Regenerate after changing either implementation with::

       NODE_NO_WARNINGS=1 node --experimental-strip-types scripts/gen_speakable_fixtures.mjs

2. **Live parity** — ``test_live_parity_with_typescript`` executes the
   TypeScript implementation through Node at test time and compares its
   outputs with the Python ones, so an edit to either side fails here.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from decafclaw.speakable import speakable_prose

FIXTURES_PATH = Path(__file__).resolve().parent / "fixtures" / "speakable_parity.json"
TS_SOURCE = Path(__file__).resolve().parents[1] / "contrib" / "android" / "src" / "utils" / "speech.ts"

PARITY_CASES = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))

NODE = shutil.which("node")


class TestRules:
    """One test per transformation rule from the shipped implementation."""

    def test_code_fences_replaced_with_marker(self):
        assert speakable_prose("```python\nprint('hi')\n```\nDone.") == "[code omitted] Done."

    def test_inline_code_unwrapped(self):
        assert speakable_prose("Run `make check` now.") == "Run make check now."

    def test_wiki_link_with_display_text(self):
        assert speakable_prose("See [[My Page|the wiki page]].") == "See the wiki page."

    def test_wiki_link_bare_target(self):
        assert speakable_prose("See [[My Page]].") == "See My Page."

    def test_markdown_link_unwrapped(self):
        assert speakable_prose("See [the docs](https://example.com).") == "See the docs."

    def test_image_dropped(self):
        assert speakable_prose("![alt](x.png) Picture.") == "Picture."

    def test_html_tags_stripped(self):
        assert speakable_prose("<b>Bold</b> text.") == "Bold text."

    def test_bare_url_replaced_with_link(self):
        assert speakable_prose("Visit https://example.com/path now.") == "Visit link now."

    def test_blockquote_marker_removed(self):
        assert speakable_prose("> quoted text") == "quoted text"

    def test_heading_markers_removed(self):
        assert speakable_prose("# Title\n### Sub") == "Title Sub"

    def test_closing_hashes_removed(self):
        assert speakable_prose("## Title ##") == "Title"

    def test_list_markers_removed(self):
        assert speakable_prose("- a\n* b\n+ c\n1. d\n2) e") == "a b c d e"

    def test_checkbox_markers_removed(self):
        assert speakable_prose("- [x] done\n- [ ] todo\n- [X] also done") == "done todo also done"

    def test_table_flattened(self):
        table = "| Name | Value |\n| --- | --- |\n| a | 1 |"
        assert speakable_prose(table) == "Name Value a 1"

    def test_horizontal_rules_removed(self):
        assert speakable_prose("a\n---\nb\n***\nc\n___\nd") == "a b c d"

    def test_bold_unwrapped(self):
        assert speakable_prose("**bold** and __also bold__") == "bold and also bold"

    def test_italic_asterisk_unwrapped(self):
        assert speakable_prose("very *good* indeed") == "very good indeed"

    def test_italic_underscore_keeps_identifiers(self):
        assert speakable_prose("use snake_case_name here") == "use snake_case_name here"
        assert speakable_prose("_emphasized_ word") == "emphasized word"

    def test_whitespace_collapsed_and_trimmed(self):
        assert speakable_prose("  lots   of \n\n whitespace \t ") == "lots of whitespace"

    def test_empty_input(self):
        assert speakable_prose("") == ""
        assert speakable_prose("   \n  ") == ""

    def test_unclosed_code_fence_passes_through(self):
        # Parity quirk: without a closing fence the block is not recognized,
        # and three bare backticks never form an inline-code pair.
        assert speakable_prose("snippet ```py unclosed") == "snippet ```py unclosed"

    def test_nested_wiki_link_inside_bold(self):
        assert speakable_prose("**[[My Page|the page]]**") == "the page"

    def test_emoji_preserved(self):
        assert speakable_prose("Ship it 🚀 **now**.") == "Ship it 🚀 now."


@pytest.mark.parametrize(
    "case",
    PARITY_CASES,
    ids=[case["name"] for case in PARITY_CASES],
)
def test_fixture_parity(case):
    """Python output must equal the TypeScript-produced golden."""
    assert speakable_prose(case["input"]) == case["expected"]


@pytest.mark.skipif(NODE is None, reason="node not available; cannot run the TypeScript reference")
def test_live_parity_with_typescript():
    """Execute the shipped TypeScript implementation and compare with Python."""
    assert NODE is not None  # skipif already guarantees this; narrows for pyright
    inputs = [case["input"] for case in PARITY_CASES]
    script = (
        f"const mod = await import({json.dumps(TS_SOURCE.as_uri())});"
        "let buf = '';"
        "for await (const chunk of process.stdin) buf += chunk;"
        "const outputs = JSON.parse(buf).map((text) => mod.cleanMarkdownForSpeech(text));"
        "process.stdout.write(JSON.stringify(outputs));"
    )
    proc = subprocess.run(
        [NODE, "--experimental-strip-types", "--input-type=module", "-e", script],
        input=json.dumps(inputs),
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "NODE_NO_WARNINGS": "1"},
    )
    if proc.returncode != 0 and "bad option" in proc.stderr:
        pytest.skip("node lacks --experimental-strip-types (needs >= 22.6)")
    assert proc.returncode == 0, f"node reference failed:\n{proc.stderr}"
    ts_outputs = json.loads(proc.stdout)
    assert ts_outputs == [case["expected"] for case in PARITY_CASES], (
        "committed goldens no longer match the TypeScript implementation; "
        "regenerate with scripts/gen_speakable_fixtures.mjs"
    )
    py_outputs = [speakable_prose(text) for text in inputs]
    assert py_outputs == ts_outputs, "Python and TypeScript outputs diverged"
