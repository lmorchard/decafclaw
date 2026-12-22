"""Computer-use collaboration tools — hand the shared webtop to a human viewer.

The computer-use skill makes DecafClaw a collaborative desktop partner over a
shared ``linuxserver/webtop`` container: the user watches the live desktop in
a Canvas ``web_frame`` tab and can take over with real mouse and keyboard at
any moment, while the agent drives the desktop through whatever control
surface the conversation has (the pelorus skill's native tools, or a
Computer-Use MCP server registered in ``mcp_servers.json``).

Desktop input itself is deliberately *not* implemented here — this module
owns the one piece only the skill can provide: opening (or focusing) the
Selkies web UI in the conversation's canvas so the two of them share one
view. The handoff rides ``tool_canvas_new_tab``, so the URL passes the
existing web_frame allowlist (``decafclaw.widgets.is_allowed_web_frame_url``)
before a tab is created.

Configuration (``SkillConfig``):

    webtop_url  Selkies web UI URL of the shared desktop, default
                ``https://mandelbrot3:13083`` (the mandelbrot3 webtop).
                Env ``COMPUTER_USE_WEBTOP_URL`` (or the systematic
                ``SKILLS_COMPUTER_USE_WEBTOP_URL``), or
                ``skills.computer-use.webtop_url`` in config.json.

The default hostname is a Tailscale MagicDNS name, which the default web_frame
allowlist does *not* cover: users must add the origin to
``widgets.web_frame.allowed_origins`` (see docs/skills/computer-use.md). The
tool surfaces that configuration hint when the allowlist refuses a URL.
"""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult
from decafclaw.skill_state import skill_state
from decafclaw.tools.canvas_tools import tool_canvas_new_tab

if TYPE_CHECKING:
    from decafclaw.context import Context

DEFAULT_WEBTOP_URL = "https://mandelbrot3:13083"

_LABEL = "Webtop desktop"

_ALLOWLIST_HINT = (
    " The desktop origin is not in the web_frame allowlist: add it to "
    "widgets.web_frame.allowed_origins in the agent config (Tailscale "
    "MagicDNS names such as mandelbrot3 need an explicit entry; "
    "100.64.0.0/10 IPs are allowed by default)."
)


@dataclass
class SkillConfig:
    """Configuration for the computer-use skill."""

    webtop_url: str = field(default=DEFAULT_WEBTOP_URL, metadata={"env_alias": "COMPUTER_USE_WEBTOP_URL"})


_skill_config = skill_state(SkillConfig())


def init(config, skill_config: SkillConfig):
    """Store the resolved skill config. Called by the skill loader on activation."""
    _skill_config.init(skill_config)


async def tool_computer_use_open_desktop(ctx: "Context", url: str | None = None) -> ToolResult:
    """Open the shared webtop desktop in a Canvas web_frame tab for the user."""
    target = (url or _skill_config.webtop_url or DEFAULT_WEBTOP_URL).strip()
    if not target:
        return ToolResult(
            text=(
                "[error: no webtop URL configured — set skills.computer-use.webtop_url "
                "or COMPUTER_USE_WEBTOP_URL, or pass url explicitly]"
            )
        )

    result = await tool_canvas_new_tab(
        ctx,
        widget_type="web_frame",
        data={"url": target},
        label=_LABEL,
    )

    text = result.text or ""
    if text.startswith("[error"):
        if "allowed web_frame origins" in text:
            text += _ALLOWLIST_HINT
        return ToolResult(text=text, data=result.data)

    tab_id = result.data.get("tab_id") if isinstance(result.data, dict) else None
    where = f" (tab {tab_id})" if tab_id else ""
    return ToolResult(
        text=(
            f"webtop desktop {target} is open for the user in the canvas{where} — "
            "they see the live desktop alongside the chat and can take over with "
            "real mouse and keyboard at any time"
        ),
        data=result.data,
    )


TOOLS = {
    "computer_use_open_desktop": tool_computer_use_open_desktop,
}


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "computer_use_open_desktop",
            "description": (
                "Open the shared webtop Linux desktop in the conversation's canvas as a "
                "web_frame tab, so the user watches the live desktop alongside the chat "
                "and can take over with real mouse and keyboard at any moment. Call this "
                "at the start of a computer-use session, before driving the desktop; if "
                "a desktop tab is already open, do not open another. Pass url only to "
                "open a different desktop for this session — otherwise the configured "
                "webtop URL is used. The URL must be in the web_frame allowlist "
                "(widgets.web_frame.allowed_origins); Tailscale MagicDNS hostnames need "
                "an explicit entry."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": (
                            "Selkies webtop URL override (e.g. https://host:13083). "
                            "Defaults to the configured desktop URL."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
]


def get_tools(ctx: "Context") -> tuple[dict, list]:
    """Dynamic-tool entrypoint required by the skill loader."""
    return TOOLS, TOOL_DEFINITIONS
