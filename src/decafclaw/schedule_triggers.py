"""Declarative schedule triggers evaluated against the Mise en Place board (#2163).

A schedule can declare *when it is worth running* instead of *when the clock
says so*: ``trigger:`` frontmatter carries structured predicates evaluated
deterministically against a :class:`~decafclaw.mise.MiseSnapshot`, plus a
``cooldown`` that rate-limits re-triggering. ``schedule:`` also accepts a
natural-language condition string, which is advisory text (it rides the
prompt of any run) — the deterministic gate is ``trigger:``.

This module is the pure matching layer: no I/O, no config reads. The
timer loop in :mod:`decafclaw.schedules` collects the snapshot, calls
:func:`evaluate_trigger`, and only enqueues a turn when the decision is
ripe — a task whose preconditions are not satisfied never spends an LLM
turn.

Trigger declaration (YAML frontmatter)::

    trigger:
      untriaged_issues: ">0"            # bare key: any section's data, or a section reference
      vault_cadence: "ripe"             # section reference: status equality
      vault_cadence.dream_stale: "==true"  # scoped: a specific data value
      resources: ">=2"                  # section reference: attention_count comparison
      cooldown: "4h"                    # minimum interval between runs

Predicate key forms:

- ``section`` — the section the snapshot resolves by that name: a status-word
  operand compares ``status``, a numeric operand compares ``attention_count``.
- ``section.data_key`` — a value inside that section's ``data`` dict.
- ``data_key`` (no dot, no such section) — scanned across every section's
  ``data``; satisfied when any section reports a matching value.

Operand forms: a comparison operator (``>``, ``>=``, ``<``, ``<=``, ``==``,
``!=``) plus a number or a status word (``ok``/``ripe``/``idle``/``waiting``/
``fault``), or a bare status word / number (equality). Relational operators
(``>``/``<``) have no defined meaning between statuses and never fire; a
``fault`` section, a missing section, a missing data key, or an absent
snapshot never satisfy a predicate (fail closed — an unverifiable
precondition is an unmet one).
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from croniter import croniter

from .mise import STATUS_FAULT, STATUSES, MiseSnapshot

log = logging.getLogger(__name__)

# "4h", "30m", "90s", "2d", "1w", or a bare number (seconds). Case-insensitive.
_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|m|h|d|w)?$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}

# ">0", ">=3", "<5", "<=0", "==ripe", "!=idle" — operator is optional (bare
# word/number means equality).
_EXPR_RE = re.compile(r"^(>=|<=|==|!=|>|<)\s*(.+)$")

_COMPARISON_OPS = frozenset({">", ">=", "<", "<=", "==", "!="})


def parse_duration(value: Any) -> float | None:
    """Parse a cooldown duration into seconds, or None if invalid.

    Accepts ``"90s"``/``"30m"``/``"4h"``/``"2d"``/``"1w"`` (any case), a bare
    number or numeric string (seconds), and int/float inputs. Negative,
    non-finite, and unrecognized forms return None.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        match = _DURATION_RE.match(value.strip())
        if match is None:
            return None
        number = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        number *= _DURATION_MULTIPLIERS[unit]
    else:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


@dataclass(frozen=True)
class TriggerPredicate:
    """One parsed predicate: an operator, an operand, and where to look.

    ``key`` is the raw frontmatter key. A dotted key (``section.data_key``)
    scopes the lookup; a bare key resolves against a same-named section when
    the snapshot has one, and otherwise scans every section's ``data``.
    """

    key: str
    op: str
    operand: float | str

    @property
    def is_scoped(self) -> bool:
        return "." in self.key

    @property
    def section(self) -> str:
        """Section name: the dotted prefix, or the bare key itself."""
        return self.key.split(".", 1)[0] if self.is_scoped else self.key

    @property
    def data_key(self) -> str | None:
        """Data key inside the section, or None for a section-level reference."""
        return self.key.split(".", 1)[1] if self.is_scoped else None


@dataclass(frozen=True)
class TriggerSpec:
    """A parsed ``trigger:`` declaration."""

    predicates: tuple[TriggerPredicate, ...] = ()
    cooldown_sec: float = 0.0

    @property
    def has_predicates(self) -> bool:
        return bool(self.predicates)


@dataclass(frozen=True)
class TriggerDecision:
    """The matcher's verdict for one task. ``reasons`` explains every unmet
    precondition (empty when ripe) — logged, never silently dropped."""

    ripe: bool
    reasons: tuple[str, ...] = field(default=())


def _parse_operand(text: str) -> float | str | None:
    """Normalize an operand: status words stay words, everything else must be a number."""
    text = text.strip()
    if not text:
        return None
    if text.lower() in STATUSES:
        return text.lower()
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number


def _parse_expr(expr: Any) -> tuple[str, float | str] | None:
    """Parse a predicate expression into ``(op, operand)`` or None if invalid."""
    if isinstance(expr, bool):
        return None
    if not isinstance(expr, str):
        # YAML ints/floats arrive here pre-coerced by the caller; be strict.
        if isinstance(expr, (int, float)):
            expr = str(expr)
        else:
            return None
    text = expr.strip()
    if not text:
        return None
    match = _EXPR_RE.match(text)
    if match is not None:
        op, operand_text = match.group(1), match.group(2).strip()
        if op not in _COMPARISON_OPS:
            return None
    else:
        op, operand_text = "==", text
    operand = _parse_operand(operand_text)
    if operand is None:
        return None
    return op, operand


def parse_trigger(raw: Any) -> TriggerSpec | None:
    """Parse a raw frontmatter ``trigger:`` mapping into a :class:`TriggerSpec`.

    Returns None when the declaration is unusable (not a mapping, a bad
    cooldown duration, or an unparseable predicate expression) so the caller
    can reject the schedule file the same way it rejects an invalid cron
    expression. An empty mapping is valid: a cooldown-only trigger is
    rate-limiting without state gating.
    """
    if not isinstance(raw, Mapping):
        return None
    predicates: list[TriggerPredicate] = []
    cooldown_sec = 0.0
    for raw_key, raw_value in raw.items():
        key = str(raw_key).strip()
        # Coerce scalar values to strings so YAML ints/floats work ("5" → ==5);
        # containers and bools stay invalid.
        if isinstance(raw_value, str):
            value: Any = raw_value
        elif isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
            value = str(raw_value)
        else:
            return None
        if not key:
            return None
        if key == "cooldown":
            seconds = parse_duration(value)
            if seconds is None:
                return None
            cooldown_sec = seconds
            continue
        parsed = _parse_expr(value)
        if parsed is None:
            return None
        op, operand = parsed
        if "." in key:
            section, data_key = key.split(".", 1)
            if not section or not data_key:
                return None
        predicates.append(TriggerPredicate(key=key, op=op, operand=operand))
    return TriggerSpec(predicates=tuple(predicates), cooldown_sec=cooldown_sec)


def _compare(op: str, actual: Any, operand: float | str) -> bool:
    """Apply one comparison. Type mismatches and undefined combinations are
    unsatisfied (False), never errors."""
    if isinstance(operand, str):
        if not isinstance(actual, str):
            return False
        left, right = actual.strip().lower(), operand.strip().lower()
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
        # Relational operators have no defined meaning between statuses.
        return False
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return False
    if op == ">":
        return actual > operand
    if op == ">=":
        return actual >= operand
    if op == "<":
        return actual < operand
    if op == "<=":
        return actual <= operand
    if op == "==":
        return actual == operand
    if op == "!=":
        return actual != operand
    return False


def _satisfies(snapshot: MiseSnapshot, pred: TriggerPredicate) -> tuple[bool, str]:
    """Evaluate one predicate against the snapshot. Returns
    ``(satisfied, reason_when_unsatisfied)``."""
    if pred.is_scoped:
        section = snapshot.section(pred.section)
        if section is None:
            return False, f"no section {pred.section!r} in the snapshot"
        if section.status == STATUS_FAULT:
            return False, f"section {pred.section!r} faulted: {section.error or 'unknown error'}"
        if pred.data_key is not None:
            if pred.data_key not in section.data:
                return False, f"section {pred.section!r} reports no data key {pred.data_key!r}"
            actual = section.data[pred.data_key]
        elif isinstance(pred.operand, str):
            actual = section.status
        else:
            actual = section.attention_count
        if _compare(pred.op, actual, pred.operand):
            return True, ""
        return False, f"{pred.key} {pred.op} {pred.operand!r} not met (actual: {actual!r})"

    # Bare key: a same-named section wins; otherwise scan every section's data.
    section = snapshot.section(pred.section)
    if section is not None:
        if section.status == STATUS_FAULT:
            return False, f"section {pred.section!r} faulted: {section.error or 'unknown error'}"
        actual = section.status if isinstance(pred.operand, str) else section.attention_count
        if _compare(pred.op, actual, pred.operand):
            return True, ""
        return False, f"{pred.key} {pred.op} {pred.operand!r} not met (actual: {actual!r})"
    for candidate in snapshot.sections:
        if candidate.status == STATUS_FAULT:
            continue
        if pred.section in candidate.data and _compare(pred.op, candidate.data[pred.section], pred.operand):
            return True, ""
    return False, f"no section reports data key {pred.section!r} in the snapshot"


def cooldown_elapsed(last_run_ts: float, cooldown_sec: float, now: float) -> bool:
    """True when the cooldown allows a run: no cooldown configured, never
    run before, or the interval since ``last_run_ts`` has elapsed."""
    if cooldown_sec <= 0:
        return True
    return last_run_ts <= 0 or now - last_run_ts >= cooldown_sec


def evaluate_trigger(
    spec: TriggerSpec,
    snapshot: MiseSnapshot | None,
    last_run_ts: float = 0.0,
    *,
    now: float | None = None,
) -> TriggerDecision:
    """Decide whether a trigger-declaring task is ripe to run.

    All predicates must hold (AND) and the cooldown must have elapsed. A
    missing snapshot, a faulted section, or a missing data key never
    satisfies a predicate — an unverifiable precondition is treated as
    unmet, so an unmet task is skipped without an LLM turn. Cooldown-only
    triggers need no snapshot at all.
    """
    now = time.time() if now is None else now
    reasons: list[str] = []
    if not cooldown_elapsed(last_run_ts, spec.cooldown_sec, now):
        remaining = spec.cooldown_sec - max(0.0, now - last_run_ts)
        reasons.append(f"cooldown: {remaining:.0f}s remaining")
    if spec.has_predicates:
        if snapshot is None:
            reasons.append("no Mise en Place snapshot available to evaluate predicates")
        else:
            for pred in spec.predicates:
                satisfied, reason = _satisfies(snapshot, pred)
                if not satisfied:
                    reasons.append(reason)
    return TriggerDecision(ripe=not reasons, reasons=tuple(reasons))


def is_cron_expression(schedule: str) -> bool:
    """True when ``schedule`` is a 5-field cron expression. A non-empty
    non-cron string is a semantic condition (advisory), not a clock."""
    return bool(schedule) and croniter.is_valid(schedule)


def semantic_condition(schedule: str) -> str:
    """Return ``schedule`` when it is a semantic (non-cron) condition string,
    else "" — the advisory text a run's prompt should carry."""
    if isinstance(schedule, str) and schedule.strip() and not croniter.is_valid(schedule):
        return schedule.strip()
    return ""
