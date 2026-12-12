"""Tests for the bundled deploy_watch skill (#2334).

The skill runs on the delayed wake turn a forward deploy schedules. Its
``deploy_watch_scan`` tool deterministically collects the post-deploy
window (journalctl lines since the deploy timestamp, plus an optional
watchdog state claim) and classifies it into findings. The LLM judges
from those findings; these tests cover the deterministic half: a clean
window must classify clean, and injected error/warning bursts, tracebacks,
PRE_COMPOSE timeouts, malformed/empty responses, MCP retry churn, and
restart loops must each produce a finding with counts and samples.
"""

from __future__ import annotations

import json

import pytest

from decafclaw.skills.deploy_watch.tools import (
    SkillConfig,
    deploy_watch_scan,
    init,
    read_watchdog_claim,
    scan_log_lines,
)

CLEAN_LINES = [
    "2026-12-11T21:30:01+00:00 host decafclaw[123]: INFO heartbeat ok",
    "2026-12-11T21:30:31+00:00 host decafclaw[123]: INFO turn completed in 2.1s",
    "2026-12-11T21:31:02+00:00 host decafclaw[123]: DEBUG MCP server alpha: connected (3 tools)",
    "2026-12-11T21:31:30+00:00 host decafclaw[123]: INFO scheduled wake dispatched",
]


def _categories(result):
    return {f["category"] for f in result["findings"]}


def test_scan_clean_window_has_no_findings():
    result = scan_log_lines(CLEAN_LINES)
    assert result["clean"] is True
    assert result["findings"] == []
    assert result["line_count"] == len(CLEAN_LINES)


def test_scan_distinguishes_clean_from_injected_error_burst():
    """The issue's core behavior: clean window vs error burst."""
    clean = scan_log_lines(CLEAN_LINES)
    burst_lines = CLEAN_LINES + [
        f"2026-12-11T21:32:{i:02d}+00:00 host decafclaw[123]: ERROR boom {i}" for i in range(6)
    ]
    burst = scan_log_lines(burst_lines)
    assert clean["clean"] is True
    assert burst["clean"] is False
    finding = next(f for f in burst["findings"] if f["category"] == "error_burst")
    assert finding["count"] == 6
    assert finding["samples"], "a finding must carry log evidence"


def test_scan_below_warning_threshold_stays_clean():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host decafclaw[123]: WARNING disk usage 70%",
        "2026-12-11T21:32:02+00:00 host decafclaw[123]: WARNING slow turn 8.2s",
    ]
    result = scan_log_lines(lines)
    assert result["clean"] is True


def test_scan_detects_warning_burst():
    lines = CLEAN_LINES + [f"2026-12-11T21:32:{i:02d}+00:00 host decafclaw[123]: WARNING flake {i}" for i in range(12)]
    result = scan_log_lines(lines)
    assert result["clean"] is False
    finding = next(f for f in result["findings"] if f["category"] == "warning_burst")
    assert finding["count"] == 12


def test_scan_detects_traceback():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host decafclaw[123]: ERROR handler failed",
        "Traceback (most recent call last):",
        '  File "decafclaw/agent.py", line 1, in run',
        "ValueError: bad value",
    ]
    result = scan_log_lines(lines)
    assert "traceback" in _categories(result)
    finding = next(f for f in result["findings"] if f["category"] == "traceback")
    assert finding["count"] >= 1
    assert any("Traceback" in s for s in finding["samples"])


def test_scan_detects_pre_compose_timeout():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host decafclaw[123]: WARNING PRE_COMPOSE hook timed out after 30s",
    ]
    result = scan_log_lines(lines)
    assert "pre_compose_timeout" in _categories(result)


def test_scan_detects_malformed_and_empty_responses():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host decafclaw[123]: ERROR MALFORMED_RESPONSE from provider",
        "2026-12-11T21:32:02+00:00 host decafclaw[123]: WARNING empty response from model, retrying",
    ]
    result = scan_log_lines(lines)
    assert "malformed_response" in _categories(result)


def test_scan_detects_restart_loop():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host systemd[1]: Started decafclaw.service - DecafClaw.",
        "2026-12-11T21:32:20+00:00 host systemd[1]: Started decafclaw.service - DecafClaw.",
        "2026-12-11T21:32:40+00:00 host systemd[1]: Started decafclaw.service - DecafClaw.",
    ]
    result = scan_log_lines(lines)
    assert "restart_loop" in _categories(result)


def test_scan_ignores_a_single_start():
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host systemd[1]: Started decafclaw.service - DecafClaw.",
    ]
    result = scan_log_lines(lines)
    assert result["clean"] is True


def test_scan_detects_mcp_retry_churn():
    lines = CLEAN_LINES + [
        f"2026-12-11T21:32:{i:02d}+00:00 host decafclaw[123]: WARNING MCP server mordecai: retrying connection (attempt {i + 1})"
        for i in range(6)
    ]
    result = scan_log_lines(lines)
    assert "mcp_retry_churn" in _categories(result)


def test_scan_thresholds_are_configurable():
    cfg = SkillConfig(error_threshold=2)
    lines = CLEAN_LINES + [
        "2026-12-11T21:32:01+00:00 host decafclaw[123]: ERROR boom 1",
        "2026-12-11T21:32:02+00:00 host decafclaw[123]: ERROR boom 2",
    ]
    assert scan_log_lines(lines)["clean"] is True  # default threshold not met
    assert scan_log_lines(lines, cfg)["clean"] is False


@pytest.mark.asyncio
async def test_deploy_watch_tools_register_via_skill_loader(ctx):
    """The skill loader discovers deploy_watch and registers deploy_watch_scan."""
    from decafclaw.skills import discover_skills
    from decafclaw.tools.skill_tools import activate_skill_internal

    skills = discover_skills(ctx.config)
    info = next((s for s in skills if s.name == "deploy_watch"), None)
    assert info is not None, "deploy_watch skill not found in bundled skills"
    assert info.has_native_tools, "deploy_watch skill should have native tools"

    await activate_skill_internal(ctx, info)

    assert "deploy_watch_scan" in ctx.tools.extra
    def_names = {d["function"]["name"] for d in ctx.tools.extra_definitions}
    assert "deploy_watch_scan" in def_names


# -- Watchdog claim ---------------------------------------------------------------


def test_read_watchdog_claim_reads_last_valid_line(tmp_path):
    state = tmp_path / "state.jsonl"
    state.write_text(
        json.dumps({"state": "ready", "pid": 1})
        + "\n"
        + "not json\n"
        + json.dumps({"state": "starting", "pid": 2})
        + "\n"
    )
    claim = read_watchdog_claim(str(state))
    assert claim is not None
    assert claim["state"] == "starting"


def test_read_watchdog_claim_missing_file_is_none(tmp_path):
    assert read_watchdog_claim(str(tmp_path / "nope.jsonl")) is None


def test_scan_includes_watchdog_claim():
    result = scan_log_lines(CLEAN_LINES, watchdog={"state": "ready", "pid": 1})
    assert result["watchdog"] == {"state": "ready", "pid": 1}
    assert result["clean"] is True


# -- Tool wrapper -------------------------------------------------------------------


def test_tool_fail_open_when_journalctl_is_missing(ctx, monkeypatch):
    """No journalctl (e.g. macOS dev hosts): report unavailability, never raise."""
    import subprocess

    def missing(*args, **kwargs):
        raise FileNotFoundError("journalctl")

    monkeypatch.setattr(subprocess, "run", missing)
    result = deploy_watch_scan(ctx, since="2026-12-11T21:30:00Z")
    assert "journalctl" in result.text
    assert result.data.get("error") == "journal_unavailable"


def test_tool_returns_findings_from_journal(ctx, monkeypatch):
    import subprocess

    class FakeCompleted:
        returncode = 0
        stdout = (
            "\n".join(
                CLEAN_LINES + [f"2026-12-11T21:32:{i:02d}+00:00 host decafclaw[1]: ERROR boom {i}" for i in range(6)]
            )
            + "\n"
        )
        stderr = ""

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return FakeCompleted()

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = deploy_watch_scan(ctx, since="2026-12-11T21:30:00Z")
    # The journalctl invocation carries the unit and the window start.
    assert "--user" in captured["cmd"]
    assert "decafclaw" in captured["cmd"]
    assert "--since" in captured["cmd"]
    assert "2026-12-11T21:30:00Z" in captured["cmd"]
    assert result.data["line_count"] == len(CLEAN_LINES) + 6
    assert result.data["clean"] is False


def test_tool_init_stores_skill_config(ctx, monkeypatch):
    """init() must store the resolved config: the scan has to use its unit and thresholds.

    A fail-open note appears whether or not init() stored anything, so the
    assertion observes behavior only the stored config can produce: the
    journalctl invocation carries the configured unit, and three ERROR lines
    fire a finding (below the default error_threshold of 5).
    """
    import subprocess

    captured = {}

    class FakeCompleted:
        returncode = 0
        # Three ERROR lines: silent at the default threshold (5), a finding
        # at the configured threshold (3).
        stdout = (
            "\n".join(f"2026-12-11T21:32:{i:02d}+00:00 host custom-unit[1]: ERROR boom {i}" for i in range(3)) + "\n"
        )
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return FakeCompleted()

    monkeypatch.setattr(subprocess, "run", fake_run)
    init(ctx.config, SkillConfig(log_unit="custom-unit", error_threshold=3))
    try:
        result = deploy_watch_scan(ctx)
    finally:
        init(ctx.config, SkillConfig())  # restore defaults; the holder is process-global
    # The journalctl invocation carries the configured unit, not the default.
    assert "custom-unit" in captured["cmd"]
    assert "decafclaw" not in captured["cmd"]
    assert result.data["clean"] is False
    categories = {f["category"] for f in result.data["findings"]}
    assert "error_burst" in categories
