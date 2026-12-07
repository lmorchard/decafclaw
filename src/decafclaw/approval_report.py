"""Approval counters over the audit log (#1641 Phase 0).

The approval pipeline publishes ``approval_decision`` and ``approval_human``
events; the audit-log subscriber writes them to ``audit.jsonl``. This module
turns that JSONL into the small surface the design needs to measure a change
before trusting it: prompts per period, judge decline rate, human approval
rate, a per-tier breakdown, and — joined on the per-invocation ``call_id``
(#2209) — a calibration view that compares machine verdicts against human
answers per tool, tier, and rule.

Usage::

    decafclaw approvals report [--days 7] [--json] [--path FILE]
    decafclaw approvals calibration [--days 7] [--json] [--path FILE]
"""

import argparse
import json
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path


def audit_file_paths(path: Path, backups: int = 0) -> list[Path]:
    """The audit log plus its rotation backups, existing only."""
    candidates = [path]
    candidates.extend(path.with_name(f"{path.name}.{index}") for index in range(1, max(0, backups) + 1))
    return [candidate for candidate in candidates if candidate.exists()]


def load_records(paths: list[Path]) -> list[dict]:
    """Parse approval records, skipping malformed lines and other events."""
    records: list[dict] = []
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("event") in ("approval_decision", "approval_human"):
                records.append(record)
    return records


def _timestamp(record: dict) -> datetime | None:
    raw = record.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def summarize(records: list[dict], *, days: int = 7, now: datetime | None = None) -> dict:
    """Count prompts, verdicts, and tiers inside the trailing window."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(0, days))
    decisions: list[dict] = []
    human: list[dict] = []
    for record in records:
        stamp = _timestamp(record)
        if stamp is None or stamp < cutoff:
            continue
        if record.get("event") == "approval_decision":
            decisions.append(record)
        else:
            human.append(record)

    approved = sum(1 for record in human if record.get("approved") is True)
    denied = len(human) - approved
    judge_allowed = sum(1 for record in decisions if record.get("tier") == "aux_allow")
    judge_declined = sum(1 for record in decisions if record.get("tier") == "aux_decline")
    judge_total = judge_allowed + judge_declined

    by_tier: Counter = Counter(str(record.get("tier") or "") for record in decisions)
    human_by_tier: Counter = Counter(str(record.get("tier") or "") for record in human)
    by_decision: Counter = Counter(str(record.get("decision") or "") for record in decisions)

    def rate(numerator: int, denominator: int) -> float | None:
        return round(numerator / denominator, 4) if denominator else None

    return {
        "window_days": days,
        "human_prompts": len(human),
        "human_approved": approved,
        "human_denied": denied,
        "human_approval_rate": rate(approved, len(human)),
        "judge_allowed": judge_allowed,
        "judge_declined": judge_declined,
        "judge_decline_rate": rate(judge_declined, judge_total),
        "read_only_auto_approved": by_tier.get("read_only", 0),
        "activity_new_prompts": by_tier.get("activity_new", 0),
        "decisions": len(decisions),
        "by_tier": dict(sorted(by_tier.items())),
        "human_by_tier": dict(sorted(human_by_tier.items())),
        "by_decision": dict(sorted(by_decision.items())),
    }


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


# Machine decisions that constitute a refusal (#2209). ``prompt``/``defer``/
# ``redirect`` mean the machine asked or stepped aside, so there is no stance
# to disagree with.
_MACHINE_DENIALS = frozenset({"decline", "deny", "block"})


def _record_call_id(record: dict) -> str:
    """The join key of an approval record (#2209).

    Publishers attach ``call_id`` explicitly; ``Context.publish`` also stamps
    ``tool_call_id`` automatically, which older records may carry instead.
    """
    call_id = record.get("call_id") or record.get("tool_call_id") or ""
    return str(call_id).strip()


def _machine_stance(decision_records: list[dict]) -> str:
    """The machine's stance on one call: ``allow``, ``deny``, or ``prompt``."""
    decisions = [str(record.get("decision") or "") for record in decision_records]
    if "allow" in decisions:
        return "allow"
    if any(decision in _MACHINE_DENIALS for decision in decisions):
        return "deny"
    return "prompt"


def _first_field(records: list[dict], *fields: str) -> str:
    for record in records:
        for field in fields:
            value = str(record.get(field) or "")
            if value:
                return value
    return ""


def calibrate(records: list[dict], *, days: int = 7, now: datetime | None = None) -> dict:
    """Join machine verdicts to human verdicts by ``call_id`` (#2209).

    A joined pair is one tool call that carries both an ``approval_decision``
    and an ``approval_human`` record. Per (tool, tier, rule) it reports
    proposal volume, the machine stance breakdown, the human verdict
    breakdown, the disagreement rate (the machine refused and the human
    approved anyway — the false-positive signal — or allowed and the human
    denied), and the median human latency. Human prompts that never joined a
    machine verdict are counted separately so coverage stays visible.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(0, days))
    decisions: dict[str, list[dict]] = {}
    humans: dict[str, list[dict]] = {}
    human_prompts = 0
    unjoined_human = 0
    for record in records:
        stamp = _timestamp(record)
        if stamp is None or stamp < cutoff:
            continue
        if record.get("event") == "approval_decision":
            call_id = _record_call_id(record)
            if call_id:
                decisions.setdefault(call_id, []).append(record)
            continue
        human_prompts += 1
        call_id = _record_call_id(record)
        if call_id:
            humans.setdefault(call_id, []).append(record)
        else:
            unjoined_human += 1

    groups: dict[tuple[str, str, str], dict] = {}
    joined = 0
    disagreements = 0
    for call_id, human_records in humans.items():
        machine_records = decisions.get(call_id)
        if not machine_records:
            # A prompt no machine verdict ever accompanied (or no join key):
            # counted, not guessed at.
            unjoined_human += 1
            continue
        joined += 1
        human = human_records[0]
        stance = _machine_stance(machine_records)
        approved = human.get("approved") is True
        disagree = (stance == "deny" and approved) or (stance == "allow" and not approved)
        if disagree:
            disagreements += 1
        tool = str(human.get("tool") or _first_field(machine_records, "tool"))
        tier = str(human.get("tier") or _first_field(machine_records, "tier"))
        rule = _first_field(machine_records, "rule", "reason")
        group = groups.setdefault(
            (tool, tier, rule),
            {
                "tool": tool,
                "tier": tier,
                "rule": rule,
                "proposals": 0,
                "machine_allow": 0,
                "machine_deny": 0,
                "machine_prompt": 0,
                "human_approved": 0,
                "human_denied": 0,
                "disagreements": 0,
                "latencies": [],
            },
        )
        group["proposals"] += 1
        group[f"machine_{stance}"] += 1
        group["human_approved" if approved else "human_denied"] += 1
        if disagree:
            group["disagreements"] += 1
        latency = human.get("latency_ms")
        if isinstance(latency, (int, float)) and latency >= 0:
            group["latencies"].append(float(latency))

    calibrated_groups = []
    for group in groups.values():
        latencies = group.pop("latencies")
        group["disagreement_rate"] = (
            round(group["disagreements"] / group["proposals"], 4) if group["proposals"] else None
        )
        group["median_latency_ms"] = int(statistics.median(latencies)) if latencies else None
        calibrated_groups.append(group)
    calibrated_groups.sort(key=lambda g: (-g["proposals"], g["tool"], g["tier"], g["rule"]))

    return {
        "window_days": days,
        "human_prompts": human_prompts,
        "joined_pairs": joined,
        "unjoined_human_prompts": unjoined_human,
        "disagreements": disagreements,
        "groups": calibrated_groups,
    }


def _shorten(text: str, limit: int = 60) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_calibration(summary: dict, paths: list[Path]) -> str:
    lines = [
        f"Approval calibration — last {summary['window_days']} days",
        "audit: " + ", ".join(str(path) for path in paths),
        "",
        f"human prompts:  {summary['human_prompts']}",
        f"joined pairs:   {summary['joined_pairs']} (machine verdict + human answer on one call_id)",
        f"unjoined:       {summary['unjoined_human_prompts']} (no join key, or no machine verdict)",
        f"disagreements:  {summary['disagreements']}",
        "",
        "per (tool, tier, rule):",
    ]
    if not summary["groups"]:
        lines.append("  (no joined verdicts)")
    for group in summary["groups"]:
        latency = "n/a" if group["median_latency_ms"] is None else f"{group['median_latency_ms']}ms"
        lines.append(
            f"  {group['tool'] or '(none)'} | {group['tier'] or '(none)'} | {_shorten(group['rule']) or '(none)'}"
            f" — proposals {group['proposals']}"
            f" (machine {group['machine_allow']} allow/{group['machine_deny']} deny/{group['machine_prompt']} prompt;"
            f" human {group['human_approved']} approved/{group['human_denied']} denied)"
            f" — disagreement {_percent(group['disagreement_rate'])}, median latency {latency}"
        )
    return "\n".join(lines)


def format_text(summary: dict, paths: list[Path]) -> str:
    lines = [
        f"Approval report — last {summary['window_days']} days",
        "audit: " + ", ".join(str(path) for path in paths),
        "",
        f"human prompts:  {summary['human_prompts']}",
        f"  approved:     {summary['human_approved']} ({_percent(summary['human_approval_rate'])})",
        f"  denied:       {summary['human_denied']}",
        f"judge allowed:  {summary['judge_allowed']}",
        f"judge declined: {summary['judge_declined']} ({_percent(summary['judge_decline_rate'])})",
        f"read-only auto: {summary['read_only_auto_approved']}",
        f"new activity:   {summary['activity_new_prompts']}",
        "",
        "by tier:",
    ]
    for tier, count in summary["by_tier"].items():
        lines.append(f"  {tier or '(none)':<28} {count}")
    if not summary["by_tier"]:
        lines.append("  (no decisions)")
    lines.append("")
    lines.append("by decision:")
    for decision, count in summary["by_decision"].items():
        lines.append(f"  {decision or '(none)':<28} {count}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="decafclaw approvals")
    subparsers = parser.add_subparsers(dest="command", required=True)
    report = subparsers.add_parser("report", help="show approval counters from the audit log")
    report.add_argument("--days", type=int, default=7)
    report.add_argument("--json", action="store_true")
    report.add_argument("--path", default="", help="audit log path (default: the resolved config)")

    calibration = subparsers.add_parser(
        "calibration",
        help="join machine verdicts to human verdicts by call_id (#2209)",
    )
    calibration.add_argument("--days", type=int, default=7)
    calibration.add_argument("--json", action="store_true")
    calibration.add_argument("--path", default="", help="audit log path (default: the resolved config)")

    replay = subparsers.add_parser(
        "replay", help="replay archived shell commands through the current decision pipeline (dry run)"
    )
    replay.add_argument("--root", default="", help="agent data dir or workspace dir (default: the resolved config)")
    replay.add_argument("--limit", type=int, default=200, help="conversations to sample (default 200)")
    replay.add_argument("--all", action="store_true", help="replay every archive instead of sampling")
    replay.add_argument("--seed", type=int, default=0, help="sampling seed (default 0)")
    replay.add_argument("--json", action="store_true")
    replay.add_argument(
        "--workspace",
        default="",
        help="workspace path the archived commands ran in (default: the replay root)",
    )
    replay.add_argument("--activity-window", type=int, default=None)
    replay.add_argument("--no-read-only", action="store_true", help="disable the read-only tier for the replay")
    replay.add_argument("--aux-enabled", choices=["auto", "on", "off"], default="auto")
    replay.add_argument(
        "--check-denials", action="store_true", help="exit 1 when an archived human denial would be silently allowed"
    )
    replay.add_argument("--show-denials", action="store_true", help="list every archived human denial")
    replay.add_argument("--denials-out", default="", help="write the denial report as JSON to this path")
    args = parser.parse_args(argv)

    if args.command == "replay":
        from .approval_replay import run_cli

        return run_cli(args)

    if args.path:
        paths = [Path(args.path)]
    else:
        from .config import load_config

        config = load_config()
        paths = audit_file_paths(config.workspace_path / config.audit_log.path, config.audit_log.max_backups)

    records = load_records(paths)
    if args.command == "calibration":
        calibration_summary = calibrate(records, days=args.days)
        if args.json:
            print(json.dumps(calibration_summary, indent=2))
        else:
            print(format_calibration(calibration_summary, paths))
        return 0

    summary = summarize(records, days=args.days)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(format_text(summary, paths))
    return 0
