"""Unit tests for the computer-use contrib skill.

No network and no live desktop: every test swaps ``tools.tool_canvas_new_tab``
for a fake that records the call, so these run in CI without a deployed
webtop. The live handoff (a real Canvas tab on a real Selkies desktop) is a
manual walkthrough — see docs/skills/computer-use.md.
"""

import importlib.util
from pathlib import Path

from decafclaw.config import load_sub_config
from decafclaw.frontmatter import parse_frontmatter
from decafclaw.media import ToolResult

_THIS_DIR = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("decafclaw_contrib_computer_use_tools", _THIS_DIR / "tools.py")
assert _spec is not None and _spec.loader is not None
computer_use = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(computer_use)


class _FakeCanvas:
    """Stand-in for tool_canvas_new_tab: records the call, returns a canned result."""

    def __init__(self, result: ToolResult | None = None):
        self.calls: list[dict] = []
        self._result = result

    async def __call__(self, ctx, widget_type=None, data=None, label=None, **kwargs):
        self.calls.append({"widget_type": widget_type, "data": data, "label": label, "kwargs": kwargs})
        if self._result is not None:
            return self._result
        return ToolResult(text="tab created (id=canvas_1)", data={"tab_id": "canvas_1"})


def _install(monkeypatch, result: ToolResult | None = None) -> _FakeCanvas:
    fake = _FakeCanvas(result)
    monkeypatch.setattr(computer_use, "tool_canvas_new_tab", fake)
    return fake


# ---------------------------------------------------------------------------
# URL resolution and canvas handoff
# ---------------------------------------------------------------------------


async def test_open_desktop_builds_web_frame(monkeypatch):
    """The handoff rides canvas_new_tab as a web_frame tab with the configured URL."""
    computer_use.init(None, computer_use.SkillConfig(webtop_url="https://desktop.test:1234"))
    fake = _install(monkeypatch)

    result = await computer_use.tool_computer_use_open_desktop(None)

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["widget_type"] == "web_frame"
    assert call["data"] == {"url": "https://desktop.test:1234"}
    assert call["label"] == "Webtop desktop"
    assert "desktop.test:1234" in result.text
    assert "canvas_1" in result.text
    assert result.data == {"tab_id": "canvas_1"}


async def test_default_url_matches_pelorus_endpoint(monkeypatch):
    """With no configuration the tool opens the same webtop the pelorus skill drives."""
    computer_use.init(None, computer_use.SkillConfig(webtop_url=""))
    fake = _install(monkeypatch)

    result = await computer_use.tool_computer_use_open_desktop(None)

    assert fake.calls[0]["data"] == {"url": "https://mandelbrot3:13083"}
    assert result.text.startswith("webtop desktop")


async def test_explicit_url_overrides_config(monkeypatch):
    computer_use.init(None, computer_use.SkillConfig(webtop_url="https://desktop.test:1234"))
    fake = _install(monkeypatch)

    await computer_use.tool_computer_use_open_desktop(None, url="https://other.test:9999")

    assert fake.calls[0]["data"] == {"url": "https://other.test:9999"}


async def test_blank_url_errors_without_touching_canvas(monkeypatch):
    computer_use.init(None, computer_use.SkillConfig(webtop_url=""))
    fake = _install(monkeypatch)

    result = await computer_use.tool_computer_use_open_desktop(None, url="   ")

    assert fake.calls == []
    assert result.text.startswith("[error:")
    assert "webtop" in result.text


# ---------------------------------------------------------------------------
# Error passthrough and the allowlist hint
# ---------------------------------------------------------------------------


async def test_allowlist_error_gets_config_hint(monkeypatch):
    """A refused origin tells the user the exact config key to add."""
    computer_use.init(None, computer_use.SkillConfig())
    _install(
        monkeypatch,
        result=ToolResult(text="[error: URL origin 'https://mandelbrot3:13083' is not in allowed web_frame origins]"),
    )

    result = await computer_use.tool_computer_use_open_desktop(None)

    assert result.text.startswith("[error:")
    assert "widgets.web_frame.allowed_origins" in result.text


async def test_generic_error_passes_through_unchanged(monkeypatch):
    computer_use.init(None, computer_use.SkillConfig())
    _install(monkeypatch, result=ToolResult(text="[error: failed to write canvas state to disk]"))

    result = await computer_use.tool_computer_use_open_desktop(None)

    assert result.text == "[error: failed to write canvas state to disk]"


# ---------------------------------------------------------------------------
# Configuration surface
# ---------------------------------------------------------------------------


def test_env_alias_resolves_webtop_url(monkeypatch):
    monkeypatch.setenv("COMPUTER_USE_WEBTOP_URL", "https://env.test:9")
    cfg = load_sub_config(computer_use.SkillConfig, {}, "SKILLS_COMPUTER_USE")
    assert cfg.webtop_url == "https://env.test:9"


def test_systematic_env_prefix_resolves(monkeypatch):
    monkeypatch.setenv("SKILLS_COMPUTER_USE_WEBTOP_URL", "https://prefix.test:9")
    cfg = load_sub_config(computer_use.SkillConfig, {}, "SKILLS_COMPUTER_USE")
    assert cfg.webtop_url == "https://prefix.test:9"


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv("COMPUTER_USE_WEBTOP_URL", raising=False)
    monkeypatch.delenv("SKILLS_COMPUTER_USE_WEBTOP_URL", raising=False)
    cfg = load_sub_config(computer_use.SkillConfig, {}, "SKILLS_COMPUTER_USE")
    assert cfg.webtop_url == "https://mandelbrot3:13083"


# ---------------------------------------------------------------------------
# Skill packaging
# ---------------------------------------------------------------------------


def test_skill_md_frontmatter_valid():
    fm, body = parse_frontmatter((_THIS_DIR / "SKILL.md").read_text())
    assert fm.get("name") == "computer-use"
    description = fm.get("description") or ""
    assert description and len(description) <= 1024
    allowed = [entry.strip() for entry in str(fm.get("allowed-tools", "")).split(",") if entry.strip()]
    assert "computer_use_open_desktop" in allowed
    # Every allowed-tools entry must name a tool this skill actually registers.
    for entry in allowed:
        assert entry in computer_use.TOOLS or not entry.startswith("computer_use"), (
            f"allowed-tools entry {entry!r} does not resolve to a tool in TOOLS"
        )
    assert body.strip()


def test_tools_module_avoids_future_annotations():
    """The skill loader execs tools.py outside sys.modules; postponed
    annotations would crash SkillConfig resolution and silently drop the skill."""
    source = (_THIS_DIR / "tools.py").read_text()
    assert "from __future__ import annotations" not in source


def test_tool_definitions_shape():
    names = [d["function"]["name"] for d in computer_use.TOOL_DEFINITIONS]
    assert names == ["computer_use_open_desktop"]
    definition = computer_use.TOOL_DEFINITIONS[0]["function"]
    assert definition["description"]
    params = definition["parameters"]
    assert params["required"] == []
    assert "url" in params["properties"]
    assert set(computer_use.TOOLS) == set(names)
