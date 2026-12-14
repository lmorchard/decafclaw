"""Unit tests for the deterministic eval-diagnostics helpers (#528, #531)."""

import json

import pytest

from decafclaw.config import Config
from decafclaw.eval import runner as eval_runner
from decafclaw.eval.diagnostics import (
    CANONICAL_AXES,
    aggregate_by_axis,
    aggregate_wasted_turns,
    audit_wasted_turns,
    build_turn_diagnostics,
    detect_files_cited,
    detect_files_read,
    parse_axes,
    validate_axes,
)
from decafclaw.eval.runner import _build_test_config, run_test


def test_parse_axes_absent_returns_empty():
    assert parse_axes({"name": "x"}) == []


def test_parse_axes_string_form():
    assert parse_axes({"tests": "retrieval"}) == ["retrieval"]


def test_parse_axes_list_form():
    assert parse_axes({"tests": ["routing", "answer_quality"]}) == ["routing", "answer_quality"]


def test_parse_axes_unknown_raises():
    with pytest.raises(ValueError, match="unknown axis"):
        parse_axes({"tests": "smartness"})


def test_parse_axes_unknown_in_list_raises():
    with pytest.raises(ValueError, match="unknown axis"):
        parse_axes({"tests": ["retrieval", "bogus"]})


def test_parse_axes_non_iterable_raises_valueerror():
    with pytest.raises(ValueError):
        parse_axes({"tests": 123})


def test_parse_axes_unhashable_element_raises_valueerror():
    with pytest.raises(ValueError):
        parse_axes({"tests": [{"nested": "dict"}]})


def test_validate_axes_passes_for_valid_cases():
    validate_axes(
        [{"name": "a", "tests": "retrieval"}, {"name": "b", "tests": ["routing", "answer_quality"]}, {"name": "c"}]
    )  # untagged is fine


def test_validate_axes_raises_on_unknown_axis_naming_the_case():
    with pytest.raises(ValueError, match="bad-case"):
        validate_axes([{"name": "ok", "tests": "retrieval"}, {"name": "bad-case", "tests": "smartness"}])


def test_canonical_axes_exact_set():
    assert CANONICAL_AXES == frozenset({"retrieval", "routing", "answer_quality", "workflow_discipline", "compaction"})


def test_aggregate_single_axis_and_untagged():
    cases = [
        {"name": "a", "tests": "retrieval"},
        {"name": "b", "tests": "retrieval"},
        {"name": "c"},  # untagged
    ]
    results = [
        {"name": "a", "status": "pass"},
        {"name": "b", "status": "fail"},
        {"name": "c", "status": "pass"},
    ]
    agg = aggregate_by_axis(results, cases)
    assert agg["retrieval"] == {"total": 2, "passed": 1, "failed": 1, "pass_rate": 0.5}
    assert agg["untagged"] == {"total": 1, "passed": 1, "failed": 0, "pass_rate": 1.0}


def test_aggregate_multi_axis_double_counts():
    cases = [{"name": "a", "tests": ["routing", "answer_quality"]}]
    results = [{"name": "a", "status": "pass"}]
    agg = aggregate_by_axis(results, cases)
    assert agg["routing"]["total"] == 1
    assert agg["answer_quality"]["total"] == 1


def test_aggregate_empty_axis_absent():
    agg = aggregate_by_axis([{"name": "a", "status": "pass"}], [{"name": "a"}])
    assert "retrieval" not in agg  # only axes actually present appear
    assert agg["untagged"]["passed"] == 1


def test_detect_files_read_maps_args():
    calls = [
        ("vault_read", {"page": "agent/pages/DecafClaw"}),
        ("workspace_read", {"path": "notes/todo.md"}),
        ("conversation_search", {"query": "x"}),  # not a read tool
        ("vault_read", {"page": "agent/pages/DecafClaw"}),  # dup
    ]
    assert detect_files_read(calls) == ["agent/pages/DecafClaw", "notes/todo.md"]


def test_detect_files_read_drops_empty():
    assert detect_files_read([("vault_read", {})]) == []


def test_detect_files_cited_path_and_wiki():
    resp = "See [[Escalation Runbook]]. I read the escalation-runbook page."
    known = ["agent/pages/escalation-runbook.md", "agent/pages/oncall-rotation.md"]
    cited = detect_files_cited(resp, known)
    assert "agent/pages/escalation-runbook.md" in cited  # stem 'escalation-runbook' matched
    assert "Escalation Runbook" in cited  # wiki-mention
    assert "agent/pages/oncall-rotation.md" not in cited  # never mentioned


def test_detect_files_cited_no_false_positive_on_unrelated():
    resp = "I don't have anything on that topic."
    assert detect_files_cited(resp, ["agent/pages/escalation-runbook.md"]) == []


def _sidecar():
    return {
        "total_tokens_estimated": 12000,
        "total_tokens_actual": 11800,
        "context_window_size": 1000000,
        "compaction_threshold": 150000,
        "sources": [
            {"source": "system", "tokens_estimated": 3000, "items_included": 1, "items_truncated": 0, "details": {}},
            {"source": "tools", "tokens_estimated": 2000, "items_included": 8, "items_truncated": 40, "details": {}},
            {
                "source": "retrieved_context",
                "tokens_estimated": 1500,
                "items_included": 3,
                "items_truncated": 0,
                "details": {},
            },
        ],
        "memory_candidates": [
            {
                "file_path": "agent/pages/escalation-runbook.md",
                "composite_score": 0.82,
                "similarity": 0.79,
                "recency": 0.5,
                "importance": 0.9,
            },
        ],
    }


def test_build_turn_diagnostics_full():
    calls = [("vault_read", {"page": "agent/pages/escalation-runbook.md"})]
    resp = "Per the escalation-runbook, Priya is paged first."
    d = build_turn_diagnostics(_sidecar(), calls, resp)
    assert d["tokens_by_section"] == {"system": 3000, "tools": 2000, "retrieved_context": 1500}
    assert d["active_tools"] == 8
    assert d["deferred_tools"] == 40
    assert d["total_tokens_estimated"] == 12000
    assert d["files_read"] == ["agent/pages/escalation-runbook.md"]
    assert "agent/pages/escalation-runbook.md" in d["files_cited"]
    assert d["tool_calls"] == {"names": ["vault_read"], "count": 1}
    assert d["retrieved_candidates"][0]["file_path"] == "agent/pages/escalation-runbook.md"


def test_build_turn_diagnostics_none_sidecar_degrades():
    calls = [("workspace_read", {"path": "notes/x.md"})]
    d = build_turn_diagnostics(None, calls, "read notes/x.md")
    assert d["tokens_by_section"] == {}
    assert d["active_tools"] is None
    assert d["deferred_tools"] is None
    assert d["total_tokens_estimated"] is None
    assert d["retrieved_candidates"] == []
    assert d["files_read"] == ["notes/x.md"]
    assert d["tool_calls"] == {"names": ["workspace_read"], "count": 1}


class _FakeResult:
    def __init__(self, text):
        self.text = text


@pytest.mark.asyncio
async def test_run_test_attaches_diagnostics(tmp_path, monkeypatch):
    # Fake the LLM turn: append a synthetic vault_read call to history, no model.
    async def _fake_turn(ctx, turn_input, history):
        history.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c0",
                        "function": {"name": "vault_read", "arguments": json.dumps({"page": "agent/pages/foo"})},
                    }
                ],
            }
        )
        history.append({"role": "tool", "tool_call_id": "c0", "content": "ok"})
        return _FakeResult("I read agent/pages/foo and here is the answer.")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    monkeypatch.setattr(
        eval_runner,
        "read_context_sidecar",
        lambda config, conv_id: {
            "total_tokens_estimated": 100,
            "sources": [
                {"source": "tools", "tokens_estimated": 10, "items_included": 5, "items_truncated": 20, "details": {}}
            ],
            "memory_candidates": [],
        },
    )

    cfg = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(cfg, {"name": "t", "input": "hi", "expect": {}})

    diag = result["diagnostics"]
    assert diag["files_read"] == ["agent/pages/foo"]
    assert "agent/pages/foo" in diag["files_cited"]
    assert diag["active_tools"] == 5
    assert diag["deferred_tools"] == 20
    assert diag["tool_calls"]["count"] == 1


# --- Wasted-turn audit (#2285) ---


def _call(cid: str, name: str, args: dict) -> dict:
    """Build a synthetic assistant message carrying one tool call."""
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": cid, "function": {"name": name, "arguments": json.dumps(args)}}],
    }


def _tool_msg(cid: str, content: str = "ok") -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": content}


def test_audit_clean_transcript_reports_zero_wasted():
    history = [
        _call("c0", "vault_read", {"page": "agent/pages/a"}),
        _tool_msg("c0"),
        _call("c1", "workspace_read", {"path": "notes/b.md"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 0
    assert audit["total_turns"] == 2
    assert audit["waste_rate"] == 0.0
    assert audit["offending_tools"] == {}
    assert audit["findings"] == []


def test_audit_empty_history():
    audit = audit_wasted_turns([])
    assert audit == {
        "wasted_turns": 0,
        "total_turns": 0,
        "waste_rate": 0.0,
        "offending_tools": {},
        "findings": [],
    }


def test_audit_duplicate_identical_calls_counted():
    history = [
        _call("c0", "vault_read", {"page": "p"}),
        _tool_msg("c0"),
        _call("c1", "vault_read", {"page": "p"}),
        _tool_msg("c1"),
        _call("c2", "vault_read", {"page": "p"}),
        _tool_msg("c2"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 2
    assert audit["total_turns"] == 3
    assert audit["waste_rate"] == round(2 / 3, 4)
    assert audit["offending_tools"] == {"vault_read": 2}
    assert [f["kind"] for f in audit["findings"]] == ["duplicate_call", "duplicate_call"]
    assert all(f["tool"] == "vault_read" for f in audit["findings"])


def test_audit_duplicate_ignores_argument_key_order():
    history = [
        _call("c0", "vault_search", {"query": "x", "limit": 5}),
        _tool_msg("c0"),
        _call("c1", "vault_search", {"limit": 5, "query": "x"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["kind"] == "duplicate_call"


def test_audit_same_tool_different_args_not_wasted():
    history = [
        _call("c0", "vault_read", {"page": "a"}),
        _tool_msg("c0"),
        _call("c1", "vault_read", {"page": "b"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 0
    assert audit["total_turns"] == 2


def test_audit_unparseable_duplicate_args_still_detected():
    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c0", "function": {"name": "t", "arguments": "{not json"}}],
        },
        _tool_msg("c0"),
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "t", "arguments": "{not json"}}],
        },
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["tool"] == "t"


def test_audit_repeated_discovery_setup_flagged():
    history = [
        _call("c0", "activate_skill", {"skill": "x"}),
        _tool_msg("c0"),
        _call("c1", "activate_skill", {"skill": "y"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["kind"] == "repeated_discovery"
    assert audit["findings"][0]["tool"] == "activate_skill"
    assert audit["offending_tools"] == {"activate_skill": 1}


def test_audit_single_discovery_call_not_wasted():
    history = [_call("c0", "activate_skill", {"skill": "x"}), _tool_msg("c0")]
    assert audit_wasted_turns(history)["wasted_turns"] == 0


def test_audit_discovery_tool_set_override():
    history = [
        _call("c0", "web_fetch", {"url": "a"}),
        _tool_msg("c0"),
        _call("c1", "web_fetch", {"url": "b"}),
        _tool_msg("c1"),
    ]
    # Default set does not include web_fetch → no waste.
    assert audit_wasted_turns(history)["wasted_turns"] == 0
    # Override opts web_fetch in → second call is a repeated discovery/setup call.
    audit = audit_wasted_turns(history, discovery_setup_tools=frozenset({"web_fetch"}))
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["kind"] == "repeated_discovery"


def test_audit_error_retry_flagged():
    history = [
        _call("c0", "vault_read", {"page": "p"}),
        _tool_msg("c0", "[error: page not found]"),
        _call("c1", "vault_read", {"page": "q"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["kind"] == "error_retry"
    assert audit["findings"][0]["tool"] == "vault_read"


def test_audit_error_retry_consumed_by_next_call():
    history = [
        _call("c0", "vault_read", {"page": "p"}),
        _tool_msg("c0", "[error: nope]"),
        _call("c1", "vault_read", {"page": "q"}),
        _tool_msg("c1"),
        _call("c2", "vault_read", {"page": "r"}),
        _tool_msg("c2"),
    ]
    audit = audit_wasted_turns(history)
    # Only the retry after the error is flagged; the following distinct call is not.
    assert audit["wasted_turns"] == 1
    assert audit["findings"][0]["kind"] == "error_retry"


def test_audit_duplicate_after_error_counted_once():
    history = [
        _call("c0", "vault_read", {"page": "p"}),
        _tool_msg("c0", "[error: nope]"),
        _call("c1", "vault_read", {"page": "p"}),  # same args, after error
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    # One wasted turn, not two (error-retry takes precedence over duplicate).
    assert audit["wasted_turns"] == 1
    assert len(audit["findings"]) == 1


def test_audit_unattributable_tool_error_ignored():
    history = [
        _call("c0", "vault_read", {"page": "p"}),
        _tool_msg("c0"),
        # Error result whose tool_call_id matches no call in history.
        {"role": "tool", "tool_call_id": "stray", "content": "[error: orphan]"},
        _call("c1", "vault_read", {"page": "q"}),
        _tool_msg("c1"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 0


def test_audit_mixed_patterns_counts_each_rule():
    history = [
        _call("c0", "vault_read", {"page": "a"}),  # first: fine
        _tool_msg("c0"),
        _call("c1", "vault_read", {"page": "a"}),  # duplicate
        _tool_msg("c1"),
        _call("c2", "activate_skill", {"skill": "x"}),  # first discovery: fine
        _tool_msg("c2"),
        _call("c3", "activate_skill", {"skill": "y"}),  # repeated discovery
        _tool_msg("c3"),
        _call("c4", "shell", {"cmd": "ls"}),  # errors, then retried
        _tool_msg("c4", "[error: denied]"),
        _call("c5", "shell", {"cmd": "ls -la"}),  # error_retry
        _tool_msg("c5"),
    ]
    audit = audit_wasted_turns(history)
    assert audit["wasted_turns"] == 3
    assert audit["total_turns"] == 6
    assert audit["offending_tools"] == {"vault_read": 1, "activate_skill": 1, "shell": 1}
    kinds = sorted(f["kind"] for f in audit["findings"])
    assert kinds == ["duplicate_call", "error_retry", "repeated_discovery"]


def test_aggregate_wasted_turns_sums_across_cases():
    audits = [
        {"wasted_turns": 0, "total_turns": 5, "waste_rate": 0.0, "offending_tools": {}, "findings": []},
        {
            "wasted_turns": 2,
            "total_turns": 3,
            "waste_rate": 0.6667,
            "offending_tools": {"vault_read": 2},
            "findings": [],
        },
        None,  # a case whose audit is missing degrades, never raises
    ]
    agg = aggregate_wasted_turns(audits)
    assert agg["wasted_turns"] == 2
    assert agg["total_turns"] == 8
    assert agg["waste_rate"] == 0.25
    assert agg["offending_tools"] == {"vault_read": 2}
    assert agg["cases_audited"] == 2
    assert agg["cases_flagged"] == 1


def test_aggregate_wasted_turns_empty():
    agg = aggregate_wasted_turns([])
    assert agg["wasted_turns"] == 0
    assert agg["total_turns"] == 0
    assert agg["waste_rate"] == 0.0
    assert agg["offending_tools"] == {}
    assert agg["cases_audited"] == 0
    assert agg["cases_flagged"] == 0


@pytest.mark.asyncio
async def test_run_test_attaches_wasted_turn_audit(tmp_path, monkeypatch):
    # Fake the LLM turn: the same vault_read call twice → one wasted turn.
    async def _fake_turn(ctx, turn_input, history):
        history.append(_call("c0", "vault_read", {"page": "agent/pages/foo"}))
        history.append(_tool_msg("c0"))
        history.append(_call("c1", "vault_read", {"page": "agent/pages/foo"}))
        history.append(_tool_msg("c1"))
        return _FakeResult("done")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    monkeypatch.setattr(eval_runner, "read_context_sidecar", lambda config, conv_id: None)

    cfg = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(cfg, {"name": "t", "input": "hi", "expect": {}})

    assert result["status"] == "pass"
    audit = result["wasted_turn_audit"]
    assert audit["wasted_turns"] == 1
    assert audit["total_turns"] == 2
    assert audit["offending_tools"] == {"vault_read": 1}


@pytest.mark.asyncio
async def test_run_test_excludes_seeded_history_from_audit(tmp_path, monkeypatch):
    # Seeded fixture rows that duplicate each other are fixture data, not
    # agent waste — the audit must only see agent-produced messages.
    async def _fake_turn(ctx, turn_input, history):
        history.append(_call("c0", "vault_read", {"page": "fresh"}))
        history.append(_tool_msg("c0"))
        return _FakeResult("done")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    monkeypatch.setattr(eval_runner, "read_context_sidecar", lambda config, conv_id: None)

    seeded = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "s0", "function": {"name": "vault_read", "arguments": json.dumps({"page": "seeded"})}},
                {"id": "s1", "function": {"name": "vault_read", "arguments": json.dumps({"page": "seeded"})}},
            ],
        },
        {"role": "tool", "tool_call_id": "s0", "content": "ok"},
        {"role": "tool", "tool_call_id": "s1", "content": "ok"},
    ]
    case = {"name": "t", "input": "hi", "expect": {}, "setup": {"conversation_history": seeded}}
    cfg = _build_test_config(Config(), case, str(tmp_path))
    result = await run_test(cfg, case)

    assert result["status"] == "pass"
    assert result["wasted_turn_audit"]["wasted_turns"] == 0
    assert result["wasted_turn_audit"]["total_turns"] == 1


@pytest.mark.asyncio
async def test_run_eval_summary_includes_wasted_turn_audit(tmp_path, monkeypatch):
    # Duplicate identical calls in one case; the functional suite still passes
    # and the summary carries the wasted-turn counts alongside.
    async def _fake_turn(ctx, turn_input, history):
        history.append(_call("c0", "vault_read", {"page": "agent/pages/foo"}))
        history.append(_tool_msg("c0"))
        history.append(_call("c1", "vault_read", {"page": "agent/pages/foo"}))
        history.append(_tool_msg("c1"))
        return _FakeResult("done")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    monkeypatch.setattr(eval_runner, "read_context_sidecar", lambda config, conv_id: None)

    cases = [{"name": "dup", "input": "hi", "expect": {}}]
    results, _timestamp, _model = await eval_runner.run_eval(cases, Config())

    assert results["summary"]["passed"] == 1
    agg = results["summary"]["wasted_turn_audit"]
    assert agg["wasted_turns"] == 1
    assert agg["total_turns"] == 2
    assert agg["waste_rate"] == 0.5
    assert agg["offending_tools"] == {"vault_read": 1}
    assert agg["cases_flagged"] == 1
