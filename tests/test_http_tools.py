"""Tests for HTTP request tool — allowlist and request logic."""

import json

import httpx
import pytest

from decafclaw.tools.http_tools import (
    _allow_patterns_path,
    _is_bodyless_local_probe,
    _is_local_address,
    _load_allow_patterns,
    _suggest_pattern,
    _url_matches_pattern,
    tool_http_request,
)


def test_url_matches_pattern():
    """URL glob matching works."""
    patterns = ["http://localhost:*", "https://api.example.com/*"]
    assert _url_matches_pattern("http://localhost:8080/api/test", patterns)
    assert _url_matches_pattern("https://api.example.com/v1/users", patterns)
    assert not _url_matches_pattern("https://evil.com/steal", patterns)


def test_url_matches_empty_patterns():
    """No patterns means no match."""
    assert not _url_matches_pattern("http://localhost:8080", [])


def test_suggest_pattern():
    """Pattern suggestion keeps scheme+host+port, wildcards path."""
    assert _suggest_pattern("http://localhost:8080/api/v1/users") == "http://localhost:8080/*"
    assert _suggest_pattern("https://example.com/foo") == "https://example.com/*"
    # Standard ports omitted
    assert _suggest_pattern("https://example.com:443/foo") == "https://example.com/*"
    assert _suggest_pattern("http://example.com:80/foo") == "http://example.com/*"


def test_load_allow_patterns_missing(tmp_path, config):
    """Returns empty list when file doesn't exist."""
    patterns = _load_allow_patterns(config)
    assert patterns == []


def test_load_patterns_from_admin_written_file(config):
    """The admin-managed JSON list format loads correctly (#2352).

    http_allow_patterns.json is written by operators only — the agent no
    longer gains a writer through confirmations — so load must accept the
    documented list-of-strings shape.
    """
    path = _allow_patterns_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(["http://localhost:*", "https://api.example.com/*"]) + "\n")

    assert _load_allow_patterns(config) == ["http://localhost:*", "https://api.example.com/*"]


def test_load_allow_patterns_corrupt(config):
    """Returns empty list for corrupt file."""
    path = config.agent_path / "http_allow_patterns.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json")
    assert _load_allow_patterns(config) == []


def test_is_local_address_covers_loopback_and_rfc1918():
    assert _is_local_address("localhost")
    assert _is_local_address("api.localhost")
    assert _is_local_address("127.0.0.1")
    assert _is_local_address("::1")
    assert _is_local_address("10.1.2.3")
    assert _is_local_address("172.16.0.5")
    assert _is_local_address("192.168.1.10")
    assert _is_local_address("fd12:3456::1")


def test_is_local_address_rejects_public_and_link_local():
    assert not _is_local_address("example.com")
    assert not _is_local_address("8.8.8.8")
    # Link-local includes the cloud metadata endpoint; never auto-allow it.
    assert not _is_local_address("169.254.169.254")
    assert not _is_local_address("fe80::1")
    assert not _is_local_address("")
    assert not _is_local_address(None)


def test_is_bodyless_local_probe_only_get_and_head_without_body():
    assert _is_bodyless_local_probe("http://localhost:8080/health", "HEAD", "")
    assert _is_bodyless_local_probe("http://127.0.0.1:8080/health", "GET", "")
    assert _is_bodyless_local_probe("http://192.168.1.5/x", "GET", "")
    assert not _is_bodyless_local_probe("http://localhost:8080/health", "POST", "")
    assert not _is_bodyless_local_probe("http://localhost:8080/health", "GET", "payload")
    assert not _is_bodyless_local_probe("https://example.com/", "GET", "")
    assert not _is_bodyless_local_probe("not a url", "GET", "")


@pytest.mark.asyncio
async def test_http_request_local_head_skips_confirmation(ctx, monkeypatch):
    """A body-less local probe does not prompt or need an allow pattern (#2078)."""
    confirmations = []

    async def fake_confirmation(*args, **kwargs):
        confirmations.append((args, kwargs))
        return {"approved": False}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            return httpx.Response(
                204,
                request=httpx.Request(method, url),
                headers={"content-type": "text/plain"},
                content=b"",
            )

    monkeypatch.setattr("decafclaw.tools.http_tools.request_confirmation", fake_confirmation)
    monkeypatch.setattr("decafclaw.tools.http_tools.httpx.AsyncClient", FakeClient)

    result = await tool_http_request(ctx, "http://localhost:32848/artifact/base.stl", method="HEAD")

    assert confirmations == []
    assert result.data["status_code"] == 204


@pytest.mark.asyncio
async def test_http_request_external_still_requires_confirmation(ctx, monkeypatch):
    """The local-probe shortcut does not loosen external requests."""
    confirmations = []

    async def fake_confirmation(*args, **kwargs):
        confirmations.append((args, kwargs))
        return {"approved": False}

    monkeypatch.setattr("decafclaw.tools.http_tools.request_confirmation", fake_confirmation)

    result = await tool_http_request(ctx, "https://example.com/data", method="HEAD")

    assert len(confirmations) == 1
    assert "denied" in result.text
