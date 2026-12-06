"""Fleet metrics export tests for the scavenger skill (#1752).

Scavenger hosts stay daemonless, so the controller records fleet state into
DecafClaw's Prometheus /metrics endpoint. These tests exercise the tool call
paths end to end (with SSH faked) and assert the exposition output.
"""

from __future__ import annotations

import json
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import EnvReservation, HostConfig, HostStatus, parse_mem_limit
from contrib.skills.scavenger.tools import (
    scavenger_env_create,
    scavenger_env_destroy,
    scavenger_env_list,
    scavenger_probe,
    scavenger_run,
    scavenger_wake,
)
from decafclaw import metrics as metrics_mod
from decafclaw.metrics import format_prometheus_metrics


@pytest.fixture(autouse=True)
def clear_metrics_state():
    """Keep the process-wide metrics state isolated per test."""
    metrics_mod._prom_counters.clear()
    metrics_mod._prom_sums.clear()
    metrics_mod._prom_counts.clear()
    yield
    metrics_mod._prom_counters.clear()
    metrics_mod._prom_sums.clear()
    metrics_mod._prom_counts.clear()


@pytest.fixture
def mock_fleet():
    return {
        "desktop-linux": HostConfig(
            name="desktop-linux",
            ssh_alias="scavenger-desktop",
            engine="podman",
            arch="x86_64",
            wol_mac="AA:BB:CC:DD:EE:01",
        ),
        "laptop-mac": HostConfig(
            name="laptop-mac",
            ssh_alias="scavenger-laptop",
            engine="docker",
            arch="arm64",
            battery_check=True,
        ),
    }


#: Output of the remote probe script, as a reachable Linux host with podman.
PROBE_OUTPUT = """---SYS---
x86_64
---LOAD---
 10:30:00 up 1 day,  2:34,  1 user,  load average: 0.53, 0.58, 0.59
---MEM---
              total        used        free      shared  buff/cache   available
Mem:          32000        8000        2000         500       24000       22000
---BATT---
AC Power; 100%; charged
---SUNSHINE---
inactive
---ENGINE---
podman version 4.9.3
"""


def _probe_ssh(alias, command, timeout=15, capture=True):
    """Stands in for run_ssh: answers the probe script, succeeds on anything else."""
    if "---SYS---" in command:
        return subprocess.CompletedProcess(["ssh"], 0, PROBE_OUTPUT, "")
    return subprocess.CompletedProcess(["ssh"], 0, "", "")


def _listing(entries=()):
    """A host `ps`/`volume ls` listing. Entries are env_id strings (unexpired)
    or (env_id, expires_at) tuples."""
    rows = []
    for e in entries:
        env_id, expires_at = e if isinstance(e, tuple) else (e, "9999999999")
        rows.append(
            {
                "Names": [f"scavenger-env-{env_id}"],
                "Image": "alpine",
                "Labels": {
                    "scavenger.env_id": env_id,
                    "scavenger.expires_at": str(expires_at),
                    "scavenger.created_at": "100",
                    "scavenger.ttl_seconds": "3600",
                },
            }
        )
    return f"---CONTAINERS---\n{json.dumps(rows)}\n---VOLUMES---\n[]\n---NATIVE---\n\n---END---\n"


class _FakeSSH:
    """Stands in for run_ssh: serves host listings, succeeds on every other command."""

    def __init__(self, listings):
        self.listings = listings  # ssh_alias -> listing text

    def __call__(self, alias, command, timeout=15, capture=True):
        if "---CONTAINERS---" in command:
            out = self.listings.get(alias)
            if out is None:
                return subprocess.CompletedProcess(["ssh"], 255, "", "unreachable")
            return subprocess.CompletedProcess(["ssh"], 0, out, "")
        return subprocess.CompletedProcess(["ssh"], 0, "", "")


# -----------------------------------------------------------------------------
# parse_mem_limit (pure helper feeding scavenger_offloaded_memory_bytes)
# -----------------------------------------------------------------------------


def test_parse_mem_limit():
    assert parse_mem_limit("16g") == 16 * 1024**3
    assert parse_mem_limit("512m") == 512 * 1024**2
    assert parse_mem_limit("1073741824") == 1073741824
    assert parse_mem_limit("2GB") == 2 * 1024**3
    assert parse_mem_limit(" 4g ") == 4 * 1024**3
    assert parse_mem_limit("abc") is None
    assert parse_mem_limit("") is None


# -----------------------------------------------------------------------------
# Tool call paths update the exposition state
# -----------------------------------------------------------------------------


def test_probe_records_host_gauges(mock_fleet):
    """scavenger_probe keeps the fleet health gauges current (#1752)."""
    ctx = MagicMock()
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch("contrib.skills.scavenger.tools.env_reap", return_value=[]),
        patch.object(sc, "is_ssh_open", return_value=True),
        patch.object(sc, "run_ssh", _probe_ssh),
    ):
        res = scavenger_probe(ctx)

    assert "ELIGIBLE" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_host_online{arch="x86_64",host="desktop-linux"} 1.0' in prom_out
    assert 'scavenger_host_eligible{host="desktop-linux"} 1.0' in prom_out
    assert 'scavenger_host_on_ac_power{host="desktop-linux"} 1.0' in prom_out
    assert 'scavenger_host_load_average{host="desktop-linux"} 0.53' in prom_out
    # 22000 MiB available, reported as bytes.
    assert 'scavenger_host_available_memory_bytes{host="desktop-linux"} 23085449216.0' in prom_out


def test_wake_records_host_status(mock_fleet):
    """A successful wake probes the host, so the gauges reflect it."""
    ctx = MagicMock()
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "send_magic_packet"),
        patch.object(sc, "is_ssh_open", return_value=True),
        patch.object(sc, "run_ssh", _probe_ssh),
    ):
        res = scavenger_wake(ctx, "desktop-linux")

    assert "awake and answering SSH" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_host_online{arch="x86_64",host="desktop-linux"} 1.0' in prom_out
    assert 'scavenger_host_eligible{host="desktop-linux"} 1.0' in prom_out


def test_run_records_job_metrics(mock_fleet):
    """An ephemeral job records its duration, exit status, and offloaded memory."""
    ctx = MagicMock()
    ctx.workspace_path = "/tmp"
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch(
            "contrib.skills.scavenger.tools.probe_host",
            return_value=HostStatus(name="desktop-linux", eligible=True),
        ),
        patch("subprocess.run") as mock_run,
    ):
        mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="ok", stderr="")
        res = scavenger_run(ctx, command="true", host="desktop-linux", mem="16g")

    assert "Exit Code: 0" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_jobs_total{host="desktop-linux",status="success"} 1.0' in prom_out
    assert 'scavenger_job_duration_seconds_sum{host="desktop-linux"}' in prom_out
    assert 'scavenger_job_duration_seconds_count{host="desktop-linux"} 1' in prom_out
    assert 'scavenger_offloaded_memory_bytes{host="desktop-linux"} 17179869184.0' in prom_out


def test_run_timeout_records_timeout_status(mock_fleet):
    """A watchdog timeout is recorded as status="timeout" and reported cleanly."""
    ctx = MagicMock()
    ctx.workspace_path = "/tmp"
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch(
            "contrib.skills.scavenger.tools.probe_host",
            return_value=HostStatus(name="desktop-linux", eligible=True),
        ),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=1800)),
    ):
        res = scavenger_run(ctx, command="true", host="desktop-linux")

    assert "timed out" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_jobs_total{host="desktop-linux",status="timeout"} 1.0' in prom_out


def test_run_failure_records_failure_status(mock_fleet):
    ctx = MagicMock()
    ctx.workspace_path = "/tmp"
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch(
            "contrib.skills.scavenger.tools.probe_host",
            return_value=HostStatus(name="desktop-linux", eligible=True),
        ),
        patch("subprocess.run") as mock_run,
    ):
        mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=1, stdout="", stderr="boom")
        res = scavenger_run(ctx, command="false", host="desktop-linux")

    assert "Exit Code: 1" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_jobs_total{host="desktop-linux",status="failure"} 1.0' in prom_out


def test_env_create_and_destroy_update_lease_metrics(mock_fleet):
    """Lease gauges appear on reservation and disappear on destroy."""
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    ssh = _FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "env_reap", return_value=[]),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
        patch.object(sc, "run_ssh", ssh),
    ):
        res = scavenger_env_create(ctx, env_id="new-env", host="desktop-linux")
    assert "reserved on desktop-linux" in res

    prom_out = format_prometheus_metrics()
    assert 'scavenger_active_leases{host="desktop-linux",kind="container"} 1.0' in prom_out
    assert 'scavenger_lease_remaining_seconds{env_id="new-env",host="desktop-linux",kind="container"}' in prom_out

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", _FakeSSH({})),
    ):
        res = scavenger_env_destroy(ctx, "new-env")
    assert "destroyed" in res

    prom_out = format_prometheus_metrics()
    assert "scavenger_active_leases" not in prom_out
    assert "scavenger_lease_remaining_seconds" not in prom_out


def test_env_list_refreshes_lease_metrics(mock_fleet):
    """Listing environments rebuilds the cache and keeps the gauges in step."""
    lease = EnvReservation(
        env_id="e1",
        host="desktop-linux",
        kind="container",
        created_at=time.time() - 10,
        expires_at=time.time() + 3600,
        ttl_seconds=3600,
        container_name="scavenger-env-e1",
        volume_name="scavenger-vol-e1",
    )
    sc.save_leases({"e1": lease})
    ssh = _FakeSSH({"scavenger-desktop": _listing(["e1"]), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        res = scavenger_env_list(MagicMock())

    assert "e1" in res
    prom_out = format_prometheus_metrics()
    assert 'scavenger_active_leases{host="desktop-linux",kind="container"} 1.0' in prom_out
    assert "scavenger_lease_remaining_seconds" in prom_out


def test_probe_reap_updates_lease_metrics(mock_fleet):
    """A probe that reaps an expired environment clears its lease gauges."""
    ctx = MagicMock()
    expired = EnvReservation(
        env_id="old-env",
        host="desktop-linux",
        kind="container",
        created_at=100.0,
        expires_at=200.0,
        ttl_seconds=100,
        container_name="scavenger-env-old-env",
        volume_name="scavenger-vol-old-env",
    )
    sc.save_leases({"old-env": expired})
    # The host still reports the expired container, so reconcile keeps the
    # record and the reaper destroys it during the probe. The real probe_host
    # runs (over the fake SSH) so its status is recorded too.
    ssh = _FakeSSH({"scavenger-desktop": _listing([("old-env", 200)]), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        res = scavenger_probe(ctx)

    assert "Reaped 1 expired environment(s): old-env" in res
    prom_out = format_prometheus_metrics()
    assert "scavenger_active_leases" not in prom_out
    assert 'scavenger_host_online{arch="x86_64",host="desktop-linux"} 1.0' in prom_out
