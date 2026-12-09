"""Tests for host-declared scavenger hold flags, TTL expiry, CLI, and tools."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.scavenger import HostConfig, HostStatus
from contrib.skills.scavenger.tools import scavenger_hold, scavenger_probe, scavenger_release


def _write_fleet(path, extra_host=None):
    hosts = [
        {
            "name": "gaming-pc",
            "ssh_alias": "scavenger-gaming",
            "os": "linux",
            "arch": "x86_64",
            "priority": 10,
            "container": {"engine": "podman"},
            "courtesy": {"hold_file": "/var/tmp/custom-hold"},
        },
        {
            "name": "fallback-box",
            "ssh_alias": "scavenger-fallback",
            "os": "linux",
            "arch": "x86_64",
            "priority": 20,
            "container": {"engine": "podman"},
        },
    ]
    if extra_host:
        hosts.append(extra_host)
    path.write_text(json.dumps({"hosts": hosts}), encoding="utf-8")
    return str(path)


def _probe_stdout(host_now=1700000000, hold_blocks="", engine="podman version 6.1.3"):
    return (
        "---SYS---\n"
        "x86_64\n"
        "---LOAD---\n"
        " 10:00:00 up 1 day, load average: 0.25, 0.20, 0.15\n"
        "---MEM---\n"
        "              total        used        free      shared  buff/cache   available\n"
        "Mem:          64000       12000       40000         100       12000       52000\n"
        "---BATT---\n"
        "N/A\n"
        "---SUNSHINE---\n"
        "inactive\n"
        "---ENGINE---\n"
        f"{engine}\n"
        "---HOLD---\n"
        f"{host_now}\n"
        f"{hold_blocks}"
    )


# --- parse_hold_file ---------------------------------------------------------


def test_parse_hold_file_empty_is_indefinite():
    assert sc.parse_hold_file("", now=1000.0) == (None, sc.DEFAULT_HOLD_REASON)
    assert sc.parse_hold_file("   \n\t ", now=1000.0) == (None, sc.DEFAULT_HOLD_REASON)


def test_parse_hold_file_json_active_and_expired():
    body = json.dumps({"expires_at": 2000, "reason": "gaming"})
    assert sc.parse_hold_file(body, now=1500.0) == (2000.0, "gaming")
    assert sc.parse_hold_file(body, now=2000.0) is None
    assert sc.parse_hold_file(body, now=2500.0) is None


def test_parse_hold_file_json_indefinite_reason():
    body = json.dumps({"reason": "maintenance"})
    assert sc.parse_hold_file(body, now=1500.0) == (None, "maintenance")


def test_parse_hold_file_key_value_and_plain_text():
    kv = "expires_at=2000\nreason=Warframe session\n"
    assert sc.parse_hold_file(kv, now=1900.0) == (2000.0, "Warframe session")
    assert sc.parse_hold_file(kv, now=2000.0) is None

    assert sc.parse_hold_file("until=1500\n", now=1400.0) == (1500.0, sc.DEFAULT_HOLD_REASON)
    assert sc.parse_hold_file("until=1500\n", now=1500.0) is None
    assert sc.parse_hold_file("manual desk session", now=1500.0) == (None, "manual desk session")
    assert sc.parse_hold_file("{not valid json", now=1500.0) == (None, "{not valid json")


# --- probe & host selection --------------------------------------------------


def test_probe_host_marks_held_from_hold_section():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming", engine="podman", hold_file="/var/tmp/custom-hold")
    seen_commands = []

    def fake_ssh(alias, cmd, timeout=10):
        seen_commands.append(cmd)
        if cmd.strip() == "true":
            return subprocess.CompletedProcess([], 0, "", "")
        hold_block = 'HOLD_BEGIN:/tmp/scavenger-hold\n{"expires_at": 1700003600, "reason": "gaming"}\nHOLD_END\n'
        return subprocess.CompletedProcess([], 0, _probe_stdout(host_now=1700000000, hold_blocks=hold_block), "")

    with patch.object(sc, "run_ssh", side_effect=fake_ssh):
        st = sc._probe_host_status(host, try_wake=False)

    assert st.online is True
    assert st.held is True
    assert st.eligible is False
    assert st.hold_until == 1700003600.0
    assert st.hold_reason == "gaming"
    assert "gaming" in st.reason
    assert "/var/tmp/custom-hold" in seen_commands[1]


def test_probe_host_ignores_expired_hold_using_host_clock():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming", engine="podman")

    def fake_ssh(alias, cmd, timeout=10):
        if cmd.strip() == "true":
            return subprocess.CompletedProcess([], 0, "", "")
        hold_block = 'HOLD_BEGIN:/tmp/scavenger-hold\n{"expires_at": 1699999999, "reason": "stale gaming"}\nHOLD_END\n'
        return subprocess.CompletedProcess([], 0, _probe_stdout(host_now=1700000000, hold_blocks=hold_block), "")

    with patch.object(sc, "run_ssh", side_effect=fake_ssh):
        st = sc._probe_host_status(host, try_wake=False)

    assert st.held is False
    assert st.eligible is True
    assert st.reason == "Ready"


def test_probe_host_indefinite_beats_timed_and_stopped_engine():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming", engine="podman")

    def fake_ssh(alias, cmd, timeout=10):
        if cmd.strip() == "true":
            return subprocess.CompletedProcess([], 0, "", "")
        hold_blocks = (
            'HOLD_BEGIN:/tmp/scavenger-hold\n{"expires_at": 1700003600, "reason": "timed"}\nHOLD_END\n'
            "HOLD_BEGIN:$HOME/.scavenger-hold\n\nHOLD_END\n"
        )
        return subprocess.CompletedProcess(
            [], 0, _probe_stdout(host_now=1700000000, hold_blocks=hold_blocks, engine="NO_ENGINE"), ""
        )

    with patch.object(sc, "run_ssh", side_effect=fake_ssh):
        st = sc._probe_host_status(host, try_wake=False)

    assert st.held is True
    assert st.eligible is False
    assert st.hold_until is None
    assert st.reason == sc.DEFAULT_HOLD_REASON


def test_select_best_host_skips_held_priority_host(tmp_path):
    cfg_path = _write_fleet(tmp_path / "fleet.json")
    fleet = sc.load_fleet_config(cfg_path)
    assert fleet["gaming-pc"].hold_file == "/var/tmp/custom-hold"

    def fake_probe(host, try_wake=True):
        if host.name == "gaming-pc":
            return HostStatus(name=host.name, online=True, eligible=False, held=True, reason="Host on hold: gaming")
        return HostStatus(name=host.name, online=True, eligible=True, reason="Ready")

    with patch.object(sc, "probe_host", side_effect=fake_probe):
        chosen, st = sc.select_best_host(fleet, preferred_arch="x86_64")

    assert chosen.name == "fallback-box"
    assert st.eligible is True


# --- hold_host / release_host ------------------------------------------------


def test_hold_host_timed_uses_host_clock_and_validates_minutes():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming")

    with pytest.raises(ValueError, match="positive"):
        sc.hold_host(host, minutes=0)

    seen = []

    def fake_ssh(alias, cmd, timeout=15):
        seen.append((alias, cmd))
        return subprocess.CompletedProcess([], 0, "1700014400\n", "")

    with patch.object(sc, "run_ssh", side_effect=fake_ssh):
        res = sc.hold_host(host, minutes=240, reason="Warframe")

    assert res["held"] is True
    assert res["expires_at"] == 1700014400.0
    assert res["reason"] == "Warframe"
    assert "14400" in seen[0][1]
    assert ".scavenger-hold" in seen[0][1]


def test_hold_host_indefinite_writes_json_without_expires_at():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming")
    seen = []

    def fake_ssh(alias, cmd, timeout=15):
        seen.append(cmd)
        return subprocess.CompletedProcess([], 0, "", "")

    with patch.object(sc, "run_ssh", side_effect=fake_ssh):
        res = sc.hold_host(host, reason="maintenance")

    assert res["held"] is True
    assert res["expires_at"] is None
    assert "maintenance" in seen[0]


def test_release_host_clean_and_remaining_local_hold():
    host = HostConfig(name="gaming-pc", ssh_alias="scavenger-gaming")

    with patch.object(sc, "run_ssh", return_value=subprocess.CompletedProcess([], 0, "", "")):
        ok = sc.release_host(host)
    assert ok["released"] is True
    assert ok["remaining_hold_files"] == []

    with patch.object(
        sc, "run_ssh", return_value=subprocess.CompletedProcess([], 0, "REMAINING:/tmp/scavenger-hold\n", "")
    ):
        partial = sc.release_host(host)
    assert partial["released"] is False
    assert partial["remaining_hold_files"] == ["/tmp/scavenger-hold"]
    assert "/tmp/scavenger-hold" in partial["message"]


# --- CLI & Tools -------------------------------------------------------------


def _run_cli(capsys, *argv):
    code = sc.main(list(argv))
    io = capsys.readouterr()
    return code, io.out, io.err


def test_cli_probe_shows_on_hold_and_hold_release_commands(tmp_path, capsys):
    cfg = _write_fleet(tmp_path / "fleet.json")

    def fake_probe(host, try_wake=True):
        if host.name == "gaming-pc":
            return HostStatus(
                name="gaming-pc",
                online=True,
                arch="x86_64",
                engine="podman",
                eligible=False,
                held=True,
                hold_reason="gaming",
                reason="Host on hold: gaming",
            )
        return HostStatus(
            name="fallback-box", online=True, arch="x86_64", engine="podman", eligible=True, reason="Ready"
        )

    with (
        patch.object(sc, "env_reap", return_value=[]),
        patch.object(sc, "probe_host", side_effect=fake_probe),
    ):
        code, out, _ = _run_cli(capsys, "--config", cfg, "probe", "--no-wake")
    assert code == 0
    assert "ON HOLD" in out
    assert "Host on hold: gaming" in out

    with patch.object(
        sc, "hold_host", return_value={"host": "gaming-pc", "held": True, "message": "Host on hold: gaming"}
    ):
        code, out, _ = _run_cli(
            capsys, "--config", cfg, "hold", "gaming-pc", "--minutes", "60", "--reason", "gaming", "--json"
        )
    assert code == 0
    assert json.loads(out)["held"] is True

    with patch.object(
        sc,
        "release_host",
        return_value={
            "host": "gaming-pc",
            "released": False,
            "remaining_hold_files": ["/tmp/scavenger-hold"],
            "message": "local hold remains",
        },
    ):
        code, out, _ = _run_cli(capsys, "--config", cfg, "release", "gaming-pc", "--json")
    assert code == 1
    assert json.loads(out)["released"] is False


def test_tools_probe_hold_and_release(tmp_path):
    cfg = _write_fleet(tmp_path / "fleet.json")
    fleet = sc.load_fleet_config(cfg)
    ctx = SimpleNamespace(conv_id="test")

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet),
        patch("contrib.skills.scavenger.tools.env_reap", return_value=[]),
        patch(
            "contrib.skills.scavenger.tools.probe_host",
            return_value=HostStatus(
                name="gaming-pc",
                online=True,
                arch="x86_64",
                engine="podman",
                eligible=False,
                held=True,
                reason="Host on hold: gaming",
            ),
        ),
    ):
        probe_out = scavenger_probe(ctx, host="gaming-pc")
    assert "ON HOLD" in probe_out

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet),
        patch(
            "contrib.skills.scavenger.tools.hold_host", return_value={"message": "Host on hold: gaming (until 14:00)"}
        ),
        patch("contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="gaming-pc", held=True)),
    ):
        hold_out = scavenger_hold(ctx, host="gaming-pc", minutes=240, reason="gaming")
    assert "Host on hold: gaming" in hold_out

    with (
        patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet),
        patch("contrib.skills.scavenger.tools.release_host", return_value={"message": "Hold released on 'gaming-pc'."}),
        patch("contrib.skills.scavenger.tools.probe_host", return_value=HostStatus(name="gaming-pc", eligible=True)),
    ):
        rel_out = scavenger_release(ctx, host="gaming-pc")
    assert "Hold released" in rel_out

    with patch("contrib.skills.scavenger.tools.load_fleet_config", return_value=fleet):
        assert "Unknown host" in scavenger_hold(ctx, host="ghost")
        assert "Unknown host" in scavenger_release(ctx, host="ghost")
