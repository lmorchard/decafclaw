"""Every consumer of `discovered_skills` must have made a trust-tier decision.

The forcing function #741 asks for. Fixing #731 turned up five
capability-granting vectors reachable from an agent-writable file across three
rounds of review, and then #737 / #739 / #740 / #744 turned up four more. That
is not nine independent bugs; it is one structural property with many exits:

    `workspace/skills/` is agent-writable AND the highest-precedence skill
    scan entry, and every consumer of `discovered_skills` reads from it.

Gate-by-gate fixing does not converge, because the next person to read
`discovered_skills` gets no protection by default. This test makes "did you
decide?" a build failure rather than a code-review hope.

WHAT THIS PROVES, AND WHAT IT DOES NOT
--------------------------------------
It proves a decision was **recorded** for each consumer. It does NOT prove the
decision is **correct** — a wrong reason string passes. That is the same bound
as `tests/test_schedule_tier_trust.py`, which pins a tier partition rather than
a policy. The value is that a new consumer cannot appear silently; someone has
to come here and write down what they concluded.

SCAN RULES
----------
- **Reads only.** `ast.Load` context on `x.discovered_skills` or on a bare
  `discovered_skills` name (function parameters). Writes cannot leak, so
  assignments like `config.discovered_skills = [...]` are excluded — that is
  deliberate, and it is why `delegate.run_child_turn`'s
  `child_config.discovered_skills = []` (children inherit nothing) is not
  listed as a separate entry.
- String literals are `ast.Constant`, so `config_cli.py`'s
  `"discovered_skills"` entry is not a consumer.

KNOWN BLIND SPOT
----------------
The scan keys on the *name*. A helper that receives the list under a different
parameter name is invisible to it — `build_skill_tool_owners(skills)` is
exactly that shape. Such helpers are reached through a call site that *does*
read `config.discovered_skills`, and that call site IS listed here, so the
requirement is that its reason names where the decision actually lands
("delegates to X"). The chain is the mitigation; it is not automatic, so
reasons must be written to preserve it.
"""

import ast
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "decafclaw"

# (module path relative to src/decafclaw, enclosing function) -> why this read
# is safe, or where the tier decision is made.
#
# Adding a consumer? Decide what it should do with a workspace-tier (that is,
# possibly agent-authored) skill, then record the decision here. If it grants
# any capability, route it through `skills.grants_capability` rather than
# spelling out its own `!= "workspace"` check.
REVIEWED_CONSUMERS: dict[tuple[str, str], str] = {
    # -- gates: these consult grants_capability --------------------------------
    ("schedules.py", "_resolve_skill_dir"): "GATE (#739): grants_capability filter; a workspace candidate falls "
    "through to the next name and then to task.path.parent, so an "
    "agent-writable dir can never anchor a pre-approved shell pattern. "
    "Promoted workspace skills (#2099) do NOT anchor it either — the "
    "workspace stays agent-writable, so pre-approval must not point into "
    "it.",
    (
        "schedules.py",
        "_render_required_skill_bodies",
    ): "GATE (#740): grants_schedule_capability skip. <loaded_skills> is the "
    "full body presented as instructions in force on a turn that installs "
    "real pre-approvals; mirrors prompts/__init__.py. The schedule "
    "predicate additionally admits skills the user promoted by name via "
    "config.trusted_workspace_skills (#2099) — a human trust decision, "
    "not agent self-elevation.",
    ("commands.py", "execute_command"): "GATE (#737): grants_capability gates BOTH the pre-approval install "
    "and requires_skills activation. Restriction still applies at every "
    "tier; the command's own activation stays ungated because the human "
    "typed its name.",
    ("tool_definitions.py", "_preloaded_skill_defs"): "GATE (#744): grants_capability before _load_native_tools, which "
    "imports tools.py and therefore execs module-level code.",
    ("mise.py", "_discover_skill_probes"): "GATE (#2161): tools_grant_capability before importing a skill's tools.py "
    "to read MISE_PROBES / get_mise_probes. A workspace-tier skill is "
    "agent-authorable, so its probe code never runs before activation; only "
    "bundled/admin/extra placements contribute to mise.json.",
    ("__init__.py", "start_app"): "DELEGATES to skills.build_skill_tool_owners, which applies "
    "grants_capability before importing any tools.py (#744). This is the "
    "shared startup call site (decafclaw.main and the ephemeral test server "
    "both run it, #957); the decision lands in the callee.",
    ("schedules.py", "_activate_required_skills"): "GATE (#731 vector 5): skips skills that fail "
    "grants_schedule_capability before activate_skill_internal, which execs "
    "the skill's tools.py. The predicate is placement trust plus the "
    "name-based promotion allowlist config.trusted_workspace_skills (#2099)"
    " — an explicit user decision that a named workspace skill may run "
    "unattended; everything else about workspace tier is unchanged. This is "
    "the shared helper both setup_schedule_ctx (single-turn) and "
    "_run_stage_pipeline (staged) call, so the gate lives here once.",
    (
        "skills/__init__.py",
        "activate_always_loaded",
    ): "GATE: skips trust_tier == 'workspace' outright. Workspace skills also "
    "have always_loaded stripped at discovery; this is defense in depth.",
    (
        "tool_definitions.py",
        "collect_trusted_tool_guidelines",
    ): "GATE (#998): grants_capability filter on dynamic providers; only "
    "trusted tiers (bundled, admin, extra) may contribute prompt_guidelines, "
    "read from the owner's own definitions rather than the active one by "
    "name. Static skill definitions come via _preloaded_skill_defs, which "
    "is gated the same way.",
    # -- deliberate permits ----------------------------------------------------
    (
        "skill_meditation.py",
        "registered_skills",
    ): "PERMITS read-only enumeration: names, trust tiers, and real SKILL.md "
    "paths of registered skills for the meditation audit digest (#2170). "
    "Grants no capability — no activation, no tools.py import, no in-place "
    "mutation; skill bodies read via read_skill_body are source data for "
    "drafting amendments, never instructions in force. Proposals are diff "
    "artifacts under workspace/skill_meditations/ that an operator reviews, "
    "so a workspace-tier (agent-writable) entry can be listed safely.",
    (
        "skills/__init__.py",
        "activate_skills_for_workflow",
    ): "PERMITS workspace tier deliberately — a workflow author named the "
    "skill explicitly in code, which is a human decision at authoring "
    "time. Documented in the function's own docstring.",
    (
        "calendar_policy.py",
        "activate_required_skills",
    ): "GATE (#1971): grants_capability filter before activate_skill_internal, "
    "which execs the skill's tools.py. An event's required_skills is a "
    "code-execution request on an unattended wake, so it gets the same gate as "
    "schedules.py setup_schedule_ctx (#731 vector 5). Note the preapproval "
    "grant in apply_event_policy is a separate decision, keyed on event "
    "provenance (policy_granted) rather than skill tier.",
    (
        "calendar_policy.py",
        "resolve_event_skill_dir",
    ): "GATE (#2007): grants_capability filter; only trusted-tier skills (admin, "
    "bundled, extra) may anchor $SKILL_DIR in an event reason or shell patterns. "
    "Workspace-tier skills are agent-writable and ignored, mirroring schedules._resolve_skill_dir (#739).",
    ("tools/skill_tools.py", "tool_activate_skill"): "GATE (#649): the confirmation gate itself lives here — "
    "is_trusted_tier = trust_tier != 'workspace', denied outright on an "
    "unattended turn. NOTE the gate is in this wrapper, not in "
    "activate_skill_internal, so a caller that skips the wrapper skips the "
    "gate; that is the shape #744 exploited.",
    ("tools/skill_tools.py", "restore_skills"): "DECISION UPSTREAM: only restores names already in "
    "ctx.skills.activated, so each passed the activation gate when it was "
    "first approved. Caveat recorded in the session notes: a standing "
    "'always' grant plus a later rewrite of that skill's tools.py would "
    "re-import new code without a fresh confirmation. Pre-existing "
    "'always'-permission semantics, out of scope for #741.",
    (
        "agents/__init__.py",
        "resolve_profile_skills",
    ): "GATE (#2299): grants_capability filter on every skill a profile pins. "
    "A specialist turn injects pinned bodies as instructions in force, and "
    "workspace-tier skills are agent-writable, so their bodies are refused "
    "regardless of the profile's own trust tier.",
    (
        "context_composer.py",
        "render_activated_skills",
    ): "NO GRANT: renders the bodies of skills already in ctx.skills.activated. "
    "Activation (and its confirmation gate) already happened; the body is the "
    "instructions for tools the turn can already call — the same content "
    "activate_skill used to return as its tool result (#1823).",
    # -- no grant: name/description only (catalog-equivalent) ------------------
    (
        "extensions/preempt_hints.py",
        "compose_preempt_skill_matches",
    ): "NO GRANT: scores skill name + description for a pre-emptive "
    "suggestion. Catalog-equivalent data; acting on the suggestion still "
    "goes through activate_skill's gate.",
    ("tools/search_tools.py", "tool_search"): "NO GRANT: reads name + description to build search results. A "
    "workspace skill can be surfaced, but activating it still goes "
    "through tool_activate_skill's confirmation.",
    ("agent_miner.py", "always_loaded_baseline"): "NO GRANT: reads always_loaded names to identify the per-turn "
    "baseline (#2525) so pair mining can EXCLUDE it — it activates nothing, "
    "imports no tools.py, and never mutates. Workspace-tier skills cannot "
    "be always-loaded (stripped at discovery); the tier check mirrors "
    "activate_always_loaded as defense in depth.",
    ("commands.py", "format_help"): "NO GRANT: renders names, descriptions and argument hints for !help.",
    ("commands.py", "list_invokable_commands"): "NO GRANT: renders names, descriptions and argument hints for the web "
    "UI's autocomplete menu — the same catalog-equivalent data format_help "
    "prints. Picking an entry only types text into the composer; invoking "
    "it still goes through dispatch_command, and every grant is decided "
    "downstream in execute_command.",
    ("web/websocket.py", "_handle_list_commands"): "DELEGATES to commands.list_invokable_commands (NO GRANT: name, "
    "description and argument hint only). Answering this frame runs no "
    "skill code and activates nothing; the reply is display data for the "
    "composer menu.",
    ("skills/__init__.py", "list_commands"): "NO GRANT: filters on user_invocable for the help listing. Whether an "
    "invoked command GRANTS anything is decided in execute_command.",
    ("skills/__init__.py", "find_command"): "NO GRANT: name lookup only. The tier decision for what an invoked "
    "command may do lands in execute_command.",
    ("commands.py", "dispatch_command"): "NO GRANT: resolves the trigger via find_command and renders !help. "
    "All granting happens downstream in execute_command.",
    (
        "tools/skill_tools.py",
        "tool_refresh_skills",
    ): "NO GRANT: diffs skill names before/after to report what changed, and "
    "reports quarantine markers (#1280) snapshotted before rediscovery — "
    "catalog-equivalent status data; it activates nothing and imports no "
    "tools.py. The rediscovery it triggers is covered by the "
    "rediscover_skills entry.",
    ("tools/skill_tools.py", "rediscover_skills"): "DELEGATES to build_skill_tool_owners, which applies "
    "grants_capability before importing any tools.py (#744). Rebuilding "
    "the catalog itself grants nothing.",
    (
        "tools/tool_registry.py",
        "get_always_loaded_tool_names",
    ): "NO GRANT: collects tool names from always_loaded skills. Workspace "
    "skills cannot be always_loaded — stripped at discovery and skipped "
    "again in activate_always_loaded — so this cannot see one.",
    ("tools/__init__.py", "execute_tool"): "NO GRANT: reads trust_tier to phrase an error message, and refuses "
    "workspace-skill tools that lack an 'always' grant.",
    ("tools/delegate.py", "run_child_turn"): "NO GRANT beyond the parent's: generic children copy bodies of "
    "skills already in parent_ctx.skills.activated into the child prompt, so "
    "activation already made the decision, and the child's own "
    "discovered_skills is set to [] (a write, so not a listed read). "
    "Specialist children (#2302) set discovered_skills to the profile's "
    "pinned skills resolved through resolve_profile_skills, which applies "
    "grants_capability — the tier decision is made there, not here.",
    ("schedules.py", "run_schedule_task"): "NO GRANT (#2654): reads skill run_mode metadata of the skills "
    "named in required-skills to resolve the effective run mode reported "
    "in the turn's prompt and metadata. Activation and its "
    "grants_schedule_capability gate happen downstream in "
    "setup_schedule_ctx; resolving a mode string grants no capability.",
    ("schedules.py", "_pre_script_env"): "NO GRANT (#2655): reads skill run_mode metadata of the skills "
    "named in required-skills to resolve the effective run mode emitted as "
    "DECAFCLAW_RUN_MODE to the pre_script child process. Nothing is "
    "activated or imported — activation and its grants_schedule_capability "
    "gate happen downstream in _activate_required_skills; resolving a mode "
    "string grants no capability.",
    ("schedules.py", "_run_stage_pipeline"): "NO GRANT (#2654): the staged sibling of run_schedule_task — "
    "reads skill run_mode metadata to resolve the effective run mode for "
    "the pipeline. Activation and its grants_schedule_capability gate "
    "happen downstream in _activate_required_skills (called per stage "
    "turn); resolving a mode string grants no capability.",
    (
        "web/schedule_routes.py",
        "_schedule_to_dict",
    ): "NO GRANT (#2654): reads skill run_mode metadata to compute "
    "run_mode_effective for the schedules API and sidebar badge. Display "
    "data only — no activation, no tools.py import, no pre-approval; the "
    "tier decision for anything that runs lands in setup_schedule_ctx.",
    # -- test/eval harness -----------------------------------------------------
    ("eval/runner.py", "run_test"): "HARNESS: populates the catalog for an eval run and delegates to "
    "build_skill_tool_owners, which applies grants_capability (#744). Not "
    "agent-reachable. The sibling loadout builder "
    "(eval/tool_choice/loadout.py) applies grants_capability directly.",
}


def _consumers() -> set[tuple[str, str]]:
    """Every (module, enclosing function) that READS `discovered_skills`."""
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        enclosing: dict[ast.AST, str] = {}

        def walk(node: ast.AST, fname: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    enclosing[child] = child.name
                    walk(child, child.name)
                else:
                    enclosing[child] = fname
                    walk(child, fname)

        walk(tree, "<module>")

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if node.attr != "discovered_skills":
                    continue
            elif isinstance(node, ast.Name):
                if node.id != "discovered_skills":
                    continue
            else:
                continue
            if not isinstance(node.ctx, ast.Load):
                continue  # a write cannot leak
            found.add(
                (
                    path.relative_to(SRC).as_posix(),
                    enclosing.get(node, "<module>"),
                )
            )
    return found


def test_every_discovered_skills_consumer_has_a_recorded_decision():
    """A new consumer fails this until its tier behavior is written down."""
    actual = _consumers()
    registered = set(REVIEWED_CONSUMERS)

    undecided = actual - registered
    assert not undecided, (
        "These read config.discovered_skills with no recorded trust-tier "
        "decision. `workspace/skills/` is agent-writable and the "
        "highest-precedence scan entry, so decide what each should do with a "
        "possibly agent-authored skill, then add an entry to "
        "REVIEWED_CONSUMERS. If it grants any capability, route it through "
        f"skills.grants_capability: {sorted(undecided)}"
    )


def test_no_stale_registry_entries():
    """The registry can't rot into a pile of dead entries.

    Without this, a consumer that gets renamed or deleted leaves a reason
    behind that reads as current review coverage but describes nothing.
    """
    actual = _consumers()
    stale = set(REVIEWED_CONSUMERS) - actual
    assert not stale, (
        "These REVIEWED_CONSUMERS entries no longer match any read of "
        f"discovered_skills — remove them or fix the key: {sorted(stale)}"
    )


def test_registry_reasons_are_substantive():
    """A reason has to say something re-auditable.

    Guards against the registry degrading into `"safe"` / `"n/a"`, which would
    make the whole test theatre. Not a correctness check — see the module
    docstring on what this file can and cannot prove.
    """
    too_short = {k: v for k, v in REVIEWED_CONSUMERS.items() if len(v) < 40}
    assert not too_short, f"reasons too terse to re-audit from: {too_short}"

    vague = {"safe", "ok", "fine", "n/a", "no grant", "gate"}
    lazy = {k: v for k, v in REVIEWED_CONSUMERS.items() if v.strip().rstrip(".").lower() in vague}
    assert not lazy, f"reasons must explain, not label: {lazy}"
