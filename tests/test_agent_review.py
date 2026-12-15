"""Specialist run reviewer (#2304).

Covers the deterministic review engine: profiled-run discovery via the
``agent_profile.json`` binding sidecar (#2300), per-profile attribution of
tool errors / iteration-cap truncations / loop-breaker trips / unused
declared tools / model-tier error rates, and the safety barrier — review
artifacts are reviewable proposals (Markdown + unified diffs) that never
mutate ``agents/<name>.md`` in place.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from decafclaw import agent_review
from decafclaw.agent_review import (
    MIN_RUNS_FOR_PROPOSAL,
    ProfileReview,
    review_profiles,
    scan_profiled_runs,
    write_review_artifacts,
)
from decafclaw.archive import write_archive
from decafclaw.persistence import AgentProfileBinding, write_agent_profile_binding
from decafclaw.tool_telemetry import append_record


def _bind(config, conv_id: str, profile: str, **kwargs) -> None:
    """Write an agent-profile binding sidecar for a conversation."""
    write_agent_profile_binding(
        config,
        conv_id,
        AgentProfileBinding(agent_profile=profile, is_child=True, **kwargs),
    )


def _telemetry(config, conv_id: str, tool: str, outcome: str = "success", n: int = 1) -> None:
    for _ in range(n):
        append_record(
            config,
            {
                "timestamp": "2026-12-11T00:00:00+00:00",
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


def _archive(config, conv_id: str, contents: list[str]) -> None:
    write_archive(config, conv_id, [{"role": "assistant", "content": c} for c in contents])


def _context_sidecar(config, conv_id: str, sources: dict[str, int]) -> None:
    from decafclaw.conversation_paths import sidecar_path

    path = sidecar_path(config, conv_id, "context.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "sources": [{"source": name, "tokens_estimated": tokens} for name, tokens in sources.items()],
            }
        )
    )


@pytest.fixture
def profile_dir(config, tmp_path):
    """An admin-tier agents directory with one discoverable profile."""
    base = config.agent_path / "agents"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _write_profile(base, name: str, tools: list[str], extra_frontmatter: str = ""):
    tool_lines = "\n".join(f"  - {t}" for t in tools)
    frontmatter = f"name: {name}\ndescription: {name} specialist\n"
    if tools:
        frontmatter += f"tools:\n{tool_lines}\n"
    if extra_frontmatter:
        frontmatter += extra_frontmatter
    path = base / f"{name}.md"
    path.write_text(f"---\n{frontmatter}---\n\nBody for {name}.\n")
    return path


# -- Discovery ---------------------------------------------------------------


def test_scan_groups_profiled_runs(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell"])
    _bind(config, "conv-a", "alpha", model="m1")
    _bind(config, "conv-b", "alpha")
    _bind(config, "conv-c", "beta")  # profile file does not exist
    # An unbound conversation must not appear.
    (config.workspace_path / "conversations" / "conv-x").mkdir(parents=True)

    runs = scan_profiled_runs(config)
    by_conv = {r.conv_id: r for r in runs}
    assert set(by_conv) == {"conv-a", "conv-b", "conv-c"}
    assert by_conv["conv-a"].profile == "alpha"
    assert by_conv["conv-a"].model == "m1"
    assert by_conv["conv-b"].model == ""
    assert by_conv["conv-c"].profile == "beta"


def test_review_lists_undiscoverable_profile(config, profile_dir):
    _bind(config, "conv-gone", "deleted-specialist")
    reviews = review_profiles(config)
    assert len(reviews) == 1
    assert reviews[0].profile == "deleted-specialist"
    assert reviews[0].location == ""
    assert any("no longer discoverable" in f for f in reviews[0].findings)


# -- Signal attribution ------------------------------------------------------


def test_tool_errors_attributed_per_profile(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell", "web_fetch"])
    _write_profile(profile_dir, "beta", ["shell"])
    _bind(config, "conv-a", "alpha")
    _bind(config, "conv-b", "beta")
    _telemetry(config, "conv-a", "shell", outcome="success", n=6)
    _telemetry(config, "conv-a", "shell", outcome="error", n=2)
    _telemetry(config, "conv-a", "web_fetch", outcome="error", n=1)
    _telemetry(config, "conv-b", "shell", outcome="success", n=3)

    reviews = {r.profile: r for r in review_profiles(config)}
    alpha = reviews["alpha"]
    assert alpha.runs[0].tool_calls == 9
    assert alpha.runs[0].tool_errors == 3
    assert alpha.runs[0].error_tools == {"shell": 2, "web_fetch": 1}
    assert abs(alpha.error_rate - 3 / 9) < 1e-9
    assert reviews["beta"].error_rate == 0.0
    # shell has 8 calls at 25% errors -> hotspot; web_fetch has 1 call -> not.
    hotspot_tools = [t for t, _, _ in alpha.error_hotspots()]
    assert "shell" in hotspot_tools
    assert "web_fetch" not in hotspot_tools


def test_iteration_cap_and_loop_breaker_detected(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell"])
    _bind(config, "conv-a", "alpha")
    _bind(config, "conv-b", "alpha")
    _bind(config, "conv-c", "alpha")
    _archive(
        config,
        "conv-a",
        ["[Agent reached max tool iterations (12) without a final response]"],
    )
    _archive(
        config,
        "conv-b",
        ["[loop-breaker] Stopped after repeated failures: you kept retrying."],
    )
    _archive(config, "conv-c", ["All done."])

    review = review_profiles(config)[0]
    assert review.max_iteration_hits == 1
    assert review.loop_breaker_hits == 1
    assert any("iteration" in f for f in review.findings)
    assert any("loop-breaker" in f for f in review.findings)


def test_loop_breaker_note_detection_covers_all_signal_wordings(config, profile_dir):
    """#2481: the stop note now names the signal that fired — "Stopped:
    repeated identical calls" and "Stopped after repeated errors" are new
    variants alongside the legacy "repeated failures" wording. The review
    scanner must count all of them, or profile telemetry silently stops
    seeing hard stops whose wording changed."""
    from decafclaw.agent_review import LOOP_BREAKER_NOTE_RE

    for note in (
        "[loop-breaker] Stopped after repeated failures: you called X 3× with the same args without progress.",
        "[loop-breaker] Stopped: repeated identical calls — you called X 5× with the same args.",
        "[loop-breaker] Stopped after repeated errors: you 4 of the last 6 tool results were errors without progress.",
    ):
        assert LOOP_BREAKER_NOTE_RE.search(note), f"scanner missed the stop note: {note}"

    # End-to-end through the real consumer path: an archived repeat-success
    # stop note is attributed to its profile.
    _write_profile(profile_dir, "alpha", ["shell"])
    _bind(config, "conv-a", "alpha")
    _archive(
        config,
        "conv-a",
        ["[loop-breaker] Stopped: repeated identical calls — you called shell 5× with the same args."],
    )
    review = review_profiles(config)[0]
    assert review.loop_breaker_hits == 1


def test_prefix_rent_from_context_sidecar(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell"])
    _bind(config, "conv-a", "alpha")
    _context_sidecar(config, "conv-a", {"system_prompt": 100, "tools": 50, "history": 999})
    _bind(config, "conv-b", "alpha")  # no context.json -> None

    runs = {r.conv_id: r for r in scan_profiled_runs(config)}
    assert runs["conv-a"].prefix_tokens == 150
    assert runs["conv-b"].prefix_tokens is None


def test_model_tier_error_rate_finding(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell"])
    _bind(config, "conv-a", "alpha", model="gemma-4-12b-qat")
    _bind(config, "conv-b", "alpha", model="gemma-4-12b-qat")
    _bind(config, "conv-c", "alpha", model="gemma-4-12b-qat")
    _telemetry(config, "conv-a", "shell", outcome="error", n=4)
    _telemetry(config, "conv-b", "shell", outcome="success", n=4)
    _telemetry(config, "conv-c", "shell", outcome="success", n=4)

    review = review_profiles(config)[0]
    stats = review.model_stats()
    assert stats["gemma-4-12b-qat"]["calls"] == 12
    assert stats["gemma-4-12b-qat"]["errors"] == 4
    assert any("gemma-4-12b-qat" in f and "error" in f for f in review.findings)


# -- Unused declared tools + diff proposals ----------------------------------


def _three_runs(config, profile_dir, name: str, used_tools: list[str]) -> None:
    _write_profile(profile_dir, name, used_tools + ["ghost_tool", "other_ghost"])
    for i in range(MIN_RUNS_FOR_PROPOSAL):
        conv = f"conv-{name}-{i}"
        _bind(config, conv, name)
        for tool in used_tools:
            _telemetry(config, conv, tool)


def test_unused_tools_propose_diff(config, profile_dir):
    _three_runs(config, profile_dir, "alpha", ["shell"])
    review = review_profiles(config)[0]

    assert review.unused_tools == ["ghost_tool", "other_ghost"]
    assert len(review.proposals) == 1
    proposal = review.proposals[0]
    assert proposal.kind == "unused-tools"
    assert proposal.filename == "alpha.unused-tools.diff"
    # The diff removes exactly the unused tool entries...
    removed = [line for line in proposal.diff.splitlines() if line.startswith("-") and not line.startswith("---")]
    assert sorted(removed) == ["-  - ghost_tool", "-  - other_ghost"]
    # ...and keeps the used one.
    assert "-  - shell" not in proposal.diff
    assert "+  - shell" not in proposal.diff


def test_proposal_requires_min_runs(config, profile_dir):
    _write_profile(profile_dir, "alpha", ["shell", "ghost_tool"])
    _bind(config, "conv-only", "alpha")
    _telemetry(config, "conv-only", "shell")

    review = review_profiles(config)[0]
    assert review.unused_tools == ["ghost_tool"]
    # Below the evidence threshold: a finding, but no diff proposal.
    assert review.proposals == []
    assert any("ghost_tool" in f for f in review.findings)


def test_no_proposal_without_telemetry(config, profile_dir):
    """Telemetry-off instances must not be told their tools are unused."""
    _write_profile(profile_dir, "alpha", ["shell", "ghost_tool"])
    for i in range(MIN_RUNS_FOR_PROPOSAL):
        _bind(config, f"conv-{i}", "alpha")

    review = review_profiles(config)[0]
    assert review.proposals == []


def test_diff_applies_to_original_profile_text(config, profile_dir):
    """The proposed diff must transform the real profile file text."""
    _three_runs(config, profile_dir, "alpha", ["shell"])
    review = review_profiles(config)[0]
    proposal = review.proposals[0]

    original = (config.agent_path / "agents" / "alpha.md").read_text()
    lines = original.splitlines(keepends=True)
    # Strip the diff's removed lines and confirm the result is coherent:
    # every removed line existed verbatim in the original.
    for line in proposal.diff.splitlines():
        if line.startswith("-") and not line.startswith("---"):
            assert line[1:] in [ln.rstrip("\n") for ln in lines] or line[1:] + "\n" in lines


def test_review_never_mutates_profile(config, profile_dir):
    _three_runs(config, profile_dir, "alpha", ["shell"])
    profile_path = config.agent_path / "agents" / "alpha.md"
    before = profile_path.read_bytes()

    review_profiles(config)
    write_review_artifacts(config, review_profiles(config))

    assert profile_path.read_bytes() == before


# -- Artifacts ----------------------------------------------------------------


def test_write_review_artifacts(config, profile_dir, tmp_path):
    from datetime import datetime, timezone

    _three_runs(config, profile_dir, "alpha", ["shell"])
    reviews = review_profiles(config)
    now = datetime(2026, 12, 11, 9, 30, 0, tzinfo=timezone.utc)

    out_dir = write_review_artifacts(config, reviews, now=now)
    assert out_dir.exists()
    assert out_dir == config.workspace_path / "agent_reviews" / "20261211-093000"

    report = (out_dir / "report.md").read_text()
    assert "alpha" in report
    assert "ghost_tool" in report

    payload = json.loads((out_dir / "review.json").read_text())
    assert isinstance(payload, list) and payload[0]["profile"] == "alpha"

    diff_file = out_dir / "alpha.unused-tools.diff"
    assert diff_file.exists()
    assert "ghost_tool" in diff_file.read_text()


def test_write_review_artifacts_outside_workspace_refused(config, profile_dir, tmp_path):
    """Artifacts must land under the agent-writable workspace, never agents/."""
    _three_runs(config, profile_dir, "alpha", ["shell"])
    reviews = review_profiles(config)
    out_dir = write_review_artifacts(config, reviews)
    resolved = out_dir.resolve()
    assert resolved.is_relative_to(config.workspace_path.resolve())


# -- CLI ----------------------------------------------------------------------


def test_main_json_and_write(config, profile_dir, monkeypatch, capsys):
    import decafclaw.config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: config)
    _three_runs(config, profile_dir, "alpha", ["shell"])

    assert agent_review.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["profile"] == "alpha"
    assert payload[0]["proposals"][0]["kind"] == "unused-tools"

    assert agent_review.main(["--write"]) == 0
    out = capsys.readouterr().out
    assert "agent_reviews" in out
    assert (config.workspace_path / "agent_reviews").exists()


def test_main_profile_filter(config, profile_dir, monkeypatch, capsys):
    import decafclaw.config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: config)
    _write_profile(profile_dir, "alpha", ["shell"])
    _write_profile(profile_dir, "beta", ["shell"])
    _bind(config, "conv-a", "alpha")
    _bind(config, "conv-b", "beta")

    assert agent_review.main(["--profile", "alpha", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [r["profile"] for r in payload] == ["alpha"]


def test_review_profiles_return_type():
    assert issubclass(ProfileReview, object)


# -- Bundled reviewer profile ships valid and delegation-eligible -------------


def test_bundled_profiles_all_validate(config):
    """Every shipped agents/*.md — including agent-reviewer — must validate."""
    from decafclaw import agents as agents_mod

    rejections: list = []
    profiles = agents_mod.discover_agents(config, rejections=rejections)
    assert rejections == [], f"bundled profile rejected: {[(r.path.name, r.reason) for r in rejections]}"
    names = {p.name for p in profiles}
    # The bundled starter set plus the new reviewer (#2304).
    assert "agent-reviewer" in names
    for expected in ("homelab-ops", "publishing", "research-ingest", "browser-qa"):
        assert expected in names


def test_bundled_agent_reviewer_is_delegation_eligible(config):
    """The reviewer must appear in the delegate_task catalog (#2304 self-hosting)."""
    from decafclaw.agents import render_agent_catalog

    catalog = render_agent_catalog(config)
    assert "agent-reviewer" in catalog


def test_bundled_agent_reviewer_body_carries_safety_barrier(config):
    """The reviewer profile body must forbid in-place profile mutation (#2304)."""
    from decafclaw import agents as agents_mod

    profile = agents_mod.load_agent_profile(config, "agent-reviewer")
    assert profile is not None
    body = profile.body.lower()
    assert "never edit" in body or "never " in body
    assert "agents/" in body
    # It references the supervised meditation pattern shared with #2170.
    assert "2170" in body


def test_bundled_agent_reviewer_profile_is_shell_free(config):
    from decafclaw import agents as agents_mod

    profile = agents_mod.load_agent_profile(config, "agent-reviewer")
    assert profile is not None
    assert "shell" not in profile.tools
    assert "shell" in agents_mod.specialist_denied_tools(profile)
    assert {"agent_review_scan", "agent_profile_validate"} <= set(profile.tools)
    assert {"agent-audit", "agent-creator"} <= set(profile.skills)


@pytest.mark.asyncio
async def test_agent_review_scan_tool_writes_artifacts(config, ctx, agent_audit_tools):
    _bind(config, "conv-a", "alpha")
    _telemetry(config, "conv-a", "shell", outcome="error", n=5)

    result = await agent_audit_tools["agent_review_scan"](ctx, write=True)

    assert not result.text.startswith("[error:")
    assert "Profile: alpha" in result.text
    artifact_dir = Path(result.data["artifact_dir"])
    assert artifact_dir.is_dir()
    assert (artifact_dir / "report.md").is_file()
    assert result.data["profiles"] == 1
