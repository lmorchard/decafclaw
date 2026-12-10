"""Audit script for conversation history + tool usage telemetry (#2303).

The script must be repeatable and strictly read-only: it synthesizes nothing,
writes nothing, and degrades gracefully on missing/corrupt sidecars. These
tests build a synthetic data home and pin the audit's findings contract.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "audit_conversation_history.py"


@pytest.fixture(scope="module")
def script_module():
    spec = importlib.util.spec_from_file_location("audit_conversation_history", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Register before exec: the script's dataclasses use postponed
    # annotations, and dataclasses resolves them through sys.modules.
    sys.modules["audit_conversation_history"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_session(
    config, conv_id: str, *, messages: list[dict] | None = None, skills: dict | None = None, context: dict | None = None
):
    """Create a session-layout conversation dir with optional sidecars."""
    conv_dir = config.workspace_path / "sessions" / conv_id
    conv_dir.mkdir(parents=True, exist_ok=True)
    if messages is not None:
        lines = [json.dumps(m) for m in messages]
        (conv_dir / "archive.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if skills is not None:
        (conv_dir / "skills.json").write_text(json.dumps(skills), encoding="utf-8")
    if context is not None:
        (conv_dir / "context.json").write_text(json.dumps(context), encoding="utf-8")
    return conv_dir


def _usage_record(
    config, *, conv_id: str, tool: str, outcome: str = "success", timestamp: str = "2026-12-01T00:00:00+00:00"
):
    record = {
        "timestamp": timestamp,
        "conv_id": conv_id,
        "tool": tool,
        "source": "core",
        "source_detail": "",
        "outcome": outcome,
        "duration_ms": 10,
        "input_bytes": 5,
        "output_bytes": 10,
    }
    path = config.workspace_path / config.telemetry.tool_usage_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def _synthetic_home(config):
    """Two same-footprint conversations, one child conversation, one corrupt line."""
    _write_session(
        config,
        "conv-a",
        messages=[
            {"role": "user", "content": "fix the bug"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "shell"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "function": {"name": "shell"}}]},
            {"role": "tool", "tool_call_id": "2", "content": "ok"},
            {"role": "tool", "tool_call_id": "2", "content": "ok"},
        ],
        skills={"decafclaw": "abc123"},
        context={
            "sources": [
                {"source": "system_prompt", "tokens_estimated": 9000},
                {"source": "tools", "tokens_estimated": 28000},
                {"source": "activated_skills", "tokens_estimated": 2800},
                {"source": "history", "tokens_estimated": 500},
            ]
        },
    )
    conv_b = _write_session(
        config,
        "conv-b",
        messages=[{"role": "user", "content": "hello"}, {"not": "valid json shape, but valid json"}],
    )
    # A corrupt line must be skipped, not abort the audit.
    with (conv_b / "archive.jsonl").open("a", encoding="utf-8") as f:
        f.write("{corrupt\n")
    _write_session(
        config,
        "parent--child-xyz",
        messages=[{"role": "user", "content": "child task"}],
    )
    for _ in range(30):
        _usage_record(config, conv_id="conv-a", tool="shell", outcome="success" if _ % 3 else "error")
    for _ in range(10):
        _usage_record(config, conv_id="conv-a", tool="workspace_read")
    for _ in range(20):
        _usage_record(config, conv_id="conv-b", tool="shell", outcome="success" if _ % 4 else "error")
    for _ in range(5):
        _usage_record(config, conv_id="conv-b", tool="workspace_read")
    _usage_record(config, conv_id="parent--child-xyz", tool="vault_search")


# -- conversation scanning ----------------------------------------------------


def test_scan_conversations_counts_and_sidecars(script_module, config):
    _synthetic_home(config)

    audits = {a.conv_id: a for a in script_module.scan_conversations(config)}

    assert set(audits) == {"conv-a", "conv-b", "parent--child-xyz"}
    conv_a = audits["conv-a"]
    assert conv_a.message_count == 6
    assert conv_a.tool_call_count == 3
    assert conv_a.is_child is False
    assert conv_a.activated_skills == ["decafclaw"]
    # Prefix rent counts the fixed-prefix sources only, not history.
    assert conv_a.prefix_tokens == 9000 + 28000 + 2800
    assert audits["parent--child-xyz"].is_child is True
    assert audits["conv-b"].activated_skills == []
    # Corrupt archive line skipped; the two valid rows still counted.
    assert audits["conv-b"].message_count == 2


def test_scan_conversations_tolerates_missing_data(script_module, config):
    """An empty data home audits to zero, not an exception."""
    assert script_module.scan_conversations(config) == []


def test_prefix_tokens_none_without_context_sidecar(script_module, config):
    _write_session(config, "conv-x", messages=[{"role": "user", "content": "hi"}])

    audit = script_module.scan_conversations(config)[0]

    assert audit.prefix_tokens is None


# -- telemetry aggregation ----------------------------------------------------


def test_footprint_clusters_pure_and_ranked(script_module, config):
    _synthetic_home(config)
    from decafclaw.tool_telemetry import load_records

    clusters = script_module.footprint_clusters(load_records(config))

    # conv-a and conv-b share {shell, workspace_read}: one pure cluster,
    # ranked by call volume. The child's {vault_search} is a single
    # conversation and drops out (min_conversations=2).
    assert len(clusters) == 1
    top = clusters[0]
    assert set(top.tools) == {"shell", "workspace_read"}
    assert sorted(top.conversation_ids) == ["conv-a", "conv-b"]
    assert top.calls == 65
    assert top.errors == 15
    assert top.error_rate == pytest.approx(15 / 65)


def test_footprint_clusters_empty_without_records(script_module, config):
    assert script_module.footprint_clusters([]) == []


def test_error_hotspots_threshold(script_module):
    stats = {
        "shell": {"calls": 50, "errors": 15, "error_rate": 0.3, "unique_convs": 2, "last_called": "", "source": "core"},
        "quiet": {"calls": 2, "errors": 2, "error_rate": 1.0, "unique_convs": 1, "last_called": "", "source": "core"},
        "calm": {"calls": 50, "errors": 1, "error_rate": 0.02, "unique_convs": 2, "last_called": "", "source": "core"},
    }

    hot = script_module.error_hotspots(stats)

    # "quiet" has a 100% rate but too few calls; "shell" clears both bars.
    assert [tool for tool, _ in hot] == ["shell"]


def test_findings_include_unused_tools_and_rent(script_module, config):
    _synthetic_home(config)

    findings = script_module.build_findings(config)

    assert findings["conversations"]["total"] == 3
    assert findings["conversations"]["child"] == 1
    assert findings["tool_usage"]["records"] == 66
    assert "shell" in {entry["tool"] for entry in findings["tool_usage"]["top_tools"]}
    # Tools never called in the synthetic home are consolidation candidates.
    assert "current_time" in findings["tool_usage"]["unused_tools"]
    assert "shell" not in findings["tool_usage"]["unused_tools"]
    assert findings["prefix_rent"]["median"] == 39800
    assert findings["prefix_rent"]["max"] == 39800
    assert findings["skill_activation"]["with_skills"] == 1
    assert findings["skill_activation"]["cold"] == 2
    assert findings["skill_activation"]["top_skills"] == ["decafclaw"]
    # Machine-readable output must survive a JSON round-trip.
    assert json.loads(json.dumps(findings))["conversations"]["total"] == 3


# -- report rendering ---------------------------------------------------------


def test_build_report_renders_sections(script_module, config):
    _synthetic_home(config)

    report = script_module.build_report(config)

    assert "# Conversation history & tool usage audit" in report
    assert "## Top tools" in report
    assert "## Error hotspots" in report
    assert "`shell` — 15/50 errors (30%)" in report
    assert "## Unused tools" in report
    assert "## Footprint clusters" in report
    assert "conv-a, conv-b" in report
    assert "## Skill activation" in report
    assert "1 of 3 conversations activated skills (2 ran cold)" in report
    assert "## Fixed-prefix rent" in report
    assert "Median 39,800 tokens" in report


def test_build_report_handles_empty_home(script_module, config):
    report = script_module.build_report(config)

    assert "(no tool_usage.jsonl records)" in report
    assert "(no context.json diagnostics found)" in report


# -- read-only guarantee ------------------------------------------------------


def test_audit_writes_nothing(script_module, config):
    _synthetic_home(config)

    def snapshot(root: pathlib.Path) -> dict[str, str]:
        state = {}
        for path in sorted(root.rglob("*")):
            if path.is_file():
                state[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
            elif path.is_dir():
                state[str(path.relative_to(root)) + "/"] = ""
        return state

    before = snapshot(config.workspace_path)
    script_module.build_report(config)
    script_module.build_findings(config)
    after = snapshot(config.workspace_path)

    assert before == after
