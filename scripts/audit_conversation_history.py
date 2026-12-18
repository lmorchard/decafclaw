#!/usr/bin/env python3
"""Read-only audit of conversation history and tool usage telemetry (#2303).

Reproduces, repeatably, the empirical audit behind the bundled specialist
agent profiles in ``src/decafclaw/agents/``:

* per-conversation archives (``sessions/{conv_id}/archive.jsonl`` with the
  legacy ``conversations/{conv_id}/`` fallback) — message counts, the
  activated-skills sidecar (``skills.json``), and context-rent diagnostics
  (``context.json`` token estimates per source);
* ``workspace/tool_usage.jsonl`` — per-tool call counts and error rates,
  plus pure tool-footprint clusters: conversations whose entire tool usage
  is one identical tool set are specialist candidates (scoping a
  specialist to that set cuts fixed prefix rent).

The audit also answers the #2491 roster-expansion gate question: did the
specialist composer actually cut fixed prefix rent on this instance? The
profiled-vs-generic comparison splits conversations by their
``agent_profile.json`` binding sidecar (#2300), compares per-call prefix
rent between profiled runs and generic children, projects monthly savings
at a configurable call volume, and prints an explicit GO/NO-GO verdict.
With no profiled runs recorded it fails closed (NO-GO) — the gate that
blocks roster expansion until profiled children produce measured rent.

The audit never writes: it only reads the data directory and prints a
Markdown report. ``--json`` prints machine-readable findings instead.

Usage:
    uv run python scripts/audit_conversation_history.py
    uv run python scripts/audit_conversation_history.py --json
    uv run python scripts/audit_conversation_history.py --top 30
    uv run python scripts/audit_conversation_history.py --schedule meta-ingest --since 2026-12-01
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from decafclaw.archive import read_archive_file
from decafclaw.conversation_paths import iter_conversation_dirs
from decafclaw.persistence import read_agent_profile_binding
from decafclaw.tool_telemetry import aggregate, known_tool_names, load_records

#: Context sources that make up the per-call fixed prefix rent: the system
#: prompt, tool schemas, activated skill bodies, and (specialist turns) the
#: agent profile body. Everything else (history, user message, retrieved
#: facts) varies per turn and is not "rent".
PREFIX_SOURCES = ("system_prompt", "tools", "activated_skills", "agent_profile")

#: A tool is an error hotspot when it has at least this many calls and at
#: least this error rate.
HOTSPOT_MIN_CALLS = 5
HOTSPOT_MIN_ERROR_RATE = 0.25

#: #2491 gate: the profiled-vs-generic median rent drop must reach this
#: fraction of the generic median (0.5 = "at least half the rent is gone")
#: for a GO verdict. The epic's scoping claim is 85–90%; half of that is
#: still far above what a broken composer (tool filter not applying, so the
#: profiled child pays full rent) could produce.
GO_REDUCTION_THRESHOLD = 0.5

#: Default assumed monthly child-call volume for the savings projection
#: (~300 invocations/month on the meta-ingest harness, #2491).
DEFAULT_CALLS_PER_MONTH = 300


@dataclass
class ConversationAudit:
    """One conversation's audit slice, assembled from its sidecars."""

    conv_id: str
    is_child: bool
    message_count: int = 0
    tool_call_count: int = 0
    activated_skills: list[str] = field(default_factory=list)
    # Per-source estimated tokens from context.json; empty when the sidecar
    # is absent (None-able prefix_tokens distinguishes "no diagnostics"
    # from "diagnostics with no prefix sources").
    source_tokens: dict[str, int] = field(default_factory=dict)
    # Specialist profile name from the agent_profile.json binding sidecar
    # (#2300); "" when the conversation has no binding (generic).
    agent_profile: str = ""
    # ISO timestamp of the context.json diagnostics (latest compose), for
    # time-window filtering; "" when the sidecar carries none.
    context_timestamp: str = ""

    @property
    def prefix_tokens(self) -> int | None:
        """Fixed-prefix rent estimate, or None without a context.json sidecar."""
        if not self.source_tokens:
            return None
        return sum(tokens for name, tokens in self.source_tokens.items() if name in PREFIX_SOURCES)


@dataclass
class FootprintCluster:
    """Conversations whose tool usage is exactly one identical tool set."""

    tools: tuple[str, ...]
    conversation_ids: list[str]
    calls: int
    errors: int

    @property
    def error_rate(self) -> float:
        return self.errors / self.calls if self.calls else 0.0


def _read_json_sidecar(path: Path) -> object | None:
    """Parse a JSON sidecar, returning None when absent or corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def scan_conversations(config) -> list[ConversationAudit]:
    """Walk every conversation directory and assemble its audit slice.

    Read-only: archives are counted, skills/context sidecars are parsed,
    nothing is written. Corrupt archive lines are skipped (the shared
    reader logs and continues), so one bad line cannot abort the audit.
    """
    audits: list[ConversationAudit] = []
    for conv_id, conv_dir in iter_conversation_dirs(config):
        archive = conv_dir / "archive.jsonl"
        # Count messages via the shared reader so corrupt-line handling and
        # wake normalization match every other reader in the project.
        message_rows: list[dict] = []
        if archive.exists():
            try:
                message_rows = read_archive_file(archive)
            except OSError as exc:
                print(f"warning: cannot read {archive}: {exc}", file=sys.stderr)
        tool_calls = sum(1 for m in message_rows if m.get("role") == "tool")

        skills_raw = _read_json_sidecar(conv_dir / "skills.json")
        skills: list[str] = []
        if isinstance(skills_raw, dict):
            skills = sorted(str(name) for name in skills_raw)
        elif isinstance(skills_raw, list):
            skills = sorted(str(name) for name in skills_raw)

        source_tokens: dict[str, int] = {}
        context_timestamp = ""
        context_raw = _read_json_sidecar(conv_dir / "context.json")
        if isinstance(context_raw, dict):
            stamp = context_raw.get("timestamp")
            if isinstance(stamp, str):
                context_timestamp = stamp
            sources = context_raw.get("sources")
            if isinstance(sources, list):
                for entry in sources:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("source", ""))
                    try:
                        tokens = int(entry.get("tokens_estimated", 0))
                    except (TypeError, ValueError):
                        tokens = 0
                    if name:
                        source_tokens[name] = source_tokens.get(name, 0) + tokens

        # The binding sidecar (#2300) is the authoritative profile marker;
        # the conv-id child marker stays as the fallback classifier.
        binding = read_agent_profile_binding(config, conv_id)
        agent_profile = binding.agent_profile if binding is not None else ""
        is_child = "--child-" in conv_id or (binding is not None and binding.is_child)

        audits.append(
            ConversationAudit(
                conv_id=conv_id,
                is_child=is_child,
                message_count=len(message_rows),
                tool_call_count=tool_calls,
                activated_skills=skills,
                source_tokens=source_tokens,
                agent_profile=agent_profile,
                context_timestamp=context_timestamp,
            )
        )
    return audits


def footprint_clusters(records: list[dict], *, min_conversations: int = 2) -> list[FootprintCluster]:
    """Group conversations by their exact tool-usage footprint.

    A cluster is "pure" when every conversation in it used exactly the same
    set of tools — the signature of a repeatable task shape and therefore a
    specialist agent candidate. Clusters with fewer than ``min_conversations``
    conversations are noise and dropped. Sorted by call volume, descending.
    """
    per_conv_tools: dict[str, set[str]] = defaultdict(set)
    per_conv_calls: dict[str, int] = defaultdict(int)
    per_conv_errors: dict[str, int] = defaultdict(int)
    for record in records:
        conv_id = str(record.get("conv_id", ""))
        if not conv_id:
            continue
        tool = str(record.get("tool", ""))
        if tool:
            per_conv_tools[conv_id].add(tool)
        per_conv_calls[conv_id] += 1
        if record.get("outcome") == "error":
            per_conv_errors[conv_id] += 1

    by_frozenset: dict[frozenset[str], list[str]] = defaultdict(list)
    for conv_id, tools in per_conv_tools.items():
        if tools:
            by_frozenset[frozenset(tools)].append(conv_id)

    clusters: list[FootprintCluster] = []
    for tools, conv_ids in by_frozenset.items():
        if len(conv_ids) < min_conversations:
            continue
        clusters.append(
            FootprintCluster(
                tools=tuple(sorted(tools)),
                conversation_ids=sorted(conv_ids),
                calls=sum(per_conv_calls[c] for c in conv_ids),
                errors=sum(per_conv_errors[c] for c in conv_ids),
            )
        )
    clusters.sort(key=lambda c: c.calls, reverse=True)
    return clusters


def error_hotspots(
    stats: dict[str, dict], *, min_calls: int = HOTSPOT_MIN_CALLS, min_error_rate: float = HOTSPOT_MIN_ERROR_RATE
) -> list[tuple[str, dict]]:
    """Tools with enough calls to matter and an error rate worth fixing."""
    hot = [(tool, s) for tool, s in stats.items() if s["calls"] >= min_calls and s["error_rate"] >= min_error_rate]
    hot.sort(key=lambda kv: kv[1]["error_rate"], reverse=True)
    return hot


def _summarize_rents(ordered: list[int]) -> dict:
    """count/median/p90/max over a sorted, non-empty list of rent samples."""
    p90_index = min(len(ordered) - 1, int(len(ordered) * 0.9))
    return {
        "count": len(ordered),
        "median": int(statistics.median(ordered)),
        "p90": ordered[p90_index],
        "max": ordered[-1],
    }


def prefix_rent_summary(audits: list[ConversationAudit]) -> dict:
    """Median/max/p90 fixed-prefix rent across conversations with diagnostics."""
    rents = [a.prefix_tokens for a in audits if a.prefix_tokens is not None and a.prefix_tokens > 0]
    if not rents:
        return {"count": 0, "median": 0, "p90": 0, "max": 0}
    return _summarize_rents(sorted(rents))


def _owner_session_id(conv_id: str) -> str:
    """The session that owns a conversation: its parent for children, else itself."""
    return conv_id.split("--child-", 1)[0]


def _parse_timestamp(value: str) -> datetime | None:
    """Parse an ISO timestamp, assuming UTC when it carries no offset."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _filter_audits(
    audits: list[ConversationAudit], *, schedule: str | None = None, since: str | None = None
) -> list[ConversationAudit]:
    """Narrow audits to one schedule's conversations and/or a time window.

    ``schedule`` is a substring match on the owning session id (a child's
    parent conv id, or the conv id itself), so ``--schedule meta-ingest``
    keeps ``schedule-meta-ingest-*`` runs and drops every other schedule.
    ``since`` is an ISO date or datetime; samples whose context.json
    timestamp predates it — or carries none — are dropped, so a window
    never silently admits undated samples.
    """
    since_dt = _parse_timestamp(since) if since else None
    if since and since_dt is None:
        raise ValueError(f"unparseable --since value: {since!r}")
    kept: list[ConversationAudit] = []
    for audit in audits:
        if schedule and schedule not in _owner_session_id(audit.conv_id):
            continue
        if since_dt is not None:
            stamp = _parse_timestamp(audit.context_timestamp) if audit.context_timestamp else None
            if stamp is None or stamp < since_dt:
                continue
        kept.append(audit)
    return kept


def _rent_group(audits: list[ConversationAudit]) -> dict:
    """Rent statistics for one comparison group (profiled or generic)."""
    rents = [a.prefix_tokens for a in audits if a.prefix_tokens is not None and a.prefix_tokens > 0]
    by_source: dict[str, int] = {}
    for source in PREFIX_SOURCES:
        values = sorted(tokens for tokens in (a.source_tokens.get(source, 0) for a in audits) if tokens > 0)
        if values:
            by_source[source] = int(statistics.median(values))
    summary = _summarize_rents(sorted(rents)) if rents else {"count": 0, "median": 0, "p90": 0, "max": 0}
    return {
        "conversations": len(audits),
        "with_diagnostics": summary["count"],
        "median": summary["median"],
        "p90": summary["p90"],
        "max": summary["max"],
        "by_source": by_source,
        "sample_conversations": sorted(a.conv_id for a in audits)[:5],
    }


def profile_rent_comparison(
    audits: list[ConversationAudit],
    *,
    schedule: str | None = None,
    since: str | None = None,
    calls_per_month: int = DEFAULT_CALLS_PER_MONTH,
    go_threshold: float = GO_REDUCTION_THRESHOLD,
) -> dict:
    """Profiled-vs-generic child fixed-prefix rent comparison — the #2491 gate.

    Groups conversations by the ``agent_profile.json`` binding (#2300):
    profiled runs (non-empty ``agent_profile``) versus generic children (no
    binding). Each group's per-call rent comes from the latest
    ``context.json`` compose diagnostics. The verdict fails closed: with no
    profiled runs, or no generic baseline to compare against, or a median
    drop below ``go_threshold``, the answer is NO-GO and roster expansion
    stays blocked.
    """
    filtered = _filter_audits(audits, schedule=schedule, since=since)
    profiled = [a for a in filtered if a.agent_profile]
    generic = [a for a in filtered if not a.agent_profile and a.is_child]
    profiled_stats = _rent_group(profiled)
    generic_stats = _rent_group(generic)

    result: dict = {
        "calls_per_month": calls_per_month,
        "go_threshold": go_threshold,
        "filters": {"schedule": schedule, "since": since},
        "profiled": profiled_stats,
        "generic_children": generic_stats,
        "delta_per_call": None,
        "delta_pct": None,
        "projected_monthly_savings_tokens": 0,
        "verdict": "no-go",
        "verdict_reason": "",
    }

    if profiled_stats["with_diagnostics"] == 0:
        result["verdict_reason"] = (
            "no profiled runs with context.json diagnostics recorded — "
            "roster expansion stays blocked until profiled children produce measured rent"
        )
        return result
    if generic_stats["with_diagnostics"] == 0:
        result["verdict_reason"] = (
            "no generic-child baseline with context.json diagnostics — nothing to compare against"
        )
        return result

    delta = generic_stats["median"] - profiled_stats["median"]
    generic_median = generic_stats["median"]
    delta_pct = (delta / generic_median) if generic_median > 0 else 0.0
    result["delta_per_call"] = delta
    result["delta_pct"] = delta_pct
    result["projected_monthly_savings_tokens"] = max(0, delta) * calls_per_month

    if delta_pct >= go_threshold:
        result["verdict"] = "go"
        result["verdict_reason"] = (
            f"profiled median rent {profiled_stats['median']:,} tokens/call is {delta_pct:.0%} below the "
            f"generic-child median {generic_median:,} (threshold {go_threshold:.0%}); "
            f"projected savings ~{max(0, delta) * calls_per_month:,} tokens/month at {calls_per_month} calls/month"
        )
    else:
        result["verdict_reason"] = (
            f"profiled median rent {profiled_stats['median']:,} tokens/call versus generic-child median "
            f"{generic_median:,} is only {delta_pct:.0%} below it (threshold {go_threshold:.0%}) — "
            f"debug the composer before expanding the roster"
        )
    return result


def skill_activation_summary(audits: list[ConversationAudit]) -> dict:
    """How many conversations ran with activated skills vs cold, and top skills."""
    with_skills = [a for a in audits if a.activated_skills]
    counter: dict[str, int] = defaultdict(int)
    for audit in with_skills:
        for skill in audit.activated_skills:
            counter[skill] += 1
    top = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return {
        "conversations": len(audits),
        "with_skills": len(with_skills),
        "cold": len(audits) - len(with_skills),
        "top_skills": [name for name, _ in top],
    }


def build_findings(
    config,
    *,
    top: int = 20,
    schedule: str | None = None,
    since: str | None = None,
    calls_per_month: int = DEFAULT_CALLS_PER_MONTH,
) -> dict:
    """Assemble the full audit as a JSON-serializable dict."""
    audits = scan_conversations(config)
    records = load_records(config)
    stats = aggregate(records)
    clusters = footprint_clusters(records)
    child_convs = [a for a in audits if a.is_child]
    return {
        "conversations": {
            "total": len(audits),
            "child": len(child_convs),
            "standalone": len(audits) - len(child_convs),
            "messages": sum(a.message_count for a in audits),
            "archived_tool_calls": sum(a.tool_call_count for a in audits),
        },
        "tool_usage": {
            "records": len(records),
            "tools_used": len(stats),
            "top_tools": [
                {"tool": tool, **{k: s[k] for k in ("calls", "unique_convs", "errors", "error_rate")}}
                for tool, s in sorted(stats.items(), key=lambda kv: kv[1]["calls"], reverse=True)[:top]
            ],
            "error_hotspots": [
                {"tool": tool, "calls": s["calls"], "errors": s["errors"], "error_rate": round(s["error_rate"], 3)}
                for tool, s in error_hotspots(stats)
            ],
            "unused_tools": sorted(known_tool_names(config) - set(stats.keys())),
        },
        "footprint_clusters": [
            {
                "tools": list(cluster.tools),
                "conversations": len(cluster.conversation_ids),
                "calls": cluster.calls,
                "errors": cluster.errors,
                "error_rate": round(cluster.error_rate, 3),
                "sample_conversations": cluster.conversation_ids[:5],
            }
            for cluster in clusters[:top]
        ],
        "skill_activation": skill_activation_summary(audits),
        "prefix_rent": prefix_rent_summary(audits),
        "profiled_vs_generic_rent": profile_rent_comparison(
            audits, schedule=schedule, since=since, calls_per_month=calls_per_month
        ),
        "top_prefix_sources": _top_source_totals(audits)[:8],
    }


def _top_source_totals(audits: list[ConversationAudit]) -> list[dict]:
    totals: dict[str, int] = defaultdict(int)
    for audit in audits:
        for name, tokens in audit.source_tokens.items():
            totals[name] += tokens
    return [
        {"source": name, "tokens": tokens}
        for name, tokens in sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    ]


def build_report(
    config,
    *,
    top: int = 20,
    schedule: str | None = None,
    since: str | None = None,
    calls_per_month: int = DEFAULT_CALLS_PER_MONTH,
) -> str:
    """Render the Markdown audit report from :func:`build_findings`."""
    findings = build_findings(config, top=top, schedule=schedule, since=since, calls_per_month=calls_per_month)
    conv = findings["conversations"]
    usage = findings["tool_usage"]
    lines: list[str] = ["# Conversation history & tool usage audit", ""]
    lines.append(
        f"Conversations: {conv['total']} "
        f"({conv['standalone']} standalone, {conv['child']} child) — "
        f"{conv['messages']} archived messages, {conv['archived_tool_calls']} archived tool calls"
    )
    lines.append(f"Telemetry records: {usage['records']} across {usage['tools_used']} tools")
    lines.append("")

    lines.append(f"## Top tools (by calls, top {top})")
    lines.append("")
    if usage["top_tools"]:
        lines.append(f"{'tool':<32} {'calls':>7} {'convs':>6} {'errors':>7} {'err%':>6}")
        lines.append("-" * 66)
        for entry in usage["top_tools"]:
            lines.append(
                f"{entry['tool']:<32} {entry['calls']:>7} {entry['unique_convs']:>6} "
                f"{entry['errors']:>7} {entry['error_rate'] * 100:>5.0f}%"
            )
    else:
        lines.append("(no tool_usage.jsonl records)")
    lines.append("")

    lines.append("## Error hotspots")
    lines.append(f"(tools with >= {HOTSPOT_MIN_CALLS} calls and >= {HOTSPOT_MIN_ERROR_RATE:.0%} error rate)")
    lines.append("")
    if usage["error_hotspots"]:
        for entry in usage["error_hotspots"]:
            lines.append(f"- `{entry['tool']}` — {entry['errors']}/{entry['calls']} errors ({entry['error_rate']:.0%})")
    else:
        lines.append("(none)")
    lines.append("")

    lines.append("## Unused tools — consolidation candidates")
    lines.append("(core + skill tools never called; MCP tools not covered offline)")
    lines.append("")
    if usage["unused_tools"]:
        for name in usage["unused_tools"]:
            lines.append(f"- {name}")
    else:
        lines.append("(none)")
    lines.append("")

    lines.append("## Footprint clusters — specialist agent candidates")
    lines.append("(conversations sharing an identical tool set; scoping to a cluster's tools cuts prefix rent)")
    lines.append("")
    if findings["footprint_clusters"]:
        for cluster in findings["footprint_clusters"]:
            tools = ", ".join(f"`{t}`" for t in cluster["tools"])
            lines.append(
                f"- **{cluster['conversations']} convs / {cluster['calls']} calls** "
                f"({cluster['errors']} errors, {cluster['error_rate']:.0%}): {tools}"
            )
            if cluster["sample_conversations"]:
                lines.append(f"  - sample: {', '.join(cluster['sample_conversations'])}")
    else:
        lines.append("(none — need >= 2 conversations per identical footprint)")
    lines.append("")

    skills = findings["skill_activation"]
    lines.append("## Skill activation")
    lines.append("")
    lines.append(
        f"{skills['with_skills']} of {skills['conversations']} conversations activated skills "
        f"({skills['cold']} ran cold)"
    )
    if skills["top_skills"]:
        lines.append(f"Top skills: {', '.join(f'`{name}`' for name in skills['top_skills'])}")
    lines.append("")

    rent = findings["prefix_rent"]
    lines.append("## Fixed-prefix rent (context.json estimates)")
    lines.append("")
    if rent["count"]:
        lines.append(
            f"Median {rent['median']:,} tokens — p90 {rent['p90']:,} — max {rent['max']:,} "
            f"across {rent['count']} conversations with diagnostics"
        )
    else:
        lines.append("(no context.json diagnostics found)")
    if findings["top_prefix_sources"]:
        lines.append("")
        lines.append("Token totals by source:")
        for entry in findings["top_prefix_sources"]:
            marker = " *(prefix)*" if entry["source"] in PREFIX_SOURCES else ""
            lines.append(f"- `{entry['source']}`: {entry['tokens']:,}{marker}")
    lines.append("")

    lines.extend(_render_comparison(findings["profiled_vs_generic_rent"]))
    return "\n".join(lines)


def _render_comparison(comparison: dict) -> list[str]:
    """Markdown rendering of the profiled-vs-generic rent comparison (#2491)."""
    lines: list[str] = ["## Profiled vs generic child prefix rent (#2491 gate)", ""]
    lines.append(
        "(samples are each conversation's latest context.json compose diagnostics; "
        "groups split by the agent_profile.json binding sidecar)"
    )
    lines.append("")
    for label, key in (("Profiled runs", "profiled"), ("Generic children", "generic_children")):
        group = comparison[key]
        lines.append(
            f"**{label}**: {group['conversations']} conversations, {group['with_diagnostics']} with diagnostics"
        )
        if group["with_diagnostics"]:
            lines.append(f"  - median {group['median']:,} tokens/call — p90 {group['p90']:,} — max {group['max']:,}")
            if group["by_source"]:
                sources = ", ".join(f"`{name}`: {tokens:,}" for name, tokens in sorted(group["by_source"].items()))
                lines.append(f"  - median by source: {sources}")
        if group["sample_conversations"]:
            lines.append(f"  - sample: {', '.join(group['sample_conversations'])}")
    lines.append("")
    if comparison["delta_per_call"] is not None:
        lines.append(
            f"Delta per call: {comparison['delta_per_call']:,} tokens "
            f"({comparison['delta_pct']:.0%} below generic); "
            f"projected savings ~{comparison['projected_monthly_savings_tokens']:,} tokens/month "
            f"at {comparison['calls_per_month']} calls/month"
        )
        lines.append("")
    verdict = "GO" if comparison["verdict"] == "go" else "NO-GO"
    lines.append(f"Verdict: **{verdict}** — {comparison['verdict_reason']}")
    lines.append("")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--json", action="store_true", help="print machine-readable findings instead of Markdown")
    parser.add_argument("--top", type=int, default=20, help="rows per ranked section (default 20)")
    parser.add_argument(
        "--schedule",
        default=None,
        help="restrict the profiled-vs-generic comparison to conversations whose owning "
        "session id contains this substring (e.g. --schedule meta-ingest)",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="ISO date or datetime; comparison samples whose context.json timestamp "
        "predates it (or carries none) are dropped",
    )
    parser.add_argument(
        "--calls-per-month",
        type=int,
        default=DEFAULT_CALLS_PER_MONTH,
        help=f"assumed monthly child-call volume for the savings projection (default {DEFAULT_CALLS_PER_MONTH})",
    )
    args = parser.parse_args()

    from decafclaw.config import load_config

    config = load_config()
    kwargs = {
        "top": args.top,
        "schedule": args.schedule,
        "since": args.since,
        "calls_per_month": args.calls_per_month,
    }
    if args.json:
        print(json.dumps(build_findings(config, **kwargs), indent=2))
    else:
        print(build_report(config, **kwargs))


if __name__ == "__main__":
    main()
