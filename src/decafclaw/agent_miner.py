"""Periodic conversation miner (#2305).

Turns the one-off #2303 conversation audit into a repeatable, low-cost scan
for NET-NEW specialist agent candidates. Two halves, mirroring the issue
spec:

- **Deterministic pre-pass (this module, zero LLM cost):** stream the
  rolling 30–60 day window (default 45) of ``workspace/tool_usage.jsonl``
  and the per-conversation sidecars (``sessions/*/skills.json``,
  ``sessions/*/context.json``), compute skill co-occurrence pairs
  (guarded against baseline noise per #2525: always-loaded skills never
  pair, recurring schedule wakeups collapse to one entity per schedule,
  a pair must beat its independent expectation, and a pair draft without
  observed tool evidence is withheld), high-call "skill-less"
  interactive session footprint themes, the empirical 90%-coverage
  minimal toolset, and the in-window fixed-prefix rent context, then diff
  against the already-defined ``agents/<name>.md`` profiles so known
  patterns are suppressed and only net-new recurring patterns surface.
  Everything is streaming/bounded-memory so it runs cleanly on a 3 GB VM.
- **LLM synthesis pass (bundled ``agents/agent-miner.md`` profile):** a
  stripped specialist reviews ONLY the condensed aggregation summary this
  module renders (never raw mega-transcripts), names candidate profiles,
  recommends a ``model`` tier (``local-fast`` vs ``frontier``), and drafts
  starter ``agents/<name>.md`` definitions.

Safety: drafts are emitted as artifacts under
``workspace/agent_candidates/<stamp>/`` plus an optional inbox
notification — never auto-installed into ``admin``/``bundled``. The
bundled profile is runnable on demand via ``delegate_task(agent=
"agent-miner")`` and on a low-frequency schedule (a scheduled turn can
delegate to it, or cron can run ``python -m decafclaw.agent_miner``
directly — see docs/agents/profiles.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from .agents import SHELL_TOOL_FAMILY, discover_agents
from .conversation_paths import _is_child_conv_id, iter_conversation_dirs, sidecar_path
from .scheduled_activity import CONV_ID_RE
from .tool_telemetry import iter_records

if TYPE_CHECKING:
    from .agents import AgentProfile

log = logging.getLogger(__name__)

#: The rolling window defaults to the middle of the 30–60 day band the
#: issue specifies; operators widen/narrow it with ``--days``.
DEFAULT_WINDOW_DAYS = 45

#: Bundles whose observed sessions used a shell-family (untyped) tool get one
#: deterministic workflow stub to capture the command step in code.
_UNTYPED_TOOLS = frozenset(SHELL_TOOL_FAMILY)

#: A footprint theme needs at least this many conversations behind it.
MIN_CLUSTER_CONVERSATIONS = 2

#: A skill pair needs at least this many sessions co-activating both.
MIN_COOCCURRENCE_SESSIONS = 3

#: A pair must co-occur at least this many times more often than its
#: independent marginal frequencies predict (#2525). A pair at chance level
#: (lift ≈ 1.0) — like the always-loaded baseline trio in the captured run —
#: is explained by frequency, not task shape.
MIN_PAIR_LIFT = 1.5

#: A skill-less conversation counts toward themes at this call volume.
SKILLESS_MIN_CALLS = 20

#: The empirical minimal toolset covers this share of recorded calls.
COVERAGE_TARGET = 0.9

#: A pattern whose observed error rate reaches this gets a ``frontier``
#: tier hint instead of ``local-fast``.
FRONTIER_ERROR_RATE = 0.2

#: Per-candidate evidence stays bounded: top tools by call count.
EVIDENCE_TOP_TOOLS = 8

#: Sidecar files whose mtimes make up a conversation's recency signal.
_RECENCY_FILES = ("archive.jsonl", "skills.json", "context.json")


def _parse_ts(value: Any) -> datetime | None:
    """Parse an ISO timestamp to aware UTC, or None when absent/unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iter_windowed_records(config, *, since: datetime) -> Iterator[dict]:
    """Yield telemetry records whose timestamp falls in the rolling window.

    Records with a missing or unparseable timestamp are kept — dropping
    unknown-age records would silently hide signal from a window scan
    (fail-open toward more data, never less).
    """
    for record in iter_records(config):
        ts = _parse_ts(record.get("timestamp"))
        if ts is None or ts >= since:
            yield record


@dataclass
class _ConvUsage:
    """One conversation's in-window telemetry totals."""

    calls: int = 0
    errors: int = 0
    tool_counts: Counter[str] = field(default_factory=Counter)
    tool_errors: Counter[str] = field(default_factory=Counter)

    @property
    def tools(self) -> frozenset[str]:
        return frozenset(self.tool_counts)


def _telemetry_index(config, *, since: datetime) -> tuple[dict[str, _ConvUsage], Counter[str], int]:
    """Single streaming pass over the windowed log.

    Returns ``(per-conversation usage, per-tool call totals, record count)``.
    Memory is bounded by distinct conversations/tools in the window, never
    by file size.
    """
    per_conv: dict[str, _ConvUsage] = defaultdict(_ConvUsage)
    tool_totals: Counter[str] = Counter()
    records = 0
    for record in iter_windowed_records(config, since=since):
        records += 1
        tool = str(record.get("tool", ""))
        conv_id = str(record.get("conv_id", ""))
        if conv_id:
            usage = per_conv[conv_id]
            usage.calls += 1
            if tool:
                usage.tool_counts[tool] += 1
            if record.get("outcome") == "error":
                usage.errors += 1
                if tool:
                    usage.tool_errors[tool] += 1
        if tool:
            tool_totals[tool] += 1
    return per_conv, tool_totals, records


def _session_last_activity(conv_dir: Path) -> float:
    """Newest mtime among the conversation's sidecar files (epoch seconds).

    O(1) per conversation and no archive reads — the recency signal a
    window scan needs on a small VM. A restore/migration that resets
    mtimes can skew it; the window is soft (30–60 days), not exact.
    """
    latest = conv_dir.stat().st_mtime
    for name in _RECENCY_FILES:
        try:
            latest = max(latest, (conv_dir / name).stat().st_mtime)
        except OSError:
            continue
    return latest


def _read_json_sidecar(path: Path) -> object | None:
    """Parse a JSON sidecar, returning None when absent or corrupt."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


#: Context sources that make up the per-call fixed prefix rent (#2283/#2303):
#: system prompt, tool schemas, activated skill bodies, and the agent profile
#: body. Everything else varies per turn and is not "rent".
PREFIX_SOURCES = frozenset({"system_prompt", "tools", "activated_skills", "agent_profile"})


def _prefix_tokens(conv_dir: Path) -> int | None:
    """Sum the fixed-prefix source tokens from a ``context.json`` sidecar.

    Returns None when the sidecar is absent or carries no prefix sources —
    "no diagnostics" must stay distinguishable from "diagnostics with zero
    rent".
    """
    data = _read_json_sidecar(conv_dir / "context.json")
    if not isinstance(data, dict):
        return None
    sources = data.get("sources")
    if not isinstance(sources, list):
        return None
    total = 0
    found = False
    for entry in sources:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("source", "")) in PREFIX_SOURCES:
            try:
                total += int(entry.get("tokens_estimated", 0))
                found = True
            except (TypeError, ValueError):
                continue
    return total if found else None


def prefix_rent_summary(sessions: list[SessionSlice]) -> dict[str, int]:
    """Median/p90/max fixed-prefix rent across in-window sessions.

    Context for the synthesis pass: it quantifies the per-call fixed cost a
    scoped specialist cuts (#2303 measured ~38k tokens of prefix rent).
    """
    rents = [s.prefix_tokens for s in sessions if s.prefix_tokens is not None and s.prefix_tokens > 0]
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


@dataclass
class SessionSlice:
    """One in-window conversation's mining slice."""

    conv_id: str
    activated_skills: tuple[str, ...]
    tool_calls: int = 0
    tool_errors: int = 0
    tools: tuple[str, ...] = ()
    #: Exact per-tool call counts for this conversation.
    tool_counts: dict[str, int] = field(default_factory=dict)
    #: Exact per-tool error counts for this conversation.
    tool_error_counts: dict[str, int] = field(default_factory=dict)
    #: A scheduled turn's conversation (``schedule-`` prefix).
    scheduled: bool = False
    #: The schedule's name when ``scheduled`` and the conv_id parses as
    #: ``schedule-{name}-{timestamp}``; None otherwise. Recurring wakeups of
    #: one schedule share a name (#2525).
    schedule_name: str | None = None
    #: Fixed-prefix token estimate from ``context.json``; None without it.
    prefix_tokens: int | None = None


def scan_sessions(config, *, since: datetime, usage: dict[str, _ConvUsage]) -> list[SessionSlice]:
    """In-window conversation slices: activated skills + telemetry totals.

    Read-only: archives are never parsed here (recency comes from sidecar
    mtimes), so one bad archive line cannot abort the scan.
    """
    cutoff = since.timestamp()
    slices: list[SessionSlice] = []
    for conv_id, conv_dir in iter_conversation_dirs(config):
        if _session_last_activity(conv_dir) < cutoff:
            continue
        skills_raw = _read_json_sidecar(sidecar_path(config, conv_id, "skills.json"))
        activated: tuple[str, ...] = ()
        if isinstance(skills_raw, dict):
            activated = tuple(sorted(str(name) for name in skills_raw))
        elif isinstance(skills_raw, list):
            activated = tuple(sorted(str(name) for name in skills_raw))
        conv_usage = usage.get(conv_id)
        scheduled = conv_id.startswith("schedule-")
        schedule_name = None
        if scheduled:
            match = CONV_ID_RE.match(conv_id)
            if match:
                schedule_name = match.group(1)
        slices.append(
            SessionSlice(
                conv_id=conv_id,
                activated_skills=activated,
                tool_calls=conv_usage.calls if conv_usage else 0,
                tool_errors=conv_usage.errors if conv_usage else 0,
                tools=tuple(sorted(conv_usage.tool_counts)) if conv_usage else (),
                tool_counts=dict(conv_usage.tool_counts) if conv_usage else {},
                tool_error_counts=dict(conv_usage.tool_errors) if conv_usage else {},
                scheduled=scheduled,
                schedule_name=schedule_name,
                prefix_tokens=_prefix_tokens(conv_dir),
            )
        )
    return slices


@dataclass
class FootprintCluster:
    """Skill-less interactive conversations sharing one identical tool set."""

    tools: tuple[str, ...]
    tool_calls: Counter[str]
    tool_errors: Counter[str]
    conversation_ids: list[str]
    calls: int
    errors: int
    scheduled_sessions: int = 0

    @property
    def sessions(self) -> int:
        return len(self.conversation_ids)

    @property
    def error_rate(self) -> float:
        return self.errors / self.calls if self.calls else 0.0


def skillless_themes(
    sessions: list[SessionSlice],
    *,
    min_calls: int = SKILLESS_MIN_CALLS,
    min_conversations: int = MIN_CLUSTER_CONVERSATIONS,
    baseline: frozenset[str] = frozenset(),
) -> tuple[list[FootprintCluster], list[SessionSlice]]:
    """Footprint themes among high-call, skill-less INTERACTIVE sessions.

    Returns ``(clusters, solos)``: ``clusters`` are tool footprints shared
    by at least ``min_conversations`` sessions (the repeatable task shapes
    a specialist could own); ``solos`` are single high-call skill-less
    conversations kept as observations for the synthesis pass.

    ``baseline`` holds always-loaded skill names (#2525): a session whose
    skills are all baseline counts as skill-less — those skills ride on
    every ordinary turn and say nothing about the task.
    """
    eligible = [
        s
        for s in sessions
        if not _is_child_conv_id(s.conv_id)
        and all(skill in baseline for skill in s.activated_skills)
        and s.tool_calls >= min_calls
        and s.tools
    ]
    groups: dict[frozenset[str], list[SessionSlice]] = defaultdict(list)
    for session in eligible:
        groups[frozenset(session.tools)].append(session)

    clusters: list[FootprintCluster] = []
    solos: list[SessionSlice] = []
    for tools, group in groups.items():
        if len(group) >= min_conversations:
            tool_calls: Counter[str] = Counter()
            tool_errors: Counter[str] = Counter()
            for session in group:
                tool_calls.update(session.tool_counts)
                tool_errors.update(session.tool_error_counts)
            clusters.append(
                FootprintCluster(
                    tools=tuple(sorted(tools)),
                    tool_calls=tool_calls,
                    tool_errors=tool_errors,
                    conversation_ids=sorted(s.conv_id for s in group),
                    calls=sum(s.tool_calls for s in group),
                    errors=sum(s.tool_errors for s in group),
                    scheduled_sessions=sum(1 for s in group if s.scheduled),
                )
            )
        else:
            solos.extend(group)
    clusters.sort(key=lambda c: (-c.calls, c.tools))
    solos.sort(key=lambda s: -s.tool_calls)
    return clusters, solos[:3]


@dataclass
class CooccurrencePair:
    """Two skills co-activated across at least the threshold's sessions."""

    skills: tuple[str, str]
    session_count: int
    sample_sessions: list[str]
    session_ids: list[str]


def always_loaded_baseline(config) -> frozenset[str]:
    """Names of the always-loaded skills — the per-turn baseline (#2525).

    These activate on every ordinary turn and persist into each
    conversation's ``skills.json``, so they are baseline noise, not task
    signal: excluded from pair generation and from the skill-less test.
    The set mirrors what ``skills.activate_always_loaded`` activates —
    ``always_loaded`` skills outside the workspace tier (discovery strips
    the flag there; the tier check is defense in depth). Reads
    ``config.discovered_skills`` when populated (app runtime) and falls
    back to a fresh discovery for the CLI path, where ``load_config``
    leaves the list empty.
    """
    infos = config.discovered_skills
    if not infos:
        from .skills import discover_skills  # noqa: PLC0415 — same cycle-break pattern as schedule_gaps

        infos = discover_skills(config)
    return frozenset(info.name for info in infos if info.always_loaded and info.trust_tier != "workspace")


def _entity_key(session: SessionSlice) -> str:
    """The counting unit for a session: one schedule counts once, however many wakeups it fires (#2525)."""
    if session.schedule_name:
        return f"schedule:{session.schedule_name}"
    return session.conv_id


def cooccurrence_pairs(
    sessions: list[SessionSlice],
    *,
    min_sessions: int = MIN_COOCCURRENCE_SESSIONS,
    min_lift: float = MIN_PAIR_LIFT,
    baseline: frozenset[str] = frozenset(),
    top: int = 5,
) -> list[CooccurrencePair]:
    """Skill pairs that recur together across sessions, strongest first.

    A pair is the deterministic signature of a repeatable task shape:
    when the same two skills carry N sessions, a specialist pinning both
    (scoped to their tools) is a candidate.

    Three guards keep baseline noise from posing as signal (#2525):
    always-loaded skills (``baseline``) never form pairs; recurring
    schedule wakeups collapse to one entity per schedule name; and a pair
    must beat its independent expectation (``min_lift`` over the marginal
    frequencies) — a pair at chance level is explained by frequency, not
    task shape.
    """
    # One entry per distinct counting entity: its key, its conv ids, and the
    # on-demand skills it activates (union across a schedule's wakeups).
    entity_skills: dict[str, set[str]] = {}
    entity_conv_ids: dict[str, list[str]] = defaultdict(list)
    for session in sessions:
        skills = tuple(s for s in session.activated_skills if s not in baseline)
        if len(skills) < 2:
            continue
        key = _entity_key(session)
        entity_skills.setdefault(key, set()).update(skills)
        entity_conv_ids[key].append(session.conv_id)
    total = len(entity_skills)
    if total == 0:
        return []

    skill_entities: Counter[str] = Counter()
    for skills in entity_skills.values():
        skill_entities.update({skill: 1 for skill in skills})
    pair_entities: dict[tuple[str, str], set[str]] = defaultdict(set)
    for key, skills in entity_skills.items():
        for a, b in combinations(sorted(skills), 2):
            # Sorted key: the pair is order-independent, so (a, b) and
            # (b, a) spellings of one pattern share one counter.
            pair = (a, b) if a <= b else (b, a)
            pair_entities[pair].add(key)

    pairs = []
    for pair, entities in pair_entities.items():
        observed = len(entities)
        if observed < min_sessions:
            continue
        a, b = pair
        expected = total * (skill_entities[a] / total) * (skill_entities[b] / total)
        if expected <= 0 or observed < expected * min_lift:
            continue
        conv_ids = sorted({cid for key in entities for cid in entity_conv_ids[key]})
        pairs.append(
            CooccurrencePair(
                skills=pair,
                session_count=observed,
                sample_sessions=conv_ids[:3],
                session_ids=conv_ids,
            )
        )
    pairs.sort(key=lambda p: (-p.session_count, p.skills))
    return pairs[:top]


def minimal_toolset(tool_totals: Counter[str], *, target: float = COVERAGE_TARGET) -> dict[str, Any]:
    """The smallest tool set covering at least ``target`` of recorded calls.

    Tools are ordered by call volume (ties alphabetical, for determinism);
    the prefix whose cumulative share first reaches the target is the
    empirical minimal toolset a generalist actually needs.
    """
    total = sum(tool_totals.values())
    if not total:
        return {"tools": [], "coverage": 0.0, "total_calls": 0}
    ordered = sorted(tool_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    picked: list[str] = []
    covered = 0
    for tool, calls in ordered:
        picked.append(tool)
        covered += calls
        if covered / total >= target:
            break
    return {"tools": picked, "coverage": round(covered / total, 3), "total_calls": total}


def _covering_tool_profiles(profiles: list[AgentProfile], tools: frozenset[str]) -> list[str]:
    """Profile names whose declared tools are a superset of ``tools``.

    A profile that already pre-approves the whole footprint covers that
    pattern. Profiles declaring no tools never cover anything (an empty
    set would be a vacuous superset).
    """
    return sorted(p.name for p in profiles if p.tools and set(p.tools) >= set(tools))


def _covering_skill_profiles(profiles: list[AgentProfile], skills: frozenset[str]) -> list[str]:
    """Profile names pinning at least the skills in ``skills``."""
    return sorted(p.name for p in profiles if p.skills and set(p.skills) >= set(skills))


def _tier_hint(error_rate: float) -> tuple[str, str]:
    """Recommend a model tier from the observed error rate."""
    if error_rate >= FRONTIER_ERROR_RATE:
        return "frontier", f"observed tool-error rate {error_rate:.0%} — friction a stronger model should absorb"
    return "local-fast", f"observed tool-error rate {error_rate:.0%} — routine work a fast local model handles"


def _schedule_share(scheduled: int, sessions: int) -> float:
    return round(scheduled / sessions, 3) if sessions else 0.0


def _tool_evidence(tool_calls: Counter[str], tool_errors: Counter[str]) -> list[dict[str, Any]]:
    """Top tools by call count with per-tool error rates (bounded)."""
    ordered = sorted(tool_calls.items(), key=lambda kv: (-kv[1], kv[0]))[:EVIDENCE_TOP_TOOLS]
    return [
        {
            "tool": tool,
            "calls": calls,
            "errors": tool_errors.get(tool, 0),
            "error_rate": round(tool_errors.get(tool, 0) / calls, 3) if calls else 0.0,
        }
        for tool, calls in ordered
    ]


def _skill_draft(candidate_name: str, tool_calls: Counter[str], *, sessions: int, days: int) -> dict[str, Any] | None:
    """Derive the paired-skill draft from the observed untyped steps.

    Only a shell-family call is evidence that a deterministic step escaped
    into a command. Without one, every observed step already has a tool, so
    the bundle ships a profile only and the README says why.
    """
    untyped = sorted(tool for tool in tool_calls if tool in _UNTYPED_TOOLS)
    if not untyped:
        return None
    return {
        "name": f"{candidate_name}-workflow",
        "tool": f"{candidate_name.replace('-', '_')}_workflow",
        "untyped_tools": untyped,
        "sessions": sessions,
        "days": days,
    }


def _body_guidance(sessions: int, skill_draft: dict[str, Any] | None, *, pin_skills: bool) -> str:
    """Draft body: judgment plus the deterministic step, never command prose."""
    text = f"Your work mirrors {sessions} recent sessions."
    if pin_skills:
        text += " Pin the listed skills."
    text += " Use only the declared tools; a task that needs another tool is a capability gap to report."
    if skill_draft:
        text += f" Run `{skill_draft['tool']}` for the repeated deterministic steps instead of composing commands."
    return text


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "candidate"


def _unique_name(base: str, taken: set[str]) -> str:
    """A provisional name that collides with neither an existing profile nor a sibling."""
    name = base
    suffix = 2
    while name in taken:
        name = f"{base}-{suffix}"
        suffix += 1
    taken.add(name)
    return name


@dataclass
class Candidate:
    """A net-new specialist candidate with a provisional starter draft."""

    name: str
    kind: str
    evidence: dict[str, Any]
    tier_hint: str
    tier_rationale: str


def _footprint_candidate(cluster: FootprintCluster, *, taken: set[str], days: int) -> Candidate:
    ordered = sorted(cluster.tool_calls.items(), key=lambda kv: (-kv[1], kv[0]))
    name = _unique_name(_slug("-".join(tool for tool, _ in ordered[:2])), taken)
    tier, rationale = _tier_hint(cluster.error_rate)
    tool_evidence = _tool_evidence(cluster.tool_calls, cluster.tool_errors)
    share = _schedule_share(cluster.scheduled_sessions, cluster.sessions)
    skill_draft = _skill_draft(name, cluster.tool_calls, sessions=cluster.sessions, days=days)
    return Candidate(
        name=name,
        kind="tool-footprint",
        tier_hint=tier,
        tier_rationale=rationale,
        evidence={
            "description": (
                f"Specialist for the observed tool pattern "
                f"{', '.join(cluster.tools)} ({cluster.sessions} sessions / "
                f"{cluster.calls} tool calls in {days} days)"
            ),
            "sessions": cluster.sessions,
            "scheduled_sessions": cluster.scheduled_sessions,
            "schedule_share": share,
            "calls": cluster.calls,
            "errors": cluster.errors,
            "error_rate": round(cluster.error_rate, 3),
            "tools": list(cluster.tools),
            "tool_calls": dict(cluster.tool_calls),
            "tool_errors": dict(cluster.tool_errors),
            "tool_evidence": tool_evidence,
            "skill_draft": skill_draft,
            "sample_conversations": cluster.conversation_ids[:5],
            "summary_line": (
                f"{cluster.sessions} sessions ({cluster.scheduled_sessions} scheduled, {share:.0%}) / "
                f"{cluster.calls} calls / {cluster.errors} errors ({cluster.error_rate:.0%}) — "
                f"{', '.join(cluster.tools)}" + (f"; paired skill: {skill_draft['name']}" if skill_draft else "")
            ),
            "draft_note": (
                f"Generated from {cluster.sessions} sessions / {cluster.calls} tool calls in the last "
                f"{days} days. Review before installing."
            ),
            "body_guidance": _body_guidance(cluster.sessions, skill_draft, pin_skills=False),
        },
    )


def _pair_candidate(
    pair: CooccurrencePair,
    *,
    sessions_by_id: dict[str, SessionSlice],
    taken: set[str],
    days: int,
) -> Candidate:
    name = _unique_name(_slug(f"{pair.skills[0]}-{pair.skills[1]}"), taken)
    group = [sessions_by_id[sid] for sid in pair.session_ids if sid in sessions_by_id]
    calls = sum(session.tool_calls for session in group)
    errors = sum(session.tool_errors for session in group)
    tool_calls: Counter[str] = Counter()
    tool_errors: Counter[str] = Counter()
    for session in group:
        tool_calls.update(session.tool_counts)
        tool_errors.update(session.tool_error_counts)
    error_rate = errors / calls if calls else 0.0
    tier, rationale = _tier_hint(error_rate)
    tool_evidence = _tool_evidence(tool_calls, tool_errors)
    tools = [entry["tool"] for entry in tool_evidence]
    # Distinct entities, not wakeups: one schedule counts once however often
    # it fired (#2525).
    entities = {_entity_key(session) for session in group}
    scheduled = sum(1 for key in entities if key.startswith("schedule:"))
    share = _schedule_share(scheduled, len(entities))
    skill_draft = _skill_draft(name, tool_calls, sessions=pair.session_count, days=days)
    return Candidate(
        name=name,
        kind="skill-pair",
        tier_hint=tier,
        tier_rationale=rationale,
        evidence={
            "description": (
                f"Specialist pairing the {pair.skills[0]} and {pair.skills[1]} skills "
                f"({pair.session_count} sessions in {days} days)"
            ),
            "sessions": pair.session_count,
            "scheduled_sessions": scheduled,
            "schedule_share": share,
            "calls": calls,
            "errors": errors,
            "error_rate": round(error_rate, 3),
            "skills": list(pair.skills),
            "tools": tools,
            "tool_calls": {entry["tool"]: entry["calls"] for entry in tool_evidence},
            "tool_errors": {entry["tool"]: entry["errors"] for entry in tool_evidence},
            "tool_evidence": tool_evidence,
            "skill_draft": skill_draft,
            "sample_sessions": pair.sample_sessions,
            "summary_line": (
                f"{pair.session_count} sessions ({scheduled} scheduled, {share:.0%}) / "
                f"{calls} calls / {errors} errors ({error_rate:.0%}) — "
                f"{' + '.join(pair.skills)}; tools: {', '.join(tools) or '(none)'}"
                + (f"; paired skill: {skill_draft['name']}" if skill_draft else "")
            ),
            "draft_note": (
                f"Generated from {pair.session_count} sessions co-activating these skills in the last "
                f"{days} days. Review before installing."
            ),
            "body_guidance": _body_guidance(pair.session_count, skill_draft, pin_skills=True),
        },
    )


def schedule_gaps(config) -> list[dict[str, str]]:
    """Enabled schedules missing ``required-skills`` — flag, never mutate.

    ``required-skills`` is what gates which skill bodies a scheduled turn
    runs with; a schedule without it activates nothing and cannot be
    trusted the same way. The miner only reports the gap for the operator.
    """
    from .schedules import discover_schedules

    gaps = [
        {"name": task.name, "source": task.source, "path": str(task.path)}
        for task in discover_schedules(config)
        if task.enabled and not task.required_skills
    ]
    gaps.sort(key=lambda gap: gap["name"])
    return gaps


@dataclass
class MiningResult:
    """The full deterministic aggregation of one mining run."""

    window_days: int
    since: str
    generated_at: str
    conversations: int
    telemetry_records: int
    tool_calls: int
    minimal_toolset: dict[str, Any]
    prefix_rent: dict[str, int]
    candidates: list[Candidate]
    suppressed: list[dict[str, Any]]
    solo_skillless: list[dict[str, Any]]
    schedule_gaps: list[dict[str, str]]
    known_profiles: list[str]
    #: Always-loaded skill names excluded from pair mining (#2525), so the
    #: synthesis pass can judge the baseline without reading source.
    baseline_skills: list[str]
    #: Patterns that qualified but lacked the evidence to draft (#2525).
    withheld: list[dict[str, Any]]


def mine_candidates(
    config, *, days: int = DEFAULT_WINDOW_DAYS, now: datetime | None = None, top: int = 5
) -> MiningResult:
    """Run the deterministic pre-pass and return the net-new aggregation.

    Suppression runs BEFORE capping, so a covered pattern cannot occupy a
    ``top`` slot and hide a net-new one.
    """
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)

    per_conv, tool_totals, records = _telemetry_index(config, since=since)
    sessions = scan_sessions(config, since=since, usage=per_conv)
    baseline = always_loaded_baseline(config)
    clusters, solos = skillless_themes(sessions, baseline=baseline)
    pairs = cooccurrence_pairs(sessions, baseline=baseline)
    sessions_by_id = {session.conv_id: session for session in sessions}

    profiles = discover_agents(config)
    known = sorted(profile.name for profile in profiles)
    # Provisional names must not collide with an existing profile name.
    taken: set[str] = set(known)
    # Suppression runs BEFORE capping (contract above): partition every
    # pattern by coverage first, recording all covered ones, then cap the
    # net-new remainder at `top` per kind so covered patterns cannot
    # occupy slots and hide net-new ones.
    candidates: list[Candidate] = []
    suppressed: list[dict[str, Any]] = []
    withheld: list[dict[str, Any]] = []

    fresh_footprints = 0
    for cluster in clusters:
        covered = _covering_tool_profiles(profiles, frozenset(cluster.tools))
        if covered:
            suppressed.append({"kind": "tool-footprint", "pattern": ", ".join(cluster.tools), "covered_by": covered})
            continue
        if fresh_footprints >= top:
            continue
        candidates.append(_footprint_candidate(cluster, taken=taken, days=days))
        fresh_footprints += 1

    fresh_pairs = 0
    for pair in pairs:
        covered = _covering_skill_profiles(profiles, frozenset(pair.skills))
        if covered:
            suppressed.append({"kind": "skill-pair", "pattern": " + ".join(pair.skills), "covered_by": covered})
            continue
        group = [sessions_by_id[sid] for sid in pair.session_ids if sid in sessions_by_id]
        if not any(session.tool_counts for session in group):
            # A pair draft without a tool allowlist cannot be scoped (#2525
            # cause 3): withhold it instead of emitting an unscoped draft.
            withheld.append(
                {
                    "kind": "skill-pair",
                    "pattern": " + ".join(pair.skills),
                    "reason": "no observed tool calls in the pair's sessions — no tool allowlist to draft",
                }
            )
            continue
        if fresh_pairs >= top:
            continue
        candidates.append(_pair_candidate(pair, sessions_by_id=sessions_by_id, taken=taken, days=days))
        fresh_pairs += 1

    return MiningResult(
        window_days=days,
        since=since.isoformat(),
        generated_at=now.isoformat(),
        conversations=len(sessions),
        telemetry_records=records,
        tool_calls=sum(tool_totals.values()),
        minimal_toolset=minimal_toolset(tool_totals),
        prefix_rent=prefix_rent_summary(sessions),
        candidates=candidates,
        suppressed=suppressed,
        solo_skillless=[{"conv_id": s.conv_id, "calls": s.tool_calls, "tools": list(s.tools)} for s in solos],
        schedule_gaps=schedule_gaps(config),
        known_profiles=known,
        baseline_skills=sorted(baseline),
        withheld=withheld,
    )


def draft_candidate_markdown(candidate: Candidate) -> str:
    """Render a provisional starter ``agents/<name>.md`` draft.

    The frontmatter is valid (discovery-clean) Markdown; the model tier
    recommendation rides as a YAML comment because tier names are not
    model names — the operator substitutes real ``model_configs`` keys.
    Nothing here is ever installed: drafts live under
    ``workspace/agent_candidates/`` for human review.

    ``tools`` is definitive. Observed command-family tools are never
    declared; their deterministic step becomes the paired skill's stub,
    whose tool name is declared instead.
    """
    skill_draft = candidate.evidence.get("skill_draft")
    declared = [tool for tool in candidate.evidence.get("tools", []) if tool not in _UNTYPED_TOOLS]
    skills = [skill for skill in candidate.evidence.get("skills", [])]
    if skill_draft:
        if skill_draft["name"] not in skills:
            skills.append(skill_draft["name"])
        declared.append(skill_draft["tool"])
    lines = [
        "---",
        f"name: {candidate.name}",
        f"description: {candidate.evidence['description']}",
        "mode: subagent",
        f"# Model tier recommendation: {candidate.tier_hint} — {candidate.tier_rationale}",
        "# Set `model:` to real model_configs names for this tier, or omit it to inherit the caller's model.",
    ]
    if skills:
        lines.append("skills:")
        lines.extend(f"  - {skill}" for skill in skills)
    if declared:
        lines.append("tools:")
        lines.extend(f"  - {tool}" for tool in declared)
    lines.append("---")
    lines.append("")
    lines.append(
        f"<!-- PROVISIONAL DRAFT — periodic conversation miner (#2305). {candidate.evidence['draft_note']} -->"
    )
    lines.append("")
    lines.append(candidate.evidence["body_guidance"])
    return "\n".join(lines) + "\n"


def draft_skill_markdown(candidate: Candidate) -> str:
    """Render the paired skill's ``SKILL.md`` draft."""
    skill = candidate.evidence["skill_draft"]
    tools = ", ".join(f"`{tool}`" for tool in skill["untyped_tools"])
    return "\n".join(
        [
            "---",
            f"name: {skill['name']}",
            (
                "description: Deterministic steps for the "
                f"{candidate.name} specialist candidate. "
                f"Observed command tools ({tools}) across {skill['sessions']} sessions. "
                "Replace the stub before installing."
            ),
            "---",
            "",
            f"# {skill['name']}",
            "",
            (
                f"The {candidate.name} profile keeps the judgment. This skill owns the "
                f"deterministic step observed across {skill['sessions']} sessions in the "
                f"last {skill['days']} days."
            ),
            "",
            f"## `{skill['tool']}`",
            "",
            "Implement the repeated step as one typed operation: validate inputs, run the",
            "work, and return a structured `ToolResult`. The draft stub raises",
            "`NotImplementedError` until the synthesis pass or a human fills it in.",
            "",
            "Do not re-add a command tool to the profile.",
            "",
        ]
    )


def draft_skill_tools(candidate: Candidate) -> str:
    """Render the paired skill's ``tools.py`` stub (importable, no logic)."""
    skill = candidate.evidence["skill_draft"]
    tool = skill["tool"]
    observed = ", ".join(skill["untyped_tools"])
    description = (
        f"Deterministic step for the {candidate.name} specialist. "
        f"Captured from {skill['sessions']} sessions that used {observed}. "
        "Implement the workflow; the draft raises NotImplementedError."
    )
    return "\n".join(
        [
            '"""Draft skill tools — signed stubs for human or LLM synthesis.',
            "",
            "No `from __future__ import annotations`: the skill loader execs this module",
            "outside sys.modules, where postponed annotations can crash loading.",
            '"""',
            "",
            "from typing import TYPE_CHECKING, Any",
            "",
            "if TYPE_CHECKING:",
            "    from decafclaw.context import Context",
            "    from decafclaw.media import ToolResult",
            "",
            "",
            f'def {tool}(ctx: "Context", **kwargs: Any) -> "ToolResult":',
            f'    """{description}"""',
            f'    raise NotImplementedError("{tool} is a draft stub; implement the workflow.")',
            "",
            "",
            "TOOL_DEFINITIONS = [",
            "    {",
            '        "type": "function",',
            '        "function": {',
            f'            "name": {tool!r},',
            f'            "description": {description!r},',
            '            "parameters": {"type": "object", "properties": {}, "required": []},',
            "        },",
            "        # Writes nothing until implemented.",
            '        "writes": False,',
            "    },",
            "]",
            "",
        ]
    )


def draft_bundle_readme(candidate: Candidate) -> str:
    """Explain the bundle layout and the paired-skill decision."""
    skill = candidate.evidence.get("skill_draft")
    lines = [
        f"# {candidate.name} — candidate bundle",
        "",
        "Generated by the conversation miner. Nothing here is installed; review it first.",
        "",
        "## Layout",
        "",
        f"- `agents/{candidate.name}.md` — profile draft.",
    ]
    if skill:
        lines.extend(
            [
                f"- `skills/{skill['name']}/SKILL.md` — paired skill draft.",
                f"- `skills/{skill['name']}/tools.py` — `{skill['tool']}` stub.",
                "",
                f"The profile pins `{skill['name']}` and declares `{skill['tool']}`.",
                f"The stub covers observed command tools: {', '.join(skill['untyped_tools'])}.",
                "Fill in the tool body before installing.",
            ]
        )
    else:
        lines.extend(
            [
                "",
                "## No paired skill",
                "",
                "The observed sessions used no command-family tool, so every repeated",
                "step already has a tool. The profile declares them directly. Do not",
                "invent a skill without evidence.",
            ]
        )
    lines.extend(
        [
            "",
            "## Install",
            "",
            "Copy the profile (and skill, when present) into a trusted profile directory",
            "after `agent_profile_validate` accepts the draft.",
            "",
        ]
    )
    return "\n".join(lines)


def result_to_json(result: MiningResult) -> dict[str, Any]:
    """Machine-readable payload (the ``candidates.json`` / ``--json`` contract)."""
    return {
        "window_days": result.window_days,
        "since": result.since,
        "generated_at": result.generated_at,
        "conversations": result.conversations,
        "telemetry_records": result.telemetry_records,
        "tool_calls": result.tool_calls,
        "minimal_toolset": result.minimal_toolset,
        "prefix_rent": result.prefix_rent,
        "candidates": [
            {
                "name": candidate.name,
                "kind": candidate.kind,
                "tier_hint": candidate.tier_hint,
                "tier_rationale": candidate.tier_rationale,
                "evidence": candidate.evidence,
            }
            for candidate in result.candidates
        ],
        "suppressed": result.suppressed,
        "solo_skillless_observations": result.solo_skillless,
        "schedule_gaps": result.schedule_gaps,
        "known_profiles": result.known_profiles,
        "baseline_skills": result.baseline_skills,
        "withheld": result.withheld,
    }


def build_summary_markdown(result: MiningResult) -> str:
    """Render the condensed aggregation summary — the LLM pass's whole universe.

    Deliberately bounded (top patterns only, counts not transcripts): the
    synthesis pass must never see raw mega-transcripts, so this is the
    most conversation data any model consumes.
    """
    lines: list[str] = [
        f"# Specialist miner summary — last {result.window_days} days (since {result.since})",
        "",
        f"- Conversations in window: {result.conversations}",
        f"- Telemetry records: {result.telemetry_records} ({result.tool_calls} tool calls)",
    ]
    toolset = result.minimal_toolset
    if toolset["tools"]:
        lines.append(
            f"- Empirical {COVERAGE_TARGET:.0%}-coverage toolset ({toolset['coverage']:.0%} of calls): "
            + ", ".join(f"`{tool}`" for tool in toolset["tools"])
        )
    lines.append(f"- Known profiles suppression ran against: {', '.join(result.known_profiles) or '(none)'}")
    lines.append(
        "- Always-loaded baseline (excluded from pair mining): "
        + (", ".join(f"`{name}`" for name in result.baseline_skills) if result.baseline_skills else "(none discovered)")
    )
    rent = result.prefix_rent
    if rent["count"]:
        lines.append(
            f"- Fixed-prefix rent in window: median {rent['median']:,} tokens — p90 {rent['p90']:,} — "
            f"max {rent['max']:,} (across {rent['count']} sessions with diagnostics)"
        )
    lines.append("")

    lines.append(f"## Net-new candidates ({len(result.candidates)})")
    lines.append("")
    if result.candidates:
        for candidate in result.candidates:
            evidence = candidate.evidence
            lines.append(f"### {candidate.name} ({candidate.kind}, tier hint: {candidate.tier_hint})")
            lines.append(f"- {evidence['summary_line']}")
            lines.append(f"- Tier rationale: {candidate.tier_rationale}")
            if evidence.get("tool_evidence"):
                tools = ", ".join(
                    f"`{entry['tool']}` ({entry['calls']} calls, {entry['error_rate']:.0%} errors)"
                    for entry in evidence["tool_evidence"][:5]
                )
                lines.append(f"- Observed tools: {tools}")
            if evidence.get("skills"):
                lines.append("- Co-activated skills: " + ", ".join(f"`{s}`" for s in evidence["skills"]))
            if evidence.get("calls"):
                lines.append(
                    f"- Calls: {evidence['calls']} — errors: {evidence['errors']} "
                    f"({evidence['error_rate']:.0%}) — scheduled: "
                    f"{evidence.get('scheduled_sessions', 0)} ({evidence.get('schedule_share', 0.0):.0%})"
                )
    else:
        lines.append("(none — every recurring pattern in this window is covered by an existing profile)")
    lines.append("")

    if result.suppressed:
        lines.append(f"## Suppressed ({len(result.suppressed)}) — already covered")
        lines.append("")
        for entry in result.suppressed:
            lines.append(f"- {entry['pattern']} ({entry['kind']}) → covered by {', '.join(entry['covered_by'])}")
        lines.append("")

    if result.withheld:
        lines.append(f"## Withheld ({len(result.withheld)}) — qualified but lacked draft evidence")
        lines.append("")
        for entry in result.withheld:
            lines.append(f"- {entry['pattern']} ({entry['kind']}): {entry['reason']}")
        lines.append("")

    if result.solo_skillless:
        lines.append("## Solo skill-less observations")
        lines.append("")
        for entry in result.solo_skillless:
            lines.append(f"- {entry['conv_id']}: {entry['calls']} calls, tools: {', '.join(entry['tools'])}")
        lines.append("")

    if result.schedule_gaps:
        lines.append("## Schedule gaps (missing required-skills)")
        lines.append("")
        for gap in result.schedule_gaps:
            lines.append(f"- {gap['name']} ({gap['source']}): {gap['path']}")
        lines.append("")
    return "\n".join(lines)


def write_candidate_artifacts(config, result: MiningResult, *, now: datetime | None = None) -> Path:
    """Persist mining artifacts under ``workspace/agent_candidates/<stamp>/``.

    Writes ``report.md`` (the condensed summary), ``candidates.json``
    (machine payload), and one installable bundle per candidate:
    ``drafts/<name>/agents/<name>.md`` plus, when a deterministic step was
    observed, ``drafts/<name>/skills/<skill>/SKILL.md`` and ``tools.py``.
    This is the only write this module performs, and it is always inside the
    agent-writable workspace — never ``agents/<name>.md``.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    base = Path(config.workspace_path) / "agent_candidates"
    out_dir = base / stamp
    counter = 2
    while out_dir.exists():
        out_dir = base / f"{stamp}-{counter}"
        counter += 1
    drafts = out_dir / "drafts"
    drafts.mkdir(parents=True)

    (out_dir / "report.md").write_text(build_summary_markdown(result), encoding="utf-8")
    (out_dir / "candidates.json").write_text(json.dumps(result_to_json(result), indent=2) + "\n", encoding="utf-8")
    for candidate in result.candidates:
        bundle = drafts / candidate.name
        (bundle / "agents").mkdir(parents=True)
        (bundle / "agents" / f"{candidate.name}.md").write_text(draft_candidate_markdown(candidate), encoding="utf-8")
        skill = candidate.evidence.get("skill_draft")
        if skill:
            skill_dir = bundle / "skills" / skill["name"]
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(draft_skill_markdown(candidate), encoding="utf-8")
            (skill_dir / "tools.py").write_text(draft_skill_tools(candidate), encoding="utf-8")
        (bundle / "README.md").write_text(draft_bundle_readme(candidate), encoding="utf-8")
    log.info("Wrote agent-miner artifacts for %d candidate(s) to %s", len(result.candidates), out_dir)
    return out_dir


async def notify_candidates(config, result: MiningResult, *, event_bus: Any = None) -> None:
    """Emit the notification summary — fail-open, never breaks a turn."""
    from .notifications import notify

    try:
        top = result.candidates[:3]
        if top:
            body = "\n".join(
                f"- {candidate.name} ({candidate.kind}, tier hint {candidate.tier_hint}): "
                f"{candidate.evidence['summary_line']}"
                for candidate in top
            )
        else:
            body = "No net-new specialist candidates in this window."
        body += (
            f"\n\nSuppressed {len(result.suppressed)} pattern(s) already covered by existing profiles; "
            f"{len(result.schedule_gaps)} schedule(s) lack required-skills. "
            f"Drafts: workspace/agent_candidates/."
        )
        await notify(
            config,
            event_bus,
            category="agents",
            title=f"Agent miner: {len(result.candidates)} net-new specialist candidate(s)",
            body=body,
        )
    except Exception as exc:  # fail-open: notification is a courtesy, not a gate
        log.warning("Agent miner notification failed: %s", exc)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m decafclaw.agent_miner``."""
    parser = argparse.ArgumentParser(
        prog="python -m decafclaw.agent_miner", description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument(
        "--days", type=int, default=DEFAULT_WINDOW_DAYS, help=f"rolling window size (default {DEFAULT_WINDOW_DAYS})"
    )
    parser.add_argument("--top", type=int, default=5, help="max candidates per pattern kind (default 5)")
    parser.add_argument("--json", action="store_true", help="print the machine-readable payload instead of Markdown")
    parser.add_argument(
        "--write", action="store_true", help="persist artifacts under workspace/agent_candidates/<stamp>/"
    )
    parser.add_argument("--notify", action="store_true", help="also emit an inbox notification summary")
    args = parser.parse_args(argv)

    from .config import load_config  # deferred: keeps import cheap for tests

    config = load_config()
    result = mine_candidates(config, days=args.days, top=args.top)

    if args.write:
        out_dir = write_candidate_artifacts(config, result)
        print(f"Wrote miner artifacts for {len(result.candidates)} candidate(s) to {out_dir}")
    if args.notify:
        asyncio.run(notify_candidates(config, result))
    if args.json:
        print(json.dumps(result_to_json(result), indent=2))
    else:
        print(build_summary_markdown(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
