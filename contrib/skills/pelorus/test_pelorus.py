"""Unit tests for the pelorus contrib skill.

No network: every test swaps ``tools._client`` for a fake that returns canned
Pelorus responses, so these run in CI without a live desktop.
"""

import base64
import importlib.util
from pathlib import Path

import httpx
import pytest

from decafclaw.media import ToolResult, ToolStatus

_THIS_DIR = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("decafclaw_contrib_pelorus_tools", _THIS_DIR / "tools.py")
assert _spec is not None and _spec.loader is not None
pelorus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pelorus)

# A 1x1 PNG, enough to prove the media path decodes and labels real image bytes.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _FakeResponse:
    def __init__(self, status_code=200, json_body=None, text=None):
        self.status_code = status_code
        self._json = json_body
        self.text = text if text is not None else ("" if json_body is None else str(json_body))

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


class _FakeClient:
    """Stand-in for httpx.AsyncClient with canned get/post results."""

    def __init__(self, get_response=None, post_response=None):
        self._get = get_response
        self._post = post_response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, path):
        self.calls.append(("GET", path, None))
        if isinstance(self._get, Exception):
            raise self._get
        return self._get

    async def post(self, path, json=None):
        self.calls.append(("POST", path, json))
        if isinstance(self._post, Exception):
            raise self._post
        return self._post


def _install(monkeypatch, *, get=None, post=None):
    client = _FakeClient(get_response=get, post_response=post)
    monkeypatch.setattr(pelorus, "_client", lambda: client)
    return client


# ---------------------------------------------------------------------------
# Registration and configuration
# ---------------------------------------------------------------------------


def test_tools_and_definitions_agree():
    tools, definitions = pelorus.get_tools(None)
    names = sorted(tools)
    defined = sorted(d["function"]["name"] for d in definitions)
    assert names == defined
    assert len(names) == 9
    for definition in definitions:
        assert definition["type"] == "function"
        assert definition["function"]["description"]
        assert definition["function"]["parameters"]["type"] == "object"


def test_base_url_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("PELORUS_URL", "https://host:13083/")
    assert pelorus._base_url() == "https://host:13083"


def test_base_url_defaults(monkeypatch):
    monkeypatch.delenv("PELORUS_URL", raising=False)
    assert pelorus._base_url() == pelorus.DEFAULT_URL


def test_timeout_falls_back_on_bad_value(monkeypatch):
    monkeypatch.setenv("PELORUS_TIMEOUT", "not-a-number")
    assert pelorus._timeout() == pelorus.DEFAULT_TIMEOUT
    monkeypatch.setenv("PELORUS_TIMEOUT", "-5")
    assert pelorus._timeout() == pelorus.DEFAULT_TIMEOUT
    monkeypatch.setenv("PELORUS_TIMEOUT", "12")
    assert pelorus._timeout() == 12.0


# ---------------------------------------------------------------------------
# Observation
# ---------------------------------------------------------------------------


async def test_desktop_renders_windows(monkeypatch):
    payload = {
        "wm": True,
        "focus": 1,
        "windows": [
            {
                "id": 1,
                "app_id": "xfce4-terminal",
                "title": "Terminal",
                "rect": [549, 246, 822, 535],
                "focused": True,
                "pid": 507,
            },
            {"id": 2, "app_id": "thunar", "title": "Files", "rect": [10, 20, 400, 300], "minimized": True, "pid": 612},
        ],
    }
    _install(monkeypatch, get=_FakeResponse(json_body=payload))
    result = await pelorus.pelorus_desktop(None)
    assert result.status is ToolStatus.SUCCESS
    assert "#1 xfce4-terminal" in result.text
    assert "@549,246,822,535" in result.text
    assert "pid=507" in result.text
    assert "[focused]" in result.text
    assert "[minimized]" in result.text
    assert result.data["wm"] is True


async def test_desktop_without_wm_says_so(monkeypatch):
    """A flavor that owns its own window manager must not read as 'nothing open'."""
    _install(monkeypatch, get=_FakeResponse(json_body={"wm": False}))
    result = await pelorus.pelorus_desktop(None)
    assert "wm=false" in result.text
    assert "screenshot" in result.text.lower()
    assert "no windows are open" not in result.text


async def test_desktop_no_windows(monkeypatch):
    _install(monkeypatch, get=_FakeResponse(json_body={"wm": True, "windows": []}))
    result = await pelorus.pelorus_desktop(None)
    assert "no windows are open" in result.text


async def test_desktop_http_error(monkeypatch):
    _install(monkeypatch, get=_FakeResponse(status_code=404, text="not found"))
    result = await pelorus.pelorus_desktop(None)
    assert result.status is ToolStatus.ERROR
    assert "404" in result.text


async def test_desktop_transport_error(monkeypatch):
    _install(monkeypatch, get=httpx.ConnectError("refused"))
    result = await pelorus.pelorus_desktop(None)
    assert result.status is ToolStatus.ERROR
    assert "pelorus desktop failed" in result.text


async def test_look_returns_outline(monkeypatch):
    outline = 'window 1 "Terminal"\nbutton "Close" @1354,270\n  terminal "T" ="$ " [focused] @950,552\n'
    _install(monkeypatch, get=_FakeResponse(text=outline))
    result = await pelorus.pelorus_look(None, window_id=1)
    assert result.status is ToolStatus.SUCCESS
    assert "@1354,270" in result.text
    assert "\n" in result.text


async def test_look_empty_outline_points_at_screenshot(monkeypatch):
    _install(monkeypatch, get=_FakeResponse(text=""))
    result = await pelorus.pelorus_look(None, window_id=7)
    assert "no accessible controls" in result.text
    assert "pelorus_screenshot" in result.text


async def test_look_rejects_non_integer_window(monkeypatch):
    result = await pelorus.pelorus_look(None, window_id="abc")  # type: ignore[arg-type]
    assert result.status is ToolStatus.ERROR
    assert "integer" in result.text


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------


async def test_click_prefers_ref(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "Done."}))
    result = await pelorus.pelorus_click(None, ref="e41")
    assert result.status is ToolStatus.SUCCESS
    method, path, body = client.calls[0]
    assert (method, path) == ("POST", "/api/pelorus/tool")
    assert body["name"] == "click"
    assert body["arguments"]["ref"] == "e41"
    assert "at" not in body["arguments"]


async def test_click_accepts_point(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "Done."}))
    await pelorus.pelorus_click(None, at=[100, 200])
    assert client.calls[0][2]["arguments"]["at"] == [100, 200]


async def test_click_requires_ref_or_point():
    result = await pelorus.pelorus_click(None)
    assert result.status is ToolStatus.ERROR
    assert "ref or at" in result.text


async def test_type_requires_text():
    result = await pelorus.pelorus_type(None)
    assert result.status is ToolStatus.ERROR


async def test_type_sends_ref_when_given(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "Done."}))
    await pelorus.pelorus_type(None, text="hello", ref="e7")
    arguments = client.calls[0][2]["arguments"]
    assert arguments == {"text": "hello", "ref": "e7"}


async def test_key_requires_key():
    result = await pelorus.pelorus_key(None)
    assert result.status is ToolStatus.ERROR


async def test_window_rejects_unknown_verb(monkeypatch):
    result = await pelorus.pelorus_window(None, window_id=1, verb="explode")
    assert result.status is ToolStatus.ERROR
    assert "verb must be one of" in result.text


async def test_window_posts_verb_path(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"ok": True}))
    result = await pelorus.pelorus_window(None, window_id=3, verb="maximize")
    assert result.status is ToolStatus.SUCCESS
    assert client.calls[0][:2] == ("POST", "/api/pelorus/window/3/maximize")


# ---------------------------------------------------------------------------
# Screenshot -> ToolResult.media (the path #2733 forwards to vision models)
# ---------------------------------------------------------------------------


async def test_screenshot_returns_decoded_png_as_media(monkeypatch):
    payload = {"failed": False, "text": "The screen.", "image": base64.b64encode(_PNG).decode()}
    _install(monkeypatch, post=_FakeResponse(json_body=payload))
    result = await pelorus.pelorus_screenshot(None)
    assert result.status is ToolStatus.SUCCESS
    assert len(result.media) == 1
    item = result.media[0]
    assert item["type"] == "image"
    assert item["content_type"] == "image/png"
    assert item["data"].startswith(b"\x89PNG\r\n\x1a\n")
    assert item["filename"].endswith(".png")
    assert "image attached" in result.text


async def test_screenshot_without_image_has_no_media(monkeypatch):
    _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "The screen."}))
    result = await pelorus.pelorus_screenshot(None)
    assert result.media == []
    assert result.text == "The screen."


async def test_screenshot_undecodable_image_is_skipped(monkeypatch):
    _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "x", "image": "!!!!"}))
    result = await pelorus.pelorus_screenshot(None)
    assert result.media == []


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------


async def test_failed_tool_becomes_error_status(monkeypatch):
    _install(monkeypatch, post=_FakeResponse(json_body={"failed": True, "text": "No such ref e99"}))
    result = await pelorus.pelorus_click(None, ref="e99")
    assert result.status is ToolStatus.ERROR
    assert "No such ref" in result.text


async def test_failed_tool_without_text_still_errors(monkeypatch):
    _install(monkeypatch, post=_FakeResponse(json_body={"failed": True, "text": ""}))
    result = await pelorus.pelorus_click(None, ref="e1")
    assert result.status is ToolStatus.ERROR


async def test_non_json_body_is_an_error(monkeypatch):
    _install(monkeypatch, post=_FakeResponse(text="<html>oops</html>"))
    result = await pelorus.pelorus_launch(None, app="thunar")
    assert result.status is ToolStatus.ERROR
    assert "non-JSON" in result.text


async def test_launch_requires_app():
    result = await pelorus.pelorus_launch(None)
    assert result.status is ToolStatus.ERROR


# ---------------------------------------------------------------------------
# Escape hatch
# ---------------------------------------------------------------------------


async def test_pelorus_tool_passes_name_and_arguments(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "scrolled"}))
    result = await pelorus.pelorus_tool(None, name="scroll", arguments={"amount": 3})
    assert result.status is ToolStatus.SUCCESS
    assert client.calls[0][2] == {"name": "scroll", "arguments": {"amount": 3}}


async def test_pelorus_tool_requires_name():
    result = await pelorus.pelorus_tool(None)
    assert result.status is ToolStatus.ERROR


async def test_pelorus_tool_defaults_empty_arguments(monkeypatch):
    client = _install(monkeypatch, post=_FakeResponse(json_body={"failed": False, "text": "ok"}))
    await pelorus.pelorus_tool(None, name="apps")
    assert client.calls[0][2]["arguments"] == {}
