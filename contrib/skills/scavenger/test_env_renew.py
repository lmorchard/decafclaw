"""Tests for explicit lease renewal (keep-awake) and idle auto-reap (#2614).

Extracted from test_tools.py to keep that file under the code-health line
cap: this module owns the mutable host-side lease state surface — renewal
overrides, activity stamps, idle reaping — plus the tool and CLI layers on
top of it.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import EnvReservation, HostConfig, HostStatus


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


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = str(tmp_path / "scavenger" / "leases.json")
    monkeypatch.setattr(sc, "LEASES_FILE", path)
    return path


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


def _b64_payload(command: str):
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
