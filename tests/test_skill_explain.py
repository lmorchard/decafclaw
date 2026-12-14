"""Tests for the read-only skill-resolution explanation (#1145).

Covers: same-name collisions across all four tiers, prompt-only overrides
that inherit another tier's tools.py, actionable reasons for missing
requirements / invalid metadata / ignored capability requests, and the
read-only guarantees (no state mutation, no importing untrusted tool
code, no secret or host-path leakage).
"""

import decafclaw.skills as skills_mod
from decafclaw.skills import (
    CandidateRecord,
    discover_skills,
    display_skill_path,
    explain_skill_resolution,
)
from decafclaw.tools.skill_tools import SKILL_TOOL_DEFINITIONS, SKILL_TOOLS, tool_skill_explain
from tests.skill_helpers import _text, _write_skill


def _add_extra_root(config, tmp_path):
    """Point extra_skill_paths at a tmp dir and return it."""
    d = tmp_path / "extras"
    config.extra_skill_paths = [str(d)]
    return d


def _simulate_bundled(monkeypatch, tmp_path):
    """Redirect the bundled scan entry at a tmp dir so tests can stage one."""
    d = tmp_path / "bundled-src"
    monkeypatch.setattr(skills_mod, "_BUNDLED_SKILLS_DIR", d)
    return d


# -- candidate records ---------------------------------------------------------


def test_discover_records_candidates_for_every_outcome(config, tmp_path, monkeypatch):
    """discover_skills(candidates=...) records selected/shadowed/rejected/skipped-env."""
    bundled = _simulate_bundled(monkeypatch, tmp_path)
    extras = _add_extra_root(config, tmp_path)
    _write_skill(config.workspace_path / "skills" / "dupe", "name: dupe\ndescription: WS.")
    _write_skill(config.agent_path / "skills" / "dupe", "name: dupe\ndescription: Admin.")
    _write_skill(bundled / "dupe", "name: dupe\ndescription: Bundled.")
    _write_skill(extras / "dupe", "name: dupe\ndescription: Extra.")
    (config.workspace_path / "skills" / "broken").mkdir(parents=True)
    (config.workspace_path / "skills" / "broken" / "SKILL.md").write_text("# no frontmatter\n")
    _write_skill(
        config.workspace_path / "skills" / "needs",
        "name: needs\ndescription: Needs env.\nrequires:\n  env:\n    - NEEDS_TOKEN_X",
    )

    candidates: list[CandidateRecord] = []
    discover_skills(config, candidates=candidates)

    by_name: dict[str, list[str]] = {}
    for rec in candidates:
        by_name.setdefault(rec.name, []).append(rec.outcome)

    # First-found wins; the three lower tiers are shadowed, not dropped silently.
    assert by_name["dupe"].count("selected") == 1
    assert by_name["dupe"].count("shadowed") == 3
    assert "rejected" in by_name["broken"]
    assert "skipped-env" in by_name["needs"]

    selected = next(r for r in candidates if r.outcome == "selected" and r.name == "dupe")
    assert selected.tier == "workspace"
    shadowed = [r for r in candidates if r.outcome == "shadowed"]
    assert {r.tier for r in shadowed} == {"admin", "bundled", "extra"}
    assert all(r.winner_location is not None for r in shadowed)


def test_discover_without_accumulator_is_unchanged(config):
    """No candidates list passed — behavior must be exactly as before."""
    _write_skill(config.workspace_path / "skills" / "solo", "name: solo\ndescription: Solo.")
    skills = discover_skills(config)
    assert "solo" in [s.name for s in skills]


# -- explanation views ---------------------------------------------------------


def test_explain_collision_names_winner_and_each_shadowed(config, tmp_path, monkeypatch):
    bundled = _simulate_bundled(monkeypatch, tmp_path)
    extras = _add_extra_root(config, tmp_path)
    _write_skill(config.workspace_path / "skills" / "dupe", "name: dupe\ndescription: WS.")
    _write_skill(config.agent_path / "skills" / "dupe", "name: dupe\ndescription: Admin.")
    _write_skill(bundled / "dupe", "name: dupe\ndescription: Bundled.")
    _write_skill(extras / "dupe", "name: dupe\ndescription: Extra.")

    text = explain_skill_resolution(config, name="dupe")

    # The winner is identified by tier and location.
    assert "selected: workspace tier" in text
    assert display_skill_path(config, config.workspace_path / "skills" / "dupe") in text
    # Every shadowed alternative is named with its tier.
    for tier in ("admin", "bundled", "extra"):
        assert f"{tier} tier" in text
    assert text.count("shadowed by") == 3


def test_explain_prompt_only_override_shows_inherited_tool_provider(config, tmp_path):
    """A prompt-only workspace override reports the separate tool origin + its tier."""
    extras = _add_extra_root(config, tmp_path)
    _write_skill(
        config.workspace_path / "skills" / "widget",
        "name: widget\ndescription: WS prompt-only override.",
    )
    _write_skill(
        extras / "widget",
        "name: widget\ndescription: Extra tools provider.",
        tools_py=True,
    )

    text = explain_skill_resolution(config, name="widget")

    # Prompt body origin is the workspace tier...
    assert "selected: workspace tier" in text
    # ...and the native tools origin is reported separately as inherited
    # from the extra-tier provider, not conflated with the body location.
    assert "INHERITED" in text
    assert "extra tier" in text
    assert display_skill_path(config, extras / "widget") in text


def test_explain_own_tools_not_marked_inherited(config):
    _write_skill(
        config.workspace_path / "skills" / "owny",
        "name: owny\ndescription: Own tools.",
        tools_py=True,
    )
    text = explain_skill_resolution(config, name="owny")
    assert "own tools.py" in text
    assert "INHERITED" not in text


def test_explain_missing_env_skipped_with_actionable_reason(config, monkeypatch):
    monkeypatch.delenv("NEEDS_TOKEN_X", raising=False)
    _write_skill(
        config.workspace_path / "skills" / "needs",
        "name: needs\ndescription: Needs env.\nrequires:\n  env:\n    - NEEDS_TOKEN_X",
    )

    text = explain_skill_resolution(config, name="needs")
    assert "skipped" in text
    assert "NEEDS_TOKEN_X" in text

    # Once the requirement is met, the same scan selects it.
    monkeypatch.setenv("NEEDS_TOKEN_X", "present")
    text2 = explain_skill_resolution(config, name="needs")
    assert "selected: workspace tier" in text2
    assert "skipped" not in text2


def test_explain_rejected_candidate_has_actionable_reason(config):
    (config.workspace_path / "skills" / "broken").mkdir(parents=True)
    (config.workspace_path / "skills" / "broken" / "SKILL.md").write_text("# no frontmatter\n")

    text = explain_skill_resolution(config, name="broken")
    assert "rejected" in text
    assert "frontmatter" in text.lower()


def test_explain_ignored_workspace_capability_requests(config):
    """auto-approve/always-loaded requested on a workspace skill are explained as ignored."""
    _write_skill(
        config.workspace_path / "skills" / "self",
        "name: self\ndescription: Self.\nauto-approve: true\nalways-loaded: true",
    )

    text = explain_skill_resolution(config, name="self")
    assert "auto-approve" in text
    assert "cannot self-approve" in text
    assert "always-loaded" in text
    assert "cannot always-load" in text
    # The trust report uses the existing capability check.
    assert "grants capability — no" in text


def test_explain_config_always_loaded_ignored_for_workspace(config):
    _write_skill(config.workspace_path / "skills" / "self", "name: self\ndescription: Self.")
    config.skills_always_loaded = ["self"]

    text = explain_skill_resolution(config, name="self")
    assert "skills_always_loaded" in text
    assert "cannot always-load" in text


def test_explain_promoted_workspace_skill_noted(config):
    _write_skill(config.workspace_path / "skills" / "solo", "name: solo\ndescription: Solo.")
    config.trusted_workspace_skills = ["solo"]

    text = explain_skill_resolution(config, name="solo")
    assert "promoted" in text
    assert "trusted_workspace_skills" in text


def test_explain_unknown_name_lists_considered_names(config):
    _write_skill(config.workspace_path / "skills" / "solo", "name: solo\ndescription: Solo.")
    text = explain_skill_resolution(config, name="nope")
    assert "nope" in text
    assert "solo" in text  # the considered-names hint


def test_explain_default_covers_notable_skills_only(config):
    _write_skill(config.workspace_path / "skills" / "clean", "name: clean\ndescription: Clean.")
    _write_skill(config.agent_path / "skills" / "dupe", "name: dupe\ndescription: Admin.")
    _write_skill(config.workspace_path / "skills" / "dupe", "name: dupe\ndescription: WS.")

    text = explain_skill_resolution(config)
    assert "dupe" in text  # collision is notable
    assert "clean" not in text  # a lone clean winner has no story to tell


def test_explain_all_clean_reports_so(config, tmp_path, monkeypatch):
    _simulate_bundled(monkeypatch, tmp_path)  # empty bundled dir — no real bundled skills
    _write_skill(config.workspace_path / "skills" / "clean", "name: clean\ndescription: Clean.")
    text = explain_skill_resolution(config)
    assert "without shadowing" in text


# -- read-only guarantees ------------------------------------------------------


def test_explain_does_not_mutate_state_or_import_untrusted_tools(ctx):
    """Explain must not touch the live catalog, activated skills, or permissions,
    and must not import a workspace-tier tools.py (it raises on import)."""
    before = ctx.config.discovered_skills
    activated_before = set(ctx.skills.activated)

    d = ctx.config.workspace_path / "skills" / "boom"
    _write_skill(
        d,
        "name: boom\ndescription: Boom.",
        tools_py="raise RuntimeError('tools.py imported during explain')\n",
    )

    text = tool_skill_explain(ctx, name="boom")
    assert "selected: workspace tier" in text
    # Live state untouched.
    assert ctx.config.discovered_skills is before
    assert set(ctx.skills.activated) == activated_before
    assert not (ctx.config.agent_path / "skill_permissions.json").exists()


def test_explain_winner_consistent_with_actual_discovery(config, tmp_path, monkeypatch):
    """The explained winner must be the same skill discovery actually returns."""
    bundled = _simulate_bundled(monkeypatch, tmp_path)
    _write_skill(bundled / "dupe", "name: dupe\ndescription: Bundled.")
    _write_skill(config.agent_path / "skills" / "dupe", "name: dupe\ndescription: Admin.")
    _write_skill(config.workspace_path / "skills" / "dupe", "name: dupe\ndescription: WS.")

    skills = discover_skills(config)
    winner = next(s for s in skills if s.name == "dupe")
    assert winner.trust_tier == "workspace"

    text = explain_skill_resolution(config, name="dupe")
    assert "selected: workspace tier" in text
    assert display_skill_path(config, winner.location) in text
    # The activation gate is unchanged: workspace tier still cannot grant.
    assert "grants capability — no" in text


def test_explain_reflects_file_changes_without_refresh(config):
    """A second explain after a file change sees the new resolution (fresh scan)."""
    _write_skill(config.agent_path / "skills" / "solo", "name: solo\ndescription: Admin.")
    text1 = explain_skill_resolution(config, name="solo")
    assert "selected: admin tier" in text1
    assert "shadowed" not in text1

    _write_skill(config.workspace_path / "skills" / "solo", "name: solo\ndescription: WS.")
    text2 = explain_skill_resolution(config, name="solo")
    assert "selected: workspace tier" in text2
    assert "shadowed" in text2


def test_explain_does_not_leak_secret_values_or_host_paths(config, tmp_path, monkeypatch):
    monkeypatch.setenv("WIDGET_TOKEN_X", "super-secret-value")
    _write_skill(
        config.workspace_path / "skills" / "needs-token",
        "name: needs-token\ndescription: Widget.\nrequires:\n  env:\n    - WIDGET_TOKEN_X",
    )
    external = tmp_path / "outside" / "ext-only"
    config.extra_skill_paths = [str(tmp_path / "outside")]
    _write_skill(external, "name: ext-only\ndescription: External.")

    # Env var NAMES are actionable, values are not.
    text = explain_skill_resolution(config, name="needs-token")
    assert "super-secret-value" not in text  # satisfied env value never echoed
    _write_skill(
        config.workspace_path / "skills" / "needs-setup",
        "name: needs-setup\ndescription: Widget.\nrequires:\n  env:\n    - NEEDS_SETUP_Y",
    )
    text_skipped = explain_skill_resolution(config, name="needs-setup")
    assert "NEEDS_SETUP_Y" in text_skipped  # the missing name is actionable
    assert "super-secret-value" not in text_skipped
    # The external skill's full host path is redacted to trailing segments.
    text2 = explain_skill_resolution(config, name="ext-only")
    assert str(external) not in text2
    assert "ext-only" in text2


# -- tool surface --------------------------------------------------------------


def test_skill_explain_tool_registered_read_only():
    assert "skill_explain" in SKILL_TOOLS
    defs = {td["function"]["name"]: td for td in SKILL_TOOL_DEFINITIONS}
    assert defs["skill_explain"]["writes"] is False


def test_tool_skill_explain_default_and_lookup(ctx, tmp_path):
    d = ctx.config.workspace_path / "skills" / "dupe"
    _write_skill(d, "name: dupe\ndescription: WS.")
    agent_d = ctx.config.agent_path / "skills" / "dupe"
    _write_skill(agent_d, "name: dupe\ndescription: Admin.")

    default_text = _text(tool_skill_explain(ctx))
    assert "dupe" in default_text

    named = _text(tool_skill_explain(ctx, name="dupe"))
    assert "selected: workspace tier" in named

    missing = _text(tool_skill_explain(ctx, name="ghost"))
    assert "ghost" in missing
    assert "dupe" in missing  # considered-names hint
