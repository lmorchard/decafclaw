"""Unit tests for the overlay daemon (#2698).

No X11 and no network: the state machine is driven through
``OverlayServer.apply_command`` with a fake renderer, ref resolution is tested
through an injected ``fetch`` callable, and the HTTP surface is exercised once
against a real server on an ephemeral loopback port. The X11 backend itself
needs the deployed container on mandelbrot3 and is verified there, not here.
"""

import importlib.util
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

_THIS_DIR = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("decafclaw_contrib_pelorus_overlay", _THIS_DIR / "overlay.py")
assert _spec is not None and _spec.loader is not None
overlay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(overlay)


class FakeRenderer:
    """Records every render and exposes a condition for expiry tests."""

    name = "fake"

    def __init__(self) -> None:
        # ``overlay`` is loaded via importlib (the skill-loader pattern), so
        # pyright cannot use its classes in type expressions; Any suffices.
        self.renders: list[Any] = []
        self.hidden = 0
        self._cond = threading.Condition()

    def render(self, state: Any) -> None:
        with self._cond:
            self.renders.append(state)
            self._cond.notify_all()

    def hide(self) -> None:
        self.hidden += 1

    def wait_for_renders(self, count: int, timeout: float = 3.0) -> bool:
        """Block until at least ``count`` renders happened (no fixed sleeps)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.renders) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True


def make_server(renderer=None, resolver=None) -> Any:
    return overlay.OverlayServer(("127.0.0.1", 0), renderer or FakeRenderer(), resolver)


def make_outline_fetch(outlines: dict[str, str], calls: list | None = None):
    """A Pelorus fetch fake: window id -> outline text; unknown ids 404-ish."""

    def fetch(path: str) -> str:
        if calls is not None:
            calls.append(path)
        if path == "/api/pelorus/desktop":
            return json.dumps({"wm": True, "windows": [{"id": int(w)} for w in outlines]})
        for wid, outline in outlines.items():
            if path == f"/api/pelorus/window/{wid}/outline":
                return outline
        raise RuntimeError(f"unexpected path {path}")

    return fetch


# ---------------------------------------------------------------------------
# Status pill
# ---------------------------------------------------------------------------


def test_status_command_reaches_renderer():
    server = make_server()
    result = server.apply_command({"status": "steering"})
    assert result["ok"] is True
    assert result["state"]["status"] == "steering"
    assert result["state"]["status_text"] == "Agent steering"
    assert result["state"]["off"] is False
    assert server.renderer.renders[-1].status == "steering"


def test_human_status_text():
    server = make_server()
    result = server.apply_command({"status": "human"})
    assert result["state"]["status_text"] == "Human active"


def test_empty_status_clears_the_pill():
    server = make_server()
    server.apply_command({"status": "steering"})
    result = server.apply_command({"status": ""})
    assert result["state"]["status"] is None
    assert result["state"]["status_text"] == ""


def test_invalid_status_is_rejected_without_rendering():
    server = make_server()
    with pytest.raises(ValueError, match="status"):
        server.apply_command({"status": "purple"})
    assert server.renderer.renders == []


# ---------------------------------------------------------------------------
# Highlight lifecycle
# ---------------------------------------------------------------------------


def test_highlight_at_point_becomes_a_centered_box():
    server = make_server()
    result = server.apply_command({"highlight": {"at": [950, 552]}, "hold_ms": 5000})
    highlight = result["state"]["highlight"]
    assert highlight is not None
    assert highlight["at"] == [950, 552]
    assert highlight["rect"] == [
        950 - overlay.MARKER_W // 2,
        552 - overlay.MARKER_H // 2,
        overlay.MARKER_W,
        overlay.MARKER_H,
    ]
    assert 4000 < highlight["hold_ms"] <= 5000


def test_highlight_expires_after_hold():
    renderer = FakeRenderer()
    server = make_server(renderer=renderer)
    server.apply_command({"highlight": {"at": [10, 20]}, "hold_ms": overlay.HOLD_MS_MIN})
    assert renderer.renders[0].highlight is not None
    # The expiry timer re-renders with the highlight gone; wait on the
    # condition, never on a fixed sleep.
    assert renderer.wait_for_renders(2)
    assert renderer.renders[1].highlight is None


def test_hold_ms_is_clamped():
    server = make_server()
    low = server.apply_command({"highlight": {"at": [1, 1]}, "hold_ms": 1})
    assert 0 < low["state"]["highlight"]["hold_ms"] <= overlay.HOLD_MS_MIN
    high = server.apply_command({"highlight": {"at": [1, 1]}, "hold_ms": 10**9})
    assert 0 < high["state"]["highlight"]["hold_ms"] <= overlay.HOLD_MS_MAX
    default = server.apply_command({"highlight": {"at": [1, 1]}})
    assert 0 < default["state"]["highlight"]["hold_ms"] <= overlay.HOLD_MS_DEFAULT


def test_bad_hold_ms_falls_back_to_default():
    server = make_server()
    result = server.apply_command({"highlight": {"at": [1, 1]}, "hold_ms": "soon"})
    assert 0 < result["state"]["highlight"]["hold_ms"] <= overlay.HOLD_MS_DEFAULT


def test_bad_highlight_shapes_are_rejected():
    server = make_server()
    with pytest.raises(ValueError):
        server.apply_command({"highlight": "e41"})
    with pytest.raises(ValueError):
        server.apply_command({"highlight": {"at": [1]}})
    with pytest.raises(ValueError):
        server.apply_command({"highlight": {}})
    with pytest.raises(ValueError):
        server.apply_command({"highlight": {"at": ["x", "y"]}})


def test_clear_drops_the_highlight_and_cancels_the_timer():
    server = make_server()
    server.apply_command({"highlight": {"at": [5, 5]}, "hold_ms": 5000})
    assert server._timer is not None
    result = server.apply_command({"clear": True})
    assert result["state"]["highlight"] is None
    assert server._timer is None


# ---------------------------------------------------------------------------
# Ref resolution (the daemon's only Pelorus coupling)
# ---------------------------------------------------------------------------


def test_ref_resolves_through_outline_and_caches():
    calls: list = []
    outlines = {"1": 'window 1\nbutton "Close" e9 @10,10\n', "2": 'window 2 "Files"\nbutton "Close" e41 @1354,270\n'}
    resolver = overlay.RefResolver(fetch=make_outline_fetch(outlines, calls))
    server = make_server(resolver=resolver)
    result = server.apply_command({"highlight": {"ref": "e41"}})
    highlight = result["state"]["highlight"]
    assert highlight is not None
    assert highlight["at"] == [1354, 270]
    assert highlight["rect"] == [
        1354 - overlay.MARKER_W // 2,
        270 - overlay.MARKER_H // 2,
        overlay.MARKER_W,
        overlay.MARKER_H,
    ]
    fetched = len(calls)
    server.apply_command({"highlight": {"ref": "e41"}})
    assert len(calls) == fetched, "second resolve within the TTL must not refetch"


def test_ref_resolution_failure_is_open():
    def fetch(path: str) -> str:
        raise ConnectionError("pelorus unreachable")

    resolver = overlay.RefResolver(fetch=fetch)
    server = make_server(resolver=resolver)
    result = server.apply_command({"status": "steering", "highlight": {"ref": "e41"}})
    assert result["ok"] is True
    assert result["state"]["status"] == "steering"
    assert result["state"]["highlight"] is None


def test_ref_without_resolver_still_updates_status():
    server = make_server()
    result = server.apply_command({"status": "human", "highlight": {"ref": "e41"}})
    assert result["state"]["status"] == "human"
    assert result["state"]["highlight"] is None


def test_outline_ref_must_be_a_word():
    # "e411" must not match a lookup for "e41".
    outlines = {"1": 'button "e411" @7,7\n'}
    resolver = overlay.RefResolver(fetch=make_outline_fetch(outlines))
    server = make_server(resolver=resolver)
    result = server.apply_command({"highlight": {"ref": "e41"}})
    assert result["state"]["highlight"] is None


# ---------------------------------------------------------------------------
# Off semantics — disabling must not depend on the overlay itself
# ---------------------------------------------------------------------------


def test_off_hides_without_touching_render_path():
    renderer = FakeRenderer()
    server = make_server(renderer=renderer)
    result = server.apply_command({"off": True})
    assert result["state"]["off"] is True
    assert renderer.hidden == 1
    assert renderer.renders == [], "off must hide, not render"


def test_next_command_re_enables_after_off():
    renderer = FakeRenderer()
    server = make_server(renderer=renderer)
    server.apply_command({"off": True})
    result = server.apply_command({"status": "steering"})
    assert result["state"]["off"] is False
    assert result["state"]["status"] == "steering"
    assert renderer.renders[-1].status == "steering"


def test_off_drops_pending_highlight():
    server = make_server()
    server.apply_command({"highlight": {"at": [3, 3]}, "hold_ms": 5000})
    server.apply_command({"off": True})
    assert server._timer is None


# ---------------------------------------------------------------------------
# HTTP surface (real server, loopback only)
# ---------------------------------------------------------------------------


def test_http_post_get_and_errors():
    server = make_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with httpx.Client(timeout=5.0) as client:
            ok = client.post(base + "/overlay", json={"status": "steering", "highlight": {"at": [10, 20]}})
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["state"]["status"] == "steering"
            assert body["state"]["highlight"]["at"] == [10, 20]
            assert body["renderer"] == "fake"

            state = client.get(base + "/overlay")
            assert state.status_code == 200
            assert state.json()["state"]["status"] == "steering"

            bad_json = client.post(base + "/overlay", content=b"not json")
            assert bad_json.status_code == 400
            assert bad_json.json()["ok"] is False

            bad_status = client.post(base + "/overlay", json={"status": "nope"})
            assert bad_status.status_code == 400
            assert "status" in bad_status.json()["error"]

            missing = client.get(base + "/nope")
            assert missing.status_code == 404
    finally:
        server.shutdown()
        server.close()


# ---------------------------------------------------------------------------
# Renderer factory
# ---------------------------------------------------------------------------


def test_make_renderer_headless_flag():
    renderer = overlay.make_renderer(headless=True)
    assert isinstance(renderer, overlay.HeadlessRenderer)


def test_make_renderer_falls_back_when_x11_missing():
    # python-xlib is not a project dependency, so the X11 backend cannot be
    # built here; the factory must degrade instead of raising.
    renderer = overlay.make_renderer(headless=False)
    assert isinstance(renderer, overlay.HeadlessRenderer)


def test_headless_renderer_logs_without_raising():
    renderer = overlay.HeadlessRenderer()
    server_state = overlay.OverlayState(status="steering", highlight=overlay.Highlight(x=0, y=0, w=10, h=10))
    renderer.render(server_state)
    renderer.hide()
