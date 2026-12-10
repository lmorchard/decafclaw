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

The audit never writes: it only reads the data directory and prints a
Markdown report. ``--json`` prints machine-readable findings instead.

Usage:
    uv run python scripts/audit_conversation_history.py
    uv run python scripts/audit_conversation_history.py --json
    uv run python scripts/audit_conversation_history.py --top 30
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from decafclaw.archive import read_archive_file
from decafclaw.conversation_paths import iter_conversation_dirs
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
        context_raw = _read_json_sidecar(conv_dir / "context.json")
        if isinstance(context_raw, dict):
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

        audits.append(
            ConversationAudit(
                conv_id=conv_id,
                is_child="--child-" in conv_id,
                message_count=len(message_rows),
                tool_call_count=tool_calls,
                activated_skills=skills,
                source_tokens=source_tokens,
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


def prefix_rent_summary(audits: list[ConversationAudit]) -> dict:
    """Median/max/p90 fixed-prefix rent across conversations with diagnostics."""
    rents = [a.prefix_tokens for a in audits if a.prefix_tokens is not None and a.prefix_tokens > 0]
    if not rents:
        return {"count": 0, "median": 0, "p90": 0, "max": 0}
    ordered = sorted(rents)
    p90_index = min(len(ordered) - 1, int(len(ordered) * 0.9))
    return {
        "count": len(ordered),
        "median": int(statistics.median(ordered)),
        "p90": ordered[p90_index],
        "max": ordered[-1],
    }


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


def build_findings(config, *, top: int = 20) -> dict:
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


def build_report(config, *, top: int = 20) -> str:
    """Render the Markdown audit report from :func:`build_findings`."""
    findings = build_findings(config, top=top)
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
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--json", action="store_true", help="print machine-readable findings instead of Markdown")
    parser.add_argument("--top", type=int, default=20, help="rows per ranked section (default 20)")
    args = parser.parse_args()

    from decafclaw.config import load_config

    config = load_config()
    if args.json:
        print(json.dumps(build_findings(config, top=args.top), indent=2))
    else:
        print(build_report(config, top=args.top))


if __name__ == "__main__":
    main()
