"""Declarative schedule triggers evaluated against the Mise en Place board (#2163).

Covers the pure matching layer in ``decafclaw.schedule_triggers``: duration
parsing, predicate expressions, cooldown enforcement, and the readiness
matcher. Timer-loop and frontmatter integration live in test_schedules.py.
"""

import time

import pytest

from decafclaw.mise import MiseSection, MiseSnapshot
from decafclaw.schedule_triggers import (
    cooldown_elapsed,
    evaluate_trigger,
    is_cron_expression,
    parse_duration,
    parse_trigger,
    semantic_condition,
)


def _snapshot(*sections: MiseSection) -> MiseSnapshot:
    return MiseSnapshot(sections=list(sections))


# -- Duration parsing ----------------------------------------------------------


class TestParseDuration:
    def test_units(self):
        assert parse_duration("90s") == 90
        assert parse_duration("30m") == 1800
        assert parse_duration("4h") == 14400
        assert parse_duration("2d") == 172800
        assert parse_duration("1w") == 604800

    def test_case_insensitive_and_spaces(self):
        assert parse_duration("4H") == 14400
        assert parse_duration(" 4 h ") == 14400

    def test_bare_number_is_seconds(self):
        assert parse_duration("3600") == 3600
        assert parse_duration(120) == 120
        assert parse_duration(0) == 0

    def test_invalid(self):
        assert parse_duration("abc") is None
        assert parse_duration("") is None
        assert parse_duration("-5h") is None
        assert parse_duration("5x") is None
        assert parse_duration(None) is None
        assert parse_duration("4 hours") is None


# -- Trigger parsing -----------------------------------------------------------


class TestParseTrigger:
    def test_predicates_and_cooldown(self):
        spec = parse_trigger({"untriaged_issues": ">0", "cooldown": "4h"})
        assert spec is not None
        assert spec.cooldown_sec == 14400
        assert len(spec.predicates) == 1
        pred = spec.predicates[0]
        assert pred.key == "untriaged_issues"
        assert pred.op == ">"
        assert pred.operand == 0.0

    def test_scoped_key_splits_section_and_data_key(self):
        spec = parse_trigger({"vault_cadence.unprocessed_journal_entries": ">0"})
        assert spec is not None
        pred = spec.predicates[0]
        assert pred.section == "vault_cadence"
        assert pred.data_key == "unprocessed_journal_entries"

    def test_status_word_operand_becomes_equality(self):
        spec = parse_trigger({"vault_cadence": "ripe"})
        assert spec is not None
        pred = spec.predicates[0]
        assert pred.op == "=="
        assert pred.operand == "ripe"

    @pytest.mark.parametrize(
        ("expr", "op"),
        [(">0", ">"), (">=3", ">="), ("<5", "<"), ("<=0", "<="), ("==ripe", "=="), ("!=idle", "!=")],
    )
    def test_operators(self, expr, op):
        spec = parse_trigger({"k": expr})
        assert spec is not None
        assert spec.predicates[0].op == op

    def test_numeric_value_coerced(self):
        spec = parse_trigger({"count": 5})
        assert spec is not None
        assert spec.predicates[0].operand == 5.0

    def test_empty_mapping_is_valid(self):
        # A cooldown-only trigger is legitimate: rate-limited, state-agnostic.
        spec = parse_trigger({})
        assert spec is not None
        assert spec.cooldown_sec == 0
        assert not spec.has_predicates

    def test_invalid_forms(self):
        assert parse_trigger(None) is None
        assert parse_trigger("trigger-as-string") is None
        assert parse_trigger(["a"]) is None
        assert parse_trigger({"cooldown": "abc"}) is None
        assert parse_trigger({"cooldown": "-1h"}) is None
        assert parse_trigger({"k": "ripe?"}) is None  # not an operator, status, or number
        assert parse_trigger({"flag": True}) is None  # bools are not predicate values
        assert parse_trigger({"": ">0"}) is None  # empty key
        assert parse_trigger({".foo": ">0"}) is None  # empty section half
        assert parse_trigger({"foo.": ">0"}) is None  # empty data-key half


# -- Evaluation ----------------------------------------------------------------


class TestEvaluateTrigger:
    def test_no_predicates_cooldown_only(self):
        spec = parse_trigger({"cooldown": "1h"})
        assert spec is not None
        now = 10_000_000.0
        # Never run → cooldown satisfied.
        assert evaluate_trigger(spec, None, 0, now=now).ripe
        # Ran moments ago → cooling down.
        assert not evaluate_trigger(spec, None, now - 60, now=now).ripe
        # Cooldown elapsed → ripe again.
        assert evaluate_trigger(spec, None, now - 7200, now=now).ripe

    def test_predicates_require_a_snapshot(self):
        spec = parse_trigger({"untriaged_issues": ">0"})
        assert spec is not None
        decision = evaluate_trigger(spec, None)
        assert not decision.ripe
        assert any("snapshot" in reason for reason in decision.reasons)

    def test_all_predicates_must_hold(self):
        snap = _snapshot(
            MiseSection(name="issues", status="ripe", attention_count=5, data={"untriaged_issues": 5}),
            MiseSection(name="resources", status="ok"),
        )
        spec = parse_trigger({"untriaged_issues": ">0", "resources": "ok"})
        assert spec is not None
        assert evaluate_trigger(spec, snap).ripe

        failing = parse_trigger({"untriaged_issues": ">0", "resources": "ripe"})
        assert failing is not None
        decision = evaluate_trigger(failing, snap)
        assert not decision.ripe
        # Only the failing predicate is reported.
        assert len(decision.reasons) == 1

    def test_bare_key_resolves_section_status_and_attention(self):
        snap = _snapshot(MiseSection(name="vault_cadence", status="ok", attention_count=7))
        assert evaluate_trigger(parse_trigger({"vault_cadence": "ripe"}), snap).ripe is False
        assert evaluate_trigger(parse_trigger({"vault_cadence": "ok"}), snap).ripe
        assert evaluate_trigger(parse_trigger({"vault_cadence": ">0"}), snap).ripe
        assert not evaluate_trigger(parse_trigger({"vault_cadence": ">10"}), snap).ripe

    def test_bare_key_scans_all_sections_data(self):
        snap = _snapshot(
            MiseSection(name="resources", status="ok", data={}),
            MiseSection(name="gh", status="ok", data={"untriaged_issues": 0}),
        )
        assert not evaluate_trigger(parse_trigger({"untriaged_issues": ">0"}), snap).ripe
        ripe = _snapshot(MiseSection(name="gh", status="ok", data={"untriaged_issues": 3}))
        assert evaluate_trigger(parse_trigger({"untriaged_issues": ">0"}), ripe).ripe

    def test_scoped_data_key(self):
        snap = _snapshot(
            MiseSection(name="vault_cadence", status="ok", data={"unprocessed_journal_entries": 12}),
        )
        spec = parse_trigger({"vault_cadence.unprocessed_journal_entries": ">0"})
        assert spec is not None
        assert evaluate_trigger(spec, snap).ripe
        assert not evaluate_trigger(parse_trigger({"vault_cadence.unprocessed_journal_entries": ">50"}), snap).ripe

    def test_missing_section_is_unsatisfied(self):
        snap = _snapshot(MiseSection(name="other", status="ok"))
        decision = evaluate_trigger(parse_trigger({"issues": ">0"}), snap)
        assert not decision.ripe
        assert any("issues" in reason for reason in decision.reasons)

    def test_missing_data_key_is_unsatisfied(self):
        snap = _snapshot(MiseSection(name="issues", status="ripe", data={"other": 1}))
        decision = evaluate_trigger(parse_trigger({"issues.untriaged_issues": ">0"}), snap)
        assert not decision.ripe

    def test_faulted_section_is_unsatisfied(self):
        snap = _snapshot(MiseSection(name="issues", status="fault", error="boom"))
        decision = evaluate_trigger(parse_trigger({"issues": ">0"}), snap)
        assert not decision.ripe
        assert any("fault" in reason for reason in decision.reasons)

    def test_status_relational_operators_are_unsatisfied(self):
        # `>` / `<` have no defined meaning between statuses; they never fire.
        snap = _snapshot(MiseSection(name="vault_cadence", status="idle"))
        assert not evaluate_trigger(parse_trigger({"vault_cadence": ">idle"}), snap).ripe
        assert not evaluate_trigger(parse_trigger({"vault_cadence": "<ripe"}), snap).ripe

    def test_status_not_compared_as_number(self):
        snap = _snapshot(MiseSection(name="vault_cadence", status="ripe", attention_count=0))
        # A numeric operand against a section reference compares attention_count,
        # not status; a status word never matches a number and vice versa.
        assert not evaluate_trigger(parse_trigger({"vault_cadence": ">=1"}), snap).ripe
        assert evaluate_trigger(parse_trigger({"vault_cadence": "==ripe"}), snap).ripe
        assert not evaluate_trigger(parse_trigger({"vault_cadence": "==idle"}), snap).ripe

    def test_bool_data_value_never_satisfies(self):
        snap = _snapshot(MiseSection(name="issues", status="ok", data={"flag": True}))
        # Bool data values are not comparable: neither numeric nor status.
        assert not evaluate_trigger(parse_trigger({"issues.flag": ">0"}), snap).ripe
        assert not evaluate_trigger(parse_trigger({"issues.flag": "==1"}), snap).ripe

    def test_reasons_accumulate(self):
        snap = _snapshot(MiseSection(name="a", status="idle"))
        spec = parse_trigger({"a": "ripe", "b": ">0", "cooldown": "4h"})
        assert spec is not None
        now = time.time()
        decision = evaluate_trigger(spec, snap, last_run_ts=now, now=now)
        assert not decision.ripe
        assert len(decision.reasons) >= 2  # cooldown + both predicates

    def test_now_defaults_to_wall_clock(self):
        spec = parse_trigger({"cooldown": "1h"})
        assert spec is not None
        assert evaluate_trigger(spec, None, last_run_ts=time.time() - 7200).ripe
        assert not evaluate_trigger(spec, None, last_run_ts=time.time()).ripe


# -- Schedule-kind helpers ------------------------------------------------------


class TestScheduleKinds:
    def test_is_cron_expression(self):
        assert is_cron_expression("0 9 * * 1-5")
        assert not is_cron_expression("When untriaged issues exist")
        assert not is_cron_expression("not a cron")
        assert not is_cron_expression("")

    def test_semantic_condition(self):
        assert semantic_condition("When PR reviews are waiting") == "When PR reviews are waiting"
        assert semantic_condition("0 9 * * *") == ""
        assert semantic_condition("") == ""


class TestCooldownElapsed:
    def test_elapsed_rules(self):
        now = 1_000_000.0
        assert cooldown_elapsed(0, 3600, now)  # never run
        assert not cooldown_elapsed(now - 10, 3600, now)
        assert cooldown_elapsed(now - 3600, 3600, now)
        assert cooldown_elapsed(now - 100, 0, now)  # no cooldown configured
