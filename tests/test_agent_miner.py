"""Periodic conversation miner (#2305).

Covers the deterministic pre-pass: streaming window filtering of
``tool_usage.jsonl``, skill co-occurrence pairs, skill-less interactive
session footprint themes, the empirical 90%-coverage minimal toolset,
suppression of patterns already covered by ``agents/<name>.md`` profiles,
schedule gaps, the provisional draft artifacts, and the never-install
safety barrier (drafts live only under ``workspace/agent_candidates/``).
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw import notifications
from decafclaw.agent_miner import (
    Candidate,
    SessionSlice,
    _telemetry_index,
    build_summary_markdown,
    cooccurrence_pairs,
    draft_candidate_markdown,
    iter_windowed_records,
    main,
    mine_candidates,
    minimal_toolset,
    notify_candidates,
    prefix_rent_summary,
    result_to_json,
    scan_sessions,
    schedule_gaps,
    skillless_themes,
    write_candidate_artifacts,
)
from decafclaw.archive import write_archive
from decafclaw.conversation_paths import conversation_dir
from decafclaw.tool_telemetry import append_record, iter_records, load_records

#: Fixed clock for every deterministic assertion.
NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
#: A telemetry timestamp inside the 45-day window.
IN_WINDOW = "2026-12-10T00:00:00+00:00"
#: A telemetry timestamp outside the 45-day window (since = 2026-10-28).
OUT_WINDOW = "2026-09-01T00:00:00+00:00"


def _telemetry(
    config, conv_id: str, tool: str, *, n: int = 1, outcome: str = "success", timestamp: str = IN_WINDOW
) -> None:
    for _ in range(n):
        append_record(
            config,
            {
                "timestamp": timestamp,
                "conv_id": conv_id,
                "tool": tool,
                "source": "core",
                "source_detail": "",
                "outcome": outcome,
                "duration_ms": 10,
                "input_bytes": 0,
                "output_bytes": 0,
            },
        )


def _session(config, conv_id: str, skills: list[str] | None = None, *, age_days: int = 0) -> None:
    """Create a conversation dir, optionally with a skills.json sidecar.

    ``age_days`` backdates the dir and every sidecar file so the recency
    signal (mtimes) sees the conversation as outside the window.
    """
    conv_dir = conversation_dir(config, conv_id, create=True)
    if skills is not None:
        (conv_dir / "skills.json").write_text(json.dumps({name: {} for name in skills}))
    if age_days:
        old = (NOW - timedelta(days=age_days)).timestamp()
        os.utime(conv_dir, (old, old))
        for path in conv_dir.iterdir():
            if path.is_file():
                os.utime(path, (old, old))


def _profile(base, name: str, tools: list[str] | None = None, skills: list[str] | None = None):
    """Write an admin-tier agent profile and return its path."""
    base.mkdir(parents=True, exist_ok=True)
    frontmatter = f"name: {name}\ndescription: {name} specialist\n"
    if tools:
        frontmatter += "tools:\n" + "".join(f"  - {tool}\n" for tool in tools)
    if skills:
        frontmatter += "skills:\n" + "".join(f"  - {skill}\n" for skill in skills)
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}---\n\nBody for {name}.\n")
    return path


@pytest.fixture
def profile_dir(config):
    base = config.agent_path / "agents"
    base.mkdir(parents=True, exist_ok=True)
    return base


# -- Streaming window filter -------------------------------------------------


def test_iter_windowed_records_filters_timestamps(config):
    _telemetry(config, "conv-a", "shell", timestamp=IN_WINDOW)
    _telemetry(config, "conv-a", "shell", timestamp=OUT_WINDOW)
    # Missing timestamp: unattributable records are kept (fail-open).
    _telemetry(config, "conv-a", "shell", timestamp="")
    # Corrupt lines are skipped, never fatal.
    from decafclaw.tool_telemetry import _usage_path

    with _usage_path(config).open("a", encoding="utf-8") as f:
        f.write("{not json}\n")

    since = NOW - timedelta(days=45)
    tools = [r["tool"] for r in iter_windowed_records(config, since=since)]
    assert tools == ["shell", "shell"]


def test_load_records_matches_iter_records(config):
    _telemetry(config, "conv-a", "shell", n=2)
    _telemetry(config, "conv-a", "shell", timestamp=OUT_WINDOW)
    assert load_records(config) == list(iter_records(config))


def test_telemetry_index_counts_calls_errors_and_tools(config):
    _telemetry(config, "conv-a", "shell", n=3)
    _telemetry(config, "conv-a", "shell", outcome="error")
    _telemetry(config, "conv-b", "web_fetch", n=2, timestamp=OUT_WINDOW)

    per_conv, tool_totals, records = _telemetry_index(config, since=NOW - timedelta(days=45))
    assert records == 4  # the two out-of-window records are excluded entirely
    assert per_conv["conv-a"].calls == 4
    assert per_conv["conv-a"].errors == 1
    assert per_conv["conv-a"].tool_counts["shell"] == 4
    assert per_conv["conv-a"].tool_errors["shell"] == 1
    assert tool_totals["shell"] == 4
    assert "web_fetch" not in tool_totals
    assert "conv-b" not in per_conv


# -- Session scan -------------------------------------------------------------


def test_scan_sessions_honors_window_and_reads_skills(config):
    _session(config, "recent", skills=["vault", "dream"])
    _session(config, "old-timer", skills=["vault"], age_days=60)

    per_conv, _, _ = _telemetry_index(config, since=NOW - timedelta(days=45))
    sessions = scan_sessions(config, since=NOW - timedelta(days=45), usage=per_conv)
    by_id = {s.conv_id: s for s in sessions}
    assert set(by_id) == {"recent"}
    assert by_id["recent"].activated_skills == ("dream", "vault")


# -- Minimal toolset ----------------------------------------------------------


def test_minimal_toolset_covers_ninety_percent():
    from collections import Counter

    totals = Counter({"a": 50, "b": 30, "c": 15, "d": 5})
    result = minimal_toolset(totals)
    assert result["tools"] == ["a", "b", "c"]
    assert result["coverage"] >= 0.9
    assert result["total_calls"] == 100


def test_minimal_toolset_empty_log():
    from collections import Counter

    assert minimal_toolset(Counter()) == {"tools": [], "coverage": 0.0, "total_calls": 0}


# -- Skill-less themes --------------------------------------------------------


def _slice(conv_id: str, tools: list[str], *, calls_per_tool: int = 10, skills: tuple[str, ...] = ()) -> SessionSlice:
    counts = {tool: calls_per_tool for tool in tools}
    return SessionSlice(
        conv_id=conv_id,
        activated_skills=skills,
        tool_calls=sum(counts.values()),
        tools=tuple(sorted(tools)),
        tool_counts=counts,
    )


def test_skillless_themes_clusters_and_solos():
    sessions = [
        _slice("conv-a", ["shell", "workspace_read"]),  # cluster member 1
        _slice("conv-b", ["shell", "workspace_read"]),  # cluster member 2
        _slice("conv-solo", ["ssh_exec"], calls_per_tool=25),  # solo observation
        _slice("conv-skilled", ["shell"], skills=("dream",)),  # has skills — excluded
        SessionSlice(
            conv_id="conv-child--child-x",
            activated_skills=(),
            tool_calls=30,
            tools=("shell",),
            tool_counts={"shell": 30},
        ),  # child — excluded
        _slice("conv-light", ["shell"], calls_per_tool=5),  # below min calls — excluded
    ]
    clusters, solos = skillless_themes(sessions)
    assert len(clusters) == 1
    cluster = clusters[0]
    assert cluster.tools == ("shell", "workspace_read")
    assert cluster.sessions == 2
    assert cluster.calls == 40
    assert cluster.tool_calls == {"shell": 20, "workspace_read": 20}
    assert [s.conv_id for s in solos] == ["conv-solo"]


# -- Skill co-occurrence ------------------------------------------------------


def _context_sidecar(config, conv_id: str, sources: dict[str, int]) -> None:
    from decafclaw.conversation_paths import sidecar_path

    path = sidecar_path(config, conv_id, "context.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"sources": [{"source": name, "tokens_estimated": tokens} for name, tokens in sources.items()]})
    )


def test_prefix_rent_summary_uses_context_json():
    def _slice_with_rent(conv_id: str, rent: int | None) -> SessionSlice:
        return SessionSlice(conv_id=conv_id, activated_skills=(), prefix_tokens=rent)

    sessions = [
        _slice_with_rent("a", 100),
        _slice_with_rent("b", 300),
        _slice_with_rent("c", None),  # no diagnostics — excluded
        _slice_with_rent("d", 0),  # zero rent — excluded
    ]
    summary = prefix_rent_summary(sessions)
    assert summary == {"count": 2, "median": 200, "p90": 300, "max": 300}


def test_scan_sessions_reads_context_json(config):
    _session(config, "conv-a")
    _context_sidecar(config, "conv-a", {"system_prompt": 1200, "tools": 800, "history": 5000})

    per_conv, _, _ = _telemetry_index(config, since=NOW - timedelta(days=45))
    sessions = scan_sessions(config, since=NOW - timedelta(days=45), usage=per_conv)
    assert len(sessions) == 1
    # Only prefix sources count; the variable "history" source is ignored.
    assert sessions[0].prefix_tokens == 2000


def test_cooccurrence_pairs_threshold_and_ordering():
    sessions = [
        _slice("conv-a", [], skills=("vault", "dream")),
        _slice("conv-b", [], skills=("vault", "dream")),
        _slice("conv-c", [], skills=("dream", "vault")),
        _slice("conv-d", [], skills=("vault", "ssh")),  # below threshold
        _slice("conv-e", [], skills=("vault",)),  # single skill — ignored
    ]
    pairs = cooccurrence_pairs(sessions)
    assert len(pairs) == 1
    assert pairs[0].skills == ("dream", "vault")
    assert pairs[0].session_count == 3
    assert pairs[0].sample_sessions == ["conv-a", "conv-b", "conv-c"]
    assert pairs[0].session_ids == ["conv-a", "conv-b", "conv-c"]


def test_pair_candidate_carries_tool_and_error_evidence(config):
    """Skill-pair candidates carry the same tool/error evidence as footprints."""
    for conv_id in ("conv-a", "conv-b", "conv-c"):
        _session(config, conv_id, skills=["skill-x", "skill-y"])
    _telemetry(config, "conv-a", "alpha_tool", n=6)
    _telemetry(config, "conv-a", "beta_tool", n=2, outcome="error")
    _telemetry(config, "conv-b", "alpha_tool", n=4)
    _telemetry(config, "conv-b", "beta_tool", n=2, outcome="error")
    _telemetry(config, "conv-c", "alpha_tool", n=2)
    _telemetry(config, "conv-c", "beta_tool", n=2, outcome="error")
    _session(config, "schedule-conv-d", skills=["skill-x", "skill-y"])

    result = mine_candidates(config, now=NOW)
    pair = next(candidate for candidate in result.candidates if candidate.kind == "skill-pair")

    evidence = pair.evidence
    assert evidence["sessions"] == 4
    assert evidence["scheduled_sessions"] == 1
    assert evidence["schedule_share"] == 0.25
    assert evidence["calls"] == 18
    assert evidence["errors"] == 6
    assert evidence["error_rate"] == 0.333
    assert pair.tier_hint == "frontier"
    assert evidence["tools"] == ["alpha_tool", "beta_tool"]
    assert evidence["tool_errors"] == {"alpha_tool": 0, "beta_tool": 6}
    assert evidence["tool_evidence"][1]["error_rate"] == 1.0

    draft = draft_candidate_markdown(pair)
    assert "  - alpha_tool" in draft
    assert "  - beta_tool" in draft
    assert "shell" not in draft


# -- Suppression --------------------------------------------------------------


def test_suppresses_cluster_covered_by_profile_tools(config, profile_dir):
    # Fictional tools: no bundled profile can accidentally cover them.
    _profile(profile_dir, "ops", tools=["alpha_tool", "beta_tool"])
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "alpha_tool", n=15)
    _telemetry(config, "conv-a", "beta_tool", n=15)
    _telemetry(config, "conv-b", "alpha_tool", n=15)
    _telemetry(config, "conv-b", "beta_tool", n=15)

    result = mine_candidates(config, now=NOW)
    assert result.candidates == []
    assert len(result.suppressed) == 1
    assert result.suppressed[0]["kind"] == "tool-footprint"
    assert result.suppressed[0]["covered_by"] == ["ops"]


def test_suppresses_pair_covered_by_profile_skills(config, profile_dir):
    _profile(profile_dir, "paired", skills=["skill-x", "skill-y"])
    for conv_id in ("conv-a", "conv-b", "conv-c"):
        _session(config, conv_id, skills=["skill-x", "skill-y"])

    result = mine_candidates(config, now=NOW)
    assert result.candidates == []
    assert len(result.suppressed) == 1
    assert result.suppressed[0]["kind"] == "skill-pair"
    assert result.suppressed[0]["covered_by"] == ["paired"]


def test_uncovered_patterns_become_candidates(config):
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "alpha_tool", n=15)
    _telemetry(config, "conv-a", "beta_tool", n=15)
    _telemetry(config, "conv-b", "alpha_tool", n=15)
    _telemetry(config, "conv-b", "beta_tool", n=15)
    for conv_id in ("conv-c", "conv-d", "conv-e"):
        _session(config, conv_id, skills=["skill-x", "skill-y"])

    result = mine_candidates(config, now=NOW)
    kinds = {candidate.kind for candidate in result.candidates}
    assert kinds == {"tool-footprint", "skill-pair"}
    names = {candidate.name for candidate in result.candidates}
    assert names == {"alpha-tool-beta-tool", "skill-x-skill-y"}


def test_tier_hint_follows_error_rate(config):
    _session(config, "conv-a")
    _session(config, "conv-b")
    # Clustered error rate: 20 errors / 100 calls = 20% → frontier.
    _telemetry(config, "conv-a", "gamma_tool", n=20, outcome="error")
    _telemetry(config, "conv-a", "gamma_tool", n=30)
    _telemetry(config, "conv-b", "gamma_tool", n=50)

    result = mine_candidates(config, now=NOW)
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.name == "gamma-tool"
    assert candidate.tier_hint == "frontier"
    assert "20%" in candidate.tier_rationale


def test_suppression_runs_before_capping_for_tool_footprints(config, profile_dir):
    # Regression (review of a844c410): the `top` cap used to be applied
    # before suppression, so more covered clusters than `top` could consume
    # every slot and hide a net-new pattern behind them — a false "(none)"
    # report. Six covered clusters (50 calls each, the busiest) precede one
    # net-new cluster (40 calls); with top=5 the old cap never examined it.
    covered_tools = [f"tool_{i}" for i in range(1, 7)]
    _profile(profile_dir, "ops", tools=covered_tools)
    for i, tool in enumerate(covered_tools):
        for suffix in ("a", "b"):
            _session(config, f"covered-{i}-{suffix}")
            _telemetry(config, f"covered-{i}-{suffix}", tool, n=25)
    for suffix in ("a", "b"):
        _session(config, f"fresh-{suffix}")
        _telemetry(config, f"fresh-{suffix}", "fresh_tool", n=20)

    result = mine_candidates(config, now=NOW)  # default top=5

    assert [candidate.name for candidate in result.candidates] == ["fresh-tool"]
    assert len(result.suppressed) == 6
    assert all(entry["covered_by"] == ["ops"] for entry in result.suppressed)


def test_suppression_runs_before_capping_for_skill_pairs(config, profile_dir):
    # Same contract for the skill-pair loop: with top=2, the two covered
    # pairs (busiest first) used to fill both slots, so the net-new pair
    # beyond them never surfaced.
    _profile(profile_dir, "paired-ab", skills=["skill-a", "skill-b"])
    _profile(profile_dir, "paired-ac", skills=["skill-a", "skill-c"])
    for i in range(6):
        _session(config, f"covered-b-{i}", skills=["skill-a", "skill-b"])
    for i in range(5):
        _session(config, f"covered-c-{i}", skills=["skill-a", "skill-c"])
    for i in range(3):
        _session(config, f"fresh-{i}", skills=["skill-d", "skill-e"])

    result = mine_candidates(config, now=NOW, top=2)

    assert [candidate.name for candidate in result.candidates] == ["skill-d-skill-e"]
    assert sorted(entry["pattern"] for entry in result.suppressed) == ["skill-a + skill-b", "skill-a + skill-c"]


# -- Drafts -------------------------------------------------------------------


def test_draft_markdown_is_a_valid_agent_profile(tmp_path):
    candidate = Candidate(
        name="shell-worker",
        kind="tool-footprint",
        tier_hint="local-fast",
        tier_rationale="observed tool-error rate 0% — routine work",
        evidence={
            "description": "Specialist for shell work (2 sessions / 40 calls in 45 days)",
            "sessions": 2,
            "calls": 40,
            "errors": 0,
            "error_rate": 0.0,
            "tools": ["shell", "wait"],
            "summary_line": "2 sessions / 40 calls — shell, wait",
            "draft_note": "Review before installing.",
            "body_guidance": "You own shell work.",
        },
    )
    path = tmp_path / "shell-worker.md"
    path.write_text(draft_candidate_markdown(candidate), encoding="utf-8")

    from decafclaw.agents import parse_agent_md

    profile = parse_agent_md(path)
    assert profile is not None
    assert profile.name == "shell-worker"
    # Shell never rides a draft's allowlist (#2523/#2527): the paired-skill
    # principle moves command work into a skill tool instead.
    assert profile.tools == ["wait"]
    assert not profile.allow_shell
    assert profile.mode == "subagent"


def test_skill_pair_draft_pins_skills(tmp_path):
    candidate = Candidate(
        name="vault-dream",
        kind="skill-pair",
        tier_hint="local-fast",
        tier_rationale="no tool-error signal",
        evidence={
            "description": "Specialist pairing vault and dream (3 sessions in 45 days)",
            "sessions": 3,
            "skills": ["dream", "vault"],
            "summary_line": "3 sessions — dream + vault",
            "draft_note": "Review before installing.",
            "body_guidance": "You own dream work.",
        },
    )
    path = tmp_path / "vault-dream.md"
    path.write_text(draft_candidate_markdown(candidate), encoding="utf-8")

    from decafclaw.agents import parse_agent_md

    profile = parse_agent_md(path)
    assert profile is not None
    assert profile.skills == ["dream", "vault"]
    assert profile.tools == []


# -- Artifacts ----------------------------------------------------------------


def test_write_candidate_artifacts(config):
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "gamma_tool", n=25)
    _telemetry(config, "conv-b", "gamma_tool", n=25)

    result = mine_candidates(config, now=NOW)
    assert len(result.candidates) == 1
    out_dir = write_candidate_artifacts(config, result, now=NOW)

    assert (out_dir / "report.md").read_text(encoding="utf-8").startswith("# Specialist miner summary")
    payload = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
    assert payload["candidates"][0]["name"] == "gamma-tool"
    draft = out_dir / "drafts" / "gamma-tool.md"
    assert draft.exists()
    assert "PROVISIONAL DRAFT" in draft.read_text(encoding="utf-8")

    # A same-second second run gets a numbered directory, never an overwrite.
    out_dir2 = write_candidate_artifacts(config, result, now=NOW)
    assert out_dir2 != out_dir
    assert out_dir2.name.endswith("-2")


def test_summary_markdown_is_bounded_and_complete(config):
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "gamma_tool", n=25)
    _telemetry(config, "conv-b", "gamma_tool", n=25)

    result = mine_candidates(config, now=NOW)
    summary = build_summary_markdown(result)
    assert "gamma-tool" in summary
    assert "Net-new candidates (1)" in summary
    assert "Observed tools:" in summary
    assert "errors:" in summary
    assert "scheduled:" in summary
    payload = result_to_json(result)
    assert payload["minimal_toolset"]["coverage"] >= 0.9
    evidence = payload["candidates"][0]["evidence"]
    assert evidence["tool_evidence"][0]["tool"] == "gamma_tool"
    assert evidence["error_rate"] == 0.0
    assert "scheduled_sessions" in evidence


# -- Paired-skill bundles (#2527) ----------------------------------------------


def _footprint_fixture(config):
    """Two sessions sharing one non-shell tool footprint, mined and written."""
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "alpha_tool", n=15)
    _telemetry(config, "conv-a", "beta_tool", n=10)
    _telemetry(config, "conv-b", "alpha_tool", n=15)
    _telemetry(config, "conv-b", "beta_tool", n=10)
    result = mine_candidates(config, now=NOW)
    out_dir = write_candidate_artifacts(config, result, now=NOW)
    return result, out_dir


def test_footprint_candidate_emits_profile_and_skill_skeleton(config):
    from decafclaw.agents import parse_agent_md
    from decafclaw.skills import validate_skill_md

    result, out_dir = _footprint_fixture(config)
    assert [c.name for c in result.candidates] == ["alpha-tool-beta-tool"]
    drafts = out_dir / "drafts"

    # The profile draft names exactly the paired-skill tools it needs.
    profile_draft = drafts / "alpha-tool-beta-tool.md"
    assert profile_draft.is_file()
    profile = parse_agent_md(profile_draft)
    assert profile is not None
    assert profile.tools == ["alpha_tool", "beta_tool"]

    # The paired-skill skeleton ships next to it: SKILL.md + tools.py stubs.
    skill_dir = drafts / "skills" / "alpha-tool-beta-tool-skill"
    skill_md = skill_dir / "SKILL.md"
    tools_py = skill_dir / "tools.py"
    assert skill_md.is_file(), "paired-skill SKILL.md stub missing"
    assert tools_py.is_file(), "paired-skill tools.py stub missing"

    # The skeleton passes the real discovery-level skill validation.
    validation = validate_skill_md(skill_md)
    assert validation.ok, validation.first_failure
    assert (validation.meta or {}).get("name") == "alpha-tool-beta-tool-skill"

    # tools.py is valid Python exporting one loud-failing stub per observed tool.
    namespace: dict = {}
    exec(compile(tools_py.read_text(encoding="utf-8"), str(tools_py), "exec"), namespace)
    tools = namespace["TOOLS"]
    assert set(tools) == {"alpha_tool", "beta_tool"}
    for name, func in tools.items():
        assert callable(func)
        assert name in (func.__doc__ or ""), f"stub {name} has no docstring naming it"
        with pytest.raises(NotImplementedError):
            func(None)
    assert namespace["TOOL_DEFINITIONS"], "stub bundle must keep the tools contract structurally complete"

    # The summary tells the synthesis pass about the bundle.
    summary = build_summary_markdown(result)
    assert "alpha-tool-beta-tool-skill" in summary


def test_bundled_drafts_never_grant_shell(config):
    from decafclaw.agents import SHELL_TOOL_FAMILY, parse_agent_md

    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "shell", n=15)
    _telemetry(config, "conv-a", "alpha_tool", n=10)
    _telemetry(config, "conv-b", "shell", n=15)
    _telemetry(config, "conv-b", "alpha_tool", n=10)
    result = mine_candidates(config, now=NOW)
    out_dir = write_candidate_artifacts(config, result, now=NOW)
    drafts = out_dir / "drafts"

    profile = parse_agent_md(drafts / "shell-alpha-tool.md")
    assert profile is not None
    assert profile.tools == ["alpha_tool"], "shell must be stripped from the draft allowlist"
    assert not profile.allow_shell
    assert not (set(profile.tools) & SHELL_TOOL_FAMILY)

    # The paired-skill stubs skip the shell-family tool too.
    tools_src = (drafts / "skills" / "shell-alpha-tool-skill" / "tools.py").read_text(encoding="utf-8")
    namespace: dict = {}
    exec(compile(tools_src, "tools.py", "exec"), namespace)
    assert set(namespace["TOOLS"]) == {"alpha_tool"}
    assert "def shell(" not in tools_src


def test_shell_only_footprint_gets_note_instead_of_skill(config):
    # `shell_background_stop` is shell-family but no bundled profile declares
    # it, so the footprint surfaces as a candidate — and still gets no skill.
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "shell_background_stop", n=25)
    _telemetry(config, "conv-b", "shell_background_stop", n=25)
    result = mine_candidates(config, now=NOW)
    assert [c.name for c in result.candidates] == ["shell-background-stop"]
    out_dir = write_candidate_artifacts(config, result, now=NOW)
    drafts = out_dir / "drafts"

    assert (drafts / "shell-background-stop.md").is_file()
    assert (drafts / "shell-background-stop.note.md").is_file(), "shell-only footprint must not invent a skill"
    assert not (drafts / "skills" / "shell-background-stop-skill").exists()
    assert "shell" in (drafts / "shell-background-stop.note.md").read_text(encoding="utf-8")


def test_candidate_without_tool_evidence_gets_note(config):
    from decafclaw.agents import parse_agent_md

    for conv_id in ("conv-a", "conv-b", "conv-c"):
        _session(config, conv_id, skills=["skill-x", "skill-y"])
    result = mine_candidates(config, now=NOW)
    out_dir = write_candidate_artifacts(config, result, now=NOW)
    drafts = out_dir / "drafts"

    # No telemetry behind the pair: no invented skill, a note instead (#2525).
    assert (drafts / "skill-x-skill-y.note.md").is_file()
    assert not (drafts / "skills" / "skill-x-skill-y-skill").exists()
    note = (drafts / "skill-x-skill-y.note.md").read_text(encoding="utf-8")
    assert "pinned" in note.lower()

    # The profile draft still pins the skills — they own the deterministic work.
    profile = parse_agent_md(drafts / "skill-x-skill-y.md")
    assert profile is not None
    assert profile.skills == ["skill-x", "skill-y"]
    assert profile.tools == []

    summary = build_summary_markdown(result)
    assert "skill-x-skill-y.note.md" in summary


def _agent_creator_tools():
    """Load the bundled agent-creator skill's tools without activating it."""
    import decafclaw
    from decafclaw.skills import SkillInfo
    from decafclaw.tools.native_tools import _load_native_tools

    root = Path(decafclaw.__file__).parent / "skills" / "agent-creator"
    info = SkillInfo(
        name="agent-creator",
        description="authoring guide",
        location=root,
        has_native_tools=True,
        tools_location=root,
        trust_tier="bundled",
    )
    tools, _definitions, _module = _load_native_tools(info)
    return tools


def test_agent_profile_validate_accepts_generated_profile_draft(config, ctx):
    _, out_dir = _footprint_fixture(config)
    draft_text = (out_dir / "drafts" / "alpha-tool-beta-tool.md").read_text(encoding="utf-8")

    report = _agent_creator_tools()["agent_profile_validate"](ctx, text=draft_text)

    assert report.data["ok"] is True, report.text
    assert report.data["profile"]["tools"] == ["alpha_tool", "beta_tool"]


# -- Notification -------------------------------------------------------------


def test_notify_candidates_writes_inbox(config):
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "gamma_tool", n=25)
    _telemetry(config, "conv-b", "gamma_tool", n=25)

    result = mine_candidates(config, now=NOW)
    asyncio.run(notify_candidates(config, result))

    from decafclaw.notifications import read_inbox

    records, _ = read_inbox(config)
    assert len(records) == 1
    assert records[0].title == "Agent miner: 1 net-new specialist candidate(s)"
    assert records[0].category == "agents"


def test_notify_candidates_fails_open(config, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("inbox unavailable")

    monkeypatch.setattr(notifications, "notify", _boom)
    result = mine_candidates(config, now=NOW)
    # Must not propagate — a notification is a courtesy, not a gate.
    asyncio.run(notify_candidates(config, result))


# -- Schedule gaps ------------------------------------------------------------


def test_schedule_gaps_flags_missing_required_skills(config):
    schedules = config.agent_path / "schedules"
    schedules.mkdir(parents=True, exist_ok=True)
    (schedules / "no-gate.md").write_text('---\nschedule: "0 3 * * *"\n---\n\nDo the thing.\n')
    (schedules / "gated.md").write_text(
        '---\nschedule: "0 4 * * *"\nrequired-skills:\n  - dream\n---\n\nDo the thing.\n'
    )

    gaps = schedule_gaps(config)
    names = [gap["name"] for gap in gaps]
    assert "no-gate" in names
    assert "gated" not in names


# -- CLI ----------------------------------------------------------------------


def test_cli_main_json_and_write(config, monkeypatch, capsys):
    from decafclaw import config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: config)
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "gamma_tool", n=25)
    _telemetry(config, "conv-b", "gamma_tool", n=25)

    assert main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["conversations"] == 2
    assert payload["candidates"][0]["name"] == "gamma-tool"

    assert main(["--write"]) == 0
    out = capsys.readouterr().out
    assert "Wrote miner artifacts" in out
    assert (config.workspace_path / "agent_candidates").is_dir()


# -- Bundled profile ----------------------------------------------------------


def test_bundled_agent_miner_profile_is_discovered(config):
    from decafclaw.agents import load_agent_profile, specialist_denied_tools

    profile = load_agent_profile(config, "agent-miner")
    assert profile is not None
    assert profile.trust_tier == "bundled"
    assert profile.mode in ("subagent", "all")
    assert "shell" not in profile.tools
    # The specialist machinery denies shell by default; the profile does not
    # need to repeat it in disallowed_tools.
    assert "shell" in specialist_denied_tools(profile)
    assert {"agent_miner_scan", "agent_profile_validate"} <= set(profile.tools)
    assert {"agent-audit", "agent-creator"} <= set(profile.skills)


@pytest.mark.asyncio
async def test_agent_miner_scan_tool_writes_artifacts(config, ctx, agent_audit_tools):
    _session(config, "conv-a")
    _session(config, "conv-b")
    _telemetry(config, "conv-a", "gamma_tool", n=25)
    _telemetry(config, "conv-b", "gamma_tool", n=25)

    result = await agent_audit_tools["agent_miner_scan"](ctx, days=45, top=5, write=True)

    assert not result.text.startswith("[error:")
    assert "gamma-tool" in result.text
    artifact_dir = Path(result.data["artifact_dir"])
    assert artifact_dir.is_dir()
    assert (artifact_dir / "drafts" / "gamma-tool.md").is_file()
    assert result.data["candidates"] >= 1


# -- End to end ---------------------------------------------------------------


def test_mine_candidates_end_to_end(config, profile_dir):
    # A covered pattern (an existing profile owns the tools) plus a net-new
    # one, plus a schedule gap and out-of-window noise. Fictional tool names
    # keep the assertions independent of the bundled starter profiles.
    _profile(profile_dir, "ops", tools=["alpha_tool", "beta_tool"])
    _session(config, "covered-a")
    _session(config, "covered-b")
    _telemetry(config, "covered-a", "alpha_tool", n=15)
    _telemetry(config, "covered-a", "beta_tool", n=15)
    _telemetry(config, "covered-b", "alpha_tool", n=15)
    _telemetry(config, "covered-b", "beta_tool", n=15)

    _session(config, "fresh-a")
    _session(config, "fresh-b")
    _telemetry(config, "fresh-a", "gamma_tool", n=25)
    _telemetry(config, "fresh-b", "gamma_tool", n=25)

    _session(config, "stale", skills=["vault", "dream"], age_days=60)
    _telemetry(config, "stale", "vault_write", timestamp=OUT_WINDOW)

    schedules = config.agent_path / "schedules"
    schedules.mkdir(parents=True, exist_ok=True)
    (schedules / "ungated.md").write_text('---\nschedule: "0 3 * * *"\n---\n\nDo the thing.\n')

    result = mine_candidates(config, now=NOW)

    assert result.window_days == 45
    assert result.conversations == 4  # the stale session is outside the window
    assert result.telemetry_records == 110
    assert result.minimal_toolset["coverage"] >= 0.9
    assert [c.name for c in result.candidates] == ["gamma-tool"]
    assert result.suppressed[0]["covered_by"] == ["ops"]
    assert [gap["name"] for gap in result.schedule_gaps] == ["ungated"]
    assert "ops" in result.known_profiles

    # The archive of a conversation is never read by the miner — writing one
    # must not change the aggregation (recency comes from sidecar mtimes).
    write_archive(config, "fresh-a", [{"role": "assistant", "content": "ignored"}])
    result2 = mine_candidates(config, now=NOW)
    assert result2.conversations == result.conversations
    assert [c.name for c in result2.candidates] == [c.name for c in result.candidates]
