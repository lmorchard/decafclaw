"""Tests for the config CLI tool."""

import json
import os

import pytest

from decafclaw.config_cli import cmd_get, cmd_import_env, cmd_set, cmd_show


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Prevent .env file from leaking into tests."""
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    for key in list(os.environ):
        if any(
            key.startswith(p)
            for p in (
                "LLM_",
                "MATTERMOST_",
                "COMPACTION_",
                "EMBEDDING_",
                "HTTP_",
                "TABSTACK_",
                "CLAUDE_CODE_",
                "SECRET_POLICY_",
                "SKILLS_",
                "MEMORY_SEARCH",
                "SYSTEM_PROMPT",
                "RUN_MODE",
                "DECAFCLAW_",
            )
        ):
            monkeypatch.delenv(key, raising=False)


class _Args:
    """Simple namespace for argparse-like args."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_show_masks_secrets(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({"llm": {"api_key": "sk-test"}}))
    cmd_show(_Args(group="llm", reveal=False))
    out = capsys.readouterr().out
    assert "llm.api_key = ****" in out
    assert "llm.url" in out


def test_show_reveal(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({"llm": {"api_key": "sk-test"}}))
    cmd_show(_Args(group="llm", reveal=True))
    out = capsys.readouterr().out
    assert "****" not in out
    assert "llm.api_key = sk-test" in out


def test_show_group_filter(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    cmd_show(_Args(group="mattermost", reveal=False))
    out = capsys.readouterr().out
    assert "mattermost.enabled" in out
    assert "llm." not in out


def test_show_top_level_scalar_fields(capsys, monkeypatch, tmp_path):
    """Top-level scalar/list fields appear in unfiltered output (issue #431)."""
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    cmd_show(_Args(group=None, reveal=False))
    out = capsys.readouterr().out
    # Scalars and lists that are NOT nested dataclasses used to be dropped.
    assert "default_model = " in out
    assert "extra_skill_paths = " in out
    assert "skills_always_loaded = " in out


def test_show_excludes_runtime_only_fields(capsys, monkeypatch, tmp_path):
    """Runtime-only (non-config-file) fields stay out of `show` output."""
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    cmd_show(_Args(group=None, reveal=False))
    out = capsys.readouterr().out
    assert "system_prompt" not in out
    assert "discovered_skills" not in out
    assert "always_loaded_skill_tools" not in out
    assert "skill_tool_owners" not in out
    # The runtime state holder (#1330) and its tracking set are process state,
    # not config data — they must not print as if resolved from config.json.
    assert "runtime.applied_env" not in out
    assert "catalog_materialized" not in out


def test_show_secret_policy_defaults(capsys, monkeypatch, tmp_path):
    """`secret_policy` surfaces in `config show` with its defaults (issue #1013).

    Guards against a regression that silently drops the new Config field; the two
    admin knobs must be visible and loadable."""
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    cmd_show(_Args(group="secret_policy", reveal=False))
    out = capsys.readouterr().out
    assert "secret_policy.refuse_paths = []" in out
    assert "secret_policy.redact_paths = []" in out


def test_show_secret_policy_values(capsys, monkeypatch, tmp_path):
    """`secret_policy` values from config.json appear in `config show` (issue #1013)."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {"secret_policy": {"refuse_paths": ["custom_secrets.json"], "redact_paths": ["some_group.legacy_key"]}}
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_show(_Args(group="secret_policy", reveal=False))
    out = capsys.readouterr().out
    assert '"custom_secrets.json"' in out
    assert '"some_group.legacy_key"' in out


def test_show_extensions_masks_api_key(capsys, monkeypatch, tmp_path):
    """`config show` masks extensions.*.options.api_key unless --reveal."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "extensions": {
                    "mem0": {
                        "enabled": True,
                        "type": "mem0",
                        "options": {
                            "api_key": "SECRET_EXT_KEY",
                            "qdrant_path": "data/mem0_qdrant",
                            "top_k": 5,
                        },
                    }
                }
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_show(_Args(group="extensions", reveal=False))
    out = capsys.readouterr().out
    assert "SECRET_EXT_KEY" not in out
    assert "extensions.mem0.enabled = true" in out
    assert "extensions.mem0.type = mem0" in out
    assert '"api_key": "****"' in out
    assert "data/mem0_qdrant" in out
    assert '"top_k": 5' in out

    cmd_show(_Args(group="extensions", reveal=True))
    out = capsys.readouterr().out
    assert "SECRET_EXT_KEY" in out


def test_show_providers_masks_api_key(capsys, monkeypatch, tmp_path):
    """providers dict prints per-entry fields, masking api_key by default."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {"type": "openai", "api_key": "sk-secret-123"},
                },
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_show(_Args(group=None, reveal=False))
    out = capsys.readouterr().out
    assert "providers.openai.type = openai" in out
    assert "providers.openai.api_key = ****" in out
    assert "sk-secret-123" not in out


def test_show_providers_reveal(capsys, monkeypatch, tmp_path):
    """--reveal unmasks provider secrets."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {"type": "openai", "api_key": "sk-secret-123"},
                },
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_show(_Args(group="providers", reveal=True))
    out = capsys.readouterr().out
    assert "providers.openai.api_key = sk-secret-123" in out


def test_show_model_configs(capsys, monkeypatch, tmp_path):
    """model_configs dict prints per-entry fields."""
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "model_configs": {
                    "flash": {"provider": "vertex", "model": "gemini-2.5-flash"},
                },
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_show(_Args(group="model_configs", reveal=False))
    out = capsys.readouterr().out
    assert "model_configs.flash.provider = vertex" in out
    assert "model_configs.flash.model = gemini-2.5-flash" in out


def test_model_effort_cli_roundtrip(capsys, monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    path = agent_dir / "config.json"
    path.write_text(json.dumps({"model_configs": {"luna": {"provider": "openai", "model": "gpt-6-luna"}}}))
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_set(_Args(path="model_configs.luna.reasoning_effort", value="low"))
    assert json.loads(path.read_text())["model_configs"]["luna"]["reasoning_effort"] == "low"
    cmd_get(_Args(path="model_configs.luna.reasoning_effort"))
    assert capsys.readouterr().out.endswith("low\n")
    cmd_set(_Args(path="model_configs.luna.reasoning_effort", value="null"))
    assert json.loads(path.read_text())["model_configs"]["luna"]["reasoning_effort"] is None
    previous = path.read_text()
    with pytest.raises(SystemExit):
        cmd_set(_Args(path="model_configs.luna.reasoning_effort", value="bogus"))
    assert path.read_text() == previous


def test_show_top_level_field_filter(capsys, monkeypatch, tmp_path):
    """A top-level scalar name is a valid `show` filter, not an unknown group."""
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    cmd_show(_Args(group="default_model", reveal=False))
    out = capsys.readouterr().out
    assert "default_model = " in out
    assert "llm." not in out


def test_get(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(json.dumps({"llm": {"model": "test-model"}}))
    cmd_get(_Args(path="llm.model"))
    out = capsys.readouterr().out.strip()
    assert out == "test-model"


def test_get_unknown_path(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    (tmp_path / "decafclaw").mkdir()
    with pytest.raises(SystemExit):
        cmd_get(_Args(path="nonexistent.field"))


def test_set_creates_file(monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_set(_Args(path="llm.model", value="new-model"))
    config_file = agent_dir / "config.json"
    assert config_file.exists()
    data = json.loads(config_file.read_text())
    assert data["llm"]["model"] == "new-model"


def test_set_preserves_existing(monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    config_file = agent_dir / "config.json"
    config_file.write_text(json.dumps({"llm": {"url": "http://existing"}}))
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_set(_Args(path="llm.model", value="added-model"))
    data = json.loads(config_file.read_text())
    assert data["llm"]["url"] == "http://existing"
    assert data["llm"]["model"] == "added-model"


def test_set_bool_coercion(monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_set(_Args(path="mattermost.require_mention", value="false"))
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["mattermost"]["require_mention"] is False


def test_set_int_coercion(monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    cmd_set(_Args(path="mattermost.debounce_ms", value="2000"))
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["mattermost"]["debounce_ms"] == 2000


def test_import_env(capsys, monkeypatch, tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "# Comment\n"
        "LLM_MODEL=test-model\n"
        "MATTERMOST_URL=https://mm.test.com\n"
        "HTTP_PORT=9999\n"
        "CUSTOM_API_KEY=secret123\n"
    )
    cmd_import_env(_Args(file=str(env_file)))
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["llm"]["model"] == "test-model"
    assert data["mattermost"]["url"] == "https://mm.test.com"
    assert data["http"]["port"] == 9999
    # Unknown vars go to env section
    assert data["env"]["CUSTOM_API_KEY"] == "secret123"
    out = capsys.readouterr().out
    assert "3 settings" in out
    assert "1 env vars" in out


# -- `decafclaw mode` (#2167) ------------------------------------------------------


def _agent_dir(tmp_path):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    return agent_dir


def test_mode_show_default_is_auto(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    _agent_dir(tmp_path)
    mode_main([])
    assert capsys.readouterr().out.strip() == "auto"


def test_mode_show_reads_config_json(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    (agent_dir / "config.json").write_text(json.dumps({"run_mode": "supervised"}))
    mode_main([])
    assert capsys.readouterr().out.strip() == "supervised"


def test_mode_set_writes_config_json(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    mode_main(["set", "manual"])
    assert capsys.readouterr().out.strip() == "run_mode = manual"
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["run_mode"] == "manual"


def test_mode_set_updates_existing_config(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    (agent_dir / "config.json").write_text(json.dumps({"default_model": "x"}))
    mode_main(["set", "supervised"])
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["run_mode"] == "supervised"
    assert data["default_model"] == "x"  # untouched


def test_mode_set_rejects_invalid_mode(monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        mode_main(["set", "automatic"])
    assert exc_info.value.code == 1
    assert not (agent_dir / "config.json").exists()


def test_mode_set_requires_a_value(monkeypatch):
    from decafclaw.config_cli import mode_main

    with pytest.raises(SystemExit):
        mode_main(["set"])


def test_mode_rejects_unknown_action(monkeypatch):
    from decafclaw.config_cli import mode_main

    with pytest.raises(SystemExit):
        mode_main(["toggle"])


def test_mode_show_notes_per_schedule_overrides(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import mode_main

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    schedules = agent_dir / "schedules"
    schedules.mkdir()
    (schedules / "nightly.md").write_text('---\nschedule: "0 3 * * *"\nrun-mode: manual\n---\n\nBody.\n')
    (schedules / "plain.md").write_text('---\nschedule: "0 4 * * *"\n---\n\nBody.\n')
    mode_main([])
    err = capsys.readouterr().err
    assert "nightly" in err
    assert "plain" not in err


def test_config_set_run_mode_validates(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import cmd_set

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    _agent_dir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        cmd_set(_Args(path="run_mode", value="bogus"))
    assert exc_info.value.code == 1
    assert "invalid run mode" in capsys.readouterr().err


def test_config_set_run_mode_accepts_valid(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import cmd_set

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    cmd_set(_Args(path="run_mode", value="supervised"))
    data = json.loads((agent_dir / "config.json").read_text())
    assert data["run_mode"] == "supervised"


def test_config_show_reports_run_mode(capsys, monkeypatch, tmp_path):
    from decafclaw.config_cli import cmd_show

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    _agent_dir(tmp_path)
    cmd_show(_Args(group=None, reveal=False))
    out = capsys.readouterr().out
    assert "run_mode = auto" in out


def test_run_mode_env_overrides_config_json(monkeypatch, tmp_path):
    from decafclaw.config import load_config

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = _agent_dir(tmp_path)
    (agent_dir / "config.json").write_text(json.dumps({"run_mode": "supervised"}))
    monkeypatch.setenv("DECAFCLAW_RUN_MODE", "manual")
    config = load_config()
    assert config.run_mode == "manual"


def test_invalid_run_mode_env_falls_back(capsys, monkeypatch, tmp_path):
    from decafclaw.config import load_config

    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    _agent_dir(tmp_path)
    monkeypatch.setenv("RUN_MODE", "sort-of")
    config = load_config()
    assert config.run_mode == "auto"
