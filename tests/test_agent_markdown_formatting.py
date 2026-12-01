"""The bundled response-style rule against `~~` for emphasis (#1811).

The web renderer turns `~~text~~` into `<del>`, which Pico styles red.
The fix keeps the renderer and teaches the agent to reserve `~~` for real
deletions, using bold or italic for emphasis instead. These tests pin the
prompt text and the eval that guards the behavior.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from decafclaw.eval.diagnostics import validate_axes

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AGENT_MD = _REPO_ROOT / "src" / "decafclaw" / "prompts" / "AGENT.md"
_EVAL_FILE = _REPO_ROOT / "evals" / "formatting.yaml"


def test_agent_md_reserves_strikethrough_for_deletions():
    text = _AGENT_MD.read_text(encoding="utf-8")
    # The rule names both emphasis markers and the deletion-only use of `~~`.
    assert "~~" in text
    assert "**bold**" in text
    assert "*italic*" in text
    assert "delet" in text.lower()


def test_formatting_eval_asserts_no_strikethrough():
    cases = yaml.safe_load(_EVAL_FILE.read_text(encoding="utf-8"))
    assert isinstance(cases, list) and cases
    validate_axes(cases)

    for case in cases:
        expect = case.get("expect", {})
        not_contains = expect.get("response_not_contains", [])
        if isinstance(not_contains, str):
            not_contains = [not_contains]
        assert "~~" in not_contains, f"case {case.get('name')!r} must forbid `~~`"
        assert "max_tool_calls" in expect, f"case {case.get('name')!r} must bound tool calls"
