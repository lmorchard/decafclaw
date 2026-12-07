"""Approval telemetry in the audit log and the report counter surface (#1641)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw.approval_report import (
    audit_file_paths,
    calibrate,
    format_calibration,
    format_text,
    load_records,
    summarize,
)
from decafclaw.audit_log import make_audit_log_subscriber
from decafclaw.events import EventBus

pytestmark = pytest.mark.asyncio


def _config(tmp_path: Path):
    return type(
        "Config",
        (),
        {
            "workspace_path": tmp_path,
            "audit_log": type(
                "AuditLogConfig",
                (),
                {
                    "enabled": True,
                    "path": "audit.jsonl",
                    "max_size_bytes": 1024 * 1024,
                    "max_backups": 3,
                },
            )(),
        },
    )()


def _decision(tier: str, decision: str = "allow", *, days_ago: float = 0, **extra) -> dict:
    record = {
        "event": "approval_decision",
        "timestamp": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
        "tier": tier,
        "decision": decision,
        "activity": "decafclaw",
        "activity_established": True,
    }
    record.update(extra)
    return record


def _human(approved: bool, *, days_ago: float = 0, **extra) -> dict:
    record = {
        "event": "approval_human",
        "timestamp": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
        "approved": approved,
        "latency_ms": 1200,
    }
    record.update(extra)
    return record


async def test_audit_log_records_approval_events(tmp_path):
    bus = EventBus()
    bus.subscribe(make_audit_log_subscriber(_config(tmp_path)))

    await bus.publish(
        {
            "type": "approval_decision",
            "conv_id": "conv-1",
            "command": "make deploy",
            "cwd": "/workspace/homelab",
            "decision": "prompt",
            "tier": "activity_new",
            "reason": "first `homelab` command in this conversation",
            "activity": "homelab",
            "activity_established": False,
        }
    )
    await bus.publish(
        {
            "type": "approval_human",
            "conv_id": "conv-1",
            "command": "make deploy",
            "approved": True,
            "latency_ms": 800,
            "tier": "activity_new",
            "activity": "homelab",
            "activity_established": False,
        }
    )

    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert [record["event"] for record in records] == ["approval_decision", "approval_human"]
    decision, human = records
    assert decision["tier"] == "activity_new"
    assert decision["activity"] == "homelab"
    assert decision["activity_established"] is False
    assert decision["conv_id"] == "conv-1"
    assert human["approved"] is True
    assert human["latency_ms"] == 800


async def test_summarize_counts_prompts_rates_and_tiers():
    records = [
        _decision("aux_allow"),
        _decision("aux_allow"),
        _decision("aux_decline", decision="decline"),
        _decision("read_only"),
        _decision("activity_new", decision="prompt"),
        _human(True),
        _human(True),
        _human(False),
    ]

    summary = summarize(records, days=7)

    assert summary["human_prompts"] == 3
    assert summary["human_approved"] == 2
    assert summary["human_denied"] == 1
    assert summary["human_approval_rate"] == pytest.approx(0.6667)
    assert summary["judge_allowed"] == 2
    assert summary["judge_declined"] == 1
    assert summary["judge_decline_rate"] == pytest.approx(0.3333)
    assert summary["read_only_auto_approved"] == 1
    assert summary["activity_new_prompts"] == 1
    assert summary["by_tier"]["aux_allow"] == 2


async def test_summarize_windows_out_old_records():
    records = [_decision("aux_allow", days_ago=10), _decision("aux_allow", days_ago=1)]
    summary = summarize(records, days=7)
    assert summary["decisions"] == 1


async def test_summarize_ignores_unparseable_timestamps():
    records = [_decision("aux_allow"), {"event": "approval_decision", "timestamp": "not-a-time"}]
    assert summarize(records, days=7)["decisions"] == 1


async def test_load_records_skips_malformed_lines_and_other_events(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(_decision("aux_allow")),
                "{broken json",
                json.dumps({"event": "tool_call", "tool_name": "shell"}),
                json.dumps(_human(True)),
            ]
        )
    )

    records = load_records([path])
    assert [record["event"] for record in records] == ["approval_decision", "approval_human"]


async def test_audit_file_paths_returns_existing_rotation_backups(tmp_path):
    base = tmp_path / "audit.jsonl"
    base.write_text("")
    (tmp_path / "audit.jsonl.1").write_text("")
    paths = audit_file_paths(base, backups=3)
    assert paths == [base, tmp_path / "audit.jsonl.1"]


async def test_format_text_reports_rates():
    summary = summarize([_decision("aux_allow"), _decision("aux_decline"), _human(True), _human(False)], days=7)
    text = format_text(summary, [Path("/tmp/audit.jsonl")])
    assert "human prompts:  2" in text
    assert "50.0%" in text
    assert "aux_allow" in text


# -- Calibration: joining machine verdicts to human verdicts (#2209) ---------


def _joined_pair(
    call_id: str,
    *,
    tool: str = "shell",
    tier: str = "aux_decline_prompt",
    rule: str = "",
    decision: str = "decline",
    approved: bool = True,
    latency_ms: int = 1000,
    days_ago: float = 0,
) -> list[dict]:
    """One tool call that carries both a machine decision and a human answer."""
    stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    return [
        {
            "event": "approval_decision",
            "timestamp": stamp,
            "call_id": call_id,
            "tool": tool,
            "tier": tier,
            "decision": decision,
            "rule": rule,
        },
        {
            "event": "approval_human",
            "timestamp": stamp,
            "call_id": call_id,
            "tool": tool,
            "tier": tier,
            "approved": approved,
            "latency_ms": latency_ms,
        },
    ]


async def test_audit_log_records_call_id_and_tool_for_join(tmp_path):
    bus = EventBus()
    bus.subscribe(make_audit_log_subscriber(_config(tmp_path)))

    await bus.publish(
        {
            "type": "approval_decision",
            "conv_id": "conv-1",
            "call_id": "call-1",
            "tool": "send_email",
            "command": "email to a@b.c",
            "decision": "prompt",
            "tier": "human_prompt",
            "reason": "not on the allowlist",
        }
    )
    await bus.publish(
        {
            "type": "approval_human",
            "conv_id": "conv-1",
            # Context.publish stamps tool_call_id automatically; the audit
            # record must accept it as the join key when call_id is absent.
            "tool_call_id": "call-1",
            "tool": "send_email",
            "command": "email to a@b.c",
            "approved": True,
            "latency_ms": 900,
        }
    )

    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    decision, human = records
    assert decision["call_id"] == "call-1"
    assert decision["tool"] == "send_email"
    assert human["call_id"] == "call-1"
    assert human["tool"] == "send_email"


async def test_calibration_joins_machine_and_human_by_call_id():
    records = _joined_pair("call-1", decision="decline", approved=True, latency_ms=1000, rule="irreversible")
    summary = calibrate(records, days=7)

    assert summary["human_prompts"] == 1
    assert summary["joined_pairs"] == 1
    assert summary["unjoined_human_prompts"] == 0
    assert summary["disagreements"] == 1

    group = summary["groups"][0]
    assert group["tool"] == "shell"
    assert group["tier"] == "aux_decline_prompt"
    assert group["rule"] == "irreversible"
    assert group["proposals"] == 1
    assert group["machine_deny"] == 1
    assert group["human_approved"] == 1
    assert group["disagreement_rate"] == pytest.approx(1.0)
    assert group["median_latency_ms"] == 1000


async def test_calibration_counts_agreement_without_disagreement():
    records = [
        *_joined_pair("call-1", decision="decline", approved=False),
        *_joined_pair("call-2", decision="prompt", approved=True),
    ]
    summary = calibrate(records, days=7)

    assert summary["joined_pairs"] == 2
    assert summary["disagreements"] == 0
    groups = {(g["tool"], g["tier"]): g for g in summary["groups"]}
    assert groups[("shell", "aux_decline_prompt")]["machine_deny"] == 1
    assert groups[("shell", "aux_decline_prompt")]["disagreement_rate"] == 0.0


async def test_calibration_flags_human_overruling_a_machine_allow():
    records = _joined_pair("call-1", decision="allow", approved=False, latency_ms=500)
    summary = calibrate(records, days=7)
    assert summary["disagreements"] == 1
    assert summary["groups"][0]["human_denied"] == 1


async def test_calibration_groups_per_tool_tier_rule_with_median_latency():
    records = [
        *_joined_pair("call-1", rule="irreversible", latency_ms=100),
        *_joined_pair("call-2", rule="irreversible", latency_ms=300),
        *_joined_pair("call-3", rule="irreversible", latency_ms=500),
        *_joined_pair("call-4", tool="send_email", tier="", rule="", decision="prompt", approved=True, latency_ms=700),
    ]
    summary = calibrate(records, days=7)

    assert summary["human_prompts"] == 4
    assert summary["joined_pairs"] == 4
    assert summary["groups"][0]["tool"] == "shell"  # most proposals first
    shell_group = next(g for g in summary["groups"] if g["tool"] == "shell")
    assert shell_group["proposals"] == 3
    assert shell_group["median_latency_ms"] == 300
    email_group = next(g for g in summary["groups"] if g["tool"] == "send_email")
    assert email_group["machine_prompt"] == 1
    assert email_group["disagreement_rate"] == 0.0


async def test_calibration_counts_unjoined_human_prompts():
    records = [
        # A decision and a human answer that share no call_id cannot join.
        _decision("aux_decline", decision="decline"),
        _human(True),
        # A human answer keyed to a call the machine never decided on.
        _human(True, call_id="call-orphan"),
    ]
    summary = calibrate(records, days=7)
    assert summary["joined_pairs"] == 0
    assert summary["unjoined_human_prompts"] == 2
    assert summary["groups"] == []


async def test_calibration_windows_out_old_records():
    records = _joined_pair("call-1", days_ago=10)
    summary = calibrate(records, days=7)
    assert summary["joined_pairs"] == 0
    assert summary["human_prompts"] == 0


async def test_format_calibration_reports_join_coverage_and_groups():
    records = _joined_pair("call-1", rule="risk: irreversible", latency_ms=1234)
    text = format_calibration(calibrate(records, days=7), [Path("/tmp/audit.jsonl")])
    assert "joined pairs:   1" in text
    assert "unjoined:       0" in text
    assert "irreversible" in text
    assert "1234ms" in text
    assert "100.0%" in text
