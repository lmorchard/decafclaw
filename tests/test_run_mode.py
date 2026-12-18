"""Tests for the typed run-mode trust dial (#2653).

Covers the pure contract module — normalization, the documented default, the
two predicates — plus ``global_run_mode`` fallbacks and ``load_config()``
resolution order: env (DECAFCLAW_RUN_MODE > RUN_MODE) > config.json >
dataclass default, with invalid values warning instead of crashing. Also
covers the transition telemetry sidecar (#2656).
"""

import json
import logging
import os
from datetime import datetime

import pytest

from decafclaw.config import Config, load_config
from decafclaw.run_mode import (
    DEFAULT_RUN_MODE,
    VALID_RUN_MODES,
    RunMode,
    RunModeError,
    auto_dispatches,
    global_run_mode,
    landing_requires_confirmation,
    parse_run_mode,
    record_transition,
    transition_path,
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Prevent .env and the ambient environment from leaking run-mode values."""
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    for key in ("DECAFCLAW_RUN_MODE", "RUN_MODE", "DATA_HOME", "AGENT_ID"):
        monkeypatch.delenv(key, raising=False)


class TestRunModeContract:
    def test_enum_members(self):
        assert RunMode.AUTO.value == "auto"
        assert RunMode.SUPERVISED.value == "supervised"
        assert RunMode.MANUAL.value == "manual"

    def test_valid_run_modes_built_from_enum(self):
        assert set(VALID_RUN_MODES) == {member.value for member in RunMode}
        assert VALID_RUN_MODES == ("auto", "supervised", "manual")

    def test_default_run_mode_is_auto(self):
        assert DEFAULT_RUN_MODE == "auto"
        assert DEFAULT_RUN_MODE == RunMode.AUTO.value

    def test_run_mode_error_is_value_error_naming_valid_values(self):
        assert issubclass(RunModeError, ValueError)
        message = str(RunModeError("bogus"))
        assert "bogus" in message
        for mode in VALID_RUN_MODES:
            assert mode in message


class TestParseRunMode:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("auto", RunMode.AUTO),
            ("supervised", RunMode.SUPERVISED),
            ("manual", RunMode.MANUAL),
            ("AUTO", RunMode.AUTO),
            ("  Supervised  ", RunMode.SUPERVISED),
            ("\tManual\n", RunMode.MANUAL),
        ],
    )
    def test_normalizes_case_and_whitespace(self, raw, expected):
        assert parse_run_mode(raw) is expected

    @pytest.mark.parametrize(
        "raw",
        ["bogus", "automated", "", "   ", None, 42, ["auto"], {"mode": "auto"}],
    )
    def test_invalid_values_warn_and_return_none(self, raw, caplog):
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            assert parse_run_mode(raw) is None
        assert len(caplog.records) == 1
        message = caplog.records[0].getMessage()
        for mode in VALID_RUN_MODES:
            assert mode in message

    def test_context_is_named_in_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            assert parse_run_mode("nope", context="DECAFCLAW_RUN_MODE") is None
        assert "DECAFCLAW_RUN_MODE" in caplog.records[0].getMessage()


class TestPredicates:
    def test_auto_dispatches_is_false_only_for_manual(self):
        assert auto_dispatches(RunMode.AUTO) is True
        assert auto_dispatches(RunMode.SUPERVISED) is True
        assert auto_dispatches(RunMode.MANUAL) is False

    def test_landing_requires_confirmation_is_true_only_for_supervised(self):
        assert landing_requires_confirmation(RunMode.AUTO) is False
        assert landing_requires_confirmation(RunMode.SUPERVISED) is True
        assert landing_requires_confirmation(RunMode.MANUAL) is False


class TestGlobalRunMode:
    def test_valid_values(self):
        assert global_run_mode(Config(run_mode="supervised")) is RunMode.SUPERVISED
        assert global_run_mode(Config(run_mode="manual")) is RunMode.MANUAL

    def test_default_config(self):
        assert global_run_mode(Config()) is RunMode.AUTO

    def test_invalid_value_falls_back_to_default_with_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            assert global_run_mode(Config(run_mode="bogus")) is RunMode.AUTO
        assert caplog.records

    def test_absent_value_falls_back_to_default_with_warning(self, monkeypatch, caplog):
        config = Config()
        monkeypatch.setattr(config, "run_mode", None)
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            assert global_run_mode(config) is RunMode.AUTO
        assert caplog.records


class TestLoadConfigResolution:
    """``load_config()`` resolves run_mode: DECAFCLAW_RUN_MODE > RUN_MODE >
    config.json > dataclass default."""

    def test_default_when_absent_everywhere(self, tmp_path, monkeypatch):
        (tmp_path / "decafclaw").mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.run_mode == "auto"

    def test_config_json_value(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": "supervised"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.run_mode == "supervised"

    def test_env_overrides_config_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": "manual"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_RUN_MODE", "supervised")
        cfg = load_config()
        assert cfg.run_mode == "supervised"

    def test_decafclaw_env_precedes_generic_alias(self, tmp_path, monkeypatch):
        (tmp_path / "decafclaw").mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_RUN_MODE", "auto")
        monkeypatch.setenv("RUN_MODE", "manual")
        cfg = load_config()
        assert cfg.run_mode == "auto"

    def test_generic_env_alias_alone(self, tmp_path, monkeypatch):
        (tmp_path / "decafclaw").mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("RUN_MODE", "manual")
        cfg = load_config()
        assert cfg.run_mode == "manual"

    def test_empty_env_falls_through_to_config_json(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": "manual"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_RUN_MODE", "")
        monkeypatch.setenv("RUN_MODE", "")
        cfg = load_config()
        assert cfg.run_mode == "manual"

    def test_invalid_env_value_warns_and_resolves_to_default(self, tmp_path, monkeypatch, caplog):
        (tmp_path / "decafclaw").mkdir()
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        monkeypatch.setenv("DECAFCLAW_RUN_MODE", "typo-mode")
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            cfg = load_config()
        assert cfg.run_mode == "auto"
        assert any("typo-mode" in rec.getMessage() for rec in caplog.records)

    def test_invalid_file_value_warns_and_resolves_to_default(self, tmp_path, monkeypatch, caplog):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": "nope"}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            cfg = load_config()
        assert cfg.run_mode == "auto"
        assert any("nope" in rec.getMessage() for rec in caplog.records)

    def test_explicit_null_falls_back_to_default(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": None}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.run_mode == "auto"

    def test_case_and_whitespace_normalized(self, tmp_path, monkeypatch):
        agent_dir = tmp_path / "decafclaw"
        agent_dir.mkdir()
        (agent_dir / "config.json").write_text(json.dumps({"run_mode": "  Supervised "}))
        monkeypatch.setenv("DATA_HOME", str(tmp_path))
        cfg = load_config()
        assert cfg.run_mode == "supervised"


class TestTransitionTelemetry:
    """``record_transition`` appends a JSONL record; it never breaks a reload."""

    @pytest.fixture
    def config(self, tmp_path):
        # Config() does not read env — that is load_config's job — so pin the
        # agent dir explicitly rather than monkeypatching DATA_HOME.
        from decafclaw.config_types import AgentConfig

        return Config(agent=AgentConfig(data_home=str(tmp_path), id="test-agent"))

    def test_transition_path_points_at_workspace_telemetry(self, config, tmp_path):
        assert transition_path(config) == tmp_path / "test-agent" / "workspace" / "telemetry" / "run_mode.jsonl"

    def test_record_transition_appends_one_json_line_per_call(self, config, tmp_path):
        record_transition(config, "auto", "manual", trigger="test")
        record_transition(config, "manual", "auto", trigger="test")
        lines = transition_path(config).read_text().splitlines()
        assert len(lines) == 2
        first, second = (json.loads(line) for line in lines)
        assert first["previous"] == "auto"
        assert first["current"] == "manual"
        assert second["previous"] == "manual"
        assert second["current"] == "auto"

    def test_record_transition_fields(self, config):
        record_transition(config, "auto", "manual", trigger="config-reload")
        record = json.loads(transition_path(config).read_text())
        assert record["trigger"] == "config-reload"
        assert record["pid"] == os.getpid()
        # Timestamp is a real, parseable ISO-8601 instant.
        datetime.fromisoformat(record["timestamp"])

    def test_record_transition_fail_open_on_os_error(self, config, monkeypatch, caplog):
        blocker = config.agent_path.parent / "blocker"
        blocker.write_text("not a directory")
        monkeypatch.setattr(
            "decafclaw.run_mode.transition_path",
            lambda cfg: blocker / "telemetry" / "run_mode.jsonl",
        )
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            record_transition(config, "auto", "manual", trigger="test")  # must not raise
        assert caplog.records

    def test_record_transition_fail_open_on_serialization_error(self, config, caplog):
        with caplog.at_level(logging.WARNING, logger="decafclaw.run_mode"):
            record_transition(config, "auto", object(), trigger="test")  # must not raise
        assert caplog.records
        assert not transition_path(config).exists()
