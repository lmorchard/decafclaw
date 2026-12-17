"""Unit tests for Scavenger skill tools."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import (
    EnvReservation,
    HostConfig,
    HostStatus,
    SelfcheckOps,
    container_limit_flags,
    env_create,
    env_destroy,
    env_reap,
    execute_job,
    load_fleet_config,
    parse_ttl,
    resolve_recipe,
    run_selfcheck,
)
from contrib.skills.scavenger.tools import (
    scavenger_env_create,
    scavenger_env_destroy,
    scavenger_env_info,
    scavenger_env_list,
    scavenger_env_set,
    scavenger_env_sync,
    scavenger_exec_native,
    scavenger_probe,
    scavenger_reap,
    scavenger_run,
    scavenger_wake,
)


@pytest.fixture
def mock_fleet():
    return {
        "desktop-linux": HostConfig(
            name="desktop-linux",
            ssh_alias="scavenger-desktop",
            os="linux",
            engine="podman",
            arch="x86_64",
            wol_mac="AA:BB:CC:DD:EE:01",
            priority=10,
        ),
        "laptop-mac": HostConfig(
            name="laptop-mac",
            ssh_alias="scavenger-laptop",
            os="darwin",
            engine="docker",
            arch="arm64",
            battery_check=True,
            priority=20,
        ),
    }


def test_parse_ttl():
    assert parse_ttl("30s") == 30
    assert parse_ttl("15m") == 900
    assert parse_ttl("2h") == 7200
    assert parse_ttl("1d") == 86400
    assert parse_ttl("invalid") == 3600


def test_scavenger_env_sync_reports_entry_count():
    """The success message must carry the landed entry count (#2403)."""
    from contrib.skills.scavenger import tools

    res = EnvReservation(env_id="e1", host="box", kind="container", created_at=0.0, expires_at=10**11, ttl_seconds=60)
    host = HostConfig(
        name="box",
        ssh_alias="scavenger-box",
        engine="docker",
    )
    with (
        patch.object(tools, "load_fleet_config", return_value={"box": host}),
        patch.object(tools, "find_lease", return_value=res),
        patch.object(tools, "env_sync", return_value=7) as sync,
    ):
        result = scavenger_env_sync(MagicMock(), env_id="e1", direction="down", local_path="out")
    assert "7 entries" in result, f"count missing from: {result}"
    sync.assert_called_once()


def test_scavenger_env_sync_surfaces_empty_sync_failure():
    """A zero-entry sync-down must surface as a failure, not a success string."""
    from contrib.skills.scavenger import tools

    res = EnvReservation(env_id="e1", host="box", kind="container", created_at=0.0, expires_at=10**11, ttl_seconds=60)
    with (
        patch.object(tools, "load_fleet_config", return_value={}),
        patch.object(tools, "find_lease", return_value=res),
        patch.object(
            tools,
            "env_sync",
            side_effect=sc.EmptySyncError("Sync-down wrote 0 entries (tar exit 0, ssh exit 0)"),
        ),
    ):
        result = scavenger_env_sync(MagicMock(), env_id="e1", direction="down", local_path="out")
    assert result.startswith("Sync failed:")
    assert "0 entries" in result


def test_scavenger_probe(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch("contrib.skills.scavenger.tools.env_reap", return_value=[]):
            with patch("contrib.skills.scavenger.tools.probe_host") as mock_probe:
                mock_probe.side_effect = [
                    HostStatus(
                        name="desktop-linux", online=True, arch="x86_64", engine="podman", eligible=True, reason="Ready"
                    ),
                    HostStatus(
                        name="laptop-mac",
                        online=True,
                        arch="arm64",
                        engine="docker",
                        on_ac_power=True,
                        eligible=True,
                        reason="Ready",
                    ),
                ]
                res = scavenger_probe(ctx)
                assert "desktop-linux" in res
                assert "laptop-mac" in res
                assert "ELIGIBLE" in res


def _expired_lease(env_id: str, host: str) -> EnvReservation:
    """A container lease whose TTL has long since passed (1970 timestamps)."""
    return EnvReservation(
        env_id=env_id,
        host=host,
        kind="container",
        created_at=100.0,
        expires_at=200.0,
        ttl_seconds=100,
        container_name=f"scavenger-env-{env_id}",
        volume_name=f"scavenger-vol-{env_id}",
    )


def test_scavenger_probe_calls_reaper(mock_fleet):
    """probe triggers the expired-environment reaper before reporting."""
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch("contrib.skills.scavenger.tools.env_reap", return_value=[]) as mock_reap:
            with patch(
                "contrib.skills.scavenger.tools.probe_host",
                return_value=HostStatus(name="desktop-linux", online=True, eligible=True, reason="Ready"),
            ):
                res = scavenger_probe(ctx)

    mock_reap.assert_called_once_with(mock_fleet)
    assert "desktop-linux" in res


def test_scavenger_probe_reaps_expired_environments(mock_fleet, cache):
    """An expired lease is destroyed and its lease released when probe runs."""
    ctx = MagicMock()
    ssh = FakeSSH({"scavenger-desktop": _listing(containers=[("old-env", 200)]), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
        patch("contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="desktop-linux", online=True)),
    ):
        res = scavenger_probe(ctx)

    assert any("scavenger-env-old-env" in cmd for _, cmd in ssh.commands)
    assert "old-env" not in sc.load_leases()
    assert "Reaped 1 expired environment(s): old-env" in res


def test_scavenger_env_create_calls_reaper(mock_fleet, cache):
    """env_create triggers the expired-environment reaper before reserving."""
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "env_reap", return_value=[]) as mock_reap,
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
        patch.object(sc, "run_ssh", ssh),
    ):
        res = scavenger_env_create(ctx, env_id="new-env", host="desktop-linux")

    mock_reap.assert_called_once_with(mock_fleet)
    assert "reserved on desktop-linux" in res


def test_env_create_reaps_host_records_before_reserving(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-desktop": _listing(containers=[("old-env", 200)]), "scavenger-laptop": _listing()})

    def run_ssh(alias, command, timeout=15, capture=True):
        result = ssh(alias, command, timeout, capture)
        if "rm -f scavenger-env-old-env" in command:
            ssh.listings[alias] = _listing()
        return result

    with (
        patch.object(sc, "run_ssh", run_ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        env_create(mock_fleet, "new-env", host_name="desktop-linux", network="none")

    commands = [command for _, command in ssh.commands]
    assert "scavenger-env-old-env" in commands[0]
    assert "--network=none" in commands[1]
    assert "old-env" not in sc.load_leases()
    assert "new-env" in sc.load_leases()


def test_reap_failure_does_not_block_probe(mock_fleet, cache):
    """A host that fails to reap is logged, and probe still completes."""
    ctx = MagicMock()
    expired = _expired_lease("old-env", "desktop-linux")
    sc.save_leases({"old-env": expired})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", FakeSSH({})),
        patch("contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="desktop-linux")),
    ):
        res = scavenger_probe(ctx)

    assert "desktop-linux" in res
    assert "old-env" in sc.load_leases()


def test_reap_failure_does_not_block_env_create(mock_fleet, cache):
    """A failing reap on one host does not stop creation on another."""
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    expired = _expired_lease("old-env", "desktop-linux")  # on the failing host

    sc.save_leases({"old-env": expired})
    ssh = FakeSSH({"scavenger-desktop": None, "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="laptop-mac", eligible=True)),
    ):
        res = scavenger_env_create(ctx, env_id="new-env", host="laptop-mac")

    assert "reserved on laptop-mac" in res
    assert set(sc.load_leases()) == {"old-env", "new-env"}


def test_env_destroy_releases_lease_on_success(mock_fleet, cache):
    lease = _expired_lease("e1", "desktop-linux")
    sc.save_leases({"e1": lease})
    with patch.object(sc, "run_ssh", FakeSSH({})):
        assert env_destroy(mock_fleet, "e1") is True
    assert "e1" not in sc.load_leases()


def test_env_destroy_keeps_lease_when_host_unreachable(mock_fleet, cache):
    """A failed remote teardown keeps the lease so a later sweep can retry."""
    lease = _expired_lease("e1", "desktop-linux")
    sc.save_leases({"e1": lease})
    with patch.object(sc, "run_ssh", return_value=subprocess.CompletedProcess(["ssh"], 255, "", "No route to host")):
        assert env_destroy(mock_fleet, "e1") is False
    assert "e1" in sc.load_leases()


def _exists_ssh(teardown_rc, container_present, volume_present, teardown_stderr=""):
    """run_ssh stand-in: fails the teardown, then answers existence probes.

    The teardown command (``rm -f``) returns ``teardown_rc``; the existence
    probes (``exists``/``inspect``) return 0 when the resource is present and 1
    when it is absent.
    """

    def ssh(alias, command, timeout=15, capture=True):
        if " exists " in command or " inspect " in command:
            if " volume " in command:
                present = volume_present
            else:
                present = container_present
            return subprocess.CompletedProcess(["ssh"], 0 if present else 1, "", "")
        return subprocess.CompletedProcess(["ssh"], teardown_rc, "", teardown_stderr)

    return ssh


def test_env_destroy_releases_lease_when_teardown_fails_but_env_is_gone(mock_fleet, cache):
    """A transport failure after a successful removal must not leave a stale lease.

    Reproduces the 2026-12-08 incident: the remote `rm -f` removed the container
    and volume, but the SSH call returned non-zero, so the old code kept the
    lease and reported failure while the environment was already gone.
    """
    sc.save_leases({"e1": _expired_lease("e1", "desktop-linux")})
    ssh = _exists_ssh(teardown_rc=255, container_present=False, volume_present=False)
    with patch.object(sc, "run_ssh", ssh):
        assert env_destroy(mock_fleet, "e1") is True
    assert "e1" not in sc.load_leases()


def test_env_destroy_keeps_lease_when_teardown_fails_and_container_remains(mock_fleet, cache):
    """A genuinely failed teardown (container still present) retains the lease."""
    sc.save_leases({"e1": _expired_lease("e1", "desktop-linux")})
    ssh = _exists_ssh(teardown_rc=255, container_present=True, volume_present=True)
    with patch.object(sc, "run_ssh", ssh):
        assert env_destroy(mock_fleet, "e1") is False
    assert "e1" in sc.load_leases()


def test_env_destroy_keeps_lease_when_existence_probe_is_unreachable(mock_fleet, cache):
    """If the teardown fails and the probe cannot reach the host, retain the lease."""
    sc.save_leases({"e1": _expired_lease("e1", "desktop-linux")})
    ssh = _exists_ssh(teardown_rc=255, container_present=False, volume_present=False)
    original = ssh

    def flaky(alias, command, timeout=15, capture=True):
        # The teardown fails; the follow-up probe also cannot reach the host.
        if " exists " in command or " inspect " in command:
            return subprocess.CompletedProcess(["ssh"], 255, "", "No route to host")
        return original(alias, command, timeout=timeout, capture=capture)

    with patch.object(sc, "run_ssh", flaky):
        assert env_destroy(mock_fleet, "e1") is False
    assert "e1" in sc.load_leases()


def test_env_destroy_releases_lease_when_teardown_raises_but_env_is_gone(mock_fleet, cache):
    """A timeout/exception from the teardown must still verify before retaining."""
    sc.save_leases({"e1": _expired_lease("e1", "desktop-linux")})
    ssh = _exists_ssh(teardown_rc=0, container_present=False, volume_present=False)

    def raising(alias, command, timeout=15, capture=True):
        if " exists " in command or " inspect " in command:
            return ssh(alias, command, timeout=timeout, capture=capture)
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=timeout)

    with patch.object(sc, "run_ssh", raising):
        assert env_destroy(mock_fleet, "e1") is True
    assert "e1" not in sc.load_leases()


def test_tools_report_retained_lease_after_failed_teardown(mock_fleet, cache):
    sc.save_leases({"e1": _expired_lease("e1", "desktop-linux")})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", return_value=subprocess.CompletedProcess(["ssh"], 255, "", "unreachable")),
    ):
        assert "retained" in scavenger_env_destroy(MagicMock(), "e1")
        assert "Could not reap" in scavenger_reap(MagicMock())
    assert "e1" in sc.load_leases()


def test_env_destroy_missing_lease(mock_fleet, cache):
    with patch.object(sc, "run_ssh", FakeSSH({})):
        assert env_destroy(mock_fleet, "nope") is False


def test_env_reap_continues_after_host_failure(mock_fleet, cache):
    """env_reap reaps what it can and keeps leases whose hosts fail."""
    bad = _expired_lease("bad-env", "desktop-linux")
    good = _expired_lease("good-env", "laptop-mac")

    sc.save_leases({"bad-env": bad, "good-env": good})
    ssh = FakeSSH({"scavenger-desktop": None, "scavenger-laptop": _listing(containers=[("good-env", 200)])})
    with patch.object(sc, "run_ssh", ssh):
        reaped = env_reap(mock_fleet)

    assert reaped == ["good-env"]
    assert "bad-env" in sc.load_leases() and "good-env" not in sc.load_leases()


def test_env_reap_continues_after_destroy_exception(mock_fleet, cache):
    """An unexpected exception from one destroy does not abort the sweep."""
    bad = _expired_lease("bad-env", "desktop-linux")
    good = _expired_lease("good-env", "laptop-mac")

    def fake_destroy(fleet: dict, env_id: str) -> bool:
        if env_id == "bad-env":
            raise RuntimeError("boom")
        return True

    sc.save_leases({"bad-env": bad, "good-env": good})
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(containers=[("bad-env", 200)]),
            "scavenger-laptop": _listing(containers=[("good-env", 200)]),
        }
    )
    with patch.object(sc, "run_ssh", ssh), patch.object(sc, "env_destroy", side_effect=fake_destroy):
        reaped = env_reap(mock_fleet)

    assert reaped == ["good-env"]


def test_scavenger_wake(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch("contrib.skills.scavenger.scavenger.send_magic_packet") as mock_send:
            with patch("contrib.skills.scavenger.scavenger.is_ssh_open", return_value=True):
                res = scavenger_wake(ctx, "desktop-linux")
                assert "awake and answering SSH" in res
                mock_send.assert_called_once()


def test_scavenger_run(mock_fleet):
    ctx = MagicMock()
    ctx.workspace_path = "/tmp"
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch(
            "contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)
        ):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["ssh"], returncode=0, stdout="test success\n", stderr=""
                )
                res = scavenger_run(ctx, command="pytest", host="desktop-linux")
                assert "Exit Code: 0" in res
                assert "test success" in res


def test_scavenger_exec_native(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch("contrib.skills.scavenger.tools.run_ssh") as mock_ssh:
            mock_ssh.return_value = subprocess.CompletedProcess(
                args=["ssh"], returncode=0, stdout="Apple Silicon\n", stderr=""
            )
            res = scavenger_exec_native(ctx, host="laptop-mac", command="uname -m")
            assert "Host: laptop-mac" in res
            assert "Exit Code: 0" in res
            assert "Apple Silicon" in res


def _container_row(env_id, expires_at, created_at=100, ttl=3600, engine="podman"):
    labels = {
        "decafclaw.env_id": env_id,
        "decafclaw.expires_at": str(expires_at),
        "decafclaw.created_at": str(created_at),
        "decafclaw.ttl_seconds": str(ttl),
    }
    if engine == "docker":
        labels = ",".join(f"{k}={v}" for k, v in labels.items())
    return {
        "Names": [f"scavenger-env-{env_id}"] if engine == "podman" else f"scavenger-env-{env_id}",
        "Image": "alpine",
        "Labels": labels,
    }


def _listing(containers=(), volumes=(), native=(), overrides=(), activity=(), engine="podman"):
    rows = [_container_row(*c, engine=engine) if isinstance(c, tuple) else c for c in containers]
    if engine == "podman":
        ctr_out = json.dumps(rows)
        vol_out = json.dumps(list(volumes))
    else:
        ctr_out = "\n".join(json.dumps(r) for r in rows)
        vol_out = "\n".join(json.dumps(v) for v in volumes)
    native_out = "\n".join(json.dumps(n) for n in native)
    override_out = "\n".join(json.dumps(o) for o in overrides)
    activity_out = "\n".join(f"{env_id} {ts}" for env_id, ts in activity)
    return (
        f"---CONTAINERS---\n{ctr_out}\n---VOLUMES---\n{vol_out}\n---NATIVE---\n{native_out}\n"
        f"---OVERRIDES---\n{override_out}\n---ACTIVITY---\n{activity_out}\n---END---\n"
    )


def _b64_payload(command: str) -> Any:
    """Decode the base64 record carried by a remote lease-write command."""
    m = re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", command)
    assert m, f"no base64 record payload in remote command: {command}"
    return json.loads(base64.b64decode(m.group(1)))


class FakeSSH:
    """Stands in for run_ssh: serves host listings and records every other command."""

    def __init__(self, listings):
        self.listings = listings  # ssh_alias -> listing text, or None for unreachable
        self.commands = []

    def __call__(self, alias, command, timeout=15, capture=True):
        if "---CONTAINERS---" in command:
            out = self.listings.get(alias)
            if out is None:
                return subprocess.CompletedProcess(["ssh"], 255, "", "unreachable")
            return subprocess.CompletedProcess(["ssh"], 0, out, "")
        self.commands.append((alias, command))
        return subprocess.CompletedProcess(["ssh"], 0, "", "")


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = str(tmp_path / "scavenger" / "leases.json")
    monkeypatch.setattr(sc, "LEASES_FILE", path)
    return path


def test_parse_labels_podman_dict_and_docker_string():
    assert sc.parse_labels({"a": "1", "b": "2"}) == {"a": "1", "b": "2"}
    assert sc.parse_labels("a=1,b=x=y") == {"a": "1", "b": "x=y"}
    assert sc.parse_labels(None) == {}


def test_parse_engine_json_array_and_lines():
    assert sc.parse_engine_json('[{"a": 1}, {"a": 2}]') == [{"a": 1}, {"a": 2}]
    assert sc.parse_engine_json('{"a": 1}\n{"a": 2}\n') == [{"a": 1}, {"a": 2}]
    assert sc.parse_engine_json("  ") == []


@pytest.mark.parametrize("engine", ["podman", "docker"])
def test_parse_host_listing_containers_volumes_native(engine):
    out = _listing(
        containers=[("c1", 5000, 1000, 4000)],
        volumes=[{"Name": "scavenger-vol-v1", "Labels": {"decafclaw.env_id": "v1", "decafclaw.expires_at": "7000"}}],
        native=[{"env_id": "n1", "created_at": 10, "expires_at": 9000, "ttl_seconds": 100}],
        engine=engine,
    )
    parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    envs = {e.env_id: e for e in parsed}
    assert envs["c1"].kind == "container"
    assert envs["c1"].container_name == "scavenger-env-c1"
    assert envs["c1"].expires_at == 5000
    assert envs["c1"].ttl_seconds == 4000
    assert envs["c1"].created_at == 1000
    # A volume with no container (container died, volume left behind) is still an environment.
    assert envs["v1"].volume_name == "scavenger-vol-v1"
    assert envs["v1"].expires_at == 7000
    assert envs["n1"].kind == "native"
    assert envs["n1"].workspace_path == "workspaces/n1"


def test_parse_host_listing_accepts_standalone_labels():
    out = _listing(
        containers=[
            {
                "Names": ["scavenger-env-new"],
                "Image": "alpine",
                "Labels": {
                    "scavenger.env_id": "new",
                    "scavenger.expires_at": "5000",
                    "scavenger.created_at": "1000",
                    "scavenger.ttl_seconds": "4000",
                },
            }
        ]
    )
    parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    assert parsed[0].env_id == "new"
    assert parsed[0].expires_at == 5000


def test_parse_host_listing_skips_unlabelled_and_bad_records():
    out = _listing(
        containers=[
            {"Names": ["other"], "Labels": {}},
            {"Names": ["x"], "Labels": {"decafclaw.env_id": "no-expiry"}},
        ],
        native=[{"env_id": "n1"}],
    )
    assert sc.parse_host_listing("h", out) == []


def test_parse_host_listing_incomplete_is_untrusted():
    assert sc.parse_host_listing("h", "---CONTAINERS---\n[]\n") is None
    assert sc.parse_host_listing("h", "---CONTAINERS---\n---FAILED---\n") is None
    assert sc.parse_host_listing("h", "---CONTAINERS---\nnot json\n---VOLUMES---\n---NATIVE---\n---END---\n") is None


def test_list_host_envs_unreachable_returns_none(mock_fleet):
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        assert sc.list_host_envs(mock_fleet["desktop-linux"]) is None


def test_reconcile_rebuilds_missing_cache_from_hosts(mock_fleet, cache):
    ssh = FakeSSH(
        {"scavenger-desktop": _listing(containers=[("e1", 5000, 1000, 4000)]), "scavenger-laptop": _listing()}
    )
    with patch.object(sc, "run_ssh", ssh):
        leases, unreachable, dropped = sc.reconcile_leases(mock_fleet)
    assert unreachable == []
    assert dropped == []
    assert leases["e1"].host == "desktop-linux"
    assert "e1" in sc.load_leases()


def test_reconcile_drops_stale_cache_entries_and_keeps_unreachable_hosts(mock_fleet, cache):
    sc.save_leases(
        {
            "gone": EnvReservation("gone", "desktop-linux", "container", 1.0, 2.0, 1),
            "away": EnvReservation("away", "laptop-mac", "container", 1.0, 2.0, 1),
        }
    )
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": None})
    with patch.object(sc, "run_ssh", ssh):
        leases, unreachable, _ = sc.reconcile_leases(mock_fleet)
    assert unreachable == ["laptop-mac"]
    assert set(leases) == {"away"}


def test_reconcile_drops_entry_for_host_absent_from_roster(mock_fleet, cache, caplog):
    """A record on a host removed from fleet.json can never be verified or destroyed: drop it."""
    sc.save_leases(
        {"e1": EnvReservation("e1", "box", "container", 1000.0, 9000.0, 7200, container_name="scavenger-env-e1")}
    )
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh), caplog.at_level("WARNING"):
        leases, unreachable, dropped = sc.reconcile_leases(mock_fleet)
    assert unreachable == []
    assert "e1" not in leases
    assert "e1" not in sc.load_leases()
    assert dropped == [("e1", "box")]
    # The removal is reported, naming the host, so a roster typo is visible rather than silent loss.
    assert "box" in caplog.text


def test_reconcile_drops_expired_entry_for_host_absent_from_roster(mock_fleet, cache):
    """An expired record whose host left the roster is dropped by the same rule."""
    past = sc.time.time() - 7200
    sc.save_leases({"e1": EnvReservation("e1", "box", "container", past - 7200, past, 7200)})
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh):
        leases, _, dropped = sc.reconcile_leases(mock_fleet)
    assert "e1" not in leases
    assert dropped == [("e1", "box")]


def test_reconcile_host_expiry_overrides_cache(mock_fleet, cache):
    sc.save_leases({"e1": EnvReservation("e1", "desktop-linux", "container", 1.0, 2.0, 1, image="img")})
    ssh = FakeSSH({"scavenger-desktop": _listing(containers=[("e1", 9999, 1000, 100)]), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh):
        leases, _, _ = sc.reconcile_leases(mock_fleet)
    assert leases["e1"].expires_at == 9999


def test_corrupt_cache_is_logged_and_rebuilt_not_dropped(mock_fleet, cache, caplog):
    os.makedirs(os.path.dirname(cache))
    with open(cache, "w") as f:
        f.write("{not json")
    ssh = FakeSSH(
        {"scavenger-desktop": _listing(containers=[("e1", 5000, 1000, 4000)]), "scavenger-laptop": _listing()}
    )
    with patch.object(sc, "run_ssh", ssh), caplog.at_level("ERROR"):
        leases, _, _ = sc.reconcile_leases(mock_fleet)
    assert "e1" in leases
    assert "unreadable" in caplog.text
    # The corrupt file is preserved for inspection, and the live cache is valid again.
    assert any(n.startswith("leases.json.corrupt-") for n in os.listdir(os.path.dirname(cache)))
    assert "e1" in json.load(open(cache))


def test_env_list_and_reap_work_with_deleted_cache(mock_fleet, cache, monkeypatch):
    """Manual check from the issue: delete leases.json, env-list still lists, reap still reaps."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(containers=[("live", now + 500, 1, 500), ("dead", now - 5, 1, 10)]),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        leases, _, _ = sc.reconcile_leases(mock_fleet)
        assert set(leases) == {"live", "dead"}
        os.remove(cache)
        reaped = sc.env_reap(mock_fleet)
    assert reaped == ["dead"]
    teardown = [c for _, c in ssh.commands if "rm -f scavenger-env-dead" in c]
    assert teardown
    assert not any("scavenger-env-live" in c for _, c in ssh.commands)


def test_reap_skips_expired_envs_on_unreachable_host(mock_fleet, cache):
    sc.save_leases({"old": EnvReservation("old", "laptop-mac", "container", 1.0, 2.0, 1)})
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": None})
    with patch.object(sc, "run_ssh", ssh):
        assert sc.env_reap(mock_fleet) == []
    assert "old" in sc.load_leases()


def test_failed_teardown_keeps_cache_entry(mock_fleet, cache):
    """A teardown that fails *and leaves the environment present* retains the lease.

    The fake distinguishes a transport-failed teardown (`rm` exits non-zero) from
    the follow-up existence probes, which report the container and volume still
    present. Only then is retaining the lease correct; a teardown that left
    nothing behind releases it (see the transport-failure tests above).
    """
    sc.save_leases({"e1": EnvReservation("e1", "desktop-linux", "container", 1.0, 2.0, 1)})
    ssh = _exists_ssh(teardown_rc=1, container_present=True, volume_present=True, teardown_stderr="boom")

    with patch.object(sc, "run_ssh", ssh):
        assert sc.env_destroy(mock_fleet, "e1") is False
    assert "e1" in sc.load_leases()


def test_native_single_occupancy_reads_host_lease_files(mock_fleet, cache):
    """The cache is empty, but the host holds a live native lease: creating a second env must fail."""
    now = 10_000.0
    ssh = FakeSSH(
        {
            "scavenger-laptop": _listing(
                native=[{"env_id": "busy", "created_at": 1, "expires_at": now + 600, "ttl_seconds": 600}]
            ),
            "scavenger-desktop": _listing(),
        }
    )
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="laptop-mac", eligible=True)),
        patch.object(sc.time, "time", return_value=now),
    ):
        with pytest.raises(RuntimeError, match="currently leased to busy"):
            sc.env_create(mock_fleet, "second", host_name="laptop-mac", kind="native")


def test_native_create_writes_lease_file_on_host(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-laptop": _listing(), "scavenger-desktop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="laptop-mac", eligible=True)),
    ):
        res = sc.env_create(mock_fleet, "n1", host_name="laptop-mac", kind="native")
    assert res.kind == "native"
    mkdir_cmds = [c for _, c in ssh.commands if sc.NATIVE_LEASE_FILE in c]
    assert mkdir_cmds and "workspaces/n1" in mkdir_cmds[0]


def test_native_create_refuses_when_host_listing_fails(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-desktop": _listing()})  # laptop unreachable
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="laptop-mac", eligible=True)),
    ):
        with pytest.raises(RuntimeError, match="Cannot verify native execution slot"):
            sc.env_create(mock_fleet, "n1", host_name="laptop-mac", kind="native")


def test_container_create_labels_container_and_volume(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        res = sc.env_create(mock_fleet, "c1", host_name="desktop-linux", ttl="1h")
    script = next(c for _, c in ssh.commands if "run -d" in c)
    assert script.count("scavenger.env_id=c1") == 2  # container and volume
    assert "scavenger.ttl_seconds=3600" in script
    assert f"scavenger.expires_at={int(res.expires_at)}" in script
    assert sc.load_leases()["c1"].container_name == "scavenger-env-c1"


def test_concurrent_cache_updates_do_not_lose_leases(cache):
    import threading

    def add(i):
        res = EnvReservation(f"e{i}", "h", "container", 1.0, 2.0, 1)
        sc.update_leases(lambda leases: leases.__setitem__(res.env_id, res))

    threads = [threading.Thread(target=add, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sc.load_leases()) == 20


def test_cache_lock_is_exclusive_across_processes(cache):
    """A second process cannot take the lock while update_leases holds it."""
    import fcntl

    def probe(leases):
        with open(cache + ".lock", "a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    sc.update_leases(probe)


def test_scavenger_env_list_tool_reports_host_state(mock_fleet, cache):
    ctx = MagicMock()
    ssh = FakeSSH({"scavenger-desktop": _listing(containers=[("e1", 5000, 1000, 4000)]), "scavenger-laptop": None})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        out = scavenger_env_list(ctx)
    assert "e1" in out
    assert "laptop-mac" in out  # flagged as unlistable


def test_scavenger_env_list_caveat_names_only_failed_hosts(mock_fleet, cache):
    """A healthy host is not implicated in the caveat; only the host that failed is named."""
    ctx = MagicMock()
    sc.save_leases({"away": EnvReservation("away", "laptop-mac", "container", 1.0, 9999.0, 1)})
    ssh = FakeSSH({"scavenger-desktop": _listing(containers=[("e1", 5000, 1000, 4000)]), "scavenger-laptop": None})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        out = scavenger_env_list(ctx)
    caveat = next(line for line in out.splitlines() if line.startswith("("))
    assert "laptop-mac" in caveat
    assert "desktop-linux" not in caveat
    assert "unreachable" not in caveat


def test_scavenger_env_list_no_caveat_when_every_host_lists(mock_fleet, cache):
    """A reachable host with no environments is not a listing failure."""
    ctx = MagicMock()
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        out = scavenger_env_list(ctx)
    assert "could not list" not in out
    assert "unreachable" not in out


def test_scavenger_env_list_reports_phantom_host_eviction(mock_fleet, cache):
    """The eviction is surfaced, naming the host that is absent from the roster."""
    ctx = MagicMock()
    sc.save_leases({"e1": EnvReservation("e1", "box", "container", 1.0, 9999.0, 1)})
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
    ):
        out = scavenger_env_list(ctx)
    assert "box" in out
    assert "e1" not in out


def test_scavenger_env_lifecycle(mock_fleet, cache):
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        assert "reserved on desktop-linux" in scavenger_env_create(ctx, env_id="test-env", host="desktop-linux")
        assert "Environment: test-env" in scavenger_env_info(ctx, env_id="test-env")
        assert "destroyed and lease released" in scavenger_env_destroy(ctx, env_id="test-env")
    assert "test-env" not in sc.load_leases()


# =============================================================================
# Container limit argument builder (network / pids-limit / log size)
# =============================================================================


def _host(**overrides: Any) -> HostConfig:
    return HostConfig(name="test-host", ssh_alias="scavenger-test", **overrides)


def test_container_limit_flags_network_none():
    flags = container_limit_flags(_host(), network="none")
    assert "--network=none" in flags


def test_container_limit_flags_request_a_real_init():
    """--init must be present so PID 1 reaps orphaned grandchildren.

    Without it, git subprocesses whose parent died are reparented to a
    non-reaping PID 1 and accumulate as zombies until fork fails; on
    2026-12-08 that filled a burndown container's pid table (16,321 zombies,
    16,170 [git]) and opencode/Bun panicked, losing four sessions with an
    empty "session failed: ." reason.
    """
    for engine in ("podman", "docker"):
        flags = container_limit_flags(_host(engine=engine))
        assert "--init" in flags, f"{engine} containers must run with an init"


def test_container_limit_flags_network_default():
    flags = container_limit_flags(_host(), network="default")
    assert "--network=default" in flags


def test_container_limit_flags_rejects_unknown_network():
    with pytest.raises(ValueError):
        container_limit_flags(_host(), network="bridge")


def test_container_limit_flags_pids_default():
    flags = container_limit_flags(_host())
    assert "--pids-limit=16384" in flags


def test_container_limit_flags_pids_custom():
    flags = container_limit_flags(_host(pids_limit=1024))
    assert "--pids-limit=1024" in flags


def test_container_limit_flags_log_size_docker():
    flags = container_limit_flags(_host(engine="docker"))
    assert "max-size=10m" in flags
    assert "max-file=3" in flags


def test_container_limit_flags_log_size_podman():
    flags = container_limit_flags(_host(engine="podman"))
    assert "max-size=10m" in flags


def test_container_limit_flags_log_size_custom():
    flags = container_limit_flags(_host(engine="docker", log_max_size="5m", log_max_file=1))
    assert "max-size=5m" in flags
    assert "max-file=1" in flags


def test_container_limit_flags_log_skipped_unsupported_engine():
    flags = container_limit_flags(_host(engine="containerd"))
    assert not any("log-opt" in f for f in flags)


def test_load_fleet_config_limits(tmp_path):
    cfg_file = tmp_path / "fleet.json"
    cfg_file.write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "name": "h1",
                        "ssh_alias": "scavenger-h1",
                        "limits": {"pids_limit": 2048, "log_max_size": "5m", "log_max_file": 1},
                    }
                ]
            }
        )
    )
    h = load_fleet_config(str(cfg_file))["h1"]
    assert h.pids_limit == 2048
    assert h.log_max_size == "5m"
    assert h.log_max_file == 1


def test_load_fleet_config_limits_defaults(tmp_path):
    cfg_file = tmp_path / "fleet.json"
    cfg_file.write_text(json.dumps({"hosts": [{"name": "h1", "ssh_alias": "scavenger-h1"}]}))
    h = load_fleet_config(str(cfg_file))["h1"]
    assert h.pids_limit == 16384
    assert h.log_max_size == "10m"


def test_execute_job_network_none_in_remote_script():
    host = _host(engine="docker")
    with patch("contrib.skills.scavenger.scavenger.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
        execute_job(host, command="true", network="none")
    script = mock_run.call_args[0][0][-1]
    assert "--network=none" in script
    assert "--pids-limit=16384" in script


def test_execute_job_default_network_in_remote_script():
    host = _host(engine="podman")
    with patch("contrib.skills.scavenger.scavenger.subprocess.run") as mock_run:
        mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
        execute_job(host, command="true")
    script = mock_run.call_args[0][0][-1]
    assert "--network=default" in script


def test_env_create_container_limit_flags_in_script(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
        patch.object(sc, "run_ssh", ssh),
    ):
        env_create(fleet=mock_fleet, env_id="limit-env", host_name="desktop-linux", network="none")
    create_script = next(command for _, command in ssh.commands if "run -d" in command)
    assert "--network=none" in create_script
    assert "--pids-limit=16384" in create_script
    assert create_script.count("scavenger.env_id=limit-env") == 2


def test_scavenger_run_tool_network_none(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        with patch(
            "contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)
        ):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout="", stderr="")
                scavenger_run(ctx, command="pytest", host="desktop-linux", network="none")
    script = mock_run.call_args[0][0][-1]
    assert "--network=none" in script


def test_scavenger_run_tool_invalid_network(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        res = scavenger_run(ctx, command="pytest", host="desktop-linux", network="bridge")
    assert "Error" in res


def test_scavenger_env_create_tool_invalid_network(mock_fleet):
    ctx = MagicMock()
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        res = scavenger_env_create(ctx, env_id="x", host="desktop-linux", network="bridge")
    assert "Error" in res


# ---------------------------------------------------------------------------
# selfcheck step sequencing, driven by a fake host
# ---------------------------------------------------------------------------


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


class FakeHost:
    """In-memory host: a remote workspace dir plus a record of calls and leftovers."""

    def __init__(self, tmp_path, eligible=True, online=True):
        self.remote = tmp_path / "remote"
        self.remote.mkdir()
        self.calls = []
        self.eligible = eligible
        self.online = online
        self.leftover = ""
        self.fail_at: str | None = None
        self.corrupt_up = False
        self.created = False
        self.destroyed = False
        self.run_output: str | None = None

    def ops(self) -> SelfcheckOps:
        return SelfcheckOps(
            probe=self.probe,
            run_job=self.run_job,
            env_create=self.env_create,
            env_exec=self.env_exec,
            env_sync=self.env_sync,
            env_destroy=self.env_destroy,
            ssh=self.ssh,
        )

    def probe(self, host):
        self.calls.append("probe")
        return HostStatus(
            name=host.name,
            online=self.online,
            eligible=self.eligible,
            engine=host.engine,
            arch=host.arch,
            reason="" if self.eligible else "Gaming / game streaming currently active",
        )

    def run_job(self, host, command, repo_path, stdout, **kw):
        self.calls.append("run")
        if self.fail_at == "run":
            return 3
        if self.run_output is not None:
            stdout.write(self.run_output)
            return 0
        with open(os.path.join(repo_path, "marker.txt"), encoding="utf-8") as f:
            stdout.write(f.read())
        return 0

    def env_create(self, env_id, **kw):
        self.calls.append("env-create")
        if self.fail_at == "env-create":
            raise RuntimeError("engine exploded")
        self.created = True
        return EnvReservation(
            env_id=env_id, host=kw["host_name"], kind="container", created_at=0, expires_at=1, ttl_seconds=1
        )

    def env_exec(self, res, command):
        self.calls.append("env-exec")
        if self.fail_at == "env-exec":
            return _cp(returncode=1, stderr="no such container")
        if command.startswith("echo ") and ">" not in command:
            return _cp(stdout=command[len("echo ") :] + "\n")
        if command.startswith("sha256sum "):
            data = (self.remote / command.split()[1]).read_bytes()
            return _cp(stdout=f"{hashlib.sha256(data).hexdigest()}  payload.bin\n")
        m = re.match(r"echo (\S+) > (\S+)$", command)
        if m:
            (self.remote / m.group(2)).write_text(m.group(1) + "\n")
            return _cp()
        raise AssertionError(f"unexpected command {command}")

    def env_sync(self, res, direction, path):
        self.calls.append(f"sync-{direction}")
        if direction == "up":
            for name in os.listdir(path):
                shutil.copy(os.path.join(path, name), self.remote / name)
            if self.corrupt_up:
                (self.remote / "payload.bin").write_bytes(b"corrupt")
        else:
            os.makedirs(path, exist_ok=True)
            for item in self.remote.iterdir():
                shutil.copy(item, os.path.join(path, item.name))

    def env_destroy(self, env_id):
        self.calls.append("env-destroy")
        self.destroyed = True
        return True

    def ssh(self, host, command):
        self.calls.append("ssh-leftovers")
        return _cp(stdout=f"container={self.leftover}\nvolume=\nworkspace=\n")


def _run(fake, mock_fleet, host="desktop-linux"):
    lines = []
    ok = run_selfcheck(mock_fleet[host], fake.ops(), emit=lines.append, env_id="selfcheck-test")
    return ok, lines


def test_selfcheck_all_steps_pass_in_order(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    ok, lines = _run(fake, mock_fleet)

    assert ok is True
    assert [ln.split(":")[0] for ln in lines] == [
        "PASS probe",
        "PASS run",
        "PASS env-create",
        "PASS env-exec",
        "PASS env-sync-up",
        "PASS env-sync-down",
        "PASS env-destroy",
        "PASS leftovers",
    ]
    assert fake.calls.index("env-destroy") < fake.calls.index("ssh-leftovers")


def test_selfcheck_ineligible_host_stops_before_any_work(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path, eligible=False)
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert len(lines) == 1 and lines[0].startswith("FAIL probe") and "not eligible" in lines[0]
    assert fake.calls == ["probe"]


def test_selfcheck_offline_host_fails_probe(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path, online=False)
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert lines[0].startswith("FAIL probe")
    assert fake.calls == ["probe"]


def test_selfcheck_run_failure_stops_and_creates_nothing(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.fail_at = "run"
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert lines[-1].startswith("FAIL run") and "exited 3" in lines[-1]
    assert "env-create" not in fake.calls
    assert not any(ln.startswith("NOTE") for ln in lines)


def test_selfcheck_run_output_without_marker_fails(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.run_output = "something else\n"
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert lines[-1].startswith("FAIL run") and "marker missing" in lines[-1]


def test_selfcheck_checksum_mismatch_fails_and_destroys_environment(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.corrupt_up = True
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert any(ln.startswith("FAIL env-sync-up") and "checksum mismatch" in ln for ln in lines)
    assert "sync-down" not in fake.calls
    assert fake.destroyed is True
    assert any(ln.startswith("NOTE cleaned up") for ln in lines)


def test_selfcheck_env_create_exception_is_a_failure_without_cleanup(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.fail_at = "env-create"
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert lines[-1].startswith("FAIL env-create") and "engine exploded" in lines[-1]
    assert fake.destroyed is False


def test_selfcheck_exec_failure_destroys_environment(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.fail_at = "env-exec"
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert any(ln.startswith("FAIL env-exec") for ln in lines)
    assert fake.destroyed is True


def test_selfcheck_leftover_container_fails_final_step(tmp_path, mock_fleet):
    fake = FakeHost(tmp_path)
    fake.leftover = "abc123"
    ok, lines = _run(fake, mock_fleet)

    assert ok is False
    assert lines[-1].startswith("FAIL leftovers") and "container=abc123" in lines[-1]
    assert fake.calls.count("env-destroy") == 1


def test_selfcheck_cli_exit_codes(tmp_path, mock_fleet):
    from contrib.skills.scavenger import scavenger

    args = MagicMock(config=None, host="desktop-linux", image="alpine:latest", wake=False)
    for result, code in ((True, 0), (False, 1)):
        with (
            patch.object(scavenger, "load_fleet_config", return_value=mock_fleet),
            patch.object(scavenger, "run_selfcheck", return_value=result),
        ):
            with pytest.raises(SystemExit) as exc:
                scavenger.cmd_selfcheck(args)
        assert exc.value.code == code

    args.host = "nope"
    with patch.object(scavenger, "load_fleet_config", return_value=mock_fleet):
        with pytest.raises(SystemExit) as exc:
            scavenger.cmd_selfcheck(args)
    assert exc.value.code != 0


# --- env_vars through the tool layer -----------------------------------------


@pytest.fixture
def tool_env_store(tmp_path, monkeypatch):
    path = tmp_path / "env-vars.json"
    monkeypatch.setattr(sc, "ENV_VARS_FILE", str(path))
    return path


def test_tool_env_create_forwards_env_vars(mock_fleet, tool_env_store):
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return EnvReservation(
            env_id="e1",
            host="desktop-linux",
            kind="container",
            created_at=0.0,
            expires_at=10**11,
            ttl_seconds=60,
            container_name="scavenger-env-e1",
        )

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch("contrib.skills.scavenger.tools.env_create", side_effect=fake_create),
    ):
        out = scavenger_env_create(ctx, "e1", env_vars={"OPENAI_API_KEY": "sk-1"})

    assert captured["env_vars"] == {"OPENAI_API_KEY": "sk-1"}
    assert "OPENAI_API_KEY" in out


def test_tool_env_create_rejects_invalid_env_name(mock_fleet, tool_env_store):
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"

    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        out = scavenger_env_create(ctx, "e1", env_vars={"BAD NAME": "x"})

    assert out.startswith("Error:")


def test_tool_env_create_without_env_vars_passes_none(mock_fleet, tool_env_store):
    ctx = MagicMock()
    ctx.config.workspace_path = "/tmp"
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return EnvReservation(
            env_id="e1",
            host="desktop-linux",
            kind="container",
            created_at=0.0,
            expires_at=10**11,
            ttl_seconds=60,
            container_name="scavenger-env-e1",
        )

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch("contrib.skills.scavenger.tools.env_create", side_effect=fake_create),
    ):
        scavenger_env_create(ctx, "e1")

    assert captured["env_vars"] is None


def test_env_create_tool_schema_declares_env_vars():
    from contrib.skills.scavenger.tools import TOOL_DEFINITIONS

    spec = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == "scavenger_env_create")
    props = spec["function"]["parameters"]["properties"]
    assert "env_vars" in props
    assert props["env_vars"]["type"] == "object"


# =============================================================================
# Controller-side credential seeding (#2337)
# =============================================================================


def _ctx_with_providers(providers: Any) -> Any:
    """A ctx whose config carries a plain-dict providers section."""
    import types

    ctx = MagicMock()
    ctx.config = types.SimpleNamespace(workspace_path="/tmp", providers=providers)
    return ctx


def _reservation(env_id: str) -> EnvReservation:
    return EnvReservation(
        env_id=env_id,
        host="desktop-linux",
        kind="container",
        created_at=0.0,
        expires_at=10**11,
        ttl_seconds=60,
        container_name=f"scavenger-env-{env_id}",
    )


def test_env_create_seeds_providers_into_store_without_echoing(mock_fleet, tool_env_store, monkeypatch):
    """providers=['otari-homelab'] populates the 0600 store; the tool output names keys only."""
    monkeypatch.setenv("GH_TOKEN", "tok-secret")
    ctx = _ctx_with_providers({"otari-homelab": {"api_key": "sk-otari-secret", "url": "https://gw.example/v1"}})
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch.object(sc, "env_reap", return_value=[]),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
        patch.object(sc, "run_ssh", ssh),
    ):
        out = scavenger_env_create(ctx, "e1", providers=["otari-homelab"], include_gh_token=True)

    store = sc.load_env_vars("e1")
    assert store["OPENAI_API_KEY"] == "sk-otari-secret"
    assert store["OPENAI_BASE_URL"] == "https://gw.example/v1"
    assert store["GH_TOKEN"] == "tok-secret"
    assert store["GITHUB_TOKEN"] == "tok-secret"
    # The tool result carries names and statuses, never secret values.
    assert "OPENAI_API_KEY" in out
    assert "sk-otari-secret" not in out
    assert "tok-secret" not in out


def test_env_create_explicit_env_vars_beat_seeded_credentials(mock_fleet, tool_env_store):
    ctx = _ctx_with_providers({"otari-homelab": {"api_key": "sk-otari-secret"}})
    captured: dict = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return _reservation("e1")

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet),
        patch("contrib.skills.scavenger.tools.env_create", side_effect=fake_create),
    ):
        scavenger_env_create(ctx, "e1", providers=["otari-homelab"], env_vars={"OPENAI_API_KEY": "explicit-key"})

    assert captured["env_vars"]["OPENAI_API_KEY"] == "explicit-key"


def test_env_create_unknown_provider_is_an_error(mock_fleet, tool_env_store):
    ctx = _ctx_with_providers({})
    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=mock_fleet):
        out = scavenger_env_create(ctx, "e1", providers=["nope"])
    assert out.startswith("Error:")


def test_env_create_missing_gh_token_is_an_error(mock_fleet, tool_env_store, monkeypatch):
    from pathlib import Path

    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/nonexistent-home"))
    with patch("subprocess.run", side_effect=OSError("no gh")):
        out = scavenger_env_create(_ctx_with_providers({}), "e1", include_gh_token=True)
    assert out.startswith("Error:")


def test_env_set_seeds_providers_and_gh_token_by_merge(tool_env_store, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "tok-secret")
    sc.save_env_vars("e1", {"ORIGINAL": "val"})
    ctx = _ctx_with_providers({"openai": {"api_key": "sk-openai"}})

    out = scavenger_env_set(ctx, "e1", providers=["openai"], include_gh_token=True)

    assert sc.load_env_vars("e1") == {
        "ORIGINAL": "val",
        "OPENAI_API_KEY": "sk-openai",
        "GH_TOKEN": "tok-secret",
        "GITHUB_TOKEN": "tok-secret",
    }
    assert "sk-openai" not in out
    assert "tok-secret" not in out
    assert "OPENAI_API_KEY" in out


def test_env_set_clear_replaces_with_seeded_credentials(tool_env_store, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "tok-secret")
    sc.save_env_vars("e1", {"OLD": "gone"})
    ctx = _ctx_with_providers({"anthropic": {"api_key": "sk-ant"}})

    scavenger_env_set(ctx, "e1", clear=True, providers=["anthropic"], include_gh_token=True)

    assert sc.load_env_vars("e1") == {
        "ANTHROPIC_API_KEY": "sk-ant",
        "GH_TOKEN": "tok-secret",
        "GITHUB_TOKEN": "tok-secret",
    }


def test_env_tools_schemas_declare_seeding_params():
    from contrib.skills.scavenger.tools import TOOL_DEFINITIONS

    for name in ("scavenger_env_create", "scavenger_env_set"):
        spec = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == name)
        props = spec["function"]["parameters"]["properties"]
        assert "providers" in props, f"{name} must declare providers"
        assert props["providers"]["type"] == "array"
        assert "include_gh_token" in props, f"{name} must declare include_gh_token"
        assert props["include_gh_token"]["type"] == "boolean"


# ---------------------------------------------------------------------------
# Mise en Place capacity probe (#2164)
# ---------------------------------------------------------------------------


def _write_leases(leases: dict) -> None:
    """Write a lease cache to the isolated LEASES_FILE path."""
    path = Path(sc.LEASES_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(leases))


def _lease(env_id: str, host: str, *, expires_at: float) -> dict:
    return {
        "env_id": env_id,
        "host": host,
        "kind": "container",
        "created_at": expires_at - 3600,
        "expires_at": expires_at,
        "ttl_seconds": 3600,
    }


class TestScavengerCapacityProbe:
    def test_no_fleet_config_is_waiting(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value={}):
            section = scavenger_capacity_probe()
        assert section.status == "waiting"
        assert section.data["hosts"] == 0
        assert section.data["available_hosts"] == 0

    def test_unreadable_fleet_config_faults(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        with patch("contrib.skills.scavenger.tools.load_fleet_config", side_effect=OSError("boom")):
            section = scavenger_capacity_probe()
        assert section.status == "fault"
        assert "boom" in (section.error or "")

    def test_free_hosts_report_ok(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        fleet = {
            "host-a": HostConfig(name="host-a", ssh_alias="host-a"),
            "host-b": HostConfig(name="host-b", ssh_alias="host-b"),
        }
        with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet):
            section = scavenger_capacity_probe()
        assert section.status == "ok"
        assert section.data["hosts"] == 2
        assert section.data["available_hosts"] == 2
        assert section.data["active_leases"] == 0

    def test_fully_leased_fleet_reports_waiting(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        _write_leases({"busy-env": _lease("busy-env", "host-a", expires_at=time.time() + 3600)})
        fleet = {"host-a": HostConfig(name="host-a", ssh_alias="host-a")}
        with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet):
            section = scavenger_capacity_probe()
        assert section.status == "waiting"
        assert section.data["available_hosts"] == 0
        assert section.data["leased_hosts"] == ["host-a"]
        assert section.data["active_env_ids"] == ["busy-env"]

    def test_expired_leases_do_not_block_capacity(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        _write_leases({"stale-env": _lease("stale-env", "host-a", expires_at=time.time() - 60)})
        fleet = {"host-a": HostConfig(name="host-a", ssh_alias="host-a")}
        with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet):
            section = scavenger_capacity_probe()
        assert section.status == "ok"
        assert section.data["active_leases"] == 0
        assert section.data["available_hosts"] == 1

    def test_partial_lease_only_blocks_its_host(self):
        from contrib.skills.scavenger.tools import scavenger_capacity_probe

        _write_leases({"busy-env": _lease("busy-env", "host-a", expires_at=time.time() + 3600)})
        fleet = {
            "host-a": HostConfig(name="host-a", ssh_alias="host-a"),
            "host-b": HostConfig(name="host-b", ssh_alias="host-b"),
        }
        with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet):
            section = scavenger_capacity_probe()
        assert section.status == "ok"
        assert section.data["available_hosts"] == 1
        assert section.data["leased_hosts"] == ["host-a"]

    def test_probe_is_exported_for_mise_discovery(self):
        from contrib.skills.scavenger import tools as scavenger_tools

        assert callable(scavenger_tools.MISE_PROBES.get("scavenger"))


# =============================================================================
# Explicit lease renewal (keep-awake) and idle auto-reap (#2614)
# =============================================================================


def test_env_renew_container_writes_override_and_touches_activity(mock_fleet, cache, monkeypatch):
    """A container renewal writes a host-side override (labels are immutable) and refreshes activity."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    sc.save_leases(
        {
            "e1": EnvReservation(
                "e1", "desktop-linux", "container", now - 1000, now + 3600, 4600, container_name="scavenger-env-e1"
            )
        }
    )
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh):
        new_expires = sc.env_renew(mock_fleet, "e1", ttl="1h")

    assert new_expires == now + 3600
    writes = [c for _, c in ssh.commands]
    override_writes = [c for c in writes if ".local/share/scavenger/overrides/e1.json" in c]
    assert override_writes, f"no override write recorded in {writes}"
    payload = _b64_payload(override_writes[0])
    assert payload["env_id"] == "e1"
    assert payload["expires_at"] == now + 3600
    # The renewal also refreshes last activity so idle reaping is deferred.
    assert any("date +%s" in c and ".local/share/scavenger/activity/e1" in c for c in writes)
    # The override write is atomic: temp file then mv.
    assert any("overrides/e1.json.tmp" in c and "mv -f" in c for c in writes)

    leases = sc.load_leases()
    assert leases["e1"].expires_at == now + 3600
    assert leases["e1"].ttl_seconds == 4600  # renewed window measured from creation
    assert leases["e1"].last_activity == now


def test_env_renew_native_rewrites_lease_file_preserving_idle_timeout(mock_fleet, cache, monkeypatch):
    """A native renewal updates .scavenger-lease.json in place, keeping its idle_timeout."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    sc.save_leases(
        {
            "n1": EnvReservation(
                "n1",
                "desktop-linux",
                "native",
                now - 100,
                now + 500,
                600,
                idle_timeout=1800,
                workspace_path="workspaces/n1",
            )
        }
    )
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh):
        new_expires = sc.env_renew(mock_fleet, "n1", ttl="2h")

    assert new_expires == now + 7200
    writes = [c for _, c in ssh.commands]
    lease_writes = [c for c in writes if ".scavenger-lease.json" in c]
    assert lease_writes, f"no native lease write recorded in {writes}"
    payload = _b64_payload(lease_writes[0])
    assert payload["expires_at"] == now + 7200
    assert payload["idle_timeout"] == 1800
    # Atomic update: write a temp file, then mv over the lease file.
    assert any(".scavenger-lease.json.tmp" in c and "mv -f" in c for c in writes)
    assert sc.load_leases()["n1"].expires_at == now + 7200


def test_env_renew_expired_lease_rejected(mock_fleet, cache, monkeypatch):
    """Renewing an expired lease is an error, not a resurrection."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    sc.save_leases({"e1": EnvReservation("e1", "desktop-linux", "container", now - 7200, now - 10, 7200)})
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="expired"):
            sc.env_renew(mock_fleet, "e1")
    assert ssh.commands == []


def test_env_renew_unknown_env_rejected(mock_fleet, cache):
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="No active lease"):
            sc.env_renew(mock_fleet, "ghost")


def test_env_renew_unknown_host_rejected(mock_fleet, cache):
    """A cached lease whose host left the fleet cannot be renewed."""
    sc.save_leases({"e1": EnvReservation("e1", "ghost-box", "container", 1.0, 10**11, 60)})
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        with pytest.raises(ValueError, match="Unknown host"):
            sc.env_renew(mock_fleet, "e1")
    assert ssh.commands == []


def test_env_renew_ssh_failure_raises_and_keeps_cache(mock_fleet, cache, monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    sc.save_leases({"e1": EnvReservation("e1", "desktop-linux", "container", 9000.0, 10_500.0, 1500)})

    def fail(alias, command, timeout=15, capture=True):
        return subprocess.CompletedProcess([], 255, "", "ssh: connect failed")

    with patch.object(sc, "run_ssh", side_effect=fail):
        with pytest.raises(RuntimeError, match="ssh: connect failed"):
            sc.env_renew(mock_fleet, "e1")
    assert sc.load_leases()["e1"].expires_at == 10_500.0


def test_parse_host_listing_applies_override_and_activity():
    """Host-side override files win over the immutable creation labels."""
    out = _listing(
        containers=[("e1", 5000, 1000, 4000)],
        overrides=[{"env_id": "e1", "expires_at": 9000, "ttl_seconds": 8000, "idle_timeout": 1800}],
        activity=[("e1", 4200)],
    )
    parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    envs = {e.env_id: e for e in parsed}
    assert envs["e1"].expires_at == 9000
    assert envs["e1"].ttl_seconds == 8000
    assert envs["e1"].idle_timeout == 1800
    assert envs["e1"].last_activity == 4200


def test_parse_host_listing_orphan_override_is_ignored():
    """An override whose container no longer exists must not resurrect anything."""
    out = _listing(containers=[("e1", 5000, 1000, 4000)], overrides=[{"env_id": "ghost", "expires_at": 9000}])
    parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    assert {e.env_id for e in parsed} == {"e1"}
    assert next(e for e in parsed if e.env_id == "e1").expires_at == 5000


def test_parse_host_listing_malformed_override_line_is_skipped(caplog):
    out = (
        "---CONTAINERS---\n"
        + json.dumps([_container_row("e1", 5000, 1000, 4000)])
        + "\n---VOLUMES---\n\n---NATIVE---\n\n---OVERRIDES---\n{not json\n---ACTIVITY---\n\n---END---\n"
    )
    with caplog.at_level("WARNING"):
        parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    assert len(parsed) == 1
    assert parsed[0].expires_at == 5000
    assert "override" in caplog.text.lower()


def test_parse_host_listing_legacy_listing_without_new_sections_still_parses():
    """Listings from hosts running the older script (no OVERRIDES/ACTIVITY) keep working."""
    out = (
        "---CONTAINERS---\n"
        + json.dumps([_container_row("e1", 5000, 1000, 4000)])
        + "\n---VOLUMES---\n\n---NATIVE---\n\n---END---\n"
    )
    parsed = sc.parse_host_listing("h", out)
    assert parsed is not None
    assert parsed[0].expires_at == 5000
    assert parsed[0].idle_timeout == 0
    assert parsed[0].last_activity == 0.0


def test_reconcile_reflects_renewed_container_expiry(mock_fleet, cache):
    """reconcile_leases stays host-authoritative: the renewed expiry comes from the host record."""
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("e1", 5000, 1000, 4000)],
                overrides=[{"env_id": "e1", "expires_at": 9000, "ttl_seconds": 8000}],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        leases, _, _ = sc.reconcile_leases(mock_fleet)
    assert leases["e1"].expires_at == 9000
    assert leases["e1"].ttl_seconds == 8000


def test_env_reap_respects_renewed_expiry(mock_fleet, cache, monkeypatch):
    """The label expiry has passed, but the renewed override says the lease is still active."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("e1", now - 10, 1000, 4000)],
                overrides=[{"env_id": "e1", "expires_at": now + 3600, "ttl_seconds": 4600}],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        reaped = sc.env_reap(mock_fleet)
    assert reaped == []
    assert "e1" in sc.load_leases()
    assert not any("rm -f scavenger-env-e1" in c for _, c in ssh.commands)


def test_env_reap_idle_timeout_reaps_inactive_env(mock_fleet, cache, monkeypatch):
    """An env with an idle_timeout whose last activity is too old is reaped early."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("idle", now + 3600, now - 7200, 7200)],
                overrides=[{"env_id": "idle", "expires_at": now + 3600, "ttl_seconds": 7200, "idle_timeout": 1800}],
                activity=[("idle", now - 3600)],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        reaped = sc.env_reap(mock_fleet)
    assert reaped == ["idle"]


def test_env_reap_renewal_defers_idle_reap(mock_fleet, cache, monkeypatch):
    """A keep-awake renewal refreshed the activity timestamp, so idle reaping is deferred."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("warm", now - 7200, now - 7200, 7200)],
                overrides=[{"env_id": "warm", "expires_at": now + 3600, "ttl_seconds": 10800, "idle_timeout": 1800}],
                activity=[("warm", now - 60)],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        reaped = sc.env_reap(mock_fleet)
    assert reaped == []


def test_env_reap_idle_falls_back_to_created_at(mock_fleet, cache, monkeypatch):
    """Without an activity file, the idle window is measured from creation."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("stale", now + 3600, now - 7200, 7200)],
                overrides=[{"env_id": "stale", "expires_at": now + 3600, "ttl_seconds": 7200, "idle_timeout": 1800}],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        reaped = sc.env_reap(mock_fleet)
    assert reaped == ["stale"]


def test_env_reap_without_idle_timeout_never_idle_reaps(mock_fleet, cache, monkeypatch):
    """idle_timeout=0 (default) keeps the old expire-only behavior even with old activity."""
    now = 10_000.0
    monkeypatch.setattr(sc.time, "time", lambda: now)
    ssh = FakeSSH(
        {
            "scavenger-desktop": _listing(
                containers=[("e1", now + 3600, now - 7200, 7200)],
                activity=[("e1", now - 7200)],
            ),
            "scavenger-laptop": _listing(),
        }
    )
    with patch.object(sc, "run_ssh", ssh):
        reaped = sc.env_reap(mock_fleet)
    assert reaped == []


def test_env_exec_records_activity(mock_fleet):
    """env_exec stamps the host-side activity file before running the command."""
    res = EnvReservation("e1", "desktop-linux", "container", 1.0, 10**11, 60, container_name="scavenger-env-e1")
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        sc.env_exec(mock_fleet, res, "make test")
    assert ssh.commands, "env_exec should run the remote command"
    command = ssh.commands[0][1]
    assert "date +%s" in command
    assert ".local/share/scavenger/activity/e1" in command
    # The touch precedes the real command and never masks its output or exit code.
    assert command.index("date +%s") < command.index("scavenger-env-e1")
    assert "make test" in command


def test_env_exec_bg_records_activity(mock_fleet):
    res = EnvReservation("e1", "desktop-linux", "container", 1.0, 10**11, 60, container_name="scavenger-env-e1")
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        sc.env_exec_bg(mock_fleet, res, "long-job")
    assert ssh.commands
    command = ssh.commands[0][1]
    assert "date +%s" in command
    assert ".local/share/scavenger/activity/e1" in command
    # The background job still launches detached.
    assert "exec -d" in command


def test_env_create_idle_timeout_container_writes_override(mock_fleet, monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        res = sc.env_create(mock_fleet, "e1", host_name="desktop-linux", ttl="1h", idle_timeout="30m")
    assert res.idle_timeout == 1800
    assert res.last_activity == 10_000.0
    writes = [c for _, c in ssh.commands]
    override_writes = [c for c in writes if ".local/share/scavenger/overrides/e1.json.tmp" in c]
    assert override_writes, f"no override write recorded in {writes}"
    payload = _b64_payload(override_writes[0])
    assert payload["idle_timeout"] == 1800
    assert payload["expires_at"] == 10_000.0 + 3600


def test_env_create_idle_timeout_native_lease_records_it(mock_fleet, monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        res = sc.env_create(mock_fleet, "n1", host_name="desktop-linux", kind="native", ttl="1h", idle_timeout="30m")
    assert res.idle_timeout == 1800
    writes = [c for _, c in ssh.commands]
    lease_writes = [c for c in writes if ".scavenger-lease.json" in c]
    assert lease_writes
    payload = _b64_payload(lease_writes[0])
    assert payload["idle_timeout"] == 1800


def test_env_create_without_idle_timeout_writes_no_override(mock_fleet, monkeypatch):
    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        res = sc.env_create(mock_fleet, "e1", host_name="desktop-linux", ttl="1h")
    assert res.idle_timeout == 0
    # The create script still clears stale state (rm -f), but writes no override.
    assert not any(".local/share/scavenger/overrides/e1.json.tmp" in c for _, c in ssh.commands)


def test_env_create_clears_stale_lease_state(mock_fleet, monkeypatch):
    """Re-creating an env_id must not inherit a stale override/activity file from a previous life."""
    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    ssh = FakeSSH({"scavenger-desktop": _listing(), "scavenger-laptop": _listing()})
    with (
        patch.object(sc, "run_ssh", ssh),
        patch.object(sc, "probe_host", return_value=HostStatus(name="desktop-linux", eligible=True)),
    ):
        sc.env_create(mock_fleet, "e1", host_name="desktop-linux", ttl="1h")
    create_script = [c for _, c in ssh.commands if "scavenger-env-e1" in c][0]
    assert "rm -f" in create_script
    assert ".local/share/scavenger/overrides/e1.json" in create_script
    assert ".local/share/scavenger/activity/e1" in create_script


def test_env_destroy_removes_lease_state(mock_fleet):
    """Destroying an env removes its host-side override and activity files."""
    sc.save_leases(
        {"e1": EnvReservation("e1", "desktop-linux", "container", 1.0, 10**11, 60, container_name="scavenger-env-e1")}
    )
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        ok = sc.env_destroy(mock_fleet, "e1")
    assert ok
    teardown = [c for _, c in ssh.commands if "rm -f scavenger-env-e1" in c]
    assert teardown, f"no teardown command recorded in {[c for _, c in ssh.commands]}"
    assert ".local/share/scavenger/overrides/e1.json" in teardown[0]
    assert ".local/share/scavenger/activity/e1" in teardown[0]


def test_env_destroy_native_removes_activity_file(mock_fleet):
    sc.save_leases(
        {"n1": EnvReservation("n1", "desktop-linux", "native", 1.0, 10**11, 60, workspace_path="workspaces/n1")}
    )
    ssh = FakeSSH({})
    with patch.object(sc, "run_ssh", ssh):
        ok = sc.env_destroy(mock_fleet, "n1")
    assert ok
    assert any(".local/share/scavenger/activity/n1" in c for _, c in ssh.commands)


# --- tool layer --------------------------------------------------------------


def test_scavenger_env_renew_success_message(mock_fleet, monkeypatch):
    from contrib.skills.scavenger import tools

    monkeypatch.setattr(sc.time, "time", lambda: 10_000.0)
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(tools, "env_renew", return_value=13_600.0) as renew,
    ):
        out = tools.scavenger_env_renew(MagicMock(), "e1", ttl="1h")
    renew.assert_called_once()
    assert "e1" in out
    assert "3600s" in out  # remaining lifetime is reported


def test_scavenger_env_renew_rejects_invalid_env_id(mock_fleet):
    from contrib.skills.scavenger import tools

    out = tools.scavenger_env_renew(MagicMock(), "bad id!")
    assert out.startswith("Error:")


def test_scavenger_env_renew_surfaces_expired_lease_error(mock_fleet):
    from contrib.skills.scavenger import tools

    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(tools, "env_renew", side_effect=ValueError("Lease for environment 'e1' expired")),
    ):
        out = tools.scavenger_env_renew(MagicMock(), "e1")
    assert out.startswith("Error:")
    assert "expired" in out


def test_scavenger_env_renew_reports_host_failure(mock_fleet):
    from contrib.skills.scavenger import tools

    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(tools, "env_renew", side_effect=RuntimeError("ssh: connect failed")),
    ):
        out = tools.scavenger_env_renew(MagicMock(), "e1")
    assert "ssh: connect failed" in out
    assert not out.startswith("Error:") or "Failed" in out


def test_env_renew_tool_is_registered():
    from contrib.skills.scavenger import tools

    assert "scavenger_env_renew" in tools.TOOLS
    spec = next((d for d in tools.TOOL_DEFINITIONS if d["function"]["name"] == "scavenger_env_renew"), None)
    assert spec is not None, "scavenger_env_renew missing from TOOL_DEFINITIONS"
    props = spec["function"]["parameters"]["properties"]
    assert "ttl" in props


def test_env_create_tool_schema_declares_idle_timeout():
    from contrib.skills.scavenger.tools import TOOL_DEFINITIONS

    spec = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == "scavenger_env_create")
    props = spec["function"]["parameters"]["properties"]
    assert "idle_timeout" in props
    assert props["idle_timeout"]["type"] == "string"


def test_scavenger_env_create_rejects_bad_idle_timeout(mock_fleet):
    from contrib.skills.scavenger import tools

    out = tools.scavenger_env_create(MagicMock(), "e1", idle_timeout="soon")
    assert out.startswith("Error:")
    assert "idle_timeout" in out


def test_scavenger_env_create_passes_idle_timeout_through(mock_fleet):
    from contrib.skills.scavenger import tools

    captured: dict = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return EnvReservation(
            env_id="e1",
            host="desktop-linux",
            kind="container",
            created_at=10_000.0,
            expires_at=13_600.0,
            ttl_seconds=3600,
            idle_timeout=1800,
        )

    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(tools, "env_create", side_effect=fake_create),
    ):
        tools.scavenger_env_create(MagicMock(), "e1", idle_timeout="30m")
    assert captured.get("idle_timeout") == "30m"


def test_scavenger_env_info_reports_idle_timeout(mock_fleet):
    from contrib.skills.scavenger import tools

    res = EnvReservation(
        "e1",
        "desktop-linux",
        "container",
        1.0,
        time.time() + 3600,
        3600,
        idle_timeout=1800,
        container_name="scavenger-env-e1",
    )
    with (
        patch.object(tools, "load_fleet_config", return_value=mock_fleet),
        patch.object(tools, "find_lease", return_value=res),
    ):
        out = tools.scavenger_env_info(MagicMock(), "e1")
    assert "1800s" in out
