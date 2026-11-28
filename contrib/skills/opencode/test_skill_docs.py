"""Rot-guard for the opencode skill's local-vs-scavenger guidance (#2043).

The skill is prose plus tools.py. This asserts the load-bearing rules stay in
the body: the heavy-vs-local decision rule (placed before the tool docs), the
concrete scavenger tool calls, the credential rule, and the honest note that
the scavenger path has no ``opencode_send``-style session continuity.
"""

from pathlib import Path

from decafclaw.skills import validate_skill_md

SKILL = Path(__file__).parent / "SKILL.md"


def _body() -> str:
    result = validate_skill_md(SKILL)
    assert result.ok is True, result.first_failure
    return result.body


def _where_to_run_section() -> str:
    """Return the level-2 'Where to run it' section, lower-cased."""
    body = _body()
    start = body.lower().index("## where to run it")
    rest = body[start + 1 :]
    end = rest.find("\n## ")
    section = rest[:end] if end != -1 else rest
    return section.lower()


def test_frontmatter_contract():
    result = validate_skill_md(SKILL)
    assert result.ok is True, result.first_failure
    meta = result.meta
    assert meta is not None
    assert meta["name"] == "opencode"
    assert meta["user-invocable"] is True


def test_where_to_run_it_precedes_tool_docs():
    body = _body().lower()
    assert body.index("## where to run it") < body.index("## available tools")


def test_section_names_the_scavenger_path():
    section = _where_to_run_section()
    for tool in ("scavenger_env_create", "scavenger_env_exec", "scavenger_env_destroy"):
        assert tool in section, f"{tool} missing from the 'Where to run it' section"
    assert 'recipe="opencode-dev"' in section
    assert "wake_on" in section


def test_section_states_heavy_vs_local_rule():
    section = _where_to_run_section()
    assert "heavy" in section
    assert "local" in section
    assert "quick" in section


def test_section_restates_the_credential_rule():
    section = _where_to_run_section()
    assert "env_vars" in section
    assert "volume" in section
    assert "outlives" in section


def test_section_states_no_session_continuity():
    section = _where_to_run_section()
    assert "no `opencode_send` equivalent" in section
    assert "fresh" in section
