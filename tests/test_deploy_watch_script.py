"""Tests for the post-deploy health-watch helper (``scripts/deploy_watch.py``, #2334).

The helper is the stdlib-only entry point a ``deploy_runner`` post-start
hook invokes: it resolves a web-gateway token, builds the deploy-facts
payload (commit range + deploy timestamp), and POSTs it to the
authenticated local endpoint ``POST /api/ops/deploy-watch``. It must
never import the ``decafclaw`` runtime package, so a broken deploy cannot
take the watch trigger down with it — and its failure must stay
non-fatal to the runner (covered in ``tests/test_deploy_runner.py``).
"""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import re
import sys
import urllib.error

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = REPO_ROOT / "scripts" / "deploy_watch.py"

_spec = importlib.util.spec_from_file_location("deploy_watch", _SCRIPT)
assert _spec and _spec.loader
dw = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dw
_spec.loader.exec_module(dw)

PREV_SHA = "a" * 40
NEW_SHA = "b" * 40


class _FakeResponse:
    """Stands in for the http.client response urlopen yields."""

    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = json.dumps(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class _CapturingOpener:
    def __init__(self, status: int = 201, body: dict | None = None):
        self.status = status
        self.body = body if body is not None else {"conv_id": "web-testuser-1", "schedule_id": "wake_x"}
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append((req, timeout))
        return _FakeResponse(self.status, self.body)


# -- Token resolution ----------------------------------------------------------


def test_resolve_token_prefers_explicit_then_env_then_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DECAFCLAW_WEB_TOKEN", raising=False)
    assert dw.resolve_token("dfc_explicit") == "dfc_explicit"

    monkeypatch.setenv("DECAFCLAW_WEB_TOKEN", "dfc_env")
    assert dw.resolve_token("") == "dfc_env"
    assert dw.resolve_token("dfc_explicit") == "dfc_explicit"

    tokens = tmp_path / "web_tokens.json"
    tokens.write_text(json.dumps({"dfc_file": "testuser"}) + "\n")
    monkeypatch.delenv("DECAFCLAW_WEB_TOKEN")
    assert dw.resolve_token("", tokens_file=tokens) == "dfc_file"


def test_resolve_token_reads_agent_tokens_file(tmp_path, monkeypatch):
    """Without an explicit file, the helper finds <DATA_HOME>/<agent>/web_tokens.json."""
    monkeypatch.delenv("DECAFCLAW_WEB_TOKEN", raising=False)
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "web_tokens.json").write_text(json.dumps({"dfc_live": "les"}) + "\n")
    assert dw.resolve_token("") == "dfc_live"


def test_resolve_token_without_any_token_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("DECAFCLAW_WEB_TOKEN", raising=False)
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    with pytest.raises(dw.ScriptError):
        dw.resolve_token("")


# -- Payload and POST ------------------------------------------------------------


def test_build_payload_carries_deploy_facts():
    payload = dw.build_payload(
        prev_sha=PREV_SHA,
        new_sha=NEW_SHA,
        deployed_at="2026-12-11T21:30:00Z",
        delay_seconds=240,
        title="Deploy watch",
    )
    assert payload["prev_sha"] == PREV_SHA
    assert payload["new_sha"] == NEW_SHA
    assert payload["deployed_at"] == "2026-12-11T21:30:00Z"
    assert payload["delay_seconds"] == 240
    assert payload["title"] == "Deploy watch"


def test_post_deploy_watch_sends_authenticated_json():
    opener = _CapturingOpener()
    result = dw.post_deploy_watch(
        "http://127.0.0.1:18880/api/ops/deploy-watch",
        "dfc_tok",
        {"new_sha": NEW_SHA},
        opener=opener,
    )
    assert result["conv_id"] == "web-testuser-1"
    req, timeout = opener.requests[0]
    assert timeout and timeout > 0
    assert req.full_url.endswith("/api/ops/deploy-watch")
    assert req.get_header("Cookie") == "decafclaw_session=dfc_tok"
    assert json.loads(req.data.decode("utf-8")) == {"new_sha": NEW_SHA}


def test_post_deploy_watch_http_error_is_a_script_error():
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, "unauthorized", {}, io.BytesIO(b'{"error": "not authenticated"}')
        )

    with pytest.raises(dw.ScriptError):
        dw.post_deploy_watch("http://x/api/ops/deploy-watch", "dfc_tok", {}, opener=boom)


def test_post_deploy_watch_network_error_is_a_script_error():
    def boom(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    with pytest.raises(dw.ScriptError):
        dw.post_deploy_watch("http://x/api/ops/deploy-watch", "dfc_tok", {}, opener=boom)


# -- Git fallback -----------------------------------------------------------------


def test_git_head_sha_reads_repo_head():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return type("R", (), {"returncode": 0, "stdout": NEW_SHA + "\n", "stderr": ""})()

    assert dw.git_head_sha(pathlib.Path("/repo"), run=fake_run) == NEW_SHA
    assert calls[0][:3] == ["git", "-C", "/repo"]


def test_git_head_sha_failure_is_a_script_error():
    def fake_run(cmd, **kwargs):
        return type("R", (), {"returncode": 128, "stdout": "", "stderr": "not a git repo"})()

    with pytest.raises(dw.ScriptError):
        dw.git_head_sha(pathlib.Path("/repo"), run=fake_run)


# -- main() ------------------------------------------------------------------------


def test_main_end_to_end_posts_facts_and_token(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    agent_dir = tmp_path / "decafclaw"
    agent_dir.mkdir()
    (agent_dir / "web_tokens.json").write_text(json.dumps({"dfc_live": "les"}) + "\n")
    monkeypatch.setenv("DECAFCLAW_WEB_URL", "http://127.0.0.1:18880")
    opener = _CapturingOpener()

    code = dw.main(
        [
            "--prev-sha",
            PREV_SHA,
            "--new-sha",
            NEW_SHA,
            "--deployed-at",
            "2026-12-11T21:30:00Z",
            "--delay",
            "240",
        ],
        opener=opener,
    )
    assert code == 0
    req, _timeout = opener.requests[0]
    assert req.get_header("Cookie") == "decafclaw_session=dfc_live"
    payload = json.loads(req.data.decode("utf-8"))
    assert payload["prev_sha"] == PREV_SHA
    assert payload["new_sha"] == NEW_SHA
    assert payload["deployed_at"] == "2026-12-11T21:30:00Z"
    assert payload["delay_seconds"] == 240


def test_main_fails_cleanly_when_endpoint_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("DECAFCLAW_WEB_URL", "http://127.0.0.1:18880")
    monkeypatch.setenv("DECAFCLAW_WEB_TOKEN", "dfc_tok")

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, io.BytesIO(b"{}"))

    code = dw.main(["--new-sha", NEW_SHA], opener=boom)
    assert code == 1


def test_main_without_token_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("DECAFCLAW_WEB_TOKEN", raising=False)
    monkeypatch.setenv("DATA_HOME", str(tmp_path))  # empty: no tokens file
    code = dw.main(["--new-sha", NEW_SHA], opener=_CapturingOpener())
    assert code == 1


# -- Runtime-package boundary -----------------------------------------------------

_DECAFCLAW_IMPORT_RE = re.compile(r"^\s*(?:import|from)\s+.*\bdecafclaw\b", re.MULTILINE)


def test_watch_script_does_not_import_decafclaw():
    """The helper must stay stdlib-only: a broken deploy cannot take the watch trigger down."""
    text = _SCRIPT.read_text(encoding="utf-8")
    assert not _DECAFCLAW_IMPORT_RE.search(text), "deploy_watch.py must not import the runtime package"


def test_watch_script_import_boundary_detects_violation(tmp_path):
    """The boundary check must fail on a real violation, not pass vacuously."""
    bad = tmp_path / "bad_script.py"
    bad.write_text("import decafclaw\nfrom decafclaw import context\n", encoding="utf-8")
    assert _DECAFCLAW_IMPORT_RE.search(bad.read_text(encoding="utf-8"))
