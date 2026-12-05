"""Syntax-only repair for malformed JSON tool-call arguments (issue #146).

LLMs occasionally emit tool-call arguments that are *almost* valid JSON:
a trailing comma, single quotes instead of double quotes, a raw newline
inside a string, or a missing closing brace. Executing such a call with
empty arguments (the previous behavior) hides the model's syntax mistake
and causes confusing missing-parameter errors downstream.

``repair_json`` applies deterministic, syntax-only fixes and re-parses:

- trailing commas in objects and arrays are removed;
- single-quoted strings are converted to double-quoted strings;
- unescaped control characters inside strings (newlines, tabs, ...) are
  escaped;
- missing closing brackets/braces (and a dangling comma before them) at
  the end of the input are supplied.

If the text still does not parse after repair, ``JSONRepairError`` is
raised so the caller can surface an error to the model instead of
guessing. Repair never reconstructs content: a truncated string body
stays truncated (now closed), never invented. There is deliberately no
network-based repair and no schema validation here — validation belongs
to tool dispatch, not argument syntax.
"""

import json
from typing import Any

# JSON escape sequences that survive a backslash inside a string.
_VALID_ESCAPES = frozenset('"\\/bfnrtu')

# Named escapes for the control characters that plausibly appear raw in
# LLM output; anything else below 0x20 becomes a \\uXXXX escape.
_CONTROL_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


class JSONRepairError(ValueError):
    """Raised when malformed JSON cannot be repaired by syntax-only fixes."""


def repair_json(text: str) -> Any:
    """Repair common syntax mistakes in JSON text and parse the result.

    Returns the parsed value. Raises ``JSONRepairError`` when the repaired
    text still does not parse — callers must surface that failure to the
    model rather than executing a tool with guessed arguments.
    """
    repaired = _fix_json_text(text)
    try:
        return json.loads(repaired)
    except json.JSONDecodeError as e:
        raise JSONRepairError(str(e)) from e


def _escape_control(ch: str) -> str:
    mapped = _CONTROL_ESCAPES.get(ch)
    if mapped is not None:
        return mapped
    return f"\\u{ord(ch):04x}"


def _fix_json_text(text: str) -> str:
    """Rewrite malformed JSON text into its closest parseable form.

    Single pass over the input with a bracket stack and string scanner;
    every fix is local and deterministic. Whitespace, valid escapes, and
    valid JSON pass through untouched.
    """
    out: list[str] = []
    stack: list[str] = []  # open bracket characters, innermost last
    in_string = False
    quote = ""  # the string delimiter currently open: '"' or "'"
    escape = False  # previous character inside the string was a backslash
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_string:
            if escape:
                escape = False
                if quote == "'" and ch == "'":
                    # \' inside a single-quoted string is a literal apostrophe.
                    out.append("'")
                elif ch in _VALID_ESCAPES and (quote == '"' or ch in '"\\/'):
                    # Double-quoted strings keep JSON escapes as written;
                    # single-quoted strings keep only the escapes JSON needs
                    # (escaped quote, escaped backslash, escaped solidus).
                    out.append("\\")
                    out.append(ch)
                else:
                    # Not an escape JSON would accept here: keep the
                    # character by escaping the backslash (e.g. a Windows
                    # path fragment like \test or \Users).
                    out.append("\\\\")
                    out.append(ch)
                i += 1
                continue
            if ch == "\\":
                # Hold the backslash until the next character decides its fate.
                escape = True
                i += 1
                continue
            if ch == quote:
                out.append('"')
                in_string = False
                quote = ""
                i += 1
                continue
            if quote == "'" and ch == '"':
                # Double quote inside a single-quoted string must be escaped
                # now that the string becomes double-quoted.
                out.append('\\"')
                i += 1
                continue
            if ord(ch) < 0x20:
                # Raw control character inside a string: escape it.
                out.append(_escape_control(ch))
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        # Outside strings.
        if ch == '"' or ch == "'":
            in_string = True
            quote = ch
            out.append('"')  # normalize both quote styles to double quotes
            i += 1
            continue
        if ch == ",":
            # Trailing comma: drop it when the next non-whitespace character
            # closes an object or array.
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
            out.append(",")
            i += 1
            continue
        if ch in "{[":
            stack.append(ch)
            out.append(ch)
            i += 1
            continue
        if ch in "}]":
            expected = "}" if ch == "}" else "]"
            if stack and stack[-1] == expected:
                stack.pop()
                out.append(ch)
            # Stray or mismatched closer: drop it; the end-of-input pass
            # supplies whatever closers are still missing.
            i += 1
            continue
        if ord(ch) < 0x20 and not ch.isspace():
            # Control character outside a string is invalid anywhere: drop.
            i += 1
            continue
        out.append(ch)
        i += 1

    repaired = "".join(out)
    if in_string:
        if escape:
            # A dangling backslash would swallow the closing quote; turn it
            # into a literal backslash so the string closes cleanly.
            repaired += "\\"
        repaired += '"'
    if stack:
        # A dangling comma before an injected closer would be invalid.
        trimmed = repaired.rstrip()
        if trimmed.endswith(","):
            repaired = trimmed[:-1]
        repaired += "".join("]" if bracket == "[" else "}" for bracket in reversed(stack))
    return repaired
