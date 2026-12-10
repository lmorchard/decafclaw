"""Tests for the health_status diagnostic tool."""

import dataclasses
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from decafclaw.mcp_client import ConnState
from decafclaw.tools.health import tool_health_status


@pytest.mark.asyncio
async def test_health_process_section(ctx):
    """Process section shows uptime and memory."""
    result = await tool_health_status(ctx)
    assert "## Agent Health" in result
    assert "### Process" in result
    assert "Uptime:" in result
    assert "Memory (RSS):" in result
    assert "MB" in result


@pytest.mark.asyncio
async def test_health_mcp_section_no_servers(ctx):
    """MCP section handles no registry gracefully."""
    with patch("decafclaw.mcp_client.get_registry", return_value=None):
        result = await tool_health_status(ctx)
    assert "No MCP servers configured" in result


@pytest.mark.asyncio
async def test_health_mcp_section_with_servers(ctx):
    """MCP section shows server status table."""
    mock_registry = MagicMock()
    mock_state = MagicMock()
    mock_state.status = ConnState.CONNECTED
    mock_state.tools = {"mcp__test__a": None, "mcp__test__b": None}
    mock_state.retry_count = 0
    mock_registry.servers = {"test-server": mock_state}

    with patch("decafclaw.mcp_client.get_registry", return_value=mock_registry):
        result = await tool_health_status(ctx)
    assert "test-server" in result
    assert "connected" in result


@pytest.mark.asyncio
async def test_health_heartbeat_disabled(ctx):
    """Heartbeat section shows disabled when no interval."""
    ctx.config = dataclasses.replace(
        ctx.config,
        heartbeat=dataclasses.replace(ctx.config.heartbeat, interval=""),
    )
    result = await tool_health_status(ctx)
    assert "disabled" in result.lower()


@pytest.mark.asyncio
async def test_health_heartbeat_enabled(ctx):
    """Heartbeat section shows timing info when enabled."""
    ctx.config = dataclasses.replace(
        ctx.config,
        heartbeat=dataclasses.replace(ctx.config.heartbeat, interval="30m"),
    )
    # Write a fake last-run timestamp
    ts_path = ctx.config.workspace_path / ".heartbeat_last_run"
    ts_path.parent.mkdir(parents=True, exist_ok=True)
    ts_path.write_text(str(time.time() - 300))  # 5 min ago

    result = await tool_health_status(ctx)
    assert "30m" in result
    assert "ago" in result


@pytest.mark.asyncio
async def test_health_tools_section(ctx):
    """Tools section shows active/deferred counts."""
    result = await tool_health_status(ctx)
    assert "### Tools" in result
    assert "Active:" in result


@pytest.mark.asyncio
async def test_health_tools_section_with_fetched_list(ctx):
    """Fetched tools are stored as a JSON list; reporting must not error."""
    ctx.skills.data = {"fetched_tools": ["wait"]}
    result = await tool_health_status(ctx)
    assert "[error" not in result
    assert "### Tools" in result
    assert "Active:" in result


@pytest.mark.asyncio
async def test_health_tools_section_uses_effective_budget(ctx, monkeypatch):
    """Token usage compares the active set with the clamped budget (#1741)."""
    from decafclaw.config_types import ModelConfig
    from decafclaw.tools import TOOL_DEFINITIONS
    from decafclaw.tools.tool_registry import classify_tools, estimate_tool_tokens

    monkeypatch.setattr("decafclaw.mcp_client.get_registry", lambda: None)
    ctx.config.model_configs["tiny"] = ModelConfig(provider="local", model="tiny", context_window_size=2000)
    ctx.active_model = "tiny"

    result = await tool_health_status(ctx)

    all_defs = TOOL_DEFINITIONS + ctx.tools.extra_definitions
    active, _, effective = classify_tools(all_defs, ctx.config, model_name="tiny")
    active_tokens = estimate_tool_tokens(active)
    assert f"- **Token usage:** ~{active_tokens:,} / {effective:,} budget" in result
    # The critical floor exceeds the raw 10% budget, so the denominator is clamped.
    assert effective > ctx.config.tool_context_budget_for("tiny")
    # The numerator is the active set, not every definition (deferred included).
    assert active_tokens < estimate_tool_tokens(all_defs)


@pytest.mark.asyncio
async def test_health_embeddings_no_db(ctx):
    """Embeddings section handles missing database."""
    result = await tool_health_status(ctx)
    assert "No embedding" in result or "Embeddings" in result


@pytest.mark.asyncio
async def test_health_embeddings_with_data(ctx):
    """Embeddings section shows counts when DB exists."""
    import sqlite3

    db_path = ctx.config.workspace_path / "embeddings.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("""CREATE TABLE memory_embeddings (
        id INTEGER PRIMARY KEY, file_path TEXT, entry_hash TEXT UNIQUE,
        entry_text TEXT, embedding BLOB, source_type TEXT DEFAULT 'memory',
        created_at TEXT)""")
    conn.execute("INSERT INTO memory_embeddings VALUES (1,'f','h1','t',X'00','journal','2024-01-01')")
    conn.execute("INSERT INTO memory_embeddings VALUES (2,'f','h2','t',X'00','page','2024-01-01')")
    conn.commit()
    conn.close()

    result = await tool_health_status(ctx)
    assert "Journal:" in result
    assert "Page:" in result


@pytest.mark.asyncio
async def test_health_full_report_all_sections(ctx):
    """Full report includes all five section headers."""
    result = await tool_health_status(ctx)
    assert "## Agent Health" in result
    assert "### Process" in result
    assert "### MCP Servers" in result
    assert "### Heartbeat" in result
    assert "### Tools" in result
    assert "### Embeddings" in result


# -- Deploy-grade health payload (#1644) -------------------------------------


@pytest.fixture(autouse=True)
def _clear_commit_sha_cache():
    from decafclaw.tools.health import read_commit_sha

    read_commit_sha.cache_clear()
    yield
    read_commit_sha.cache_clear()


def test_read_commit_sha_from_environment(monkeypatch):
    from decafclaw.tools.health import COMMIT_SHA_ENV, read_commit_sha

    monkeypatch.setenv(COMMIT_SHA_ENV, "abc123")
    assert read_commit_sha() == "abc123"


def test_read_commit_sha_unavailable(monkeypatch):
    import decafclaw.tools.health as health_module

    monkeypatch.delenv(health_module.COMMIT_SHA_ENV, raising=False)
    monkeypatch.setattr(health_module, "_git_commit_sha", lambda: None)
    assert health_module.read_commit_sha() is None


def test_mcp_data_reports_disconnected_server():
    """A DISCONNECTED server is in the configured set, not failed/connected."""
    from decafclaw.tools.health import get_mcp_data

    connected = MagicMock()
    connected.status = ConnState.CONNECTED
    connected.tools = {"mcp__alpha__one": None, "mcp__alpha__two": None}
    connected.retry_count = 0
    connected.config.required = False
    disconnected = MagicMock()
    disconnected.status = ConnState.DISCONNECTED
    disconnected.tools = {}
    disconnected.retry_count = 0
    disconnected.config.required = False
    registry = MagicMock()
    registry.servers = {"alpha": connected, "beta": disconnected}

    with patch("decafclaw.mcp_client.get_registry", return_value=registry):
        data = get_mcp_data()

    assert data["configured"] == 2
    assert data["connected"] == 1
    assert data["disconnected"] == 1
    assert data["connected_servers"] == ["alpha"]
    assert data["required_servers"] == []
    assert data["tool_count"] == 2
    assert data["servers"]["beta"]["status"] == "disconnected"


def test_mcp_data_reports_required_servers_independently_of_connection():
    """``required_servers`` reports configured intent, not connection (#2385).

    The deploy gate needs a required server that is *already down* to be visible
    as required-but-absent; if the list were filtered to connected servers it
    could not tell "was never up" from "did not come back".
    """
    from decafclaw.tools.health import get_mcp_data

    up = MagicMock()
    up.status = ConnState.CONNECTED
    up.tools = {"mcp__autofile__one": None}
    up.retry_count = 0
    up.config.required = True
    down = MagicMock()
    down.status = ConnState.FAILED
    down.tools = {}
    down.retry_count = 1
    down.config.required = True
    flaky = MagicMock()
    flaky.status = ConnState.CONNECTED
    flaky.tools = {"mcp__solidcraft__one": None}
    flaky.retry_count = 0
    flaky.config.required = False
    registry = MagicMock()
    registry.servers = {"autofile": up, "homeassistant": down, "solidcraft": flaky}

    with patch("decafclaw.mcp_client.get_registry", return_value=registry):
        data = get_mcp_data()

    # Both required servers are listed, connected or not.
    assert data["required_servers"] == ["autofile", "homeassistant"]
    assert data["servers"]["homeassistant"]["required"] is True
    assert data["servers"]["solidcraft"]["required"] is False
    # The connected set is unchanged: it stays observation, not assertion.
    assert data["connected_servers"] == ["autofile", "solidcraft"]


def test_health_data_includes_commit_and_busy(config, monkeypatch):
    from decafclaw.tools.health import COMMIT_SHA_ENV, get_health_data

    monkeypatch.setenv(COMMIT_SHA_ENV, "deadbeef")
    manager = MagicMock()
    manager.get_busy_conversations.return_value = ["conv-1"]

    data = get_health_data(config, manager=manager)

    assert data["commit"] == "deadbeef"
    assert data["busy"] == {"known": True, "active": True, "conversations": ["conv-1"]}


def test_health_data_busy_unknown_without_manager(config):
    from decafclaw.tools.health import get_health_data

    data = get_health_data(config)
    assert data["busy"] == {"known": False, "active": False, "conversations": []}


# -- host_resources tool (#2126) ----------------------------------------------


def _full_snapshot() -> dict:
    """A plausible host_metrics snapshot for deterministic formatting tests."""
    return {
        "timestamp": 1_700_000_000.0,
        "cpu_count": 4,
        "cpu_percent": 12.5,
        "memory": {
            "total_bytes": 4 * 1024**3,
            "available_bytes": 1024**3,
            "used_bytes": 3 * 1024**3,
            "used_percent": 75.0,
            "swap_total_bytes": 2 * 1024**3,
            "swap_used_bytes": 512 * 1024**2,
            "swap_used_percent": 25.0,
        },
        "load": {"one": 1.25, "five": 0.75, "fifteen": 0.5, "running": 3, "total": 250},
        "disk_root": {
            "path": "/",
            "total_bytes": 40 * 1024**3,
            "used_bytes": 30 * 1024**3,
            "available_bytes": 10 * 1024**3,
            "used_percent": 75.0,
        },
        "disk_tmpfs": {
            "path": "/tmp",
            "total_bytes": 4 * 1024**3,
            "used_bytes": 1024**3,
            "available_bytes": 3 * 1024**3,
            "used_percent": 25.0,
        },
        "process_count": 120,
        "uptime_seconds": 3600.0,
    }


def test_humanize_bytes_prefixes():
    from decafclaw.tools.health import _humanize_bytes

    assert _humanize_bytes(None) is None
    assert _humanize_bytes(0) == "0 B"
    assert _humanize_bytes(1024) == "1.0 KiB"
    assert _humanize_bytes(1536 * 1024) == "1.5 MiB"
    assert _humanize_bytes(2 * 1024**3) == "2.0 GiB"


@pytest.mark.asyncio
async def test_host_resources_renders_all_sections(ctx, monkeypatch):
    from decafclaw import host_metrics
    from decafclaw.tools.health import tool_host_resources

    class FakeSampler:
        def snapshot(self) -> dict:
            return _full_snapshot()

    monkeypatch.setattr(host_metrics, "get_sampler", lambda: FakeSampler())

    result = await tool_host_resources(ctx)

    assert "## Host Resources" in result
    # CPU + load
    assert "4 logical cores" in result
    assert "12.5%" in result
    assert "1.25 / 0.75 / 0.5" in result
    assert "3/250 runnable" in result
    # Memory and swap, humanized and percent
    assert "3.0 GiB used of 4.0 GiB" in result
    assert "75.0%" in result
    assert "1.0 GiB available" in result
    assert "512.0 MiB" in result
    # Root disk
    assert "### Root Disk (/)" in result
    assert "30.0 GiB used of 40.0 GiB" in result
    assert "10.0 GiB available" in result
    # Tmpfs
    assert "### Tmpfs (/tmp)" in result
    assert "RAM-backed" in result
    # Uptime formatted, process count
    assert "1h" in result
    assert "120" in result


def test_host_resources_data_includes_structured_fields(monkeypatch):
    from decafclaw import host_metrics
    from decafclaw.tools.health import get_host_resources_data

    class FakeSampler:
        def snapshot(self) -> dict:
            return _full_snapshot()

    monkeypatch.setattr(host_metrics, "get_sampler", lambda: FakeSampler())

    data = get_host_resources_data()

    assert data["memory"]["available_bytes"] == 1024**3
    assert data["disk_root"]["available_bytes"] == 10 * 1024**3
    assert data["disk_tmpfs"]["used_percent"] == 25.0
    assert data["load"]["one"] == 1.25
    assert data["cpu_count"] == 4
    # Humanized mirror is present for the readable path.
    assert data["human"]["memory"]["total"] == "4.0 GiB"


@pytest.mark.asyncio
async def test_host_resources_graceful_when_sources_missing(ctx, monkeypatch):
    """A non-Linux or mock host with every gauge None still renders cleanly."""
    from decafclaw import host_metrics
    from decafclaw.tools.health import tool_host_resources

    empty = {
        "timestamp": 1_700_000_000.0,
        "cpu_count": None,
        "cpu_percent": None,
        "memory": None,
        "load": None,
        "disk_root": None,
        "disk_tmpfs": None,
        "process_count": None,
        "uptime_seconds": None,
    }

    class FakeSampler:
        def snapshot(self) -> dict:
            return empty

    monkeypatch.setattr(host_metrics, "get_sampler", lambda: FakeSampler())

    result = await tool_host_resources(ctx)

    assert "## Host Resources" in result
    assert "unknown" in result  # CPU/load/uptime degrade to unknown
    assert "unavailable" in result  # memory/disk sections degrade
    assert "Traceback" not in result


@pytest.mark.asyncio
async def test_host_resources_error_path_returns_tool_error(ctx, monkeypatch):
    """A raising sampler becomes a tool error, not an exception out of the tool."""
    from decafclaw import host_metrics
    from decafclaw.tools.health import tool_host_resources

    class BoomSampler:
        def snapshot(self) -> dict:
            raise OSError("proc is on fire")

    monkeypatch.setattr(host_metrics, "get_sampler", lambda: BoomSampler())

    result = await tool_host_resources(ctx)
    assert result.startswith("[error:")


def test_host_resources_uses_no_subprocess(monkeypatch):
    """The tool must be pure in-process: it must never reach subprocess."""
    import subprocess

    from decafclaw import host_metrics
    from decafclaw.tools.health import get_host_resources_data

    class FakeSampler:
        def snapshot(self) -> dict:
            return _full_snapshot()

    monkeypatch.setattr(host_metrics, "get_sampler", lambda: FakeSampler())

    def forbid(*args, **kwargs):
        raise AssertionError("host_resources must not spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", forbid)
    monkeypatch.setattr(subprocess, "Popen", forbid)
    monkeypatch.setattr(subprocess, "check_output", forbid)

    get_host_resources_data()  # must not raise


def test_host_resources_registered_with_definition():
    from decafclaw.tools import TOOL_DEFINITIONS, TOOLS

    assert "host_resources" in TOOLS
    defs = {td["function"]["name"]: td for td in TOOL_DEFINITIONS}
    assert "host_resources" in defs
    assert defs["host_resources"]["writes"] is False


# -- watchdog_status tool (#2291) ----------------------------------------------


def _write_state_jsonl(path, records):
    """Write lifecycle records as JSONL, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


@pytest.fixture
def watchdog_env(tmp_path, monkeypatch):
    """Point the tool at isolated state/evidence locations under tmp_path."""
    from decafclaw.tools.health import get_watchdog_data, tool_watchdog_status

    state_file = tmp_path / "state.jsonl"
    evidence_dir = tmp_path / "watchdog"
    evidence_dir.mkdir()
    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(state_file))
    monkeypatch.setenv("DECAFCLAW_WATCHDOG_EVIDENCE_DIR", str(evidence_dir))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    return {
        "state_file": state_file,
        "evidence_dir": evidence_dir,
        "get": get_watchdog_data,
        "tool": tool_watchdog_status,
    }


def test_watchdog_status_registered_with_definition():
    from decafclaw.tools import TOOL_DEFINITIONS, TOOLS

    assert "watchdog_status" in TOOLS
    defs = {td["function"]["name"]: td for td in TOOL_DEFINITIONS}
    assert "watchdog_status" in defs
    assert defs["watchdog_status"]["writes"] is False
    assert defs["watchdog_status"]["priority"] == "low"


def test_watchdog_status_uses_no_subprocess(watchdog_env):
    """The tool must be pure in-process: it must never reach subprocess."""
    import subprocess

    state_file = watchdog_env["state_file"]
    evidence_dir = watchdog_env["evidence_dir"]
    _write_state_jsonl(state_file, [{"state": "ready", "t": time.time(), "pid": 42}])
    (evidence_dir / "freeze-20261208T073000Z.txt").write_text("Thread 1: idle\n", encoding="utf-8")

    def forbid(*args, **kwargs):
        raise AssertionError("watchdog_status must not spawn a subprocess")

    with (
        patch.object(subprocess, "run", forbid),
        patch.object(subprocess, "Popen", forbid),
        patch.object(subprocess, "check_output", forbid),
    ):
        data = watchdog_env["get"]()  # must not raise

    assert data["state"]["latest"]["state"] == "ready"
    assert [capture["filename"] for capture in data["captures"]] == ["freeze-20261208T073000Z.txt"]


def test_watchdog_status_honors_state_file_override(watchdog_env):
    state_file = watchdog_env["state_file"]
    _write_state_jsonl(state_file, [{"state": "ready", "t": time.time() - 5, "pid": 7, "startup_s": 1.5}])

    data = watchdog_env["get"]()

    assert data["state"]["path"] == str(state_file)
    assert data["state"]["latest"]["state"] == "ready"
    assert data["state"]["latest"]["pid"] == 7
    assert data["state"]["latest"]["startup_s"] == 1.5
    assert data["state"]["latest"]["age_seconds"] >= 5


def test_watchdog_status_honors_xdg_state_home(tmp_path, monkeypatch):
    from decafclaw.tools.health import get_watchdog_data

    monkeypatch.delenv("DECAFCLAW_STATE_FILE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    state_file = tmp_path / "decafclaw" / "state.jsonl"
    _write_state_jsonl(state_file, [{"state": "starting", "t": time.time(), "pid": 9}])

    data = get_watchdog_data()

    assert data["state"]["path"] == str(state_file)
    assert data["state"]["latest"]["state"] == "starting"


def test_watchdog_status_honors_evidence_dir_override(tmp_path, monkeypatch):
    from decafclaw.tools.health import get_watchdog_data

    evidence_dir = tmp_path / "custom-evidence"
    evidence_dir.mkdir()
    (evidence_dir / "freeze-20261208T073000Z.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("DECAFCLAW_WATCHDOG_EVIDENCE_DIR", str(evidence_dir))
    monkeypatch.delenv("DECAFCLAW_STATE_FILE", raising=False)

    data = get_watchdog_data()

    assert data["evidence_dir"] == str(evidence_dir)
    assert [capture["filename"] for capture in data["captures"]] == ["freeze-20261208T073000Z.txt"]


def test_watchdog_status_missing_state_file_is_informational(watchdog_env):
    data = watchdog_env["get"]()

    assert data["state"]["missing"] is True
    assert data["state"].get("latest") is None


def test_watchdog_status_missing_evidence_dir_is_informational(watchdog_env, monkeypatch):
    monkeypatch.setenv("DECAFCLAW_WATCHDOG_EVIDENCE_DIR", str(watchdog_env["evidence_dir"].parent / "nope"))

    data = watchdog_env["get"]()

    assert data["captures"] == []
    assert data["captures_missing"] is True


def test_watchdog_status_empty_evidence_dir_is_informational(watchdog_env):
    data = watchdog_env["get"]()

    assert data["captures"] == []
    assert data.get("captures_missing") is not True


def test_watchdog_status_skips_torn_final_line(watchdog_env):
    state_file = watchdog_env["state_file"]
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"state": "ready", "t": time.time() - 10, "pid": 1}) + "\n" + '{"state": "stopping", "t": 123',
        encoding="utf-8",
    )

    data = watchdog_env["get"]()

    # The torn append is skipped; the claim before it is the daemon's last word.
    assert data["state"]["latest"]["state"] == "ready"
    assert len(data["state"]["transitions"]) == 1


def test_watchdog_status_reports_rotated_sibling(watchdog_env):
    state_file = watchdog_env["state_file"]
    _write_state_jsonl(state_file, [{"state": "ready", "t": time.time()}])
    rotated = state_file.with_name(state_file.name + ".1")
    rotated.write_text(json.dumps({"state": "starting", "t": 1.0}) + "\n" * 10, encoding="utf-8")

    data = watchdog_env["get"]()

    assert data["state"]["rotated"] is not None
    assert data["state"]["rotated"]["path"] == str(rotated)
    assert data["state"]["rotated"]["size_bytes"] == rotated.stat().st_size


def test_watchdog_status_bounds_transitions(watchdog_env):
    state_file = watchdog_env["state_file"]
    records = [{"state": "ready", "t": 1_700_000_000 + i, "pid": i} for i in range(250)]
    _write_state_jsonl(state_file, records)

    data = watchdog_env["get"]()
    assert len(data["state"]["transitions"]) == 20  # default bound
    assert data["state"]["transitions"][0]["pid"] == 249  # newest first

    data = watchdog_env["get"](limit=5)
    assert len(data["state"]["transitions"]) == 5
    assert data["state"]["transitions"][0]["pid"] == 249

    data = watchdog_env["get"](limit=500)
    assert len(data["state"]["transitions"]) == 100  # capped
    assert data["state"]["transitions"][0]["pid"] == 249


def test_watchdog_status_bounds_state_tail_read(watchdog_env, monkeypatch):
    """A huge state.jsonl is read from a bounded tail, not in full."""
    import decafclaw.tools.health as health_module
    from decafclaw.tools.health import get_watchdog_data

    state_file = watchdog_env["state_file"]
    _write_state_jsonl(state_file, [{"state": "ready", "t": 1_700_000_000 + i, "pid": i} for i in range(5000)])
    monkeypatch.setattr(health_module, "_STATE_TAIL_BYTES", 4096)

    data = get_watchdog_data(limit=100)

    # Only the records that fit in the 4 KB tail are reported — bounded, not
    # the whole file — and the newest claim survives.
    assert 0 < len(data["state"]["transitions"]) < 100
    assert data["state"]["transitions"][0]["pid"] == 4999


def test_watchdog_status_lists_captures_newest_first(watchdog_env):
    import os

    evidence_dir = watchdog_env["evidence_dir"]
    old = evidence_dir / "freeze-20260101T000000Z.txt"
    new = evidence_dir / "freeze-20261208T073000Z.txt"
    unrelated = evidence_dir / "notes.txt"
    old.write_text("old", encoding="utf-8")
    new.write_text("new", encoding="utf-8")
    unrelated.write_text("not a capture", encoding="utf-8")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))

    data = watchdog_env["get"]()

    assert [capture["filename"] for capture in data["captures"]] == [
        "freeze-20261208T073000Z.txt",
        "freeze-20260101T000000Z.txt",
    ]
    assert data["captures"][0]["timestamp"].startswith("2026-12-08T07:30:00")
    assert data["captures"][0]["size_bytes"] == 3


def test_watchdog_status_capture_list_bounded_to_20(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    for i in range(25):
        (evidence_dir / f"freeze-20261208T07{i:04d}Z.txt").write_text("x", encoding="utf-8")

    data = watchdog_env["get"]()

    assert len(data["captures"]) == 20
    # Newest stamp first when mtimes tie.
    assert data["captures"][0]["filename"] == "freeze-20261208T070024Z.txt"


def test_watchdog_status_rejects_path_traversal(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    (evidence_dir / "freeze-inside.txt").write_text("inside", encoding="utf-8")
    (watchdog_env["state_file"].parent / "secret.txt").write_text("TOPSECRET", encoding="utf-8")

    with pytest.raises(ValueError, match="basename"):
        watchdog_env["get"](evidence_file="../secret.txt")
    with pytest.raises(ValueError, match="basename"):
        watchdog_env["get"](evidence_file="sub/freeze-inside.txt")


def test_watchdog_status_rejects_symlink_escape(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    outside = watchdog_env["state_file"].parent / "outside.txt"
    outside.write_text("TOPSECRET", encoding="utf-8")
    (evidence_dir / "freeze-20261208T073000Z.txt").symlink_to(outside)

    with pytest.raises(ValueError, match="refused"):
        watchdog_env["get"](evidence_file="freeze-20261208T073000Z.txt")


def test_watchdog_status_tool_rejects_traversal_as_tool_error(watchdog_env):
    import asyncio

    result = asyncio.run(watchdog_env["tool"](None, evidence_file="../secret.txt"))

    assert result.startswith("[error:")
    assert "TOPSECRET" not in result


def test_watchdog_status_missing_selected_file_is_informational(watchdog_env):
    data = watchdog_env["get"](evidence_file="freeze-nope.txt")

    assert data["selected"] == {"filename": "freeze-nope.txt", "missing": True}


def test_watchdog_status_bounds_capture_body(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    capture = evidence_dir / "freeze-20261208T073000Z.txt"
    capture.write_text("".join(f"line {i}\n" for i in range(2000)), encoding="utf-8")

    data = watchdog_env["get"](evidence_file="freeze-20261208T073000Z.txt")

    selected = data["selected"]
    assert selected["truncated"] is True
    assert selected["body"].count("\n") == 400  # _MAX_CAPTURE_LINES
    assert "line 399\n" in selected["body"]
    assert "line 1999" not in selected["body"]


def test_watchdog_status_capture_char_cap(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    capture = evidence_dir / "freeze-20261208T073000Z.txt"
    capture.write_text("".join("x" * 1000 + "\n" for i in range(100)), encoding="utf-8")

    data = watchdog_env["get"](evidence_file="freeze-20261208T073000Z.txt")

    selected = data["selected"]
    assert selected["truncated"] is True
    assert len(selected["body"]) < 100_000  # bounded well below the ~100 KB file


@pytest.mark.asyncio
async def test_watchdog_status_tool_truncation_notice(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    (evidence_dir / "freeze-20261208T073000Z.txt").write_text(
        "".join(f"line {i}\n" for i in range(2000)), encoding="utf-8"
    )

    result = await watchdog_env["tool"](None, evidence_file="freeze-20261208T073000Z.txt")

    assert "[truncated:" in result
    assert "line 399" in result
    assert "line 400\n" not in result


def test_watchdog_status_redacts_secrets_in_capture(watchdog_env):
    evidence_dir = watchdog_env["evidence_dir"]
    capture = evidence_dir / "freeze-20261208T073000Z.txt"
    capture.write_text(
        "--- journal since 2026-12-08 07:29:51 (last 400 lines) ---\n"
        "Dec 08 07:30:01 host x[1]: request Authorization: Bearer supersecrettoken123\n"
        "Dec 08 07:30:02 host x[1]: Authorization: Basic dXNlcjpwYXNz\n"
        "Dec 08 07:30:03 host x[1]: token=abc123DEF\n"
        "Dec 08 07:30:04 host x[1]: password: hunter2\n"
        "Dec 08 07:30:05 host x[1]: api_key = sk-live-xyz\n"
        "Dec 08 07:30:06 host x[1]: harmless journal line\n",
        encoding="utf-8",
    )

    data = watchdog_env["get"](evidence_file="freeze-20261208T073000Z.txt")

    body = data["selected"]["body"]
    assert "supersecrettoken123" not in body
    assert "dXNlcjpwYXNz" not in body
    assert "abc123DEF" not in body
    assert "hunter2" not in body
    assert "sk-live-xyz" not in body
    assert "<redacted>" in body
    assert "harmless journal line" in body


@pytest.mark.asyncio
async def test_watchdog_status_tool_renders_sections(watchdog_env):
    _write_state_jsonl(
        watchdog_env["state_file"],
        [
            {"state": "starting", "t": time.time() - 120, "pid": 4242},
            {"state": "ready", "t": time.time() - 5, "pid": 4242, "startup_s": 1.25},
        ],
    )
    (watchdog_env["evidence_dir"] / "freeze-20261208T073000Z.txt").write_text("Thread 1: idle\n", encoding="utf-8")

    result = await watchdog_env["tool"](None)

    assert "## Watchdog & Lifecycle Diagnostics" in result
    assert "### Lifecycle State (state.jsonl)" in result
    assert "### Watchdog Evidence" in result
    assert "ready, pid 4242" in result
    assert "startup_s=1.25" in result
    assert "freeze-20261208T073000Z.txt" in result
    assert "[error" not in result


@pytest.mark.asyncio
async def test_watchdog_status_tool_missing_everything_renders_info(watchdog_env):
    watchdog_env["state_file"].unlink(missing_ok=True)
    result = await watchdog_env["tool"](None)

    assert not result.startswith("[error")
    assert "not found" in result
    assert "Traceback" not in result


@pytest.mark.asyncio
async def test_watchdog_status_tool_accepts_limit_parameter(watchdog_env):
    _write_state_jsonl(
        watchdog_env["state_file"], [{"state": "ready", "t": 1_700_000_000 + i, "pid": i} for i in range(30)]
    )

    result = await watchdog_env["tool"](None, limit=3)

    assert "(newest first, 3)" in result
