"""Stop budget derives from the on-idle drain it must cover (#1800).

The unit's ``TimeoutStopSec`` and ``RestartCoordinator``'s drain budget come
from one setting, so a normal graceful restart against an active turn cannot
be SIGKILLed at systemd's deadline and reported as ``Result=timeout``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from decafclaw import state
from decafclaw.config import Config, load_config
from decafclaw.restart import DEFAULT_MAX_WAIT_SECONDS, RestartCoordinator
from decafclaw.stop_budget import (
    ENV_VAR,
    SHUTDOWN_DRAIN_GRACE_SECONDS,
    TIMEOUT_STOP_PLACEHOLDER,
    installed_timeout_stop,
    render_unit,
    render_unit_file,
    resolve_max_wait_seconds,
    timeout_stop_seconds,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "deploy" / "decafclaw.service"


def _load_installer():
    path = REPO_ROOT / "scripts" / "install-systemd-unit.py"
    spec = importlib.util.spec_from_file_location("install_systemd_unit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- derivation -------------------------------------------------------------


def test_default_budget_exceeds_drain_and_replaces_old_15s():
    seconds = timeout_stop_seconds()
    assert seconds >= DEFAULT_MAX_WAIT_SECONDS + SHUTDOWN_DRAIN_GRACE_SECONDS
    # The old 15s budget was the defect: it could not cover the 120s drain.
    assert seconds > 15


def test_budget_tracks_configured_drain_with_headroom():
    for wait in (30.0, 60.0, 120.0, 300.0):
        assert timeout_stop_seconds(wait) == int(wait + SHUTDOWN_DRAIN_GRACE_SECONDS)
        assert timeout_stop_seconds(wait) - wait >= SHUTDOWN_DRAIN_GRACE_SECONDS


def test_fractional_drain_rounds_up_so_budget_never_lands_below_it():
    assert timeout_stop_seconds(120.5) == 151


def test_env_var_is_the_shared_knob():
    assert resolve_max_wait_seconds({ENV_VAR: "240"}) == 240.0
    assert timeout_stop_seconds(resolve_max_wait_seconds({ENV_VAR: "240"})) == 270


@pytest.mark.parametrize("raw", ["", "  ", "not-a-number", "0", "-5"])
def test_invalid_env_value_falls_back_to_default(raw):
    assert resolve_max_wait_seconds({ENV_VAR: raw}) == DEFAULT_MAX_WAIT_SECONDS


def test_restart_config_default_matches_coordinator_default(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert Config().restart.on_idle_max_wait_sec == DEFAULT_MAX_WAIT_SECONDS


def test_restart_config_reads_shared_env_var(monkeypatch, tmp_path):
    # load_config() resolves the section; Config() alone only shows defaults.
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv(ENV_VAR, "45")
    assert load_config().restart.on_idle_max_wait_sec == 45.0


# --- template / rendering ---------------------------------------------------


def test_template_carries_placeholder_not_a_literal():
    text = TEMPLATE.read_text()
    assert f"TimeoutStopSec={TIMEOUT_STOP_PLACEHOLDER}" in text
    assert installed_timeout_stop(text) is None


def test_template_uses_kill_mode_mixed():
    assert "KillMode=mixed" in TEMPLATE.read_text()


def test_rendered_template_has_literal_budget(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    result = render_unit_file(str(TEMPLATE), {})
    expected = timeout_stop_seconds(DEFAULT_MAX_WAIT_SECONDS)
    assert f"TimeoutStopSec={expected}" in result.rendered
    assert TIMEOUT_STOP_PLACEHOLDER not in result.rendered
    assert installed_timeout_stop(result.rendered) == expected


def test_rendered_template_honours_env_override():
    result = render_unit_file(str(TEMPLATE), {ENV_VAR: "600"})
    assert result.max_wait_seconds == 600.0
    assert installed_timeout_stop(result.rendered) == 630


def test_render_unit_refuses_a_template_without_placeholder():
    with pytest.raises(ValueError):
        render_unit("[Service]\nTimeoutStopSec=15\n")


# --- installed-unit check ---------------------------------------------------


def test_installed_timeout_stop_reads_literal_and_ignores_comments():
    text = "# TimeoutStopSec=1\n[Service]\nTimeoutStopSec=180\n"
    assert installed_timeout_stop(text) == 180


def test_installed_timeout_stop_none_when_absent():
    assert installed_timeout_stop("[Service]\nRestart=always\n") is None


def _run_installer(argv, monkeypatch):
    module = _load_installer()
    return module.main(argv)


def test_installer_check_fails_for_old_15s_unit(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(ENV_VAR, raising=False)
    unit = tmp_path / "decafclaw.service"
    unit.write_text("[Service]\nTimeoutStopSec=15\n")
    rc = _run_installer(["check", "--unit", str(unit)], monkeypatch)
    assert rc == 1
    err = capsys.readouterr().err
    assert "TimeoutStopSec=15s" in err
    assert "install-systemd-unit.py install" in err


def test_installer_check_fails_for_unrendered_placeholder(tmp_path, monkeypatch):
    unit = tmp_path / "decafclaw.service"
    unit.write_text(TEMPLATE.read_text())
    assert _run_installer(["check", "--unit", str(unit)], monkeypatch) == 1


def test_installer_check_passes_for_matching_unit(tmp_path, monkeypatch):
    unit = tmp_path / "decafclaw.service"
    monkeypatch.setenv(ENV_VAR, "200")
    unit.write_text(render_unit_file(str(TEMPLATE), {ENV_VAR: "200"}).rendered)
    assert _run_installer(["check", "--unit", str(unit)], monkeypatch) == 0


def test_installer_install_renders_into_xdg_dir_and_reloads(tmp_path, monkeypatch):
    template = tmp_path / "decafclaw.service"
    template.write_text("[Service]\nTimeoutStopSec=" + TIMEOUT_STOP_PLACEHOLDER + "\n")
    systemctl = tmp_path / "systemctl-stub"
    calls = tmp_path / "calls.log"
    systemctl.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n')
    systemctl.chmod(0o755)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv(ENV_VAR, "90")

    rc = _run_installer(["install", "--template", str(template), "--systemctl", str(systemctl)], monkeypatch)

    assert rc == 0
    installed = tmp_path / "cfg" / "systemd" / "user" / "decafclaw.service"
    assert installed.exists()
    assert installed_timeout_stop(installed.read_text()) == 120
    assert calls.read_text().strip() == "--user daemon-reload"


# --- coordinator wiring -----------------------------------------------------


def _busy_manager():
    manager = MagicMock()
    manager._conversations = {"conv-1": MagicMock(busy=True, agent_task=None)}
    return manager


@pytest.mark.asyncio
async def test_request_restart_defaults_to_coordinator_budget():
    shutdown = asyncio.Event()
    coord = RestartCoordinator(shutdown, manager=_busy_manager(), max_wait_seconds=50.0)
    await coord.request_restart(reason="config", on_idle=True, poll_interval=0.01)
    assert coord.max_wait_seconds == 50.0
    assert shutdown.is_set() is False
    await coord.stop_drain()


@pytest.mark.asyncio
async def test_request_restart_honours_explicit_override(tmp_path):
    shutdown = asyncio.Event()
    coord = RestartCoordinator(shutdown, manager=_busy_manager(), max_wait_seconds=999.0)
    await coord.request_restart(reason="config", on_idle=True, max_wait_seconds=0.01, poll_interval=0.01)
    assert coord._drain_task is not None
    await coord._drain_task
    assert shutdown.is_set() is True
    # The timeout announces `stopping`. It must land in the scratch file, never
    # the operator's state log where the watchdog would read it as a freeze (#2329).
    records = [
        json.loads(line) for line in state.default_path().read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert [r["reason"] for r in records if r["state"] == "stopping"] == ["restart:config:timeout"]
    assert state.default_path().is_relative_to(tmp_path)
