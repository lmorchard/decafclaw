"""Pelorus desktop-control tools — native DecafClaw access to a Selkies desktop.

Pelorus is the agentic interface built into Selkies, the streaming stack under
every ``linuxserver/webtop`` container. It describes a desktop as **text**: the
window manager reports exact window geometry because it placed the windows, and
each application reports its controls over the AT-SPI accessibility bus. Pelorus
joins the two into an *outline* — one line per control with the screen point to
click it at — so a model clicks by reference instead of guessing pixels.

Argument names here are copied from the live ``GET /api/pelorus/tools`` schema,
not invented. The API's spelling is inconsistent in ways that are easy to get
wrong: ``key`` takes ``keys``, ``window`` takes ``action`` plus ``window``, and
``apps`` takes ``action`` rather than ``list``. Tests in ``test_pelorus.py``
assert against these exact names.

Enablement on the container: ``-e PELORUS=true``. The routes 404 without it.

Requires a Selkies-managed desktop flavor. Measured on ``linuxserver/webtop``:

    latest      -> /api/pelorus/desktop returns {"wm": true, ...}  usable
    ubuntu-xfce -> {"wm": false}  no geometry; outline degrades to pixels

Configuration (environment):

    PELORUS_URL      Base URL, default ``https://mandelbrot3:13083``.
    PELORUS_TIMEOUT  Per-request timeout in seconds, default 45.

TLS verification is disabled because the container serves a self-signed
certificate and the endpoint is expected to be LAN-only. Do not point this at
an internet-reachable host.

Security: the Pelorus API carries the desktop session user's full authority.
Whoever reaches the port can drive the desktop, read every application's UI text
(AT-SPI is enabled for all apps when Pelorus is on), and — where
``SELKIES_COMMAND_ENABLED`` is set — run shell commands.
"""

import base64
import json
import os
from typing import TYPE_CHECKING, Any

import httpx

from decafclaw.media import ToolResult

if TYPE_CHECKING:
    from decafclaw.context import Context

DEFAULT_URL = "https://mandelbrot3:13083"
DEFAULT_TIMEOUT = 45.0

# Window verbs accepted as the `action` of the `window` tool.
_WINDOW_ACTIONS = ("activate", "close", "minimize", "restore", "maximize", "unmaximize")


def _base_url() -> str:
    """Configured Pelorus base URL, without a trailing slash."""
    return (os.environ.get("PELORUS_URL") or DEFAULT_URL).rstrip("/")


def _timeout() -> float:
    """Configured per-request timeout, falling back on a bad value."""
    raw = os.environ.get("PELORUS_TIMEOUT")
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _client() -> httpx.AsyncClient:
    """HTTP client for the desktop.

    ``verify=False`` because the container's certificate is self-signed; the
    endpoint is LAN-only by design (see the module docstring).
    """
    return httpx.AsyncClient(base_url=_base_url(), verify=False, timeout=_timeout())


def _error(action: str, exc: Exception) -> ToolResult:
    """Uniform error result naming the action and the failure."""
    return ToolResult(text=f"[error: pelorus {action} failed: {exc}]")


def _json_or_error(action: str, response: httpx.Response) -> dict | ToolResult:
    """Parse a JSON body, or return a labeled error carrying the status."""
    if response.status_code >= 400:
        detail = (response.text or "").strip()[:400]
        return ToolResult(text=f"[error: pelorus {action} returned HTTP {response.status_code}: {detail}]")
    try:
        payload = response.json()
    except (json.JSONDecodeError, ValueError):
        return ToolResult(text=f"[error: pelorus {action} returned non-JSON: {(response.text or '')[:300]}]")
    return payload if isinstance(payload, dict) else {"value": payload}


async def _post_tool(name: str, arguments: dict[str, Any] | None = None) -> tuple[dict | ToolResult, dict]:
    """Call one Pelorus agent tool. Returns (payload, raw) or (ToolResult, {})."""
    body = {"name": name, "arguments": arguments or {}}
    try:
        async with _client() as client:
            response = await client.post("/api/pelorus/tool", json=body)
    except httpx.HTTPError as exc:
        return _error(f"tool {name}", exc), {}
    payload = _json_or_error(f"tool {name}", response)
    if isinstance(payload, ToolResult):
        return payload, {}
    return payload, payload


def _describe_tool_payload(name: str, payload: dict) -> tuple[str, list[dict]]:
    """Turn a Pelorus tool response into (text, media_items).

    Pelorus answers ``{"failed": bool, "text": str, "image": base64|None}``. The
    image is handed back as ``ToolResult.media`` so it reaches the model through
    the tool-result image path (DecafClaw forwards those to vision models).
    """
    text = str(payload.get("text") or "").strip()
    failed = bool(payload.get("failed"))
    if failed and not text:
        text = f"pelorus tool {name} reported failure"
    if failed:
        text = f"[error: {text}]" if text else f"[error: pelorus tool {name} failed]"

    media: list[dict] = []
    image_b64 = payload.get("image")
    if isinstance(image_b64, str) and image_b64:
        try:
            raw = base64.b64decode(image_b64, validate=False)
        except (ValueError, TypeError):
            raw = b""
        if raw:
            media.append(
                {
                    "type": "image",
                    "filename": f"pelorus-{name}.png",
                    "data": raw,
                    "content_type": "image/png",
                }
            )
            if "[image attached" not in text:
                text = (text + "\n" if text else "") + "[image attached: screenshot of the desktop]"
    return text or f"pelorus tool {name} returned no text", media


async def _act(name: str, arguments: dict[str, Any]) -> ToolResult:
    """Shared tail for the acting tools: post, unwrap, attach any image."""
    payload, _ = await _post_tool(name, arguments)
    if isinstance(payload, ToolResult):
        return payload
    text, media = _describe_tool_payload(name, payload)
    return ToolResult(text=text, media=media)


# ---------------------------------------------------------------------------
# Observation
# ---------------------------------------------------------------------------


async def pelorus_desktop(ctx: "Context | None" = None) -> ToolResult:
    """Return the desktop's outputs, windows with geometry, and shell surfaces.

    ``wm`` in the payload says whether the window manager could report geometry.
    When ``wm`` is false the desktop flavor does not expose window placement to
    Pelorus, and only screenshots are useful.
    """
    try:
        async with _client() as client:
            response = await client.get("/api/pelorus/desktop")
    except httpx.HTTPError as exc:
        return _error("desktop", exc)
    payload = _json_or_error("desktop", response)
    if isinstance(payload, ToolResult):
        return payload

    windows = payload.get("windows") or []
    if not payload.get("wm"):
        text = "No window manager geometry available (wm=false). This desktop flavor cannot report window positions; use screenshots."
    elif not windows:
        text = "Desktop is up; no windows are open."
    else:
        lines = []
        for window in windows:
            rect = window.get("rect") or window.get("frame") or []
            geometry = ",".join(str(int(v)) for v in rect) if rect else "?"
            flags = []
            if window.get("focused"):
                flags.append("focused")
            if window.get("minimized"):
                flags.append("minimized")
            if window.get("maximized"):
                flags.append("maximized")
            suffix = f" [{' '.join(flags)}]" if flags else ""
            lines.append(
                f"#{window.get('id')} {window.get('app_id', '?')} "
                f'"{window.get("title", "")}" @{geometry} pid={window.get("pid")}{suffix}'
            )
        text = "\n".join(lines)

    return ToolResult(text=text, data=payload)


async def pelorus_look(ctx: "Context | None" = None, window_id: int = 0) -> ToolResult:
    """Return one window's controls as an outline: a line per control, with the point to click.

    Each line carries a control reference such as ``e41`` and a screen point such
    as ``@950,552``. Pass the reference to ``pelorus_click``. Text-bearing
    controls (terminal panes, entry fields) include their current text, so this
    doubles as a text read of the window.

    The REST route takes the window number in the path; the agent-facing tool
    name is ``window``.
    """
    try:
        window = int(window_id)
    except (TypeError, ValueError):
        return ToolResult(text="[error: window_id must be an integer]")
    try:
        async with _client() as client:
            response = await client.get(f"/api/pelorus/window/{window}/outline")
    except httpx.HTTPError as exc:
        return _error(f"look at window {window}", exc)
    if response.status_code >= 400:
        detail = (response.text or "").strip()[:400]
        return ToolResult(text=f"[error: pelorus look window {window} returned HTTP {response.status_code}: {detail}]")
    outline = (response.text or "").strip()
    if not outline:
        return ToolResult(text=f"Window {window} has no accessible controls. Use pelorus_screenshot instead.")
    return ToolResult(text=outline)


async def pelorus_screenshot(ctx: "Context | None" = None, window_id: int | None = None) -> ToolResult:
    """Capture the desktop (or one window) as an image for a vision model.

    The image rides ``ToolResult.media``, which DecafClaw forwards to vision
    models. This is the fallback for content with no accessibility tree: games,
    canvases, and some Electron apps.
    """
    arguments: dict[str, Any] = {}
    if window_id is not None:
        try:
            arguments["window"] = int(window_id)
        except (TypeError, ValueError):
            return ToolResult(text="[error: window_id must be an integer]")
    return await _act("screenshot", arguments)


# ---------------------------------------------------------------------------
# Acting
# ---------------------------------------------------------------------------


async def pelorus_click(
    ctx: "Context | None" = None,
    ref: str = "",
    at: list[int] | None = None,
    button: str = "left",
    count: int = 1,
) -> ToolResult:
    """Click a control by its outline reference, or a raw screen point.

    Prefer ``ref`` from ``pelorus_look``: it is resolved against the live
    accessibility tree, so it survives window moves between the look and the
    click. ``at`` is only for a place read off a screenshot.
    """
    arguments: dict[str, Any] = {"button": button, "count": count}
    if ref:
        arguments["ref"] = ref
    elif at:
        arguments["at"] = list(at)
    else:
        return ToolResult(text="[error: pelorus_click needs either ref or at]")
    return await _act("click", arguments)


async def pelorus_type(
    ctx: "Context | None" = None,
    text: str = "",
    ref: str = "",
    enter: bool = False,
    replace: bool = False,
) -> ToolResult:
    """Type text into the desktop, optionally focusing a control and pressing Enter.

    With ``ref`` Pelorus clicks that control before typing, which is the reliable
    way to put text in a specific field. ``replace`` selects the field's current
    contents first, so the text overwrites rather than appends. ``enter`` presses
    Return afterwards, which is usually what submits a form or runs a command.
    """
    if not text:
        return ToolResult(text="[error: pelorus_type needs text]")
    arguments: dict[str, Any] = {"text": text, "enter": enter, "replace": replace}
    if ref:
        arguments["ref"] = ref
    return await _act("type", arguments)


async def pelorus_key(ctx: "Context | None" = None, keys: str = "") -> ToolResult:
    """Press a key or chord, such as ``Return``, ``Escape``, or ``ctrl+a``.

    The Pelorus argument is ``keys`` (plural), not ``key``.
    """
    if not keys:
        return ToolResult(text="[error: pelorus_key needs keys]")
    return await _act("key", {"keys": keys})


async def pelorus_scroll(
    ctx: "Context | None" = None,
    direction: str = "down",
    amount: int = 3,
    ref: str = "",
    at: list[int] | None = None,
) -> ToolResult:
    """Scroll the desktop: direction is up, down, left, or right."""
    if direction not in ("up", "down", "left", "right"):
        return ToolResult(text="[error: direction must be up, down, left, or right]")
    arguments: dict[str, Any] = {"direction": direction, "amount": amount}
    if ref:
        arguments["ref"] = ref
    elif at:
        arguments["at"] = list(at)
    return await _act("scroll", arguments)


async def pelorus_drag(
    ctx: "Context | None" = None,
    from_ref: str = "",
    to_ref: str = "",
    from_at: list[int] | None = None,
    to_at: list[int] | None = None,
) -> ToolResult:
    """Drag from one control to another, or between two screen points.

    References are preferred for the same reason as ``pelorus_click``.
    """
    arguments: dict[str, Any] = {}
    if from_ref:
        arguments["from_ref"] = from_ref
    elif from_at:
        arguments["from"] = list(from_at)
    else:
        return ToolResult(text="[error: pelorus_drag needs from_ref or from_at]")
    if to_ref:
        arguments["to_ref"] = to_ref
    elif to_at:
        arguments["to"] = list(to_at)
    else:
        return ToolResult(text="[error: pelorus_drag needs to_ref or to_at]")
    return await _act("drag", arguments)


async def pelorus_launch(ctx: "Context | None" = None, app: str = "") -> ToolResult:
    """Launch an installed application by name, or part of its name."""
    if not app:
        return ToolResult(text="[error: pelorus_launch needs an app name]")
    return await _act("launch", {"app": app})


async def pelorus_window(
    ctx: "Context | None" = None,
    window_id: int = 0,
    action: str = "activate",
) -> ToolResult:
    """Act on a window: activate, close, minimize, restore, maximize, or unmaximize.

    The Pelorus tool is named ``window`` and takes ``action`` plus ``window``.
    """
    try:
        window = int(window_id)
    except (TypeError, ValueError):
        return ToolResult(text="[error: window_id must be an integer]")
    if action not in _WINDOW_ACTIONS:
        return ToolResult(text=f"[error: action must be one of {', '.join(_WINDOW_ACTIONS)}]")
    result = await _act("window", {"action": action, "window": window})
    if result.status is not None and result.text.startswith("[error"):
        return result
    return ToolResult(text=f"Window {window}: {action} requested.", data={"action": action, "window": window})


async def pelorus_wait(ctx: "Context | None" = None, seconds: float = 1) -> ToolResult:
    """Pause briefly for the desktop to catch up. The API caps this at 30 seconds."""
    try:
        delay = float(seconds)
    except (TypeError, ValueError):
        return ToolResult(text="[error: seconds must be a number]")
    if delay <= 0 or delay > 30:
        return ToolResult(text="[error: seconds must be greater than 0 and at most 30]")
    return await _act("wait", {"seconds": delay})


async def pelorus_apps(ctx: "Context | None" = None, action: str = "search", app: str = "") -> ToolResult:
    """Query the desktop's application catalog.

    ``action`` is one of search, install, update, remove, or status. ``search``
    needs ``app`` as the words to look for; the others need an application name.
    """
    if action not in ("search", "install", "update", "remove", "status"):
        return ToolResult(text="[error: action must be search, install, update, remove, or status]")
    arguments: dict[str, Any] = {"action": action}
    if app:
        arguments["app"] = app
    return await _act("apps", arguments)


async def pelorus_tool(ctx: "Context | None" = None, name: str = "", arguments: dict | None = None) -> ToolResult:
    """Call any Pelorus agent tool directly — the escape hatch.

    Use this for a tool the typed wrappers do not cover, or when a newer Pelorus
    has grown a tool this skill does not know about yet. Pass the tool name and
    its argument object exactly as Pelorus documents them.
    """
    if not name:
        return ToolResult(text="[error: pelorus_tool needs a tool name]")
    return await _act(name, arguments or {})


TOOLS = {
    "pelorus_desktop": pelorus_desktop,
    "pelorus_look": pelorus_look,
    "pelorus_screenshot": pelorus_screenshot,
    "pelorus_click": pelorus_click,
    "pelorus_type": pelorus_type,
    "pelorus_key": pelorus_key,
    "pelorus_scroll": pelorus_scroll,
    "pelorus_drag": pelorus_drag,
    "pelorus_launch": pelorus_launch,
    "pelorus_window": pelorus_window,
    "pelorus_wait": pelorus_wait,
    "pelorus_apps": pelorus_apps,
    "pelorus_tool": pelorus_tool,
}


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "pelorus_desktop",
            "description": (
                "List the shared desktop's open windows with their screen geometry, titles, and "
                "process ids, plus the desktop shell surfaces. Start here: it tells you which window "
                "to look at. A payload with wm=false means this desktop flavor cannot report window "
                "positions, so only pelorus_screenshot is useful."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_look",
            "description": (
                "Read one window's controls as a text outline: a line per control carrying a "
                "reference such as e41 and the screen point to click it at. Text-bearing controls "
                "include their current text, so this also reads window state without a screenshot. "
                "Prefer this over pelorus_screenshot for any app with an accessibility tree."
            ),
            "parameters": {
                "type": "object",
                "properties": {"window_id": {"type": "integer", "description": "Window id from pelorus_desktop."}},
                "required": ["window_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_screenshot",
            "description": (
                "Capture the whole desktop, or one window, as an image for a vision model. Use it "
                "for content with no accessibility tree (games, canvases, some Electron apps), or "
                "when pelorus_look reports no controls."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "integer", "description": "Optional window id to capture just that window."}
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_click",
            "description": (
                "Click a control by the reference from pelorus_look, which is the reliable way: it "
                "resolves against the live accessibility tree. Pass at=[x,y] only for a point read "
                "off a screenshot."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref": {"type": "string", "description": "Control reference such as e41."},
                    "at": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Raw screen point [x, y], only where no reference exists.",
                    },
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button."},
                    "count": {"type": "integer", "enum": [1, 2, 3], "description": "1 single, 2 double, 3 triple."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_type",
            "description": (
                "Type text into the desktop. With ref, focuses that control first. Set enter=true to "
                "press Return afterwards (submits a form, runs a shell command). Set replace=true to "
                "overwrite the field's current contents instead of appending."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type."},
                    "ref": {"type": "string", "description": "Optional control reference to focus first."},
                    "enter": {"type": "boolean", "description": "Press Return after typing (default false)."},
                    "replace": {"type": "boolean", "description": "Select existing contents first (default false)."},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_key",
            "description": "Press a key or chord on the desktop, such as Return, Escape, or ctrl+a.",
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string", "description": "Key name or chord, e.g. Return or ctrl+a."}},
                "required": ["keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_scroll",
            "description": "Scroll the desktop, optionally within a control or at a screen point.",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "integer", "description": "Wheel steps (default 3)."},
                    "ref": {"type": "string", "description": "Optional control inside the area to scroll."},
                    "at": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Optional raw screen point.",
                    },
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_drag",
            "description": "Drag from one control to another, or between two screen points.",
            "parameters": {
                "type": "object",
                "properties": {
                    "from_ref": {"type": "string", "description": "Control to press on."},
                    "to_ref": {"type": "string", "description": "Control to release on."},
                    "from_at": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Raw screen point to press at.",
                    },
                    "to_at": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Raw screen point to release at.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_launch",
            "description": "Launch an installed application by name, or part of its name.",
            "parameters": {
                "type": "object",
                "properties": {"app": {"type": "string", "description": "Application name or part of it."}},
                "required": ["app"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_window",
            "description": "Act on a window: activate, close, minimize, restore, maximize, or unmaximize.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_id": {"type": "integer", "description": "Window id from pelorus_desktop."},
                    "action": {
                        "type": "string",
                        "enum": list(_WINDOW_ACTIONS),
                        "description": "Action to apply (default activate).",
                    },
                },
                "required": ["window_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_wait",
            "description": "Pause briefly for the desktop to catch up. The API caps this at 30 seconds.",
            "parameters": {
                "type": "object",
                "properties": {"seconds": {"type": "number", "description": "Seconds to wait (max 30)."}},
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_apps",
            "description": (
                "Query the desktop's application catalog. action is search, install, update, remove, "
                "or status. search needs app as the words to look for; the others need an app name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["search", "install", "update", "remove", "status"],
                        "description": "Catalog operation (default search).",
                    },
                    "app": {"type": "string", "description": "Search words, or the application name."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pelorus_tool",
            "description": (
                "Call any Pelorus agent tool directly, for a tool the typed wrappers do not cover or "
                "one a newer Pelorus has added. Pass the tool name and its argument object exactly as "
                "Pelorus documents them."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Pelorus tool name."},
                    "arguments": {"type": "object", "description": "Argument object for that tool."},
                },
                "required": ["name"],
            },
        },
    },
]


def get_tools(ctx: "Context") -> tuple[dict, list]:
    """Dynamic-tool entrypoint required by the skill loader."""
    return TOOLS, TOOL_DEFINITIONS
