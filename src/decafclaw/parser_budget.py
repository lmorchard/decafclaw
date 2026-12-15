"""Bounded-work budgets for shell command scanning (#2444).

``security_monitor`` and the read-only shell classifier scan arbitrary
command strings with regexes and hand-rolled lexers. A huge or deeply nested
command is unbounded parser work: it can stall the event loop on an
adversarial input instead of failing closed. This module holds the one
budget rule those consumers share — an explicit character ceiling checked
*before* any scanning begins, so oversized input fails fast (ASK /
not-provably-read-only) in bounded time.

The scanners in this codebase are iterative, so their total work is bounded
by the input length; a length ceiling is therefore the complete budget. The
ceiling is generous for real commands (inline scripts, heredocs) — tripping
it means a human should look at the command, not that the scan crashed.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Default ceiling on command characters scanned by one evaluation (#2444).
#: Generous for legitimate commands; adversarial or runaway inputs trip it
#: before any regex or lexer pass runs.
DEFAULT_MAX_COMMAND_CHARS = 64 * 1024


class ParserBudgetExceeded(Exception):
    """A scan was refused because its input exceeds the character budget.

    Callers fail closed on this: ``evaluate_command`` answers ASK with the
    budget named in the reason, and the read-only classifier refuses to
    prove an oversized command read-only.
    """

    def __init__(self, limit: int, length: int):
        self.limit = limit
        self.length = length
        super().__init__(f"command exceeds the security parser budget ({length} characters > {limit} allowed)")


@dataclass(frozen=True)
class ParserBudget:
    """A linear character ceiling for one command evaluation."""

    max_chars: int = DEFAULT_MAX_COMMAND_CHARS

    def check_length(self, text: str) -> None:
        """Refuse to scan ``text`` when it alone exceeds the budget.

        Raises :class:`ParserBudgetExceeded` before any regex or lexer pass
        runs, which is what bounds the worst-case time of every downstream
        scan (they are all linear in the input length).
        """
        if len(text) > self.max_chars:
            raise ParserBudgetExceeded(self.max_chars, len(text))
