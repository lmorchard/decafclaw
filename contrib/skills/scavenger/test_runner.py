"""Tests for the OpenCode Scavenger runner adapter."""

import json
import logging
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from contrib.skills.scavenger import scavenger as sc
from contrib.skills.scavenger.runners import opencode_scavenger_runner as runner
from contrib.skills.scavenger.tools import scavenger_runner_path


def _write_config(tmp_path, mode=0o600):
    """Write a provider config file with the requested permission bits."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {
                        "api_key": "cfg-openai-key",
                        "url": "https://us.api.openai.com/v1/responses",
                    },
                    "anthropic": {"api_key": "cfg-anthropic-key"},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg_file.chmod(mode)
    return cfg_file


def _clear_credential_env(monkeypatch):
    """Clear every variable collect_env_vars can read from the environment.

    The credential set comes from the runner itself so a newly forwarded variable
    cannot be forgotten here. Tests must not depend on ambient environment state:
    a scavenger container injects provider credentials into every exec.
    """
    for key in (*runner.FORWARDED_ENV_KEYS, "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(key, raising=False)


def _set_full_credential_env(monkeypatch):
    """Set every variable collect_env_vars can read from the environment.

    The exact opposite of _clear_credential_env, so an environment-precedence
    test cannot half-set and accidentally pass.
    """
    for key in runner.FORWARDED_ENV_KEYS:
        monkeypatch.setenv(key, f"env-{key.lower().replace('_', '-')}")
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")


def test_collect_env_vars_defaults_and_env(monkeypatch, tmp_path):
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic-key")
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")

    env = runner.collect_env_vars(config_path=tmp_path / "missing.json")
    assert env["OPENAI_API_KEY"] == "env-openai-key"
    assert env["ANTHROPIC_API_KEY"] == "env-anthropic-key"
    assert env["GH_TOKEN"] == "env-gh-token"
    assert env["GITHUB_TOKEN"] == "env-gh-token"


def test_collect_env_vars_prefers_environment_over_config(monkeypatch, tmp_path):
    """Every forwarded variable comes from the environment, never the config."""
    _clear_credential_env(monkeypatch)
    _set_full_credential_env(monkeypatch)
    cfg_file = _write_config(tmp_path)

    env = runner.collect_env_vars(config_path=cfg_file)

    for key in runner.FORWARDED_ENV_KEYS:
        assert env[key] == os.environ[key]
        assert env[key].startswith("env-")
    assert env["OPENAI_BASE_URL"] == "env-openai-base-url"
    assert env["ANTHROPIC_BASE_URL"] == "env-anthropic-base-url"
    assert env["GH_TOKEN"] == "env-gh-token"
    assert env["GITHUB_TOKEN"] == "env-gh-token"


def test_collect_env_vars_reads_decafclaw_config(monkeypatch, tmp_path):
    _clear_credential_env(monkeypatch)

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {
                        "api_key": "cfg-openai-key",
                        "url": "https://us.api.openai.com/v1/responses",
                    },
                    "anthropic": {
                        "api_key": "cfg-anthropic-key",
                        "url": "https://api.anthropic.com",
                    },
                    "portia-llamacpp": {
                        "api_key": "cfg-portia-key",
                        "url": "http://100.119.43.100:1235/v1",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    with patch.object(runner, "get_token", return_value="cfg-gh-token"):
        env = runner.collect_env_vars(config_path=cfg_file)

    assert env["OPENAI_API_KEY"] == "cfg-openai-key"
    assert env["OPENAI_BASE_URL"] == "https://us.api.openai.com/v1"
    assert env["ANTHROPIC_API_KEY"] == "cfg-anthropic-key"
    assert env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert env["PORTIA_API_KEY"] == "cfg-portia-key"
    assert env["PORTIA_BASE_URL"] == "http://100.119.43.100:1235/v1"
    assert env["GH_TOKEN"] == "cfg-gh-token"


def test_collect_env_vars_store_wins_over_environment(monkeypatch, tmp_path, caplog):
    sc.save_env_vars(
        "e1",
        {
            "OPENAI_API_KEY": "store-openai-key",
            "GH_TOKEN": "store-gh-token",
        },
    )
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")

    caplog.set_level(logging.WARNING)
    env = runner.collect_env_vars(config_path=tmp_path / "missing.json", env_id="e1")

    assert env["OPENAI_API_KEY"] == "store-openai-key"
    assert env["GH_TOKEN"] == "store-gh-token"
    assert env["GITHUB_TOKEN"] == "store-gh-token"
    assert caplog.records == []


def test_collect_env_vars_environment_token_is_quiet(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")

    caplog.set_level(logging.WARNING)
    env = runner.collect_env_vars(config_path=tmp_path / "missing.json", env_id="e1")

    assert env["GH_TOKEN"] == "env-gh-token"
    assert env["GITHUB_TOKEN"] == "env-gh-token"
    assert caplog.records == []


def test_collect_env_vars_ghflow_identity_token_file(monkeypatch, tmp_path, caplog):
    _clear_credential_env(monkeypatch)
    tok_file = tmp_path / "bot.token"
    tok_file.write_text("bot-secret-token\n", encoding="utf-8")
    id_file = tmp_path / "identity.json"
    id_file.write_text(json.dumps({"login": "MokaGnome", "token_file": str(tok_file)}), encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".config/ghflow").mkdir(parents=True)
    (tmp_path / ".config/ghflow/identity.json").write_text(
        json.dumps({"login": "MokaGnome", "token_file": str(tok_file)}), encoding="utf-8"
    )

    caplog.set_level(logging.WARNING)
    env = runner.collect_env_vars(config_path=tmp_path / "missing.json", env_id="e1")

    assert env["GH_TOKEN"] == "bot-secret-token"
    assert env["GITHUB_TOKEN"] == "bot-secret-token"
    assert caplog.records == []


def test_collect_env_vars_gh_auth_token_fallback_is_loud(monkeypatch, tmp_path, caplog):
    # Isolate the ghflow identity file: this fallback is only reached when no
    # identity token file exists, and the operator's real home has one.
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    _clear_credential_env(monkeypatch)

    caplog.set_level(logging.WARNING)
    with (
        patch.object(runner, "_gh_auth_identity", return_value="octocat"),
        patch("subprocess.run", return_value=MagicMock(stdout="gh-token\n")),
    ):
        env = runner.collect_env_vars(
            config_path=tmp_path / "missing.json",
            env_id="e1",
            destination="scavenger-box",
        )

    assert env["GH_TOKEN"] == "gh-token"
    assert env["GITHUB_TOKEN"] == "gh-token"
    messages = [record.getMessage() for record in caplog.records]
    assert any("gh auth token" in message for message in messages)
    assert any("octocat" in message for message in messages)
    assert any("scavenger-box" in message for message in messages)


def test_collect_env_vars_config_permissions_warn(monkeypatch, tmp_path, caplog):
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")
    cfg_file = _write_config(tmp_path, mode=0o644)

    caplog.set_level(logging.WARNING)
    env = runner.collect_env_vars(
        config_path=cfg_file,
        env_id="e1",
        destination="scavenger-box",
    )

    assert env["OPENAI_API_KEY"] == "cfg-openai-key"
    messages = [record.getMessage() for record in caplog.records]
    permission_warnings = [message for message in messages if "group- or world-readable" in message]
    assert permission_warnings
    assert any(str(cfg_file) in message for message in permission_warnings)
    assert any("scavenger-box" in message for message in permission_warnings)
    assert any("0644" in message for message in permission_warnings)


def test_collect_env_vars_config_permissions_quiet_at_0600(monkeypatch, tmp_path, caplog):
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")
    cfg_file = _write_config(tmp_path, mode=0o600)

    caplog.set_level(logging.WARNING)
    runner.collect_env_vars(config_path=cfg_file, env_id="e1", destination="scavenger-box")

    messages = [record.getMessage() for record in caplog.records]
    assert not [message for message in messages if "group- or world-readable" in message]


def test_collect_env_vars_store_satisfied_run_logs_nothing(monkeypatch, tmp_path, caplog):
    _clear_credential_env(monkeypatch)
    sc.save_env_vars(
        "e1",
        {
            "OPENAI_API_KEY": "store-openai-key",
            "OPENAI_BASE_URL": "https://gateway.example/v1",
            "GH_TOKEN": "store-gh-token",
        },
    )
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")

    caplog.set_level(logging.WARNING)
    env = runner.collect_env_vars(config_path=tmp_path / "missing.json", env_id="e1")

    assert env["OPENAI_API_KEY"] == "store-openai-key"
    assert env["GH_TOKEN"] == "store-gh-token"
    assert caplog.records == []


def test_build_exec_command_escapes_and_passes_flags():
    env_vars = {"KEY1": "val1", "KEY2": "val'with'quotes"}
    args = ["run", "hello world", "--auto", "--format", "json"]
    cmd = runner.build_exec_command("podman", "scavenger-env-test", args, env_vars)

    assert cmd[:3] == ["podman", "exec", "-i"]
    assert "-e" in cmd
    assert "KEY1=val1" in cmd
    assert "KEY2=val'with'quotes" in cmd
    assert "scavenger-env-test" in cmd
    # The worker runs under the stdin-EOF guard (#2411), so the invocation is
    # an sh -c script whose worker command line keeps its quoting.
    assert cmd[-3:-1] == ["sh", "-c"]
    assert "opencode run 'hello world' --auto --format json" in cmd[-1]


def test_run_remote_opencode_forwards_ghflow_cli_and_session_dirs(monkeypatch, tmp_path):
    """GHFLOW_CLI and session dirs reach the container exec env (#burndown)."""
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "env-gh-token")
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")
    monkeypatch.setenv("GHFLOW_CLI", "/workspace/ghflow/cli/ghflow.py")
    monkeypatch.setenv("GHFLOW_NOTES_DIR", "/workspace/.ghflow-sessions/runner-1")
    monkeypatch.setenv("GHFLOW_SESSION_DIR", "/workspace/.ghflow-sessions/runner-1/session-review-1")

    env = runner.collect_env_vars(config_path=tmp_path / "missing.json")
    cmd = runner.build_exec_command("podman", "scavenger-env-test", ["run", "--auto"], env)

    assert "GHFLOW_CLI=/workspace/ghflow/cli/ghflow.py" in cmd
    assert "GHFLOW_NOTES_DIR=/workspace/.ghflow-sessions/runner-1" in cmd
    assert "GHFLOW_SESSION_DIR=/workspace/.ghflow-sessions/runner-1/session-review-1" in cmd
    assert "TMPDIR=/workspace/.ghflow-sessions/runner-1/session-review-1" in cmd


def test_build_exec_command_creates_and_uses_the_session_dir():
    """A session dir becomes TMPDIR and is created inside the container (#320).

    The guard script runs the mkdir in the container, not the controller, so
    TMPDIR points at the session tree instead of the shared /tmp.
    """
    env_vars = {"GHFLOW_SESSION_DIR": "/workspace/.ghflow-sessions/runner-x/session-review-changes-1"}
    args = ["run", "--auto", "--format", "json"]
    cmd = runner.build_exec_command("podman", "scavenger-env-test", args, env_vars)

    assert "TMPDIR=/workspace/.ghflow-sessions/runner-x/session-review-changes-1" in cmd
    # The tail is the guard's sh -c: it mkdirs the session dir, then runs the
    # worker under the stdin-EOF guard (#2411).
    assert cmd[-3:-1] == ["sh", "-c"]
    script = cmd[-1]
    assert 'mkdir -p "$GHFLOW_SESSION_DIR"' in script
    assert "opencode run --auto --format json" in script


def test_build_exec_command_wraps_even_without_a_session_dir():
    """The guard is unconditional: a worker without a session dir must still
    stop when the controller dies (#2411)."""
    cmd = runner.build_exec_command("podman", "c", ["run", "hi"], {"K": "v"})
    assert cmd[-3:-1] == ["sh", "-c"]
    # No session dir means no TMPDIR forwarding; the guard's mkdir stays a
    # no-op unless GHFLOW_SESSION_DIR is set at runtime.
    assert not any(arg.startswith("TMPDIR=") for arg in cmd)
    script = cmd[-1]
    assert "opencode run hi" in script
    assert 'mkdir -p "$GHFLOW_SESSION_DIR"' in script


def test_run_remote_opencode_missing_lease(tmp_path):
    leases_file = tmp_path / "leases.json"
    leases_file.write_text("{}", encoding="utf-8")

    code = runner.run_remote_opencode(["run", "--format", "json", "hi"], env_id="ghost-env", leases_file=leases_file)
    assert code == 2


def test_version_probe_answers_without_a_lease(tmp_path, capsys):
    """ghflow's worker_major() probes --version before any env exists.

    Answering "environment is not active" made it fall back to OpenCode 1.x and
    omit --standalone for a 2.x worker.
    """
    leases_file = tmp_path / "leases.json"
    leases_file.write_text("{}", encoding="utf-8")

    code = runner.run_remote_opencode(["--version"], env_id="ghost-env", leases_file=leases_file)
    assert code == 0
    assert capsys.readouterr().out.strip() == runner.ADAPTER_TARGET_VERSION
    assert runner.ADAPTER_TARGET_VERSION.split(".")[0] == "2"


def test_version_probe_does_not_swallow_a_real_command(tmp_path):
    """A run command with no lease must still fail, not report a version."""
    leases_file = tmp_path / "leases.json"
    leases_file.write_text("{}", encoding="utf-8")

    code = runner.run_remote_opencode(["run", "hi"], env_id="ghost-env", leases_file=leases_file)
    assert code == 2


def test_run_remote_opencode_fast_path_session_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "dummy-token")
    leases_file = tmp_path / "leases.json"
    leases_file.write_text(
        json.dumps(
            {
                "my-env": {
                    "host": "my-host",
                    "container_name": "scavenger-env-my-env",
                }
            }
        ),
        encoding="utf-8",
    )
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "name": "my-host",
                        "ssh_alias": "scavenger-my-host",
                        "container": {"engine": "podman"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with patch("subprocess.run") as mock_run:
        code = runner.run_remote_opencode(
            ["session", "delete", "ses_123"],
            env_id="my-env",
            leases_file=leases_file,
            fleet_file=fleet_file,
        )
        assert code == 0
        mock_run.assert_called_once()
        call_args = mock_run.call_args[0][0]
        assert "ssh" in call_args
        assert "scavenger-my-host" in call_args
        assert "podman exec scavenger-env-my-env opencode session delete ses_123" in call_args[-1]


def test_run_remote_opencode_dispatches_ssh_popen(tmp_path):
    leases_file = tmp_path / "leases.json"
    leases_file.write_text(
        json.dumps(
            {
                "my-env": {
                    "host": "my-host",
                    "container_name": "scavenger-env-my-env",
                }
            }
        ),
        encoding="utf-8",
    )
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(
        json.dumps(
            {
                "hosts": [
                    {
                        "name": "my-host",
                        "ssh_alias": "scavenger-my-host",
                        "container": {"engine": "docker"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    fake_proc = MagicMock()
    fake_proc.stdout = ['{"type": "step_start"}\n', '{"type": "text", "text": "OK"}\n']
    fake_proc.returncode = 0
    fake_proc.wait.return_value = 0

    with (
        patch("subprocess.Popen", return_value=fake_proc) as mock_popen,
        patch.object(runner, "collect_env_vars", return_value={"OPENAI_API_KEY": "secret"}),
    ):
        code = runner.run_remote_opencode(
            ["run", "Say Hi", "--auto", "--format", "json"],
            env_id="my-env",
            leases_file=leases_file,
            fleet_file=fleet_file,
        )
        assert code == 0
        mock_popen.assert_called_once()
        ssh_call = mock_popen.call_args[0][0]
        assert ssh_call[0] == "ssh"
        assert "scavenger-my-host" in ssh_call
        assert "docker exec -i" in ssh_call[-1]
        assert "OPENAI_API_KEY=secret" in ssh_call[-1]
        # The worker command reaches the remote shell inside the guard's
        # sh -c script (shlex-quoted, so inner quotes are escaped there).
        assert "sh -c" in ssh_call[-1]
        assert "opencode run" in ssh_call[-1]
        assert "Say Hi" in ssh_call[-1]
        assert "--auto --format json" in ssh_call[-1]


def test_scavenger_runner_path_tool():
    path = scavenger_runner_path(None)
    assert os.path.isabs(path)
    assert path.endswith("opencode_scavenger_runner.py")
    assert os.path.isfile(path)


# --- otari-homelab fallback (#2337) ------------------------------------------


def _write_otari_config(tmp_path, openai=None):
    providers = {}
    if openai:
        providers["openai"] = openai
    providers["otari-homelab"] = {"api_key": "otari-secret-key", "url": "https://otari.example/v1"}
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"providers": providers}), encoding="utf-8")
    return cfg_file


def test_collect_env_vars_otari_homelab_fallback(monkeypatch, tmp_path, caplog):
    """providers["otari-homelab"] supplies OPENAI_API_KEY when nothing else does."""
    _clear_credential_env(monkeypatch)
    cfg_file = _write_otari_config(tmp_path)

    caplog.set_level(logging.WARNING)
    with patch.object(runner, "get_token", return_value=None):
        env = runner.collect_env_vars(config_path=cfg_file, env_id="e1")

    assert env["OPENAI_API_KEY"] == "otari-secret-key"
    assert env["OPENAI_BASE_URL"] == "https://otari.example/v1"
    # The source is logged, the key is not.
    messages = [record.getMessage() for record in caplog.records]
    assert any("otari-homelab" in message for message in messages)
    assert not any("otari-secret-key" in message for message in messages)


def test_collect_env_vars_openai_provider_wins_over_otari_homelab(monkeypatch, tmp_path):
    _clear_credential_env(monkeypatch)
    cfg_file = _write_otari_config(tmp_path, openai={"api_key": "openai-key", "url": "https://api.openai.com/v1"})

    with patch.object(runner, "get_token", return_value=None):
        env = runner.collect_env_vars(config_path=cfg_file, env_id="e1")

    assert env["OPENAI_API_KEY"] == "openai-key"


def test_collect_env_vars_environment_wins_over_otari_homelab(monkeypatch, tmp_path):
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    cfg_file = _write_otari_config(tmp_path)

    with patch.object(runner, "get_token", return_value=None):
        env = runner.collect_env_vars(config_path=cfg_file, env_id="e1")

    assert env["OPENAI_API_KEY"] == "env-key"


def test_collect_env_vars_store_wins_over_otari_homelab(monkeypatch, tmp_path):
    sc.save_env_vars("e1", {"OPENAI_API_KEY": "store-key"})
    cfg_file = _write_otari_config(tmp_path)

    with patch.object(runner, "get_token", return_value=None):
        env = runner.collect_env_vars(config_path=cfg_file, env_id="e1")

    assert env["OPENAI_API_KEY"] == "store-key"


# --- --smoke-test (#2337) ------------------------------------------------------


def _smoke_files(tmp_path):
    leases_file = tmp_path / "leases.json"
    leases_file.write_text(
        json.dumps({"my-env": {"host": "my-host", "container_name": "scavenger-env-my-env"}}),
        encoding="utf-8",
    )
    fleet_file = tmp_path / "fleet.json"
    fleet_file.write_text(
        json.dumps(
            {"hosts": [{"name": "my-host", "ssh_alias": "scavenger-my-host", "container": {"engine": "podman"}}]}
        ),
        encoding="utf-8",
    )
    return leases_file, fleet_file


def _smoke_env(monkeypatch):
    _clear_credential_env(monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "smoke-gh-token")
    monkeypatch.setenv("OPENAI_API_KEY", "smoke-openai-key")
    monkeypatch.setenv("GHFLOW_CLI", "/workspace/ghflow/cli/ghflow.py")


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=["ssh"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_smoke_test_passes_all_checks(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            _cp(stdout='{"login": "MokaGnome", "ready": true}\n'),
            _cp(stdout="otari/deepseek-v4.1-flash-1017-flex deepseek/deepseek-v4.1-flash-1017-flex\n"),
            _cp(stdout="SMOKE_OK\n"),
        ]
        code = runner.run_smoke_test(
            env_id="my-env",
            leases_file=leases_file,
            fleet_file=fleet_file,
            models=["deepseek/deepseek-v4.1-flash-1017-flex"],
        )

    assert code == 0
    out = capsys.readouterr().out
    assert "SMOKE_OK" in out
    # The generation round-trip ran opencode with the requested model inside the container.
    gen_cmd = mock_run.call_args_list[-1][0][0][-1]
    assert "opencode run" in gen_cmd
    assert "deepseek/deepseek-v4.1-flash-1017-flex" in gen_cmd
    assert "SMOKE_OK" in gen_cmd


def test_smoke_test_fails_closed_without_lease(tmp_path, monkeypatch):
    leases_file = tmp_path / "leases.json"
    leases_file.write_text("{}", encoding="utf-8")
    _smoke_env(monkeypatch)

    with patch("subprocess.run") as mock_run:
        code = runner.run_smoke_test(env_id="ghost", leases_file=leases_file)

    assert code == 2
    mock_run.assert_not_called()


def test_smoke_test_fails_closed_without_credentials(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _clear_credential_env(monkeypatch)  # no GH_TOKEN, no provider key

    with patch("subprocess.run", side_effect=OSError("no gh")) as mock_run:
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 1
    # No container command was attempted; only the (failing) gh auth token probe.
    assert not any("ssh" in str(call) for call in mock_run.call_args_list)
    assert "credential" in capsys.readouterr().err.lower()


def test_smoke_test_fails_when_identity_is_not_ready(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)

    with patch("subprocess.run", return_value=_cp(stdout='{"login": "MokaGnome", "ready": false}\n')):
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 1
    assert "identity" in capsys.readouterr().err.lower()


def test_smoke_test_fails_when_requested_model_is_missing(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            _cp(stdout='{"ready": true}\n'),
            _cp(stdout="otari/deepseek-v4-pro deepseek/deepseek-v4-pro\n"),
        ]
        code = runner.run_smoke_test(
            env_id="my-env",
            leases_file=leases_file,
            fleet_file=fleet_file,
            models=["deepseek/deepseek-v4.1-flash-1017-flex"],
        )

    assert code == 1
    assert "deepseek-v4.1-flash-1017-flex" in capsys.readouterr().err
    # Generation is never attempted when a declared model is missing.
    assert mock_run.call_count == 2


def test_smoke_test_fails_when_generation_has_no_marker(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            _cp(stdout='{"ready": true}\n'),
            _cp(stdout="all systems nominal\n"),
        ]
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 1
    assert "SMOKE_OK" in capsys.readouterr().err


def test_smoke_test_fails_when_generation_command_errors(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            _cp(stdout='{"ready": true}\n'),
            _cp(returncode=1, stdout="", stderr="model not found"),
        ]
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 1


def test_smoke_test_generation_uses_opencode_model_env_when_no_models_requested(tmp_path, monkeypatch):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)
    monkeypatch.setenv("OPENCODE_MODEL", "otari/deepseek-v4-pro")

    with patch("subprocess.run") as mock_run:
        mock_run.side_effect = [
            _cp(stdout='{"ready": true}\n'),
            _cp(stdout="SMOKE_OK\n"),
        ]
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 0
    gen_cmd = mock_run.call_args_list[-1][0][0][-1]
    assert "--model otari/deepseek-v4-pro" in gen_cmd


def test_smoke_test_requires_ghflow_cli_forwarded(tmp_path, monkeypatch, capsys):
    leases_file, fleet_file = _smoke_files(tmp_path)
    _smoke_env(monkeypatch)
    monkeypatch.delenv("GHFLOW_CLI", raising=False)

    with patch("subprocess.run") as mock_run:
        code = runner.run_smoke_test(env_id="my-env", leases_file=leases_file, fleet_file=fleet_file)

    assert code == 1
    mock_run.assert_not_called()
    assert "GHFLOW_CLI" in capsys.readouterr().err
