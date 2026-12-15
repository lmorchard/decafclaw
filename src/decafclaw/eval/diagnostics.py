"""Deterministic helpers for eval axis tagging + per-turn context diagnostics.

Pure functions — no LLM calls, no I/O. `runner.py` wires these into the eval
result bundle. Per-turn diagnostics reuse the context sidecar written by
`agent.py:_write_diagnostics` (see #531); axis aggregation powers the
failure-mode scorecard (see #528); the wasted-turn audit (#2285) flags
redundant/no-op/repeated tool turns across eval transcripts; and
``detect_json_dump`` (#2211) separates "model declined to act" from
"model wrote the tool call as prose JSON" on failed cases.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import PurePosixPath

CANONICAL_AXES: frozenset[str] = frozenset(
    {"retrieval", "routing", "answer_quality", "workflow_discipline", "compaction"}
)

# Tools that load or discover context which stays visible for the rest of the
# run (skill bodies, outlines). Calling one again within a single run repeats
# context the model can already see, so second-and-later calls count as
# wasted. Heuristic default — audits can override via ``discovery_setup_tools``.
DISCOVERY_SETUP_TOOLS: frozenset[str] = frozenset({"activate_skill"})

# Read-shaped tool calls whose named arg identifies the file/page read.
READ_TOOL_ARGS: dict[str, str] = {
    "vault_read": "page",
    "workspace_read": "path",
    "workspace_outline": "path",
    "admin_read": "path",
}

_WIKI_RE = re.compile(r"\[\[([^\]]+)\]\]")

# Top-level JSON keys that mark an object as tool-call-shaped (#2211): the
# model wrote a tool call as prose — a JSON blob like
# ``{"tool": "bash", "command": "ls"}`` — instead of using the
# function-calling interface. Kept to unambiguously call-shaped argument
# names; generic prose keys (``name``, ``content``, ``text``) are excluded
# so ordinary answers never trip the counter.
TOOL_CALL_JSON_KEYS: frozenset[str] = frozenset(
    {
        "tool",
        "command",
        "cmd",
        "args",
        "arguments",
        "path",
        "file_path",
        "url",
        "query",
        "pattern",
    }
)


def detect_json_dump(text: str) -> bool:
    """True when ``text`` contains a JSON object with tool-call-shaped keys (#2211).

    The failure mode this separates: a model that tried to act and used the
    wrong channel (prose JSON instead of a function call) reports the same
    ``expect_tool`` failure as a model that declined to act. The detector
    scans every ``{`` position in ``text`` (fences and prose included) and
    parses forward with :meth:`json.JSONDecoder.raw_decode`; any object
    whose top-level keys intersect :data:`TOOL_CALL_JSON_KEYS` is a dump.
    Malformed JSON and brace-less text degrade to ``False`` — never raises.
    """
    if not text or "{" not in text:
        return False
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _end = decoder.raw_decode(text, idx)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and TOOL_CALL_JSON_KEYS.intersection(obj):
            return True
        idx = text.find("{", idx + 1)
    return False


def parse_axes(case: dict) -> list[str]:
    """Return the axis tags declared on an eval case's top-level ``tests:`` key.

    Absent → ``[]``. A bare string → a one-element list. A list passes through.
    Every value must be in :data:`CANONICAL_AXES`; an unknown value raises
    ``ValueError`` rather than silently vanishing from the scorecard (mirrors
    #663's strict ``setup.*`` handling).
    """
    raw = case.get("tests")
    if raw is None:
        return []
    if isinstance(raw, str):
        axes = [raw]
    elif isinstance(raw, (list, tuple)):
        axes = list(raw)
    else:
        raise ValueError(f"tests: must be a string or list of strings, got {type(raw).__name__}")
    for axis in axes:
        if not isinstance(axis, str) or axis not in CANONICAL_AXES:
            raise ValueError(f"unknown axis {axis!r} in tests: — must be one of {sorted(CANONICAL_AXES)}")
    return axes


def validate_axes(cases: list[dict]) -> None:
    """Validate every case's ``tests:`` axis tag up front, raising on the
    first unknown value so a typo fails fast BEFORE a paid real-LLM run
    rather than after (see #528). Names the offending case for quick fixing.
    """
    for case in cases:
        try:
            parse_axes(case)
        except ValueError as exc:
            name = case.get("name", "<unnamed>")
            raise ValueError(f"case {name!r}: {exc}") from exc


def aggregate_by_axis(test_results: list[dict], cases: list[dict]) -> dict:
    """Pass-rate per failure-mode axis for the #528 scorecard.

    ``test_results[i]`` pairs with ``cases[i]`` by index. A case's axes come
    from :func:`parse_axes`; an untagged case counts toward ``"untagged"``. A
    multi-axis case counts once toward each of its axes (so summed axis totals
    may exceed the test count). Only axes that actually appear are emitted.
    """
    buckets: dict[str, dict] = {}
    for result, case in zip(test_results, cases):
        axes = parse_axes(case) or ["untagged"]
        passed = result.get("status") == "pass"
        for axis in axes:
            b = buckets.setdefault(axis, {"total": 0, "passed": 0, "failed": 0, "pass_rate": 0.0})
            b["total"] += 1
            b["passed"] += 1 if passed else 0
            b["failed"] += 0 if passed else 1
    for b in buckets.values():
        b["pass_rate"] = round(b["passed"] / b["total"], 4) if b["total"] else 0.0
    return buckets


def detect_files_read(tool_calls: list[tuple[str, dict]]) -> list[str]:
    """File/page identifiers read this turn, from read-shaped tool calls.

    ``tool_calls`` is the ``(name, parsed_args)`` list from
    ``runner._collect_tool_calls``. Order-preserving, deduped, empties dropped.
    """
    out: list[str] = []
    for name, args in tool_calls:
        arg_key = READ_TOOL_ARGS.get(name)
        if not arg_key:
            continue
        value = args.get(arg_key)
        if value and value not in out:
            out.append(value)
    return out


def detect_files_cited(response: str, known_paths: list[str]) -> list[str]:
    """Heuristic: which known files/pages the final response cites.

    A ``known_path`` counts as cited if its full path, basename, or stem
    (case-insensitive) is a substring of ``response``. Additionally, every
    ``[[PageName]]`` wiki-mention in the response is included. Documented as a
    heuristic — substring matching can over- or under-count (#531).
    """
    lower = response.lower()
    cited: list[str] = []
    for path in known_paths:
        p = PurePosixPath(path)
        needles = {path.lower(), p.name.lower(), p.stem.lower()}
        if any(n and n in lower for n in needles):
            if path not in cited:
                cited.append(path)
    for m in _WIKI_RE.findall(response):
        name = m.strip()
        if name and name not in cited:
            cited.append(name)
    return cited


def build_turn_diagnostics(
    sidecar: dict | None,
    tool_calls: list[tuple[str, dict]],
    response: str,
) -> dict:
    """Assemble the per-turn ``diagnostics`` block for an eval result (#531).

    Sidecar-sourced fields (token split, tool counts, retrieved candidates,
    totals) reuse the context sidecar written on turn-exit — no recompute.
    Derived fields (files read/cited, tool-call names+count) come from the
    turn's history slice. A ``None`` sidecar (missing file) degrades to the
    derived fields only; never raises.
    """
    sidecar = sidecar or {}
    sources = sidecar.get("sources") or []
    tokens_by_section = {s.get("source", ""): s.get("tokens_estimated", 0) for s in sources}
    tools_src = next((s for s in sources if s.get("source") == "tools"), None)

    candidates = [
        {
            "file_path": c.get("file_path", ""),
            "composite_score": c.get("composite_score"),
            "similarity": c.get("similarity"),
            "recency": c.get("recency"),
            "importance": c.get("importance"),
        }
        for c in (sidecar.get("memory_candidates") or [])
    ]

    files_read = detect_files_read(tool_calls)
    candidate_paths = [c["file_path"] for c in candidates if c["file_path"]]
    files_cited = detect_files_cited(response, files_read + candidate_paths)

    return {
        "tokens_by_section": tokens_by_section,
        "total_tokens_estimated": sidecar.get("total_tokens_estimated"),
        "total_tokens_actual": sidecar.get("total_tokens_actual"),
        "context_window_size": sidecar.get("context_window_size"),
        "compaction_threshold": sidecar.get("compaction_threshold"),
        "active_tools": tools_src.get("items_included") if tools_src else None,
        "deferred_tools": tools_src.get("items_truncated") if tools_src else None,
        "retrieved_candidates": candidates,
        "files_read": files_read,
        "files_cited": files_cited,
        "tool_calls": {"names": [n for n, _ in tool_calls], "count": len(tool_calls)},
    }


def _canonical_args(raw) -> str:
    """Stable comparison key for tool-call arguments.

    JSON argument strings are parsed and re-serialized with sorted keys so
    key order can never hide a duplicate. Unparseable strings fall back to
    the raw string; missing/empty arguments canonicalize to ``""``.
    """
    if isinstance(raw, dict):
        return json.dumps(raw, sort_keys=True)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return raw
        if isinstance(parsed, dict):
            return json.dumps(parsed, sort_keys=True)
    return ""


def audit_wasted_turns(
    history: list,
    *,
    discovery_setup_tools: frozenset[str] = DISCOVERY_SETUP_TOOLS,
) -> dict:
    """Flag redundant/no-op/repeated tool turns in one eval-run transcript (#2285).

    The unit of measurement is the individual tool call: ``total_turns``
    counts every tool call in ``history`` (assistant ``tool_calls`` entries),
    and ``wasted_turns`` counts the calls matching a waste pattern. Three
    deterministic heuristics, each flagged at most once per call (first match
    wins):

    - ``error_retry`` — a tool result carried ``[error ...]`` and the next
      call to the same tool retries it (any args). One flag per error.
    - ``duplicate_call`` — the same tool + identical arguments (canonical
      JSON, key-order-insensitive) was already called this run. Each repeat
      beyond the first is wasted.
    - ``repeated_discovery`` — a tool in ``discovery_setup_tools`` is called
      again after its first call this run; discovery/setup results stay
      visible, so repeats re-inject context the model already has.

    Tool errors whose ``tool_call_id`` matches no call in ``history`` cannot
    be attributed and are ignored. Returns
    ``{wasted_turns, total_turns, waste_rate, offending_tools, findings}``.
    """
    seen_args: set[tuple[str, str]] = set()
    tool_counts: Counter = Counter()
    error_pending: set[str] = set()
    id_to_name: dict[str, str] = {}
    offending: Counter = Counter()
    findings: list[dict] = []
    wasted = 0
    total = 0

    for msg in history:
        role = msg.get("role")
        if role == "assistant":
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                name = fn.get("name")
                if not name:
                    continue
                total += 1
                tool_counts[name] += 1
                cid = call.get("id")
                if cid:
                    id_to_name[cid] = name
                canon = _canonical_args(fn.get("arguments"))
                kind = None
                if name in error_pending:
                    error_pending.discard(name)
                    kind = "error_retry"
                elif (name, canon) in seen_args:
                    kind = "duplicate_call"
                elif name in discovery_setup_tools and tool_counts[name] > 1:
                    kind = "repeated_discovery"
                if kind:
                    wasted += 1
                    offending[name] += 1
                    findings.append({"kind": kind, "tool": name, "args": canon[:120]})
                seen_args.add((name, canon))
        elif role == "tool":
            content = msg.get("content", "")
            if isinstance(content, str) and "[error" in content.lower():
                name = id_to_name.get(msg.get("tool_call_id", ""))
                if name:
                    error_pending.add(name)

    return {
        "wasted_turns": wasted,
        "total_turns": total,
        "waste_rate": round(wasted / total, 4) if total else 0.0,
        "offending_tools": dict(offending),
        "findings": findings,
    }


def aggregate_wasted_turns(audits: list) -> dict:
    """Fold per-case wasted-turn audits into run-level totals (#2285).

    ``audits[i]`` is a case's ``audit_wasted_turns`` output (or ``None`` for
    a case whose audit is missing — skipped, never raises). Returns
    ``{wasted_turns, total_turns, waste_rate, offending_tools,
    cases_audited, cases_flagged}``.
    """
    total_wasted = 0
    total_turns = 0
    offending: Counter = Counter()
    cases_audited = 0
    cases_flagged = 0
    for audit in audits:
        if not isinstance(audit, dict):
            continue
        cases_audited += 1
        wasted = audit.get("wasted_turns", 0)
        total_wasted += wasted
        total_turns += audit.get("total_turns", 0)
        if wasted:
            cases_flagged += 1
        for name, count in (audit.get("offending_tools") or {}).items():
            offending[name] += count
    return {
        "wasted_turns": total_wasted,
        "total_turns": total_turns,
        "waste_rate": round(total_wasted / total_turns, 4) if total_turns else 0.0,
        "offending_tools": dict(offending),
        "cases_audited": cases_audited,
        "cases_flagged": cases_flagged,
    }
