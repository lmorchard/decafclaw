"""Shared text-patching engine for the workspace, admin, and vault file tools.

One implementation of the mechanics every file suite needs (#1771):

- exact-match replacement (``patch_exact_match``), with line-ending preservation
- physical-line range replacement (``patch_line_range``)
- content version tokens for read/compare flows (``content_version``)
- compact unified diffs (``unified_diff``)
- the "text not found" hint for failed exact matches (``edit_not_found_hint``)

The callers own their storage domain: path resolution, security gates,
confirmation, event emission, and indexing. This module never touches disk.
"""

from __future__ import annotations

import difflib
import hashlib
import re

# Context lines shown in unified diffs
DIFF_CONTEXT_LINES = 3

# Context lines echoed around an anchored span
_SPAN_CONTEXT_LINES = 3

_PHYSICAL_LINE_SPLIT_RE = re.compile(r"(\r\n|\r|\n)")


class PatchError(ValueError):
    """A patch could not be applied. The message is agent-facing."""


class TextNotFound(PatchError):
    """``old_text`` does not occur in the content."""


class AmbiguousMatch(PatchError):
    """``old_text`` occurs more than once and ``replace_all`` is false."""

    def __init__(self, count: int):
        self.count = count
        super().__init__(f"found {count} matches")


class InvalidLineRange(PatchError):
    """The requested line range is outside the file or inverted."""


class AnchorNotFound(PatchError):
    """An ``before``/``after`` anchor for an anchored span does not occur."""

    def __init__(self, field: str):
        self.field = field
        super().__init__(f"{field} anchor not found")


def split_physical_lines(text: str, keepends: bool = False) -> list[str]:
    """Split text on physical newlines (\\r\\n, \\r, \\n) only, preserving 1-based source line numbering."""
    if not text:
        return []
    parts = _PHYSICAL_LINE_SPLIT_RE.split(text)
    result: list[str] = []
    for i in range(0, len(parts) - 1, 2):
        result.append(parts[i] + parts[i + 1] if keepends else parts[i])
    if len(parts) % 2 == 1 and parts[-1]:
        result.append(parts[-1])
    return result


def count_lines(text: str) -> int:
    """Number of physical lines in ``text``, matching ``split_physical_lines``.

    Counts ``\\r\\n``, bare ``\\r``, and ``\\n`` as line breaks, so line
    numbers agree with ``vault_read`` on every line-ending style.
    """
    return len(split_physical_lines(text))


def content_version(content: str) -> str:
    """Content version token for read/compare flows (#1126).

    Hashes the LF-normalized content so CRLF and LF files with identical
    logical text share one version, keeping version comparisons consistent
    across line-ending styles. Read results expose this version; edits accept
    an ``expected_version`` and reject when it no longer matches.
    """
    normalized = content.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def unified_diff(old_text: str, new_text: str, path: str = "") -> str:
    """Generate a compact unified diff for file-tool output."""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{path}" if path else "before",
            tofile=f"b/{path}" if path else "after",
            n=DIFF_CONTEXT_LINES,
        )
    )
    if not diff:
        return ""
    return "".join(diff)


def edit_not_found_hint(content: str, old_text: str) -> str:
    """Build a hint for a failed exact match, or "" if nothing is close enough.

    Two tiers, checked in order: a whitespace-insensitive match (the text is
    in the file but whitespace runs differ), then a near match of old_text's
    first non-blank line against the file's lines. Hints only — never writes.
    """
    if old_text.strip():
        # Escape each non-whitespace segment and join with \s+ so the match
        # succeeds iff the non-whitespace content is identical, regardless of
        # whitespace runs; m.start() maps back to a 1-based line in the file.
        # (Subbing over re.escape(old_text) won't do: it escapes whitespace
        # too, so the sub would bake literal backslashes into the pattern.)
        pattern = r"\s+".join(re.escape(p) for p in re.split(r"\s+", old_text) if p)
        match = re.search(pattern, content)
        if match:
            line = content.count("\n", 0, match.start()) + 1
            return f"It matches when whitespace differences are ignored — the match starts at line {line}."
    lines = content.splitlines()
    for candidate in old_text.splitlines():
        if not candidate.strip():
            continue
        close = difflib.get_close_matches(candidate, lines, n=1, cutoff=0.8)
        if close:
            return f"A similar line exists at line {lines.index(close[0]) + 1}: {close[0]}"
        break
    return ""


def patch_exact_match(
    content: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
) -> tuple[str, str]:
    """Replace exact text in ``content`` and return ``(new_content, unified_diff)``.

    Matching runs on LF-normalized text so an LF ``old_text`` matches a CRLF
    file (and vice versa); the returned content keeps the file's original line
    ending. The diff is generated from the normalized text.

    Raises ``TextNotFound`` when ``old_text`` is absent and ``AmbiguousMatch``
    when it occurs more than once and ``replace_all`` is false.
    """
    if not old_text:
        raise PatchError("old_text must not be empty")
    eol = "\r\n" if "\r\n" in content else "\n"
    normalized = content.replace("\r\n", "\n")
    old = old_text.replace("\r\n", "\n")
    new = new_text.replace("\r\n", "\n")

    count = normalized.count(old)
    if count == 0:
        raise TextNotFound("text not found")
    if count > 1 and not replace_all:
        raise AmbiguousMatch(count)

    replaced = normalized.replace(old, new) if replace_all else normalized.replace(old, new, 1)
    return replaced.replace("\n", eol), unified_diff(normalized, replaced)


def patch_line_range(
    content: str,
    start_line: int,
    end_line: int,
    new_content: str = "",
) -> tuple[str, str]:
    """Replace 1-based inclusive lines ``start_line``–``end_line`` in ``content``.

    An empty ``new_content`` deletes the range. Returns
    ``(new_content, unified_diff)``; raises ``InvalidLineRange`` when the
    range is inverted or outside the file.
    """
    lines = split_physical_lines(content, keepends=True)
    if start_line < 1 or end_line < start_line or end_line > len(lines):
        raise InvalidLineRange(f"invalid line range {start_line}-{end_line}. File has {len(lines)} lines.")

    if new_content:
        if not new_content.endswith("\n"):
            new_content += "\n"
        replacement = split_physical_lines(new_content, keepends=True)
    else:
        replacement = []

    new_lines = list(lines)
    new_lines[start_line - 1 : end_line] = replacement
    updated = "".join(new_lines)
    return updated, unified_diff(content, updated)


class AnchoredSpan:
    """A span located by literal anchors instead of line numbers (#2079).

    ``before`` is the line above the span and ``after`` the line below it.
    Either anchor may be ``None`` when the span runs to the start or end of
    the content. The span runs from the start of the line after ``before``
    to the start of the ``after`` line, so the anchors themselves and the
    newline that follows ``after`` are never clipped.
    """

    __slots__ = (
        "before",
        "after",
        "start",
        "end",
        "text",
        "line",
        "end_line",
        "context_before",
        "context_after",
    )

    def __init__(
        self,
        before: str | None,
        after: str | None,
        start: int,
        end: int,
        text: str,
        line: int,
        end_line: int,
    ):
        self.before = before
        self.after = after
        self.start = start
        self.end = end
        self.text = text
        self.line = line
        self.end_line = end_line
        self.context_before: list[str] = []
        self.context_after: list[str] = []

    def description(self, verb: str = "Replaced") -> str:
        """Echo the span and a few surrounding lines, numbered like a read.

        A boundary slip is then visible in the tool result itself instead of
        on a later re-read. An empty span renders as an insertion point
        between the anchors, which no numbered line would show.
        """
        removed = split_physical_lines(self.text)
        if not self.text:
            header = f"{verb} span (empty), inserted between lines {self.line - 1} and {self.line}"
        else:
            line_word = "line" if self.line == self.end_line else "lines"
            header = f"{verb} span, {line_word} {self.line}-{self.end_line} ({len(removed)} lines)"
        lines = [header]
        for offset, text in zip(range(len(self.context_before), 0, -1), self.context_before):
            lines.append(f"{self.line - offset}| {text}")
        width = len(str(self.end_line))
        for index, text in enumerate(removed):
            lines.append(f"{str(self.line + index).rjust(width)}| {text}")
        for index, text in enumerate(self.context_after):
            lines.append(f"{str(self.end_line + 1 + index).rjust(width)}| {text}")
        if len(lines) == 1:
            return header + "\n(the new content is the only text between the anchors)"
        return "\n".join(lines)


def find_line(content: str, anchor: str) -> tuple[int, int]:
    """``(line_start, line_end)`` offsets of the first line containing ``anchor``.

    ``line_end`` is the offset just past that line's newline, or the content
    length for an unterminated last line. The anchor must fall within one
    physical line, so a multi-line anchor is reported as not found rather
    than silently spanning lines.
    """
    start = 0
    for raw in content.splitlines(keepends=True):
        if anchor in raw:
            return start, start + len(raw)
        start += len(raw)
    raise AnchorNotFound("anchor")


def locate_anchored_span(
    content: str,
    before: str | None,
    after: str | None,
) -> AnchoredSpan:
    """Locate the span between ``before`` and ``after`` in ``content``.

    ``before`` and ``after`` each match their own line, so an anchor that
    shares text with the other (``## Notes`` twice on a page) is not a
    problem. ``after`` is searched only below ``before``, so anchors in the
    wrong order report not found. Raises ``AnchorNotFound`` naming the
    missing anchor.
    """
    try:
        if before:
            _before_start, span_start = find_line(content, before)
        else:
            span_start = 0
    except AnchorNotFound as exc:
        raise AnchorNotFound("before") from exc

    if after:
        try:
            offset, _line_end = find_line(content[span_start:], after)
        except AnchorNotFound as exc:
            raise AnchorNotFound("after") from exc
        span_end = span_start + offset
    else:
        span_end = len(content)

    line = count_lines(content[:span_start]) + 1
    end_line = line + count_lines(content[span_start:span_end])
    # A span ending at a line start replaced whole lines; the last one is
    # end_line - 1. A non-empty span ending mid-line includes its last line.
    if span_end > span_start and (span_end == len(content) or content[span_end - 1] in "\r\n"):
        end_line -= 1
    span = AnchoredSpan(before, after, span_start, span_end, content[span_start:span_end], line, end_line)
    span.context_before = split_physical_lines(content[:span_start])[-_SPAN_CONTEXT_LINES:]
    span.context_after = split_physical_lines(content[span_end:])[:_SPAN_CONTEXT_LINES]
    return span


def patch_anchored_span(
    content: str,
    before: str | None,
    after: str | None,
    new_content: str = "",
) -> tuple[str, str, AnchoredSpan]:
    """Replace the span between anchors and return ``(updated, diff, span)``.

    Line endings are preserved: an empty ``new_content`` removes the span
    whole, and a non-empty one is normalized to the file's line ending (a
    trailing newline is added when missing) so the ``after`` anchor keeps
    its own line. The returned span describes the replaced region in the
    original content, for the caller to echo back.
    """
    span = locate_anchored_span(content, before, after)
    eol = "\r\n" if "\r\n" in content else "\n"

    replacement = new_content
    if replacement:
        replacement = replacement.replace("\r\n", "\n")
        if not replacement.endswith("\n"):
            replacement += "\n"
        replacement = replacement.replace("\n", eol)

    updated = content[: span.start] + replacement + content[span.end :]
    return updated, unified_diff(content, updated), span
