"""Specialist run reviewer (#2304).

Stripped specialist profiles (#2299) run without the per-turn observers
(``improvement_scout``, ``reflection``) that keep the interactive agent's
friction visible, so a specialist that silently hits ``maxTurns``, fails on
a tool missing from its ``tools:`` list, or thrashes under its assigned model
leaves no automated trace. This module closes that observability gap with a
deterministic, read-only scan:

- **Data sources (read-only):** the ``agent_profile.json`` binding sidecar
  (#2300) marks which conversations ran as which specialist;
  ``workspace/tool_usage.jsonl`` supplies per-call outcomes filtered by
  ``conv_id``; each conversation's ``archive.jsonl`` carries the archived
  termination notes (iteration-cap truncation, loop-breaker stops); the
  ``context.json`` diagnostics sidecar carries the #2283 prefix-rent token
  estimates.
- **Output:** a reviewable Markdown summary plus proposed unified diffs
  against ``agents/<name>.md`` written to
  ``workspace/agent_reviews/<stamp>/``. This module NEVER mutates a
  profile definition in place — proposals exist for human approval only,
  the supervised meditation pattern shared with the skill meditation pass
  (#2170).

The bundled ``agents/agent-reviewer.md`` profile self-hosts the reviewer:
it is runnable on demand via ``delegate_task(agent="agent-reviewer")`` and
on a schedule (a scheduled turn can delegate to it, or cron can run
``python -m decafclaw.agent_review`` directly).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import Path
from typing import Any

from .archive import read_archive_file
from .conversation_paths import iter_conversation_dirs
from .persistence import read_agent_profile_binding
from .tool_telemetry import load_records

log = logging.getLogger(__name__)

#: Archived termination notes this scanner attributes back to profiles.
#: ``_finalize_max_iterations`` archives ``[Agent reached max tool iterations
#: (N) without a final response]``; ``_finalize_loop_break`` archives
#: ``[loop-breaker] Stopped ...`` — matched on the stable prefix, since the
#: wording names the signal that fired (#2481): "repeated failures" (failing
#: repeats), "repeated errors" (error surge), or "repeated identical calls"
#: (successful repeats).
MAX_ITERATIONS_NOTE_RE = re.compile(r"\[Agent reached max tool iterations", re.IGNORECASE)
LOOP_BREAKER_NOTE_RE = re.compile(r"\[loop-breaker\] Stopped", re.IGNORECASE)

#: Context sources that make up the per-call fixed prefix rent (#2283/#2303):
#: system prompt, tool schemas, activated skill bodies, and the agent profile
#: body. Everything else varies per turn and is not "rent".
PREFIX_SOURCES = frozenset({"system_prompt", "tools", "activated_skills", "agent_profile"})

#: A tool is an error hotspot / a model a tier mismatch when it has at least
#: this many calls and at least this error rate — the same thresholds the
#: empirical audit uses (``scripts/audit_conversation_history.py``).
HOTSPOT_MIN_CALLS = 5
HOTSPOT_MIN_ERROR_RATE = 0.25

#: A diff proposal needs at least this many profiled runs behind it, so one
#: unlucky run cannot propose trimming a profile's tool set.
MIN_RUNS_FOR_PROPOSAL = 3

#: Frontmatter keys that carry a profile's pre-approved tool list (canonical
#: plus the accepted aliases from ``agents/__init__.py``).
_TOOLS_KEYS = ("tools", "allowed-tools", "allowedTools")
_TOOLS_KEY_RE = re.compile(r"^(\s*)(" + "|".join(re.escape(k) for k in _TOOLS_KEYS) + r")\s*:(.*)$")
_LIST_ITEM_RE = re.compile(r"^(\s*)-\s+(.+?)\s*$")


@dataclass
class ProfiledRun:
    """One completed conversation that ran as a specialist profile."""

    conv_id: str
    profile: str
    is_child: bool = False
    model: str = ""
    message_count: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    #: Per-tool call counts and error counts from ``tool_usage.jsonl``.
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    error_tools: dict[str, int] = field(default_factory=dict)
    used_tools: list[str] = field(default_factory=list)
    max_iteration_hits: int = 0
    loop_breaker_hits: int = 0
    #: Fixed-prefix token estimate from ``context.json``; None without it.
    prefix_tokens: int | None = None


@dataclass
class ProposedChange:
    """A reviewable, unified-diff proposal against a profile file.

    ``diff`` is advisory text only — nothing in this module applies it.
    """

    profile: str
    kind: str
    summary: str
    filename: str
    diff: str
    target_path: str


@dataclass
class ProfileReview:
    """The aggregated review of every profiled run of one specialist."""

    profile: str
    location: str
    runs: list[ProfiledRun]
    declared_tools: list[str]
    findings: list[str] = field(default_factory=list)
    proposals: list[ProposedChange] = field(default_factory=list)

    @property
    def tool_calls(self) -> int:
        return sum(run.tool_calls for run in self.runs)

    @property
    def tool_errors(self) -> int:
        return sum(run.tool_errors for run in self.runs)

    @property
    def error_rate(self) -> float:
        calls = self.tool_calls
        return self.tool_errors / calls if calls else 0.0

    @property
    def max_iteration_hits(self) -> int:
        return sum(run.max_iteration_hits for run in self.runs)

    @property
    def loop_breaker_hits(self) -> int:
        return sum(run.loop_breaker_hits for run in self.runs)

    @property
    def has_telemetry(self) -> bool:
        """True when at least one run recorded tool usage.

        A telemetry-off instance must not be told its declared tools are
        unused — absence of records is not evidence of absence of use.
        """
        return any(run.tool_calls > 0 for run in self.runs)

    @property
    def unused_tools(self) -> list[str]:
        """Declared tools never called across the profiled runs.

        Empty when no telemetry exists at all (see :attr:`has_telemetry`).
        """
        if not self.has_telemetry:
            return []
        used = {tool for run in self.runs for tool in run.used_tools}
        return sorted(set(self.declared_tools) - used)

    def error_hotspots(self) -> list[tuple[str, int, int]]:
        """``(tool, errors, calls)`` for tools with enough calls to matter."""
        return error_hotspots(self.runs)

    def model_stats(self) -> dict[str, dict[str, Any]]:
        """Per-model run/call/error totals ("" = no model pinned)."""
        return model_stats(self.runs)


def _content_text(content: Any) -> str:
    """Flatten an archived message's content to text for marker matching."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _prefix_tokens(conv_dir: Path) -> int | None:
    """Sum the fixed-prefix source tokens from a ``context.json`` sidecar."""
    path = conv_dir / "context.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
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


def scan_profiled_runs(config) -> list[ProfiledRun]:
    """Discover every conversation bound to a specialist profile (#2300).

    Read-only: archives are scanned for termination notes, telemetry for
    outcomes, and ``context.json`` for prefix-rent estimates. Conversations
    without an ``agent_profile.json`` binding (or with an empty profile
    name) are not profiled runs and are skipped.
    """
    records_by_conv: dict[str, list[dict]] = defaultdict(list)
    for record in load_records(config):
        conv_id = str(record.get("conv_id", ""))
        if conv_id:
            records_by_conv[conv_id].append(record)

    runs: list[ProfiledRun] = []
    for conv_id, conv_dir in iter_conversation_dirs(config):
        binding = read_agent_profile_binding(config, conv_id)
        if binding is None or not binding.agent_profile:
            continue

        records = records_by_conv.get(conv_id, [])
        call_counts: Counter[str] = Counter()
        error_counts: Counter[str] = Counter()
        for record in records:
            tool = str(record.get("tool", ""))
            if not tool:
                continue
            call_counts[tool] += 1
            if record.get("outcome") == "error":
                error_counts[tool] += 1

        message_rows: list[dict] = []
        archive = conv_dir / "archive.jsonl"
        if archive.exists():
            try:
                message_rows = read_archive_file(archive)
            except OSError as exc:
                log.warning("Agent review cannot read archive %s: %s", archive, exc)

        iteration_hits = 0
        loop_breaker_hits = 0
        for message in message_rows:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            text = _content_text(message.get("content"))
            if MAX_ITERATIONS_NOTE_RE.search(text):
                iteration_hits += 1
            if LOOP_BREAKER_NOTE_RE.search(text):
                loop_breaker_hits += 1

        runs.append(
            ProfiledRun(
                conv_id=conv_id,
                profile=binding.agent_profile,
                is_child=bool(binding.is_child),
                model=str(binding.model or ""),
                message_count=len(message_rows),
                tool_calls=sum(call_counts.values()),
                tool_errors=sum(error_counts.values()),
                tool_call_counts=dict(call_counts),
                error_tools=dict(error_counts),
                used_tools=sorted(call_counts),
                max_iteration_hits=iteration_hits,
                loop_breaker_hits=loop_breaker_hits,
                prefix_tokens=_prefix_tokens(conv_dir),
            )
        )
    return runs


def error_hotspots(runs: list[ProfiledRun]) -> list[tuple[str, int, int]]:
    """``(tool, errors, calls)`` for tools with enough calls to matter."""
    calls: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    for run in runs:
        for tool, n in run.tool_call_counts.items():
            calls[tool] += n
        for tool, n in run.error_tools.items():
            errors[tool] += n
    hot: list[tuple[str, int, int]] = []
    for tool in set(calls) | set(errors):
        n_calls = calls.get(tool, 0)
        n_errors = errors.get(tool, 0)
        if n_calls >= HOTSPOT_MIN_CALLS and n_errors / n_calls >= HOTSPOT_MIN_ERROR_RATE:
            hot.append((tool, n_errors, n_calls))
    hot.sort(key=lambda item: (-item[1] / item[2], item[0]))
    return hot


def model_stats(runs: list[ProfiledRun]) -> dict[str, dict[str, Any]]:
    """Per-model run/call/error totals over ``runs`` ("" = no model pinned)."""
    stats: dict[str, dict[str, Any]] = {}
    for run in runs:
        entry = stats.setdefault(run.model, {"runs": 0, "calls": 0, "errors": 0, "error_rate": 0.0})
        entry["runs"] += 1
        entry["calls"] += run.tool_calls
        entry["errors"] += run.tool_errors
    for entry in stats.values():
        entry["error_rate"] = entry["errors"] / entry["calls"] if entry["calls"] else 0.0
    return stats


def _propose_unused_tools_diff(location: Path, unused: list[str]) -> str | None:
    """Render a unified diff removing unused entries from a profile's tools.

    Handles both block-style (``tools:`` + ``  - name`` lines) and inline
    (``tools: a, b`` / ``tools: [a, b]``) lists. Returns None when the file
    cannot be read, declares no tool list, or the removal would empty it —
    a profile whose ENTIRE tool set is unused needs a human decision, not a
    mechanical trim.
    """
    try:
        original = location.read_text(encoding="utf-8")
    except OSError:
        return None

    lines = original.splitlines(keepends=True)
    # Locate the frontmatter block (between the first two delimiter lines).
    try:
        open_idx = next(i for i, line in enumerate(lines) if line.strip() == "---")
        close_idx = next(
            i for i, line in enumerate(lines[open_idx + 1 :], start=open_idx + 1) if line.strip() in ("---", "...")
        )
    except StopIteration:
        return None

    key_idx = None
    for i in range(open_idx + 1, close_idx):
        if _TOOLS_KEY_RE.match(lines[i]):
            key_idx = i
            break
    if key_idx is None:
        return None

    unused_set = set(unused)
    match = _TOOLS_KEY_RE.match(lines[key_idx])
    assert match is not None
    indent, key, inline = match.group(1), match.group(2), match.group(3).strip()

    def _line_end(line: str) -> str:
        return "\n" if line.endswith("\n") else ""

    if inline:
        # Inline list: `tools: [a, b]` or `tools: a, b`.
        body = inline
        bracketed = body.startswith("[") and body.endswith("]")
        if bracketed:
            body = body[1:-1]
        entries = [part.strip() for part in body.split(",") if part.strip()]
        kept = [entry for entry in entries if entry not in unused_set]
        if not kept or len(kept) == len(entries):
            return None
        new_line = (
            f"{indent}{key}: " + (f"[{', '.join(kept)}]" if bracketed else ", ".join(kept)) + _line_end(lines[key_idx])
        )
        new_lines = lines[:key_idx] + [new_line] + lines[key_idx + 1 :]
    else:
        # Block list: consume `- name` items until a non-item line.
        entry_ranges: list[tuple[int, str]] = []
        i = key_idx + 1
        while i < close_idx:
            item = _LIST_ITEM_RE.match(lines[i])
            if item is None:
                break
            entry_ranges.append((i, item.group(2).strip()))
            i += 1
        if not entry_ranges:
            return None
        kept = [(idx, name) for idx, name in entry_ranges if name not in unused_set]
        if not kept or len(kept) == len(entry_ranges):
            return None
        removed = {idx for idx, _ in entry_ranges} - {idx for idx, _ in kept}
        new_lines = [line for idx, line in enumerate(lines) if idx not in removed]

    return "".join(
        unified_diff(
            lines,
            new_lines,
            fromfile=f"a/{location.name}",
            tofile=f"b/{location.name}",
        )
    )


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def review_profiles(config, *, profile_name: str | None = None) -> list[ProfileReview]:
    """Scan profiled runs and build one :class:`ProfileReview` per profile.

    ``profile_name`` narrows the review to a single profile. Findings are
    deterministic observations; proposals are unified-diff texts a human may
    apply — this function never writes to ``agents/<name>.md``.
    """
    runs = scan_profiled_runs(config)
    grouped: dict[str, list[ProfiledRun]] = defaultdict(list)
    for run in runs:
        grouped[run.profile].append(run)
    if profile_name:
        grouped = {name: r for name, r in grouped.items() if name == profile_name}

    from .agents import discover_agents, index_agents  # deferred: agents imports skills

    profile_index = index_agents(discover_agents(config))

    reviews: list[ProfileReview] = []
    for name in sorted(grouped):
        profile_runs = grouped[name]
        profile_obj = profile_index.get(name)
        declared = list(profile_obj.tools) if profile_obj is not None else []
        findings: list[str] = []

        if profile_obj is None:
            findings.append(
                f"agent profile '{name}' is no longer discoverable — its binding references a "
                f"missing or invalid agents/{name}.md"
            )

        iteration_hits = sum(run.max_iteration_hits for run in profile_runs)
        if iteration_hits:
            findings.append(
                f"{iteration_hits} of {len(profile_runs)} run(s) hit the tool-iteration cap "
                f"(maxTurns truncation — prompt ambiguity or insufficient model capability)"
            )
        loop_breaker_hits = sum(run.loop_breaker_hits for run in profile_runs)
        if loop_breaker_hits:
            findings.append(f"{loop_breaker_hits} of {len(profile_runs)} run(s) tripped the loop-breaker")

        for tool, errors, calls in error_hotspots(profile_runs):
            findings.append(
                f"tool '{tool}' is an error hotspot ({errors}/{calls} calls, {errors / calls:.0%} error rate)"
            )

        for model, stats in model_stats(profile_runs).items():
            if model and stats["calls"] >= HOTSPOT_MIN_CALLS and stats["error_rate"] >= HOTSPOT_MIN_ERROR_RATE:
                findings.append(
                    f"model '{model}' shows an elevated tool-error rate "
                    f"({stats['errors']}/{stats['calls']} calls, {stats['error_rate']:.0%}) — possible model-tier mismatch"
                )

        # Build the review shell first so unused_tools/has_telemetry compute.
        review = ProfileReview(
            profile=name,
            location=str(profile_obj.location) if profile_obj is not None else "",
            runs=profile_runs,
            declared_tools=declared,
            findings=findings,
        )

        unused = review.unused_tools
        if unused and review.has_telemetry:
            findings.append(
                f"declared tools never used across {len(profile_runs)} profiled run(s): {', '.join(unused)}"
            )
            if len(profile_runs) >= MIN_RUNS_FOR_PROPOSAL and profile_obj is not None:
                diff = _propose_unused_tools_diff(profile_obj.location, unused)
                if diff:
                    review.proposals.append(
                        ProposedChange(
                            profile=name,
                            kind="unused-tools",
                            summary=(
                                f"Remove {len(unused)} declared tool(s) never used across "
                                f"{len(profile_runs)} profiled run(s): {', '.join(unused)}"
                            ),
                            filename=f"{_safe_filename(name)}.unused-tools.diff",
                            diff=diff,
                            target_path=str(profile_obj.location),
                        )
                    )
        reviews.append(review)
    return reviews


def reviews_to_json(reviews: list[ProfileReview]) -> list[dict[str, Any]]:
    """Machine-readable review payload (the ``review.json`` contract)."""
    payload: list[dict[str, Any]] = []
    for review in reviews:
        payload.append(
            {
                "profile": review.profile,
                "location": review.location,
                "runs": len(review.runs),
                "conversations": [run.conv_id for run in review.runs],
                "tool_calls": review.tool_calls,
                "tool_errors": review.tool_errors,
                "error_rate": round(review.error_rate, 3),
                "max_iteration_hits": review.max_iteration_hits,
                "loop_breaker_hits": review.loop_breaker_hits,
                "unused_tools": review.unused_tools,
                "model_stats": review.model_stats(),
                "findings": review.findings,
                "proposals": [asdict(proposal) for proposal in review.proposals],
                "run_details": [asdict(run) for run in review.runs],
            }
        )
    return payload


def build_report_markdown(reviews: list[ProfileReview]) -> str:
    """Render the human-reviewable Markdown summary of all profile reviews."""
    lines: list[str] = ["# Specialist run review", ""]
    if not reviews:
        lines.append("No profiled runs found — no conversation carries an `agent_profile` binding yet.")
        return "\n".join(lines)

    total_runs = sum(len(review.runs) for review in reviews)
    lines.append(f"Profiles reviewed: {len(reviews)} across {total_runs} profiled run(s).")
    lines.append("Proposals are advisory diffs for human approval — no profile definition was modified.")
    lines.append("")

    for review in reviews:
        lines.append(f"## Profile: {review.profile}")
        lines.append("")
        if review.location:
            lines.append(f"- Definition: `{review.location}`")
        lines.append(f"- Profiled runs: {len(review.runs)}")
        lines.append(
            f"- Tool calls: {review.tool_calls} ({review.tool_errors} errors, {review.error_rate:.0%} error rate)"
        )
        lines.append(f"- Iteration-cap truncations: {review.max_iteration_hits}")
        lines.append(f"- Loop-breaker trips: {review.loop_breaker_hits}")
        if review.unused_tools:
            lines.append(f"- Unused declared tools: {', '.join(f'`{t}`' for t in review.unused_tools)}")
        model_stats = review.model_stats()
        if model_stats:
            parts = [
                f"{model or '(default)'}: {stats['calls']} calls / {stats['errors']} errors"
                for model, stats in sorted(model_stats.items())
            ]
            lines.append(f"- By model: {'; '.join(parts)}")
        if review.findings:
            lines.append("")
            lines.append("### Findings")
            lines.append("")
            lines.extend(f"- {finding}" for finding in review.findings)
        if review.proposals:
            lines.append("")
            lines.append("### Proposed diffs (review before applying)")
            lines.append("")
            for proposal in review.proposals:
                lines.append(f"**{proposal.summary}** (`{proposal.filename}` → `{proposal.target_path}`)")
                lines.append("")
                lines.append("```diff")
                lines.extend(proposal.diff.splitlines())
                lines.append("```")
        lines.append("")
    return "\n".join(lines)


def write_review_artifacts(config, reviews: list[ProfileReview], *, now: datetime | None = None) -> Path:
    """Persist review artifacts under ``workspace/agent_reviews/<stamp>/``.

    Writes ``report.md`` (human summary), ``review.json`` (machine payload),
    and one ``<profile>.<kind>.diff`` file per proposal. Returns the stamp
    directory. This is the only write this module performs, and it is always
    inside the agent-writable workspace — never ``agents/<name>.md``.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    base = Path(config.workspace_path) / "agent_reviews"
    out_dir = base / stamp
    counter = 2
    while out_dir.exists():
        out_dir = base / f"{stamp}-{counter}"
        counter += 1
    out_dir.mkdir(parents=True)

    (out_dir / "report.md").write_text(build_report_markdown(reviews), encoding="utf-8")
    (out_dir / "review.json").write_text(json.dumps(reviews_to_json(reviews), indent=2) + "\n", encoding="utf-8")
    for review in reviews:
        for proposal in review.proposals:
            (out_dir / proposal.filename).write_text(proposal.diff, encoding="utf-8")
    log.info("Wrote specialist run review artifacts to %s", out_dir)
    return out_dir


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``python -m decafclaw.agent_review``."""
    parser = argparse.ArgumentParser(
        prog="python -m decafclaw.agent_review", description=__doc__.splitlines()[0] if __doc__ else None
    )
    parser.add_argument("--profile", help="review only this specialist profile")
    parser.add_argument("--json", action="store_true", help="print machine-readable findings instead of Markdown")
    parser.add_argument("--write", action="store_true", help="persist artifacts under workspace/agent_reviews/<stamp>/")
    args = parser.parse_args(argv)

    from .config import load_config  # deferred: keeps import cheap for tests

    config = load_config()
    reviews = review_profiles(config, profile_name=args.profile)

    if args.write:
        out_dir = write_review_artifacts(config, reviews)
        print(f"Wrote review artifacts for {len(reviews)} profile(s) to {out_dir}")
    if args.json:
        print(json.dumps(reviews_to_json(reviews), indent=2))
    else:
        print(build_report_markdown(reviews))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
