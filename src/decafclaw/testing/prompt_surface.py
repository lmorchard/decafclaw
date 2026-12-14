"""Hermetic prompt-surface renderer for the committed snapshot guard (#2441).

Builds the stock system prompt and active ``tools[]`` surface from a
temporary agent home — no user ``USER.md``/``CUSTOM.md`` overrides, no MCP
servers, no network — and serializes it deterministically so a pytest
assertion (``tests/test_prompt_surface_snapshot.py``) can byte-compare it
against the fixtures committed under ``tests/fixtures/prompt_surface/``.

Prompt-text, tool-description, or schema changes must show up in review as
an explicit fixture diff. Regenerate with::

    uv run python scripts/prompt_surface.py render

and commit the resulting change (or, when the change is deliberate, review
the diff before committing).
"""

from __future__ import annotations

import difflib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..config import Config
from ..config_types import AgentConfig, ReflectionConfig
from ..context import Context
from ..context_pipeline import compose_system_prompt
from ..context_tools import compose_tools
from ..events import EventBus
from ..prompts import load_system_prompt
from ..tools.tool_registry import estimate_tool_tokens
from ..util import estimate_tokens

# Committed fixture file names, in review order. Each file maps 1:1 to a
# serialized artifact of the stock surface (see :func:`render_artifacts`).
FIXTURE_FILES: tuple[str, ...] = ("system_prompt.md", "tool_context.md", "tools.json")

# Printed in every drift finding so the fix is one copy-paste away.
REGEN_COMMAND = "uv run python scripts/prompt_surface.py render"

# Cap on diff lines echoed per drifted text file; full diff lives in git.
_MAX_DIFF_LINES = 40


@dataclass(frozen=True)
class PromptSurface:
    """The stock prompt surface a fresh stock install shows the model.

    - ``system_prompt``: the HEAD system message (``AGENT.md`` sections,
      ``<skill_catalog>``, ``<agent_catalog>``, always-loaded skill bodies).
    - ``tool_context``: the ``<deferred_tools>`` / ``<tool_guidance>``
      system messages rendered alongside the tools array ("" when neither
      is present).
    - ``tools``: the active ``tools[]`` definitions sent to the provider.
    - ``token_estimate``: deterministic token/count summary of the above.
    """

    system_prompt: str
    tool_context: str
    tools: list[dict]
    token_estimate: dict[str, object]


def build_stock_surface() -> PromptSurface:
    """Render the stock surface from a hermetic temp agent home.

    Mirrors production startup assembly: ``load_system_prompt`` builds
    ``config.system_prompt`` (bundled ``AGENT.md`` + skill catalog, since
    the temp agent dir carries no ``USER.md``/``CUSTOM.md`` overrides), and
    ``compose_tools`` — the same function the composer calls — classifies
    the active/deferred tool sets and renders the tool-context messages.
    No event bus subscribers, extensions, MCP registry, or network state
    participate, so the result depends only on the shipped code.
    """
    with tempfile.TemporaryDirectory(prefix="prompt-surface-") as data_home:
        config = Config(
            agent=AgentConfig(
                data_home=data_home,
                id="prompt-surface",
                user_id="prompt-surface",
            ),
            reflection=ReflectionConfig(enabled=False),
        )
        # Production startup pattern (decafclaw.__init__): the prompt
        # assembly and skill discovery happen together.
        config.system_prompt, config.discovered_skills = load_system_prompt(config)
        ctx: Context = Context(config=config, event_bus=EventBus(), context_id="prompt-surface")
        ctx.conv_id = "prompt-surface"
        ctx.channel_id = "prompt-surface"
        ctx.user_id = "prompt-surface"

        # The seam ContextComposer uses for the HEAD system message.
        system_prompt, system_entry = compose_system_prompt(config, ctx)
        active, deferred, deferred_text, guidance_text, tools_entry = compose_tools(ctx)

        deferred_tokens = estimate_tokens(deferred_text) if deferred_text else 0
        guidance_tokens = estimate_tokens(guidance_text) if guidance_text else 0
        token_estimate = {
            "active_tool_count": len(active),
            "deferred_tool_count": len(deferred),
            "deferred_tools": sorted(td.get("function", {}).get("name", "") for td in deferred),
            "system_prompt_tokens": system_entry.tokens_estimated,
            "tool_definitions_tokens": estimate_tool_tokens(active),
            "deferred_text_tokens": deferred_tokens,
            "guidance_text_tokens": guidance_tokens,
            "tool_surface_tokens": tools_entry.tokens_estimated,
        }
        return PromptSurface(
            system_prompt=system_prompt,
            tool_context="\n\n".join(block for block in (deferred_text, guidance_text) if block),
            tools=active,
            token_estimate=token_estimate,
        )


def render_artifacts(surface: PromptSurface) -> dict[str, str]:
    """Serialize a surface to its exact committed fixture contents.

    Text files end in a single trailing newline; ``tools.json`` is
    ``json.dumps(..., indent=2, sort_keys=True)`` with tools sorted by
    name so a schema change reads as a semantic diff, not reordering.
    """

    def tools_json() -> str:
        payload = {
            "token_estimate": surface.token_estimate,
            "tools": sorted(surface.tools, key=lambda td: td.get("function", {}).get("name", "")),
        }
        return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    return {
        "system_prompt.md": surface.system_prompt + "\n",
        "tool_context.md": surface.tool_context + "\n" if surface.tool_context else "",
        "tools.json": tools_json(),
    }


def write_fixtures(fixture_dir: Path, surface: PromptSurface) -> None:
    """Write the rendered artifacts into ``fixture_dir``."""
    fixture_dir.mkdir(parents=True, exist_ok=True)
    for name, content in render_artifacts(surface).items():
        (fixture_dir / name).write_text(content, encoding="utf-8")


def load_committed(fixture_dir: Path) -> dict[str, str]:
    """Read the committed fixtures; missing files are simply absent.

    Absent files are not an error here: :func:`compare_surface` reports
    them as findings, which is the failure mode CI and the script share.
    """
    committed: dict[str, str] = {}
    for name in FIXTURE_FILES:
        path = fixture_dir / name
        if path.is_file():
            committed[name] = path.read_text(encoding="utf-8")
    return committed


def compare_surface(committed: dict[str, str], rendered: dict[str, str]) -> list[str]:
    """Compare committed fixture contents against a rendered surface.

    Returns one human-readable finding per drifted artifact — naming the
    changed file, and for ``tools.json`` the added/removed/changed tools
    and token-estimate changes — plus a final finding carrying the exact
    regeneration command. Empty list means byte parity.
    """
    findings: list[str] = []
    for name in FIXTURE_FILES:
        rendered_text = rendered.get(name)
        if rendered_text is None:
            continue
        committed_text = committed.get(name)
        if committed_text == rendered_text:
            continue
        if name == "tools.json":
            findings.extend(_compare_tools_json(committed_text, rendered_text))
        else:
            findings.extend(_compare_text(name, committed_text, rendered_text))
    if findings:
        findings.append(
            "The stock prompt surface changed. Review the diff, then regenerate and commit "
            f"the fixtures: {REGEN_COMMAND} (run from the repo root)."
        )
    return findings


def _compare_text(name: str, committed_text: str | None, rendered_text: str) -> list[str]:
    if committed_text is None:
        return [
            f"{name}: missing from tests/fixtures/prompt_surface/ — the rendered surface begins:\n{_indent(rendered_text[:500])}"
        ]
    diff = difflib.unified_diff(
        committed_text.splitlines(),
        rendered_text.splitlines(),
        fromfile=f"committed/{name}",
        tofile=f"rendered/{name}",
        lineterm="",
    )
    lines = list(diff)
    shown = lines[:_MAX_DIFF_LINES]
    tail = f"  ... {len(lines) - len(shown)} more diff lines" if len(lines) > len(shown) else ""
    return [
        f"{name}: rendered surface differs from the committed fixture:\n"
        + _indent("\n".join(shown))
        + (("\n" + tail) if tail else "")
    ]


def _compare_tools_json(committed_text: str | None, rendered_text: str) -> list[str]:
    if committed_text is None:
        return ["tools.json: missing from tests/fixtures/prompt_surface/"]
    try:
        committed = json.loads(committed_text)
        rendered = json.loads(rendered_text)
    except json.JSONDecodeError as exc:
        return [f"tools.json: committed fixture is not valid JSON ({exc}) — regenerate it"]
    findings: list[str] = []
    committed_tools = {td.get("function", {}).get("name", ""): td for td in committed.get("tools", [])}
    rendered_tools = {td.get("function", {}).get("name", ""): td for td in rendered.get("tools", [])}
    added = sorted(set(rendered_tools) - set(committed_tools))
    removed = sorted(set(committed_tools) - set(rendered_tools))
    changed = sorted(n for n in set(committed_tools) & set(rendered_tools) if committed_tools[n] != rendered_tools[n])
    if added:
        findings.append(f"tools.json: tool(s) added to the active surface: {', '.join(added)}")
    if removed:
        findings.append(f"tools.json: tool(s) removed from the active surface: {', '.join(removed)}")
    if changed:
        findings.append(f"tools.json: tool schema(s) changed: {', '.join(changed)}")
    committed_est = committed.get("token_estimate") or {}
    rendered_est = rendered.get("token_estimate") or {}
    est_changes = [
        f"{key}: {committed_est.get(key)!r} -> {rendered_est.get(key)!r}"
        for key in sorted(set(committed_est) | set(rendered_est))
        if committed_est.get(key) != rendered_est.get(key)
    ]
    if est_changes:
        findings.append("tools.json: token estimate changed: " + "; ".join(est_changes))
    if not findings:
        # Same tools and estimates but different bytes (e.g. key order in a
        # hand-edited fixture): fall back to a text diff.
        findings.extend(_compare_text("tools.json", committed_text, rendered_text))
    return findings


def _indent(text: str) -> str:
    return "\n".join("  " + line for line in text.splitlines())
