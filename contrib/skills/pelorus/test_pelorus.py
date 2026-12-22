"""Unit tests for the pelorus contrib skill.

No network: every test swaps ``tools._client`` for a fake returning canned
Pelorus responses, so these run in CI without a live desktop.

Argument names are asserted against the **live** ``GET /api/pelorus/tools``
schema. An earlier revision of this file passed while the tools sent wrong names
(``key`` instead of ``keys``, ``window_id`` instead of ``window``+``action``),
because it asserted against the author's assumption rather than the API. The
names below were dumped from the running container on 2026-12-19; if Pelorus
changes them, these tests should fail.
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

# A 1x1 PNG: enough to prove the media path decodes and labels real image bytes.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

# The live schema, pinned. Each tuple is (tool, required args, all args).
LIVE_SCHEMA = {
    "look": (["window"], ["window"]),
    "click": ([], ["at", "button", "count", "ref"]),
    "type": (["text"], ["enter", "ref", "replace", "text"]),
    "key": (["keys"], ["keys"]),
    "scroll": (["direction"], ["amount", "at", "direction", "ref"]),
    "drag": ([], ["from", "from_ref", "to", "to_ref"]),
    "window": (["action", "window"], ["action", "window"]),
    "launch": (["app"], ["app"]),
    "apps": (["action"], ["action", "app"]),
    "shell": (["command"], ["command", "timeout"]),
    "screenshot": ([], ["window"]),
    "wait": (["seconds"], ["seconds"]),
}

# Wire-required names the tool always supplies from its own Python default, so
# the agent schema need not mark them required.
TOOL_FILLED_DEFAULTS = {"window": frozenset({"action"})}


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


class _FakeOverlayClient:
    """Stand-in for the overlay daemon client: records POSTs, succeeds or
    raises on demand. Installed for every test by the autouse fixture below,
    so no test can reach the real overlay endpoint on the LAN."""

    def __init__(self, *, fail: Exception | None = None, response=None) -> None:
        self.calls: list[tuple[str, dict | None]] = []
        self._fail = fail
        self._response = response if response is not None else _FakeResponse(json_body={"ok": True, "state": {}})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, path, json=None):
        self.calls.append((path, json))
        if self._fail is not None:
            raise self._fail
        return self._response


@pytest.fixture(autouse=True)
def overlay_client(monkeypatch):
    """Keep overlay annotation off the network in every test, and reset the
    off-flag between tests (``pelorus_overlay(off=True)`` sets module state)."""
    client = _FakeOverlayClient()
    monkeypatch.setattr(pelorus, "_overlay_client", lambda timeout=None: client)
    monkeypatch.setattr(pelorus, "_overlay_disabled", False)
    return client


def _ok(text="Done.", **extra):
    body = {"failed": False, "text": text}
    body.update(extra)
    return _FakeResponse(json_body=body)


# ---------------------------------------------------------------------------
# Registration and configuration
# ---------------------------------------------------------------------------


def test_tools_and_definitions_agree():
    tools, definitions = pelorus.get_tools(None)
    names = sorted(tools)
    defined = sorted(d["function"]["name"] for d in definitions)
    assert names == defined
    assert len(names) == 14
    for definition in definitions:
        assert definition["type"] == "function"
        assert definition["function"]["description"]
        assert definition["function"]["parameters"]["type"] == "object"


def test_definition_args_match_the_live_api():
    """Guard against the class of bug that slipped through the first revision."""
    _, definitions = pelorus.get_tools(None)
    for definition in definitions:
        fn = definition["function"]["name"]
        short = fn.removeprefix("pelorus_")
        if short in ("tool", "overlay"):
            # Neither is a Pelorus wire tool: `tool` is the escape hatch and
            # `overlay` talks to the separate overlay daemon (decafclaw #2698).
            continue
        params = definition["function"]["parameters"]
        props = params.get("properties") or {}
        if short == "desktop":
            assert props == {}
            continue
        assert short in LIVE_SCHEMA, f"unexpected tool {short}"
        required, allowed = LIVE_SCHEMA[short]
        # Agent-facing names differ from the wire name only where the tool
        # wraps a REST route (look, screenshot) or renames for clarity.
        if short in ("look", "screenshot", "window"):
            wire_to_agent = {"window": "window_id"}
        elif short == "drag":
            # The wire field is ``from``; the agent names it ``from_at`` so it
            # pairs with ``from_ref`` and cannot be confused with a reference.
            wire_to_agent = {"from": "from_at", "to": "to_at"}
        else:
            wire_to_agent = {}
        agent_props = set(props)
        for name in allowed:
            assert wire_to_agent.get(name, name) in agent_props, f"{short} missing {name}"
        for name in required:
            if name in TOOL_FILLED_DEFAULTS.get(short, frozenset()):
                # The tool supplies this wire field from its own Python default,
                # so the live API still receives it when the agent omits it.
                assert wire_to_agent.get(name, name) in agent_props, (
                    f"{short}: {name} is a tool-supplied default and must still be a property"
                )
                continue
            mapped = wire_to_agent.get(name, name)
            assert mapped in (params.get("required") or []), f"{short}: {name} should be required"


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


async def test_look_uses_window_in_the_path(monkeypatch):
    client = _install(monkeypatch, get=_FakeResponse(text="x @1,2"))
    await pelorus.pelorus_look(None, window_id=7)
    assert client.calls[0][:2] == ("GET", "/api/pelorus/window/7/outline")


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
# Acting — each asserts the exact wire argument name
# ---------------------------------------------------------------------------


async def test_click_prefers_ref(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    result = await pelorus.pelorus_click(None, ref="e41")
    assert result.status is ToolStatus.SUCCESS
    method, path, body = client.calls[0]
    assert (method, path) == ("POST", "/api/pelorus/tool")
    assert body["name"] == "click"
    assert body["arguments"]["ref"] == "e41"
    assert "at" not in body["arguments"]


async def test_click_accepts_point(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_click(None, at=[100, 200])
    assert client.calls[0][2]["arguments"]["at"] == [100, 200]


async def test_click_requires_ref_or_point():
    result = await pelorus.pelorus_click(None)
    assert result.status is ToolStatus.ERROR
    assert "ref or at" in result.text


async def test_type_requires_text():
    result = await pelorus.pelorus_type(None)
    assert result.status is ToolStatus.ERROR


async def test_type_sends_live_argument_names(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_type(None, text="hello", ref="e7", enter=True, replace=True)
    arguments = client.calls[0][2]["arguments"]
    assert arguments == {"text": "hello", "enter": True, "replace": True, "ref": "e7"}


async def test_key_sends_keys_not_key(monkeypatch):
    """The live schema calls this `keys`. Sending `key` was the original bug."""
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_key(None, keys="ctrl+a")
    arguments = client.calls[0][2]["arguments"]
    assert arguments == {"keys": "ctrl+a"}
    assert "key" not in arguments


async def test_key_requires_keys():
    result = await pelorus.pelorus_key(None)
    assert result.status is ToolStatus.ERROR


async def test_scroll_sends_direction_and_amount(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_scroll(None, direction="up", amount=5, ref="e2")
    assert client.calls[0][2]["arguments"] == {"direction": "up", "amount": 5, "ref": "e2"}


async def test_scroll_rejects_bad_direction():
    result = await pelorus.pelorus_scroll(None, direction="sideways")
    assert result.status is ToolStatus.ERROR


async def test_drag_sends_from_ref_and_to_ref(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_drag(None, from_ref="e1", to_ref="e2")
    assert client.calls[0][2]["arguments"] == {"from_ref": "e1", "to_ref": "e2"}


async def test_drag_sends_points(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_drag(None, from_at=[1, 2], to_at=[3, 4])
    assert client.calls[0][2]["arguments"] == {"from": [1, 2], "to": [3, 4]}


async def test_drag_requires_both_ends():
    result = await pelorus.pelorus_drag(None, from_ref="e1")
    assert result.status is ToolStatus.ERROR


async def test_window_sends_action_and_window(monkeypatch):
    """The live tool is `window` with `action` + `window`, not a REST verb path."""
    client = _install(monkeypatch, post=_ok())
    result = await pelorus.pelorus_window(None, window_id=3, action="maximize")
    assert result.status is ToolStatus.SUCCESS
    method, path, body = client.calls[0]
    assert (method, path) == ("POST", "/api/pelorus/tool")
    assert body["name"] == "window"
    assert body["arguments"] == {"action": "maximize", "window": 3}


async def test_window_rejects_unknown_action():
    result = await pelorus.pelorus_window(None, window_id=1, action="explode")
    assert result.status is ToolStatus.ERROR
    assert "action must be one of" in result.text


async def test_wait_sends_seconds(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_wait(None, seconds=2.5)
    assert client.calls[0][2]["arguments"] == {"seconds": 2.5}


async def test_wait_caps_at_thirty_seconds():
    result = await pelorus.pelorus_wait(None, seconds=60)
    assert result.status is ToolStatus.ERROR


async def test_apps_rejects_list_action():
    """`apps` takes search/install/update/remove/status — `list` is not valid."""
    result = await pelorus.pelorus_apps(None, action="list")
    assert result.status is ToolStatus.ERROR
    assert "search" in result.text


async def test_apps_search_passes_words(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_apps(None, action="search", app="gimp")
    assert client.calls[0][2]["arguments"] == {"action": "search", "app": "gimp"}


async def test_launch_requires_app():
    result = await pelorus.pelorus_launch(None)
    assert result.status is ToolStatus.ERROR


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


async def test_screenshot_window_uses_live_argument(monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_screenshot(None, window_id=4)
    assert client.calls[0][2]["arguments"] == {"window": 4}


async def test_screenshot_without_image_has_no_media(monkeypatch):
    _install(monkeypatch, post=_ok("The screen."))
    result = await pelorus.pelorus_screenshot(None)
    assert result.media == []
    assert result.text == "The screen."


async def test_screenshot_undecodable_image_is_skipped(monkeypatch):
    _install(monkeypatch, post=_ok("x", image="!!!!"))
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


# ---------------------------------------------------------------------------
# Escape hatch
# ---------------------------------------------------------------------------


async def test_pelorus_tool_passes_name_and_arguments(monkeypatch):
    client = _install(monkeypatch, post=_ok("scrolled"))
    result = await pelorus.pelorus_tool(None, name="scroll", arguments={"amount": 3})
    assert result.status is ToolStatus.SUCCESS
    assert client.calls[0][2] == {"name": "scroll", "arguments": {"amount": 3}}


async def test_pelorus_tool_requires_name():
    result = await pelorus.pelorus_tool(None)
    assert result.status is ToolStatus.ERROR


async def test_pelorus_tool_defaults_empty_arguments(monkeypatch):
    client = _install(monkeypatch, post=_ok("ok"))
    await pelorus.pelorus_tool(None, name="apps")
    assert client.calls[0][2]["arguments"] == {}


# ---------------------------------------------------------------------------
# Status overlay (#2698): pelorus_overlay tool + best-effort auto-annotation
# ---------------------------------------------------------------------------


def test_overlay_url_defaults_and_env(monkeypatch):
    monkeypatch.delenv("PELORUS_OVERLAY_URL", raising=False)
    assert pelorus._overlay_url() == pelorus.DEFAULT_OVERLAY_URL
    monkeypatch.setenv("PELORUS_OVERLAY_URL", "http://host:13084/")
    assert pelorus._overlay_url() == "http://host:13084"


async def test_overlay_tool_sends_status_and_ref_highlight(overlay_client):
    result = await pelorus.pelorus_overlay(None, status="steering", highlight_ref="e41", hold_ms=1200)
    assert result.status is ToolStatus.SUCCESS
    path, body = overlay_client.calls[0]
    assert path == "/overlay"
    assert body["status"] == "steering"
    assert body["highlight"] == {"ref": "e41"}
    assert body["hold_ms"] == 1200
    assert body["off"] is False
    assert "steering" in result.text


async def test_overlay_tool_sends_point_highlight(overlay_client):
    result = await pelorus.pelorus_overlay(None, highlight_at=[950, 552], label="opening")
    _, body = overlay_client.calls[0]
    assert body["highlight"] == {"at": [950, 552]}
    assert body["label"] == "opening"
    assert result.status is ToolStatus.SUCCESS


async def test_overlay_tool_off_disables_and_suppresses_annotation(overlay_client):
    result = await pelorus.pelorus_overlay(None, off=True)
    assert result.status is ToolStatus.SUCCESS
    assert overlay_client.calls[0][1]["off"] is True
    assert pelorus._overlay_disabled is True

    # While off, acting tools must not annotate — off has to mean off.
    await pelorus.pelorus_click(None, ref="e41")
    assert len(overlay_client.calls) == 1

    # An explicit overlay call re-enables.
    await pelorus.pelorus_overlay(None, status="human")
    await pelorus.pelorus_click(None, ref="e41")
    assert len(overlay_client.calls) == 3
    assert overlay_client.calls[2][1]["status"] == "steering"


async def test_overlay_tool_rejects_bad_status(overlay_client):
    result = await pelorus.pelorus_overlay(None, status="purple")
    assert result.status is ToolStatus.ERROR
    assert "status" in result.text
    assert overlay_client.calls == []


async def test_overlay_tool_needs_something_to_do(overlay_client):
    result = await pelorus.pelorus_overlay(None)
    assert result.status is ToolStatus.ERROR
    assert "needs status" in result.text
    assert overlay_client.calls == []


async def test_overlay_tool_transport_error(monkeypatch, overlay_client):
    monkeypatch.setattr(
        pelorus, "_overlay_client", lambda timeout=None: _FakeOverlayClient(fail=httpx.ConnectError("refused"))
    )
    result = await pelorus.pelorus_overlay(None, status="steering")
    assert result.status is ToolStatus.ERROR
    assert "overlay" in result.text


async def test_overlay_tool_reports_daemon_rejection(monkeypatch, overlay_client):
    response = _FakeResponse(status_code=400, json_body={"ok": False, "error": "status must be one of steering, human"})
    monkeypatch.setattr(pelorus, "_overlay_client", lambda timeout=None: _FakeOverlayClient(response=response))
    result = await pelorus.pelorus_overlay(None, status="steering")
    assert result.status is ToolStatus.ERROR
    assert "status must be one of" in result.text


async def test_click_annotates_target_before_acting(overlay_client, monkeypatch):
    client = _install(monkeypatch, post=_ok())
    result = await pelorus.pelorus_click(None, ref="e41")
    assert result.status is ToolStatus.SUCCESS
    # The annotation went to the overlay, and the click still went to Pelorus.
    assert overlay_client.calls[0][0] == "/overlay"
    assert overlay_client.calls[0][1] == {"status": "steering", "highlight": {"ref": "e41"}}
    assert client.calls[0][2]["arguments"]["ref"] == "e41"


async def test_click_fail_open_when_overlay_is_down(monkeypatch):
    monkeypatch.setattr(
        pelorus, "_overlay_client", lambda timeout=None: _FakeOverlayClient(fail=httpx.ConnectError("refused"))
    )
    client = _install(monkeypatch, post=_ok())
    result = await pelorus.pelorus_click(None, ref="e41")
    assert result.status is ToolStatus.SUCCESS
    assert client.calls[0][2]["name"] == "click"


async def test_click_point_annotation(overlay_client, monkeypatch):
    _install(monkeypatch, post=_ok())
    result = await pelorus.pelorus_click(None, at=[100, 200])
    assert result.status is ToolStatus.SUCCESS
    assert overlay_client.calls[0][1]["highlight"] == {"at": [100, 200]}


async def test_look_annotates_focused_control(overlay_client, monkeypatch):
    outline = 'window 1 "Terminal"\nbutton "Close" @1354,270\n  terminal "T" ="$ " [focused] @950,552\n'
    _install(monkeypatch, get=_FakeResponse(text=outline))
    result = await pelorus.pelorus_look(None, window_id=1)
    assert result.status is ToolStatus.SUCCESS
    assert "@950,552" in result.text
    assert overlay_client.calls[0][1]["highlight"] == {"at": [950, 552]}


async def test_look_without_focused_control_does_not_annotate(overlay_client, monkeypatch):
    _install(monkeypatch, get=_FakeResponse(text='window 1 "Terminal"\nbutton "Close" @1354,270\n'))
    result = await pelorus.pelorus_look(None, window_id=1)
    assert result.status is ToolStatus.SUCCESS
    assert overlay_client.calls == []


async def test_scroll_and_drag_annotate_their_targets(overlay_client, monkeypatch):
    client = _install(monkeypatch, post=_ok())
    await pelorus.pelorus_scroll(None, direction="down", ref="e2")
    await pelorus.pelorus_drag(None, from_ref="e1", to_at=[3, 4])
    assert overlay_client.calls[0][1]["highlight"] == {"ref": "e2"}
    assert overlay_client.calls[1][1]["highlight"] == {"ref": "e1"}
    assert client.calls[0][2]["arguments"]["ref"] == "e2"
    assert client.calls[1][2]["arguments"]["from_ref"] == "e1"


async def test_type_annotates_only_with_ref(overlay_client, monkeypatch):
    _install(monkeypatch, post=_ok())
    await pelorus.pelorus_type(None, text="hello")
    assert overlay_client.calls == []
    await pelorus.pelorus_type(None, text="hello", ref="e7")
    assert overlay_client.calls[0][1]["highlight"] == {"ref": "e7"}
    assert overlay_client.calls[0][1]["status"] == "steering"
