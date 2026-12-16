"""Tests for rotating, redacting file logging (#451).

Covers the three-handler split (agent.log INFO+, errors.log WARNING+,
mattermost.log for ``decafclaw.mattermost*`` loggers only) and the
secret-redacting formatter.
"""

import io
import json
import logging
import logging.handlers

import pytest

from decafclaw.logging_setup import RedactingFormatter, setup_file_logging

FAKE_BEARER = "abc123XYZ._-token999"
FAKE_SLACK = "xoxb-123456789012-1234567890123-abcdefABCDEF"
FAKE_JWT = "eyJ" + "a" * 20 + "." + "b" * 30 + "." + "c" * 40
FAKE_KEYWORD_VALUE = "sk-" + "z" * 50


@pytest.fixture(autouse=True)
def _isolate_root_logger():
    """Restore the root logger's handlers and level after each test.

    ``setup_file_logging`` attaches handlers to the real root logger;
    without this the suite would leak file handlers between tests.
    """
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    yield
    for handler in root.handlers:
        if handler not in saved_handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers = saved_handlers
    root.setLevel(saved_level)


def make_config(tmp_path, **logging_overrides):
    """Duck-typed Config stub carrying just what setup_file_logging reads."""
    attrs = {
        "dir": "logs",
        "rotate_bytes": 1024 * 1024,
        "backup_count": 3,
        "redact_extra_patterns": [],
    }
    attrs.update(logging_overrides)
    return type(
        "Config",
        (),
        {"agent_path": tmp_path, "logging": type("LoggingConfig", (), attrs)()},
    )()


def make_record(message, name="decafclaw.test", level=logging.INFO):
    return logging.LogRecord(name, level, __file__, 1, message, None, None)


def read_log(tmp_path, filename):
    path = tmp_path / "logs" / filename
    assert path.exists(), f"{filename} was not created"
    return path.read_text()


# --- RedactingFormatter ---------------------------------------------------


def test_bearer_token_redacted():
    formatter = RedactingFormatter("%(message)s")
    out = formatter.format(make_record(f"calling API with Bearer {FAKE_BEARER} now"))
    assert "Bearer [REDACTED]" in out
    assert FAKE_BEARER not in out


def test_slack_token_redacted():
    formatter = RedactingFormatter("%(message)s")
    out = formatter.format(make_record(f"loaded slack token {FAKE_SLACK} for bot"))
    assert "[REDACTED]" in out
    assert FAKE_SLACK not in out


def test_jwt_redacted():
    formatter = RedactingFormatter("%(message)s")
    out = formatter.format(make_record(f"got jwt {FAKE_JWT} from auth"))
    assert "[REDACTED]" in out
    assert FAKE_JWT not in out


def test_keyword_secret_redacted():
    formatter = RedactingFormatter("%(message)s")
    out = formatter.format(make_record(f"config has api_key={FAKE_KEYWORD_VALUE} loaded"))
    assert "[REDACTED]" in out
    assert FAKE_KEYWORD_VALUE not in out


def test_short_keyword_value_not_redacted():
    formatter = RedactingFormatter("%(message)s")
    message = "token: short-value"
    out = formatter.format(make_record(message))
    assert out == message


def test_dotted_module_names_not_redacted():
    formatter = RedactingFormatter("%(message)s")
    message = "see logging.handlers.RotatingFileHandler and decafclaw.audit_log.writer"
    out = formatter.format(make_record(message))
    assert out == message


def test_extra_patterns_redacted():
    formatter = RedactingFormatter("%(message)s", extra_patterns=[r"SECRET-\w+"])
    out = formatter.format(make_record("value is SECRET-hunter2 here"))
    assert "[REDACTED]" in out
    assert "SECRET-hunter2" not in out


# --- Handler split and filtering ------------------------------------------


def test_file_handlers_split_records(tmp_path):
    setup_file_logging(make_config(tmp_path))

    logging.getLogger("decafclaw.agent.test").info("hello info record")
    logging.getLogger("decafclaw.agent.test").warning("hello warning record")

    agent_log = read_log(tmp_path, "agent.log")
    assert "hello info record" in agent_log
    assert "hello warning record" in agent_log

    errors_log = read_log(tmp_path, "errors.log")
    assert "hello warning record" in errors_log
    assert "hello info record" not in errors_log

    # The mattermost file only receives decafclaw.mattermost* records.
    mattermost_log = read_log(tmp_path, "mattermost.log")
    assert "hello info record" not in mattermost_log
    assert "hello warning record" not in mattermost_log


def test_mattermost_loggers_land_in_mattermost_log(tmp_path):
    setup_file_logging(make_config(tmp_path))

    logging.getLogger("decafclaw.mattermost.test").info("mm transport event")

    assert "mm transport event" in read_log(tmp_path, "mattermost.log")
    # agent.log still sees everything (all loggers, INFO+).
    assert "mm transport event" in read_log(tmp_path, "agent.log")


def test_no_secret_leak_in_files(tmp_path):
    setup_file_logging(make_config(tmp_path))

    logging.getLogger("decafclaw.mattermost.test").info(f"connected with Bearer {FAKE_BEARER}")
    logging.getLogger("decafclaw.agent.test").error(f"llm call failed key={FAKE_KEYWORD_VALUE}")

    for filename in ("agent.log", "errors.log", "mattermost.log"):
        content = read_log(tmp_path, filename)
        assert FAKE_BEARER not in content, f"{filename} leaks the bearer token"
        assert FAKE_KEYWORD_VALUE not in content, f"{filename} leaks the api key"
    assert "[REDACTED]" in read_log(tmp_path, "agent.log")


def test_absolute_log_dir_is_used(tmp_path):
    custom = tmp_path / "custom-logs"
    setup_file_logging(make_config(tmp_path, dir=str(custom)))

    logging.getLogger("decafclaw.agent.test").info("absolute dir record")
    assert "absolute dir record" in (custom / "agent.log").read_text()


def test_setup_is_idempotent(tmp_path):
    config = make_config(tmp_path)
    setup_file_logging(config)
    setup_file_logging(config)

    logging.getLogger("decafclaw.agent.test").info("single record")
    assert read_log(tmp_path, "agent.log").count("single record") == 1


def test_console_handler_level_preserved(tmp_path):
    """Raising the root level for file handlers must not change console output."""
    root = logging.getLogger()
    stream = io.StringIO()
    console = logging.StreamHandler(stream)
    console.setLevel(logging.WARNING)
    root.addHandler(console)

    setup_file_logging(make_config(tmp_path))

    logging.getLogger("decafclaw.agent.test").info("info while console is warning-only")
    assert stream.getvalue() == ""
    assert "info while console is warning-only" in read_log(tmp_path, "agent.log")


def test_handler_rotation_settings_applied(tmp_path):
    config = make_config(tmp_path, rotate_bytes=4096, backup_count=2)
    setup_file_logging(config)

    root = logging.getLogger()
    file_handlers = [
        h
        for h in root.handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)  # noqa: F821
    ]
    assert len(file_handlers) == 3
    for handler in file_handlers:
        assert handler.maxBytes == 4096
        assert handler.backupCount == 2


# --- Config wiring ---------------------------------------------------------


@pytest.fixture
def _isolate_dotenv(monkeypatch):
    """Prevent the local .env from leaking into load_config tests."""
    monkeypatch.setattr("decafclaw.config.load_dotenv", lambda **kw: None)
    for key in ("LOGGING_DIR", "LOGGING_ROTATE_BYTES", "LOGGING_BACKUP_COUNT"):
        monkeypatch.delenv(key, raising=False)


def test_load_config_logging_section(tmp_path, monkeypatch, _isolate_dotenv):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "config.json").write_text(
        json.dumps(
            {
                "logging": {
                    "rotate_bytes": 2048,
                    "backup_count": 1,
                    "redact_extra_patterns": [r"SECRET-\w+"],
                }
            }
        )
    )
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    from decafclaw.config import load_config

    config = load_config()
    assert config.logging.rotate_bytes == 2048
    assert config.logging.backup_count == 1
    assert config.logging.redact_extra_patterns == [r"SECRET-\w+"]
    assert config.logging.dir == "logs"


def test_load_config_logging_env_override(tmp_path, monkeypatch, _isolate_dotenv):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOGGING_ROTATE_BYTES", "4096")
    monkeypatch.setenv("LOGGING_BACKUP_COUNT", "7")

    from decafclaw.config import load_config

    config = load_config()
    assert config.logging.rotate_bytes == 4096
    assert config.logging.backup_count == 7


def test_load_config_defaults_when_no_section(tmp_path, monkeypatch, _isolate_dotenv):
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()  # no config.json — pure defaults path
    monkeypatch.setenv("DATA_HOME", str(tmp_path))

    from decafclaw.config import load_config

    config = load_config()
    assert config.logging.dir == "logs"
    assert config.logging.rotate_bytes == 10 * 1024 * 1024
    assert config.logging.backup_count == 5
    assert config.logging.redact_extra_patterns == []
