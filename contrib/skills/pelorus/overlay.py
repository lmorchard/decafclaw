"""Click-through X11 status overlay for the webtop desktop (decafclaw #2698).

A small always-on-top overlay that gives a person watching the shared desktop
shared situational awareness about what the agent is doing:

- a status pill — "Agent steering" vs "Human active" — so the person knows
  who is driving before anything happens;
- a brief highlight box on the control the agent is about to act on.

The overlay never takes input. Every window is an override-redirect window
shaped to an empty XShape input region, so clicks and keystrokes pass
straight through to the desktop underneath (success condition: a person can
click and type while the overlay is up). And it never depends on itself to
be turned off: ``POST /overlay {"off": true}`` hides it without touching the
overlay's rendering path, and SIGTERM/SIGINT do the same on the way out.

Run it inside the webtop container (or anywhere with an X display):

    python3 overlay.py [--host 0.0.0.0] [--port 13084]

Environment:

    OVERLAY_HOST            bind address, default 0.0.0.0
    OVERLAY_PORT            bind port, default 13084
    OVERLAY_HEADLESS        1 -> never open X windows (log-only mode)
    OVERLAY_PELORUS_URL     Pelorus base used to resolve highlight refs,
                            default https://localhost:13083
    OVERLAY_PELORUS_TIMEOUT per-request Pelorus timeout, default 2.0
    OVERLAY_RESOLVE_TTL     ref-resolution cache seconds, default 5.0

Optional rendering dependencies, checked at startup, degrading in order:

- ``python-xlib`` plus a reachable ``DISPLAY``: real X11 overlay windows.
  If the X server lacks the SHAPE extension the renderer refuses to run —
  an overlay that cannot be made click-through is worse than none — and the
  factory falls back to headless.
- neither: headless mode. The HTTP API still works and every state change
  is logged, so the daemon stays testable and dry-runnable anywhere.

Wire protocol (what the DecafClaw pelorus skill POSTs to it):

    POST /overlay
      {"status": "steering"|"human"|null,
       "highlight": {"ref": "e41"} | {"at": [x, y]} | absent,
       "label": "text",          # optional chip drawn with the highlight
       "hold_ms": 1500,          # highlight lifetime, clamped to 100..30000
       "off": false,             # hide everything until the next command
       "clear": false}           # drop the current highlight now
    -> 200 {"ok": true, "state": {...}, "renderer": "x11"|"headless"}
    -> 400 {"ok": false, "error": "..."}

    GET /overlay -> {"ok": true, "state": {...}, "renderer": "..."}

Highlight refs are resolved against Pelorus, the same API the skill uses:
the resolver walks open windows' outlines for the ref token and the ``@x,y``
point on its line. Resolution is cached briefly and fails open — if Pelorus
cannot be reached the status pill still updates and no box is drawn.

Live-desktop behavior (marker visible within ~1s, click-through under a real
session, off-switch robustness) cannot be verified from this repo alone; it
needs the deployed container on mandelbrot3. Everything else here is covered
by ``test_overlay.py``.
"""

import argparse
import importlib
import json
import logging
import os
import re
import signal
import ssl
import threading
import time
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

log = logging.getLogger("pelorus.overlay")

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 13084
DEFAULT_PELORUS_URL = "https://localhost:13083"
DEFAULT_PELORUS_TIMEOUT = 2.0
DEFAULT_RESOLVE_TTL = 5.0

HOLD_MS_DEFAULT = 1500
HOLD_MS_MIN = 100
HOLD_MS_MAX = 30000

# A point highlight becomes a box of this size centered on the point; a ref
# that resolves to geometry would use the geometry instead (future work —
# outlines carry points, not rects).
MARKER_W = 160
MARKER_H = 100

BORDER = 3  # thickness of the highlight box's four strips
PILL_MARGIN = 16
MAX_BODY = 64 * 1024

STATUS_TEXT = {"steering": "Agent steering", "human": "Human active"}

# 0..1 RGB triples, allocated against the default colormap.
_ACCENT_RGB = {"steering": (0.13, 0.77, 0.37), "human": (0.96, 0.62, 0.04)}
_HIGHLIGHT_RGB = (0.13, 0.83, 0.93)
_PILL_BG_RGB = (0.10, 0.11, 0.13)

_CHIP_FALLBACK_SIZE = (260, 38)  # pill size when PIL cannot render text
_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

_POINT_RE = re.compile(r"@\s*(\d+)\s*,\s*(\d+)")


class OverlayUnavailableError(RuntimeError):
    """The X11 renderer cannot be built (no python-xlib, no DISPLAY, no SHAPE)."""


@dataclass
class Highlight:
    """A highlight box with a monotonic deadline."""

    x: int
    y: int
    w: int
    h: int
    label: str = ""
    until: float = 0.0
    token: int = 0

    def snapshot(self) -> dict:
        return {
            "at": [self.x + self.w // 2, self.y + self.h // 2],
            "rect": [self.x, self.y, self.w, self.h],
            "label": self.label,
            "hold_ms": max(0, int((self.until - time.monotonic()) * 1000)),
        }


@dataclass
class OverlayState:
    status: str | None = None
    highlight: Highlight | None = None
    off: bool = False

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "status_text": STATUS_TEXT.get(self.status or "", ""),
            "off": self.off,
            "highlight": self.highlight.snapshot() if self.highlight else None,
        }


def _point_for_ref_in_outline(outline: str, ref: str) -> tuple[int, int] | None:
    """Find the ``@x,y`` point on the outline line carrying ``ref``."""
    token = re.escape(ref)
    for line in outline.splitlines():
        if not re.search(rf"\b{token}\b", line):
            continue
        points = _POINT_RE.findall(line)
        if points:
            x, y = points[-1]
            return int(x), int(y)
    return None


class RefResolver:
    """Resolve a control ref like ``e41`` to a screen box via Pelorus.

    Walks the open windows' outlines (the text form the skill documents: each
    line carries the ref and an ``@x,y`` point). Results are cached for
    ``ttl`` seconds; failures return None rather than raising, so an
    unreachable Pelorus degrades to "pill updates, no box".
    """

    def __init__(
        self,
        pelorus_url: str = DEFAULT_PELORUS_URL,
        timeout: float = DEFAULT_PELORUS_TIMEOUT,
        ttl: float = DEFAULT_RESOLVE_TTL,
        fetch: Callable[[str], str] | None = None,
    ) -> None:
        self.pelorus_url = pelorus_url.rstrip("/")
        self.timeout = timeout
        self.ttl = ttl
        self._fetch = fetch or self._http_get
        self._cache: dict[str, tuple[list[int] | None, float]] = {}
        self._lock = threading.Lock()

    def _http_get(self, path: str) -> str:
        url = self.pelorus_url + path
        if url.startswith("https://"):
            # Same stance as the skill client: LAN-only endpoint, self-signed
            # certificate, so verification is off by design.
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(url, timeout=self.timeout, context=context) as resp:
                return resp.read().decode("utf-8", "replace")
        with urllib.request.urlopen(url, timeout=self.timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    def resolve(self, ref: str) -> list[int] | None:
        """Return ``[x, y, w, h]`` for ``ref``, or None. Cached for ttl seconds."""
        if not ref:
            return None
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(ref)
            if hit is not None and hit[1] > now:
                return hit[0]
        box = self._resolve_uncached(ref)
        with self._lock:
            self._cache[ref] = (box, now + self.ttl)
        return box

    def _resolve_uncached(self, ref: str) -> list[int] | None:
        try:
            desktop = json.loads(self._fetch("/api/pelorus/desktop"))
        except Exception as exc:
            log.debug("ref %s: desktop fetch failed: %s", ref, exc)
            return None
        windows = desktop.get("windows") or [] if isinstance(desktop, dict) else []
        for window in windows:
            wid = window.get("id") if isinstance(window, dict) else None
            if wid is None:
                continue
            try:
                outline = self._fetch(f"/api/pelorus/window/{wid}/outline")
            except Exception as exc:
                log.debug("ref %s: outline fetch for window %s failed: %s", ref, wid, exc)
                continue
            point = _point_for_ref_in_outline(outline, ref)
            if point:
                x, y = point
                return [x - MARKER_W // 2, y - MARKER_H // 2, MARKER_W, MARKER_H]
        return None


class HeadlessRenderer:
    """Logs what would be drawn. Used when X11 is unavailable, or on purpose."""

    name = "headless"

    def render(self, state: OverlayState) -> None:
        if state.off:
            log.info("overlay: hidden (off)")
            return
        parts = [f"pill={state.status or '-'}"]
        parts.append(f"highlight={state.highlight.snapshot() if state.highlight else '-'}")
        log.info("overlay render: %s", " ".join(parts))

    def hide(self) -> None:
        log.info("overlay: hidden")


class X11Renderer:
    """Override-redirect, click-through X11 windows: a pill and four strips.

    Every window is created override-redirect (bypasses the window manager,
    so it stays above normal windows without ever taking focus) and shaped to
    an empty input region, so it never receives clicks or keys. The highlight
    box is four thin solid strips around the target rect — a hollow box that
    needs no compositor and never covers the control's own contents.

    Any X11 failure mid-session degrades the renderer to a no-op (with one
    warning) rather than taking the daemon down: the overlay is situational
    awareness, never a gate on the desktop.
    """

    name = "x11"

    def __init__(self) -> None:
        try:
            self._X = importlib.import_module("Xlib.X")
            self._shape = importlib.import_module("Xlib.ext.shape")
            display_mod = importlib.import_module("Xlib.display")
            self._d = display_mod.Display()
        except Exception as exc:
            raise OverlayUnavailableError(f"python-xlib/DISPLAY unavailable: {exc}") from exc
        self._screen = self._d.screen()
        self._root = self._screen.root
        self._cmap = self._screen.default_colormap
        # SHAPE support is a hard requirement: an overlay that cannot be made
        # click-through would block the very clicks it describes.
        probe = self._root.create_window(0, 0, 1, 1, 0, 24, override_redirect=True)
        if not hasattr(probe, "shape_rectangles"):
            probe.destroy()
            raise OverlayUnavailableError("X server lacks the SHAPE extension; refusing a non-click-through overlay")
        probe.destroy()
        self._white = self._pixel(1.0, 1.0, 1.0)  # plane mask for put_pil_image
        self._dark = self._pixel(*_PILL_BG_RGB)
        self._highlight_pixel = self._pixel(*_HIGHLIGHT_RGB)
        self._accents = {name: self._pixel(*rgb) for name, rgb in _ACCENT_RGB.items()}
        self._chips: dict[str, dict] = {}  # "pill" / "label" -> window state
        self._strips: list | None = None
        self._font_obj: Any = None
        self._broken = False

    # -- primitives ---------------------------------------------------------

    def _pixel(self, r: float, g: float, b: float) -> int:
        reply = self._cmap.alloc_color(r, g, b)
        return int(reply.pixel)

    def _click_through(self, window) -> None:
        # Empty input region => the window never sees clicks or keys.
        window.shape_rectangles(self._shape.SO.Set, self._shape.SK.Input, self._X.Above, 0, 0, [(0, 0, 0, 0)])

    def _font(self, ImageFont):
        if self._font_obj is None:
            for path in _FONT_PATHS:
                try:
                    self._font_obj = ImageFont.truetype(path, 15)
                    break
                except Exception:
                    continue
            else:
                self._font_obj = ImageFont.load_default()
        return self._font_obj

    def _text_image(self, text: str, accent: int):
        """Rasterize the pill text with PIL, or None when PIL is unavailable."""
        try:
            Image = importlib.import_module("PIL.Image")
            ImageDraw = importlib.import_module("PIL.ImageDraw")
            ImageFont = importlib.import_module("PIL.ImageFont")
        except ImportError:
            return None
        try:
            font = self._font(ImageFont)
            probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
            bbox = probe.textbbox((0, 0), text, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            pad_x, pad_y, dot = 14, 8, 10
            width = tw + 2 * pad_x + dot + 8
            height = th + 2 * pad_y
            image = Image.new("RGB", (width, height), tuple(int(c * 255) for c in _PILL_BG_RGB))
            draw = ImageDraw.Draw(image)
            hex_accent = f"#{accent & 0xFFFFFF:06x}"
            try:
                draw.rounded_rectangle([0, 0, width - 1, height - 1], radius=height // 2, outline=hex_accent, width=2)
            except (AttributeError, TypeError):
                draw.rectangle([1, 1, width - 2, height - 2], outline=hex_accent, width=2)
            cy = height // 2
            draw.ellipse([pad_x - dot // 2, cy - dot // 2, pad_x + dot // 2, cy + dot // 2], fill=hex_accent)
            draw.text((pad_x + dot + 6, (height - th) // 2 - bbox[1]), text, font=font, fill=(255, 255, 255))
            return image
        except Exception as exc:
            log.debug("PIL text rendering failed: %s", exc)
            return None

    # -- windows -------------------------------------------------------------

    def _show_chip(
        self, key: str, text: str, accent: int, place: Callable[[int, int], tuple[int, int]] | None = None
    ) -> None:
        image = self._text_image(text, accent)
        if image is None:
            if key == "label":
                self._hide_chip(key)  # no text rendering: drop the label, keep the pill
                return
            width, height = _CHIP_FALLBACK_SIZE
        else:
            width, height = image.size
        if place is None:
            x = max(self._screen.width_in_pixels - width - PILL_MARGIN, 0)
            y = PILL_MARGIN
        else:
            x, y = place(width, height)
        chip = self._chips.get(key)
        if chip is None or chip["text"] != text or chip["accent"] != accent or chip["size"] != (width, height):
            if chip is not None:
                chip["window"].destroy()
            # With PIL the whole pill is one opaque image; without it the
            # window's own background plus an accent border stand in.
            window = self._root.create_window(
                x,
                y,
                width,
                height,
                0 if image is not None else 2,
                24,
                override_redirect=True,
                background_pixel=self._dark,
                border_pixel=0 if image is not None else accent,
            )
            self._click_through(window)
            gc = window.create_gc(foreground=self._white)
            if image is not None:
                window.put_pil_image(gc, 0, 0, image)
            chip = {"window": window, "gc": gc, "text": text, "accent": accent, "size": (width, height)}
            self._chips[key] = chip
        else:
            chip["window"].configure(x=x, y=y)
        chip["window"].raise_window()
        chip["window"].map()

    def _hide_chip(self, key: str) -> None:
        chip = self._chips.pop(key, None)
        if chip is not None:
            chip["window"].unmap()

    def _ensure_strips(self) -> None:
        if self._strips is not None:
            return
        strips = []
        for _ in range(4):
            window = self._root.create_window(
                0, 0, 1, 1, 0, 24, override_redirect=True, background_pixel=self._highlight_pixel
            )
            self._click_through(window)
            strips.append(window)
        self._strips = strips

    def _show_box(self, hl: Highlight) -> None:
        self._ensure_strips()
        w = max(hl.w, 2 * BORDER + 2)
        h = max(hl.h, 2 * BORDER + 2)
        rects = [
            (hl.x, hl.y, w, BORDER),  # top
            (hl.x, hl.y + h - BORDER, w, BORDER),  # bottom
            (hl.x, hl.y, BORDER, h),  # left
            (hl.x + w - BORDER, hl.y, BORDER, h),  # right
        ]
        assert self._strips is not None
        for window, (rx, ry, rw, rh) in zip(self._strips, rects):
            window.configure(x=rx, y=ry, width=max(rw, 1), height=max(rh, 1))
            window.raise_window()
            window.map()

    def _hide_box(self) -> None:
        if self._strips is None:
            return
        for window in self._strips:
            window.unmap()

    # -- rendering -----------------------------------------------------------

    def render(self, state: OverlayState) -> None:
        if self._broken:
            return
        try:
            self._render(state)
        except Exception as exc:
            log.warning("X11 render failed; overlay degrades to headless: %s", exc)
            self._broken = True

    def _render(self, state: OverlayState) -> None:
        if state.off or not state.status:
            self._hide_chip("pill")
        else:
            accent = self._accents.get(state.status or "", self._white)
            self._show_chip("pill", STATUS_TEXT.get(state.status or "", state.status or ""), accent)
        hl = None if state.off else state.highlight
        if hl is None:
            self._hide_box()
            self._hide_chip("label")
            return
        self._show_box(hl)
        if hl.label:
            accent = self._accents.get(state.status or "", self._highlight_pixel)
            self._show_chip(
                "label",
                hl.label,
                accent,
                place=lambda w, h: (hl.x, hl.y - h - 4 if hl.y - h - 4 >= 0 else hl.y + 4),
            )
        else:
            self._hide_chip("label")

    def hide(self) -> None:
        if self._broken:
            return
        try:
            for key in list(self._chips):
                self._hide_chip(key)
            self._hide_box()
        except Exception as exc:
            log.warning("X11 hide failed: %s", exc)
            self._broken = True


def make_renderer(headless: bool = False):
    """Build the best renderer available, degrading X11 -> headless."""
    if not headless:
        try:
            return X11Renderer()
        except OverlayUnavailableError as exc:
            log.warning("X11 overlay unavailable (%s); running headless", exc)
    return HeadlessRenderer()


def _clamp_hold_ms(value: Any) -> int:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        ms = HOLD_MS_DEFAULT
    return max(HOLD_MS_MIN, min(HOLD_MS_MAX, ms))


class OverlayServer(ThreadingHTTPServer):
    """The overlay's state machine and HTTP surface.

    ``apply_command`` holds all state transitions behind a lock and is the
    seam tests drive directly; the HTTP handler is a thin shell around it.
    """

    def __init__(self, addr, renderer, resolver: RefResolver | None = None) -> None:
        super().__init__(addr, _OverlayHandler)
        self.renderer = renderer
        self.resolver = resolver
        self._state = OverlayState()
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._token = 0

    # -- state machine -------------------------------------------------------

    def apply_command(self, cmd: dict) -> dict:
        """Apply one command; returns the HTTP response body.

        Raises ``ValueError`` for malformed commands (mapped to HTTP 400).
        """
        if not isinstance(cmd, dict):
            raise ValueError("command must be a JSON object")
        with self._lock:
            if cmd.get("off"):
                self._cancel_timer()
                self._state = OverlayState(off=True)
                self.renderer.hide()
                return self._response()

            status = cmd.get("status")
            if "status" in cmd:
                if status is not None and status != "":
                    if status not in STATUS_TEXT:
                        raise ValueError(f"status must be one of {', '.join(sorted(STATUS_TEXT))}")
                    self._state.status = status
                else:
                    self._state.status = None
            self._state.off = False

            if cmd.get("clear"):
                self._cancel_timer()
                self._state.highlight = None

            highlight = cmd.get("highlight")
            if highlight is not None:
                self._cancel_timer()
                box = self._resolve_highlight(highlight)
                if box is not None:
                    hold_ms = _clamp_hold_ms(cmd.get("hold_ms"))
                    self._token += 1
                    self._state.highlight = Highlight(
                        x=box[0],
                        y=box[1],
                        w=box[2],
                        h=box[3],
                        label=str(cmd.get("label") or ""),
                        until=time.monotonic() + hold_ms / 1000.0,
                        token=self._token,
                    )
                    self._timer = threading.Timer(hold_ms / 1000.0, self._expire)
                    self._timer.daemon = True
                    self._timer.start()

            self.renderer.render(self._state)
            return self._response()

    def get_state(self) -> dict:
        with self._lock:
            return self._response()

    def close(self) -> None:
        with self._lock:
            self._cancel_timer()
        self.server_close()

    # -- internals -----------------------------------------------------------

    def _resolve_highlight(self, highlight: Any) -> list[int] | None:
        if not isinstance(highlight, dict):
            raise ValueError("highlight must be an object")
        at = highlight.get("at")
        if at is not None:
            if not (isinstance(at, (list, tuple)) and len(at) >= 2):
                raise ValueError("highlight.at must be [x, y]")
            try:
                x, y = int(at[0]), int(at[1])
            except (TypeError, ValueError) as exc:
                raise ValueError("highlight.at must be integers") from exc
            return [x - MARKER_W // 2, y - MARKER_H // 2, MARKER_W, MARKER_H]
        ref = highlight.get("ref")
        if ref:
            if self.resolver is None:
                log.warning("highlight ref %r given but no Pelorus resolver configured", ref)
                return None
            return self.resolver.resolve(str(ref))
        raise ValueError("highlight needs ref or at")

    def _expire(self) -> None:
        with self._lock:
            if self._state.highlight is not None and self._state.highlight.token == self._token:
                self._state.highlight = None
                self.renderer.render(self._state)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _response(self) -> dict:
        return {
            "ok": True,
            "state": self._state.snapshot(),
            "renderer": getattr(self.renderer, "name", "?"),
        }


class _OverlayHandler(BaseHTTPRequestHandler):
    server: OverlayServer  # narrowed by the _overlay property below

    # -- HTTP ----------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = self.path.split("?", 1)[0]
        if path != "/overlay":
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, {"ok": False, "error": "bad Content-Length"})
            return
        if length <= 0 or length > MAX_BODY:
            self._send(400, {"ok": False, "error": f"body must be 1..{MAX_BODY} bytes"})
            return
        raw = self.rfile.read(length)
        try:
            cmd = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            self._send(400, {"ok": False, "error": "body is not valid JSON"})
            return
        try:
            self._send(200, self.server.apply_command(cmd))
        except ValueError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # fail the request, never the daemon
            log.exception("overlay command failed: %s", exc)
            self._send(500, {"ok": False, "error": str(exc)})

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        path = self.path.split("?", 1)[0]
        if path != "/overlay":
            self._send(404, {"ok": False, "error": "not found"})
            return
        self._send(200, self.server.get_state())

    def log_message(self, fmt, *args) -> None:
        log.debug("overlay http: " + fmt, *args)

    # -- helpers -------------------------------------------------------------

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Click-through status overlay for the webtop desktop (#2698)")
    parser.add_argument("--host", default=os.environ.get("OVERLAY_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.environ.get("OVERLAY_PORT", str(DEFAULT_PORT))))
    parser.add_argument("--headless", action="store_true", default=_env_flag("OVERLAY_HEADLESS"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    headless = args.headless or not os.environ.get("DISPLAY")
    renderer = make_renderer(headless=headless)
    resolver = RefResolver(
        pelorus_url=os.environ.get("OVERLAY_PELORUS_URL", DEFAULT_PELORUS_URL),
        timeout=_env_float("OVERLAY_PELORUS_TIMEOUT", DEFAULT_PELORUS_TIMEOUT),
        ttl=_env_float("OVERLAY_RESOLVE_TTL", DEFAULT_RESOLVE_TTL),
    )
    server = OverlayServer((args.host, args.port), renderer, resolver)

    def _stop(signum, frame) -> None:  # noqa: ANN001 - signal handler signature
        # shutdown() must not run on the main thread: it waits for
        # serve_forever to notice, and the handler runs inside it.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    log.info("overlay listening on %s:%s (renderer=%s)", args.host, args.port, renderer.name)
    try:
        server.serve_forever()
    finally:
        renderer.hide()
        server.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
