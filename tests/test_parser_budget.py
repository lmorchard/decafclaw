"""Bounded lex/parse budgets for the security monitor and read-only classifier (#2444).

The contract: an oversized or deeply nested command must fail closed in
bounded time — ``evaluate_command`` answers ASK with a clear reason, and the
read-only classifier refuses to prove such a command read-only — instead of
burning unbounded parser work on adversarial input.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from decafclaw.parser_budget import DEFAULT_MAX_COMMAND_CHARS, ParserBudget, ParserBudgetExceeded
from decafclaw.security_monitor import SecurityStatus, evaluate_command
from decafclaw.shell_readonly import is_read_only_command


# ---------------------------------------------------------------------------
# The budget primitive
# ---------------------------------------------------------------------------


def test_budget_accepts_input_at_the_limit():
    budget = ParserBudget(max_chars=10)
    budget.check_length("x" * 10)


def test_budget_rejects_oversized_input():
    budget = ParserBudget(max_chars=10)
    with pytest.raises(ParserBudgetExceeded) as excinfo:
        budget.check_length("x" * 11)
    assert "10" in str(excinfo.value)


def test_default_budget_is_generous_for_real_commands():
    # A realistic inline script must never trip the default budget.
    command = "python3 -c " + "'print(1)'\n" * 500
    assert len(command) < DEFAULT_MAX_COMMAND_CHARS
    ParserBudget().check_length(command)


# ---------------------------------------------------------------------------
# evaluate_command fails closed in bounded time
# ---------------------------------------------------------------------------


def test_oversized_command_fails_closed_as_ask(tmp_path: Path):
    command = "echo " + "a" * 200_000
    started = time.monotonic()
    decision = evaluate_command(command, workspace_path=str(tmp_path))
    elapsed = time.monotonic() - started

    assert decision.requires_confirmation
    assert decision.status is SecurityStatus.ASK
    assert "budget" in decision.reason.lower()
    # Bounded: the decision arrives without parsing the oversized input.
    assert elapsed < 5.0


def test_deeply_nested_substitutions_fail_closed_as_ask(tmp_path: Path):
    command = "$(" * 50_000 + "echo hi" + ")" * 50_000
    decision = evaluate_command(command, workspace_path=str(tmp_path))

    assert decision.requires_confirmation
    assert "budget" in decision.reason.lower()


def test_deeply_quoted_payload_fails_closed_as_ask(tmp_path: Path):
    # ``'"'"'`` repetition is the classic quote-desync payload; it must not
    # hang or crash the scanners.
    command = "'\"'\"'" * 20_000
    decision = evaluate_command(command, workspace_path=str(tmp_path))

    assert decision.requires_confirmation
    assert "budget" in decision.reason.lower()


def test_parser_max_chars_override_is_honored(tmp_path: Path):
    decision = evaluate_command("echo hello", workspace_path=str(tmp_path), parser_max_chars=3)

    assert decision.requires_confirmation
    assert "budget" in decision.reason.lower()


def test_normal_command_still_evaluates(tmp_path: Path):
    decision = evaluate_command("echo hello", workspace_path=str(tmp_path))
    assert decision.is_allowed


def test_dangerous_pattern_still_blocks(tmp_path: Path):
    decision = evaluate_command("rm -rf /", workspace_path=str(tmp_path))
    assert decision.is_blocked


# ---------------------------------------------------------------------------
# The read-only classifier fails closed
# ---------------------------------------------------------------------------


def test_read_only_classifier_refuses_oversized_command(tmp_path: Path):
    # ``ls`` alone would be provably read-only; the size alone disqualifies it.
    command = "ls " + "a" * 200_000
    assert is_read_only_command(command, cwd=tmp_path, workspace=tmp_path) is False


def test_read_only_classifier_still_admits_normal_commands(tmp_path: Path):
    assert is_read_only_command("ls -la", cwd=tmp_path, workspace=tmp_path) is True


def test_read_only_classifier_honors_budget_override(tmp_path: Path):
    assert is_read_only_command("ls -la", cwd=tmp_path, workspace=tmp_path, parser_max_chars=2) is False
