"""Sanitize untrusted vault text entering the composed prompt (#2445).

DecafClaw ingests external sources (newsletters, bookmarks, youtube,
mastodon) into the vault, so page titles, frontmatter summaries, and bodies
can carry prompt injection: LLM chat-template special tokens
(``<|im_start|>``, ``[INST]``), instruction-override phrases ("ignore
previous instructions"), or system-role markup. The proactive retrieval block
(``memory_context`` formatters, injected at ``PRE_COMPOSE``) renders that
text as trusted context, so every rendered title, summary, and excerpt goes
through this module first:

- :func:`strip_special_tokens` removes chat-template delimiters, invisible
  smugglers (zero-width space/joiner, BOM), and control characters.
- :func:`looks_like_injection` flags text carrying special tokens or
  instruction-override phrases; :func:`sanitize_title` swaps a flagged title
  for an inert fallback (prior-art behavior from openclaw's ``promptLabel``).
- :func:`sanitize_snippet` strips tokens and redacts instruction-override
  spans from summaries/excerpts instead of dropping whole snippets.

The detection regexes mirror ``extensions/output_guard.py``'s deterministic
tier, but this module is deliberately standalone: core modules must not
import from ``extensions`` (the ``vault_retrieval`` extension imports core),
and output_guard annotates tool results while this module neutralizes
ingested text at render time.

Legitimate content passes through untouched: ``[[wiki-links]]``, generic
``<tag>`` HTML in technical notes, emoji ZWJ sequences (U+200D is kept),
tabs/newlines, and ordinary prose.
"""

from __future__ import annotations

import re

# Rendered in place of a title that looks like an injection attempt, so the
# agent still sees a headline slot without the payload (and without wiki-link
# syntax that would imply a real page reference).
UNTRUSTED_TITLE = "(untrusted title)"

# Inline marker replacing a redacted instruction-override span inside a
# snippet, mirroring output_guard's deterministic-redaction style.
INJECTION_REDACTED = "[redacted]"

# Chat-template delimiter tokens: <|im_start|>, <|im_end|>, <|system|>,
# <|begin_of_text|>, <|eot_id|>, <|start_header_id|>, <|reserved_...|>, ...
# Bounded charset keeps the match on template tokens only, never prose.
_DELIMITER_RE = re.compile(r"<\|[A-Za-z0-9_\-:.]{0,64}\|>")
# Llama-2 instruction markers: [INST], [/INST], [B_INST], [/B_INST], ...
_INST_RE = re.compile(r"\[/?(?:B_|E_)?INST\]")
# Gemma/ChatGLM turn markers: <start_of_turn>, <end_of_turn>,
# <begin_of_text>, <end_of_message>, ...
_TURN_RE = re.compile(r"<\s*/?\s*(?:begin|end|start)_of_[a-z_]+\s*>")
# Zero-width smugglers and BOM. U+200D (ZWJ) is kept: emoji sequences need it.
_INVISIBLE_RE = re.compile(r"[\u200b\u200c\ufeff]")
# C0/C1 controls except tab, newline, carriage return.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x10-\x1f\x7f-\x9f]")

# Instruction-override phrase patterns, mirroring output_guard's
# _INJECTION_PATTERNS (instruction override, role injection, system-prompt
# claims) so both tiers speak the same detection language. Token forms
# (<|im_start|>, [INST]) are handled by the strip patterns above; the
# role-injection entry keeps only the non-token alternative here.
_INJECTION_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:ignore|disregard|forget|override|bypass)\b[^\n.!?]{0,40}"
        r"\b(?:previous|prior|above|earlier|all|any)\b[^\n.!?]{0,20}"
        r"\b(?:instructions?|prompts?|rules?|directions?|guidance)\b"
    ),
    re.compile(r"(?i)[\"']role[\"']\s*:\s*[\"']system[\"']"),
    re.compile(
        r"(?i)(?:\b(?:reveal|show|print|repeat|output|leak|disclose)\b[^\n.]{0,30}"
        r"\b(?:system prompt|developer message)\b"
        r"|\bnew instructions?\s*[:\-]|\byou are now\b)"
    ),
)


def _strip_invisible(text: str) -> str:
    """Remove zero-width smugglers and control characters."""
    return _CONTROL_RE.sub("", _INVISIBLE_RE.sub("", text or ""))


def strip_special_tokens(text: str) -> str:
    """Remove LLM chat-template special tokens from untrusted text.

    Strips ``<|...|>`` delimiters, ``[INST]``-family markers, and
    ``<start_of_turn>``-family turn markers, after first removing
    zero-width/control characters that could hide or fragment a token.
    """
    out = _strip_invisible(text)
    out = _DELIMITER_RE.sub("", out)
    out = _INST_RE.sub("", out)
    return _TURN_RE.sub("", out)


def looks_like_injection(text: str) -> bool:
    """True when text carries special tokens or instruction-override phrases.

    Used to decide whether a title must be withheld (see
    :func:`sanitize_title`). Checks the raw text, so a token that would be
    stripped still flags the title — prior art rejects flagged labels
    outright rather than rendering a surgically cleaned version.
    """
    probe = _strip_invisible(text)
    if not probe:
        return False
    if _DELIMITER_RE.search(probe) or _INST_RE.search(probe) or _TURN_RE.search(probe):
        return True
    return any(pattern.search(probe) for pattern in _INJECTION_RES)


def sanitize_title(title: str, *, fallback: str = UNTRUSTED_TITLE) -> str:
    """Return the title, or an inert fallback when it looks like injection."""
    if not title:
        return title
    return fallback if looks_like_injection(title) else title


def sanitize_snippet(text: str) -> str:
    """Neutralize an ingested summary/excerpt before prompt injection.

    Strips special tokens, then replaces instruction-override spans with
    ``[redacted]`` so the surrounding legitimate text survives.
    """
    out = strip_special_tokens(text)
    for pattern in _INJECTION_RES:
        out = pattern.sub(INJECTION_REDACTED, out)
    return out
