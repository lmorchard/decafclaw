"""Skills system — discovery, parsing, and catalog for Agent Skills standard."""

import ast
import logging
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from ..run_mode import _normalized_override

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Bundled skills directory (this package directory itself)
_BUNDLED_SKILLS_DIR = Path(__file__).parent


def _detect_repo_root() -> Path | None:
    """Auto-detect the DecafClaw repo root for `$DECAFCLAW_REPO`.

    Walks up from this file looking for a directory that has BOTH
    ``contrib/`` and ``pyproject.toml`` — the signature of a source
    checkout. Returns ``None`` when those markers aren't found (e.g.
    a wheel-only install), in which case `$DECAFCLAW_REPO` is left
    unset and `extra_skill_paths` entries that reference it will
    miss as before.
    """
    for parent in [_BUNDLED_SKILLS_DIR, *_BUNDLED_SKILLS_DIR.parents]:
        if (parent / "contrib").is_dir() and (parent / "pyproject.toml").is_file():
            return parent
    return None


_AUTO_REPO_ROOT = _detect_repo_root()


@dataclass
class SkillInfo:
    """Metadata for a discovered skill."""

    name: str
    description: str
    location: Path
    body: str = ""
    summary: str = ""
    has_native_tools: bool = False
    tools_location: Path | None = None
    tools_trust_tier: str | None = None
    requires_env: list[str] = field(default_factory=list)
    user_invocable: bool = True
    disable_model_invocation: bool = False
    allowed_tools: list[str] = field(default_factory=list)
    shell_patterns: list[str] = field(default_factory=list)
    context: str = "inline"  # "inline" or "fork"
    argument_hint: str = ""
    model: str = ""  # named model config, empty = inherit conversation model
    # Per-skill run-mode override (#2654): "auto" / "supervised" / "manual",
    # empty = inherit. When a scheduled turn involves several skills, the
    # most restrictive override wins (run_mode.most_restrictive). A
    # declaration only — trust tiers are unchanged (grants_capability).
    run_mode: str = ""
    requires_skills: list[str] = field(default_factory=list)
    always_loaded: bool = False
    auto_approve: bool = False  # bundled-only — skip activation confirmation
    # Scheduling: skills ship a SCHEDULE.md sidecar (not SKILL.md frontmatter).
    # See docs/behavior/schedules.md for the sidecar layout and overlay precedence.
    # Trust tier derived from placement at discovery time:
    #   "bundled" — src/decafclaw/skills/ (project author)
    #   "admin"   — data/{agent_id}/skills/ (user placed)
    #   "extra"   — extra_skill_paths entries (user configured)
    #   "workspace" — data/{agent_id}/workspace/skills/ (agent writable)
    # The bundled/admin/extra tiers are "trusted" — activation skips
    # confirmation, always-loaded is permitted. Workspace remains the
    # security boundary requiring explicit user approval. See
    # `grants_capability` for the predicate every capability-granting
    # consumer must route through.
    #
    # Defaults to the UNTRUSTED tier on purpose. `discover_skills` always
    # assigns the real tier from placement, so a SkillInfo that reaches a
    # consumer without one was built off the discovery path and has no
    # placement to vouch for it. Failing closed here means a future
    # constructor that forgets to set the tier loses capability rather than
    # silently gaining it.
    trust_tier: str = "workspace"
    # Name-based promotion allowlist (#2099): True when this skill was
    # discovered at the workspace tier but its frontmatter `name` appears in
    # `config.trusted_workspace_skills`, an explicit user decision that THIS
    # skill may run on scheduled (unattended) turns. Consulted only by
    # `grants_schedule_capability`; placement-based trust (`grants_capability`)
    # is unchanged, so interactive activation, pre-activation imports, and
    # always-loaded/auto-approve stripping all keep their workspace-tier
    # semantics. Set by `discover_skills`, never by a consumer.
    promoted: bool = False
    # Staging lifecycle (#1280): "draft" skills are staged for review —
    # excluded from the default prompt catalog and tool lists until a
    # management path promotes them (`promote_skill`) or a caller opts in
    # with `discover_skills(include_drafts=True)`. "active" is the default —
    # what pre-#1280 skills without a `status` field get — and participates
    # normally. "archived" retires a skill: excluded even with
    # `include_drafts`. Status never changes the trust tier: a promoted
    # workspace skill is still agent-writable and still requires activation
    # confirmation (#649).
    status: str = "active"
    # Quarantine marker (#1280): set when a workspace-tier skill's tools.py
    # failed to load (activation or post-restart restore). Advisory state —
    # the failure already failed soft — recorded so `refresh_skills` can
    # report it and the next successful load clears it. Set via
    # `mark_quarantined`, never by a consumer.
    quarantined: bool = False

    def __post_init__(self):
        if self.has_native_tools and self.tools_location is None:
            self.tools_location = self.location


@dataclass
class CheckResult:
    """One pass/fail check produced during skill validation."""

    name: str  # "readable" | "frontmatter" | "name" | "description" | tools.py checks
    passed: bool
    message: str  # actionable on failure, descriptive on pass


@dataclass
class SkillValidation:
    """Result of validating a SKILL.md — the discovery-level accept/reject decision.

    `meta`/`body` carry the parsed frontmatter so callers (e.g.
    build_skill_info) don't re-parse. Checks are appended in order and
    short-circuit at the first failure.
    """

    path: Path
    checks: list[CheckResult]
    meta: dict | None = None
    body: str = ""

    @property
    def ok(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def first_failure(self) -> str | None:
        for c in self.checks:
            if not c.passed:
                return c.message
        return None


@dataclass
class SkillRejection:
    """A skill directory found during discovery but rejected, with the reason."""

    path: Path
    reason: str


@dataclass
class CandidateRecord:
    """Diagnostic record for one SKILL.md considered during a discovery pass.

    Produced by `discover_skills(candidates=...)` and consumed by
    `explain_skill_resolution` (#1145): one record per candidate, in scan
    order, so a read-only view can say which same-named definition won,
    which alternatives were shadowed/rejected/skipped, and where a winner's
    native tools actually come from. Recording is strictly observational —
    passing an accumulator never changes what discovery selects or grants.

    Outcomes:
    - ``"selected"`` — won its name and entered the catalog. Carries the
      tool-origin provenance (``has_tools``/``tools_location``/
      ``tools_trust_tier``/``tools_inherited``) and the capability verdicts
      (``grants``/``tools_grant``) computed by the existing
      `grants_capability`/`tools_grant_capability` checks, plus any
      capability requests trust policy ignored (``ignored``).
    - ``"shadowed"`` — valid, but a higher-precedence candidate already won
      this name. ``winner_location`` names the winning definition.
    - ``"rejected"`` — SKILL.md failed validation; ``reason`` is the
      actionable first failure (same text `rejections` carries).
    - ``"skipped-env"`` — valid, but `requires.env` vars are unset;
      ``reason`` lists them.
    """

    name: str
    tier: str
    path: Path  # the skill directory that was considered
    outcome: str  # "selected" | "shadowed" | "rejected" | "skipped-env"
    reason: str = ""
    winner_location: Path | None = None  # shadowed: where the winning definition lives
    # Winner-only provenance:
    has_tools: bool = False
    tools_location: Path | None = None  # where the native tools come from, if any
    tools_trust_tier: str | None = None  # trust tier of the tools' origin
    tools_inherited: bool = False  # True when the tools come from another skill's directory
    grants: bool = False  # grants_capability(info) for the winner
    tools_grant: bool = False  # tools_grant_capability(info) for the winner
    ignored: list[str] = field(default_factory=list)  # capability requests denied by trust policy
    promoted: bool = False  # schedule promotion applied via config.trusted_workspace_skills


def display_skill_path(config, path: Path | None) -> str:
    """Show a skill path relative to a meaningful root, redacting external ones.

    For paths under the workspace or agent root, the relative path is shown.
    For anything outside both roots (e.g. an absolute ``extra_skill_paths``
    entry), only the trailing ``<skill-dir>/<file>`` segments are echoed so
    host paths are not leaked into agent-visible output. Shared by
    `explain_skill_resolution` and the refresh_skills rejection display.
    A None path (no such location recorded) renders as "(unknown)".
    """
    if path is None:
        return "(unknown)"
    for root in (config.workspace_path, config.agent_path):
        try:
            return str(path.relative_to(root))
        except ValueError:
            continue
    return str(Path(*path.parts[-2:])) if len(path.parts) >= 2 else str(path)


def substitute_skill_placeholders(body: str, *, arguments: str = "", skill_dir: str = "") -> str:
    """Substitute `$ARGUMENTS`, positional (`$0`..`$n`), and `$SKILL_DIR`
    placeholders in a skill/schedule body.

    The single source of truth for placeholder expansion, shared by every
    entry point that renders a skill or schedule body: the command path
    (`commands.execute_command`), skill activation
    (`tools.skill_tools.activate_skill_internal`), the schedule path
    (`schedules._render_required_skill_bodies`), and the calendar wake
    prompt (`calendar_manager._build_prompt`). Keeping one implementation
    stops them from drifting apart — they must expand the same
    placeholders identically.

    Supported placeholders:
    - `$ARGUMENTS` — the full argument string (replaced even when empty)
    - `$0`, `$1`, ... — positional arguments (left literal if out of range)
    - `$SKILL_DIR` — the skill's directory path (replaced only when set)

    When no placeholder is present and `arguments` is non-empty, the
    arguments are appended as a trailing ``ARGUMENTS: ...`` block so an
    untemplated body still receives them.
    """
    # Always replace placeholders, even with empty arguments.
    positional = arguments.split() if arguments else []
    has_placeholders = "$ARGUMENTS" in body or re.search(r"\$\d+", body)

    # Replace positional: $0, $1, $2, ...
    def _replace_positional(match):
        idx = int(match.group(1))
        if idx < len(positional):
            return positional[idx]
        return match.group(0)  # leave unreplaced if out of range

    result = re.sub(r"\$(\d+)", _replace_positional, body)

    # Replace $ARGUMENTS with the full string.
    result = result.replace("$ARGUMENTS", arguments)

    # Replace $SKILL_DIR with the skill directory path.
    if skill_dir:
        result = result.replace("$SKILL_DIR", skill_dir)

    # If no placeholders existed at all and there are arguments, append them.
    if not has_placeholders and arguments:
        result = result.rstrip() + f"\n\nARGUMENTS: {arguments}"

    return result


def _static_tool_names(tools_py: Path) -> set[str]:
    """Best-effort tool names declared in a tools.py source, without executing it.

    Parses with ``ast`` and reads literal ``TOOL_DEFINITIONS`` entries
    (``function.name`` strings) and ``TOOLS`` dict keys. Names built
    dynamically (comprehensions, helpers, ``get_tools`` providers) are
    invisible to a static read — the collision gate is best-effort by
    design: it must never import an untrusted skill's tools.py just to
    collect names, because importing execs module-level code and only
    trusted tiers may do that before activation (#744). A file that fails
    to parse contributes no names here; the loader's contract check and
    ``skill_validate``'s import check report that failure with better
    diagnostics.
    """
    names: set[str] = set()
    try:
        tree = ast.parse(tools_py.read_text())
    except (OSError, SyntaxError):
        return names
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id == "TOOL_DEFINITIONS" and isinstance(node.value, ast.List | ast.Tuple):
                for elt in node.value.elts:
                    if not isinstance(elt, ast.Dict):
                        continue
                    for key, val in zip(elt.keys, elt.values):
                        if isinstance(key, ast.Constant) and key.value == "function" and isinstance(val, ast.Dict):
                            for k2, v2 in zip(val.keys, val.values):
                                if (
                                    isinstance(k2, ast.Constant)
                                    and k2.value == "name"
                                    and isinstance(v2, ast.Constant)
                                    and isinstance(v2.value, str)
                                    and v2.value
                                ):
                                    names.add(v2.value)
            elif target.id == "TOOLS" and isinstance(node.value, ast.Dict):
                for key in node.value.keys:
                    if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value:
                        names.add(key.value)
    return names


_core_tool_names_cache: set[str] | None = None
_bundled_tool_owners_cache: dict[str, Path] | None = None
_reserved_tool_names_cache: set[str] | None = None


def core_tool_names() -> set[str]:
    """Names of the built-in tools declared by the registry (computed once).

    Read from ``decafclaw.tools.TOOL_DEFINITIONS`` — the same registry the
    runtime dispatches against — so a rename there moves the collision gate
    with it. Function-level import because ``tools`` imports ``skills`` at
    module level; the cycle only exists during import, not at call time.
    """
    global _core_tool_names_cache
    if _core_tool_names_cache is None:
        names: set[str] = set()
        try:
            from ..tools import TOOL_DEFINITIONS  # noqa: PLC0415 — breaks skills→tools cycle

            for td in TOOL_DEFINITIONS:
                fn = td.get("function") if isinstance(td, dict) else None
                name = fn.get("name") if isinstance(fn, dict) else None
                if isinstance(name, str) and name:
                    names.add(name)
        except Exception as exc:  # noqa: BLE001 — a registry import failure must not break validation
            log.warning("collision gate could not read the core tool registry: %s", exc)
        _core_tool_names_cache = names
    return _core_tool_names_cache


def _bundled_tool_owners() -> dict[str, Path]:
    """Map each bundled-skill tool name to the tools.py that declares it.

    Provenance matters for the collision gate: a skill declaring a tool
    name its OWN tools.py already declares is not colliding with itself,
    while a different skill declaring that name is. First declaration wins
    (matches discovery precedence), so a duplicate name owned by two
    bundled tools.py files attributes to the first.
    """
    global _bundled_tool_owners_cache
    if _bundled_tool_owners_cache is None:
        owners: dict[str, Path] = {}
        for skill_dir in _iter_skill_dirs(_BUNDLED_SKILLS_DIR):
            tools_py = skill_dir / "tools.py"
            if tools_py.is_file():
                for name in _static_tool_names(tools_py):
                    owners.setdefault(name, tools_py)
        _bundled_tool_owners_cache = owners
    return _bundled_tool_owners_cache


def reserved_tool_names() -> set[str]:
    """Tool names an agent-authored skill must not shadow (computed once).

    The union of the core registry's tool names (:func:`core_tool_names`)
    and the tool names bundled skills declare in their tools.py. A skill
    declaring any of these — from another skill's tools.py — would shadow
    an existing tool at dispatch time (``execute_tool`` checks
    ``ctx.tools.extra`` before the global registry), so
    :func:`validate_skill_md` rejects it (#1280).
    """
    global _reserved_tool_names_cache
    if _reserved_tool_names_cache is None:
        names = set(core_tool_names())
        names |= set(_bundled_tool_owners())
        _reserved_tool_names_cache = names
    return _reserved_tool_names_cache


def _reserved_name_collisions(skill_dir: Path, name: str) -> list[str]:
    """Collision reports for a skill's name and its declared tool names (#1280).

    Empty list when nothing collides. The skill's own tools.py is read
    statically (never imported — #744), so a syntactically broken tools.py
    contributes no names here; the loader and ``skill_validate`` report
    that failure with better diagnostics. A name this skill's own tools.py
    declares is not a collision with itself — only names owned by another
    skill (or the core registry) are.
    """
    problems: list[str] = []
    reserved = reserved_tool_names()
    own_tools_py = skill_dir / "tools.py"
    if name and name in reserved:
        owner = _bundled_tool_owners().get(name)
        # A bundled name owned by this skill's OWN tools.py is not a
        # collision with itself (the bundled `web_research` skill is named
        # after its own tool). Core names have no file owner, so they
        # always collide — with or without a tools.py of their own.
        self_owned = own_tools_py.is_file() and owner == own_tools_py
        if not self_owned:
            problems.append(
                f"skill name {name!r} collides with a core or bundled-skill tool "
                f"name — rename the skill so it does not shadow an existing tool"
            )
    if own_tools_py.is_file():
        owners = _bundled_tool_owners()
        colliding = sorted(n for n in _static_tool_names(own_tools_py) & reserved if owners.get(n) != own_tools_py)
        if colliding:
            problems.append(
                f"tool name(s) {', '.join(repr(c) for c in colliding)} declared in tools.py "
                f"collide with core or bundled-skill tool names — rename them so they do "
                f"not shadow existing tools"
            )
    return problems


def validate_skill_md(path: Path) -> SkillValidation:
    """Run the discovery-level checks on a SKILL.md — THE accept/reject decision.

    Checks run in order and short-circuit at the first failure (you can't
    check `name` without frontmatter). Frontmatter is parsed exactly once
    and returned via `meta`/`body` for build_skill_info to reuse.
    """
    checks: list[CheckResult] = []

    try:
        text = path.read_text()
    except OSError as e:
        checks.append(CheckResult("readable", False, f"cannot read SKILL.md: {e}"))
        return SkillValidation(path=path, checks=checks)
    checks.append(CheckResult("readable", True, "SKILL.md is readable"))

    meta, body = _split_frontmatter(text)
    if meta is None:
        checks.append(
            CheckResult(
                "frontmatter",
                False,
                "no valid YAML frontmatter — needs a '---' delimited block of "
                "parseable YAML at the top (check the opening/closing '---' "
                "delimiters and the YAML syntax between them)",
            )
        )
        return SkillValidation(path=path, checks=checks, body=text)
    checks.append(CheckResult("frontmatter", True, "valid YAML frontmatter"))

    if not meta.get("name"):
        checks.append(
            CheckResult(
                "name",
                False,
                "missing required 'name' field in frontmatter",
            )
        )
        return SkillValidation(path=path, checks=checks, meta=meta, body=body)
    checks.append(CheckResult("name", True, f"name: {meta['name']}"))

    if not meta.get("description"):
        checks.append(
            CheckResult(
                "description",
                False,
                "missing required 'description' field in frontmatter",
            )
        )
        return SkillValidation(path=path, checks=checks, meta=meta, body=body)
    checks.append(CheckResult("description", True, "description present"))

    # Collision gate (#1280): a skill whose name or declared tool names
    # shadow core/bundled tool names is rejected here, at the validation
    # boundary, instead of shadowing silently at dispatch time.
    collisions = _reserved_name_collisions(path.parent, str(meta["name"]))
    if collisions:
        checks.append(CheckResult("tool_collisions", False, "; ".join(collisions)))
        return SkillValidation(path=path, checks=checks, meta=meta, body=body)
    checks.append(CheckResult("tool_collisions", True, "no tool-name collisions with core or bundled tools"))

    return SkillValidation(path=path, checks=checks, meta=meta, body=body)


def build_skill_info(result: SkillValidation) -> SkillInfo:
    """Build a SkillInfo from a validated (ok) result. Caller ensures result.ok.

    trust_tier is left at its default and assigned by discover_skills.
    """
    meta = result.meta or {}
    skill_dir = result.path.parent
    has_native_tools = (skill_dir / "tools.py").exists()
    tools_location = skill_dir if has_native_tools else None

    requires = meta.get("requires", {})
    requires_env = requires.get("env", []) if isinstance(requires, dict) else []

    allowed_tools, shell_patterns = _parse_allowed_tools(meta.get("allowed-tools", ""))

    return SkillInfo(
        name=meta["name"],
        description=meta["description"],
        location=skill_dir,
        body=result.body.strip(),
        summary=str(meta.get("summary", "")).strip() if meta.get("summary") else "",
        has_native_tools=has_native_tools,
        tools_location=tools_location,
        requires_env=requires_env,
        user_invocable=meta.get("user-invocable", meta.get("user_invocable", True)),
        disable_model_invocation=meta.get("disable-model-invocation", meta.get("disable_model_invocation", False)),
        allowed_tools=allowed_tools,
        shell_patterns=shell_patterns,
        context=meta.get("context", "inline"),
        argument_hint=meta.get("argument-hint", ""),
        model=meta.get("model", meta.get("effort", "")),
        run_mode=_normalized_override(
            meta.get("run-mode", meta.get("run_mode", "")),
            context=f"skill {meta.get('name', skill_dir.name)!r}",
        ),
        requires_skills=_coerce_str_list(meta.get("required-skills", [])),
        always_loaded=bool(meta.get("always-loaded", False)),
        auto_approve=bool(meta.get("auto-approve", False)),
        # Staging lifecycle (#1280): absent status means "active", which is
        # what every pre-#1280 SKILL.md carries by default. Normalized so
        # "Draft"/" draft " still stage correctly; unrecognized values are
        # treated as active by discover_skills (only "draft"/"archived" are
        # special).
        status=str(meta.get("status") or "active").strip().lower(),
    )


def parse_skill_md(path: Path) -> SkillInfo | None:
    """Parse a SKILL.md into a SkillInfo, or None if invalid.

    Thin wrapper over validate_skill_md → build_skill_info so the
    accept/reject decision lives in exactly one place.
    """
    result = validate_skill_md(path)
    if not result.ok:
        log.warning(f"Rejected skill {path}: {result.first_failure}")
        return None
    return build_skill_info(result)


_SCOPED_SHELL_RE = re.compile(r"^shell\((.+)\)$")


def _parse_allowed_tools(raw: str) -> tuple[list[str], list[str]]:
    """Parse allowed-tools string into (tool_names, shell_patterns).

    Entries like "shell(pattern)" are extracted as scoped shell patterns.
    Bare "shell" and other tool names go into the tool_names list.
    """
    if not raw:
        return [], []

    tools: list[str] = []
    patterns: list[str] = []

    # Handle both comma-separated string and YAML list formats
    entries = raw if isinstance(raw, list) else raw.split(",")
    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue
        m = _SCOPED_SHELL_RE.match(entry)
        if m:
            patterns.append(m.group(1).strip())
        else:
            tools.append(entry)

    return tools, patterns


def _coerce_str_list(value) -> list[str]:
    """Coerce a YAML value to a list of strings (handles scalar or None)."""
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def _frontmatter_span(text: str) -> tuple[str, str] | None:
    """Locate the frontmatter block. Returns (frontmatter_text, body_text).

    Returns None when the text has no opening ``---`` or no closing
    delimiter. Sole owner of the delimiter arithmetic so the parsed and
    raw views cannot disagree about where the block ends.
    """
    stripped = text.strip()
    if not stripped.startswith("---"):
        return None
    end = stripped.find("\n---", 3)
    if end == -1:
        return None
    return stripped[3:end].strip(), stripped[end + 4 :]


def _extract_frontmatter_text(text: str) -> str:
    """The raw YAML frontmatter block, without the ``---`` delimiters.

    Empty string when there is no well-formed frontmatter. Used to show
    what is actually on disk, including keys the parser ignores.
    """
    span = _frontmatter_span(text)
    return span[0] if span else ""


def _split_frontmatter(text: str) -> tuple[dict | None, str]:
    """Split YAML frontmatter from markdown body.

    Returns (parsed_dict, body_str). parsed_dict is None
    if no valid frontmatter delimiters found or YAML is invalid.
    """
    span = _frontmatter_span(text)
    if span is None:
        return None, text
    frontmatter_str, body = span

    try:
        parsed = yaml.safe_load(frontmatter_str)
    except yaml.YAMLError as e:
        log.warning(f"Unparseable YAML frontmatter: {e}")
        return None, text

    if not isinstance(parsed, dict):
        return None, text

    return parsed, body


def resolve_config_paths(config, entries: Iterable[str] | None) -> list[Path]:
    """Resolve user-configured external paths (skills, agents).

    For each entry: expand $VARS and ~, then anchor relative paths to
    config.agent_path (matching vault_root). Order is preserved.

    Two variables are auto-populated from the detected source-checkout
    root (see ``_detect_repo_root``) when unset, so entries work out of the
    box:

    - ``$DECAFCLAW_REPO`` — the repo root.
    - ``$CONTRIB`` — shorthand for ``$DECAFCLAW_REPO/contrib``. Useful
      for compact entries like ``$CONTRIB/skills/<name>``.

    Explicit env-var settings always win. ``$CONTRIB`` is derived from
    the resolved value of ``$DECAFCLAW_REPO`` — set ``DECAFCLAW_REPO``
    to point at a different checkout and ``$CONTRIB`` follows.
    """
    if "DECAFCLAW_REPO" not in os.environ and _AUTO_REPO_ROOT is not None:
        os.environ["DECAFCLAW_REPO"] = str(_AUTO_REPO_ROOT)
    if "CONTRIB" not in os.environ and "DECAFCLAW_REPO" in os.environ:
        os.environ["CONTRIB"] = os.path.join(os.environ["DECAFCLAW_REPO"], "contrib")

    resolved: list[Path] = []
    for raw in entries or []:
        expanded = os.path.expandvars(str(raw))
        p = Path(expanded).expanduser()
        if not p.is_absolute():
            p = config.agent_path / p
        resolved.append(p)
    return resolved


def _resolve_extra_skill_paths(config) -> list[Path]:
    """Resolve user-configured external skill paths."""
    return resolve_config_paths(config, config.extra_skill_paths)


def _iter_skill_dirs(base_path: Path) -> Iterator[Path]:
    """Yield skill-directory candidates for a scan entry.

    If ``base_path`` itself contains ``SKILL.md`` at its root, it IS a
    skill directory — yield it directly. Otherwise, if ``base_path`` is
    a directory, yield each immediate subdirectory (the caller checks
    for SKILL.md presence inside each).

    Yields nothing when ``base_path`` doesn't exist or isn't a directory.
    """
    if (base_path / "SKILL.md").exists():
        yield base_path
        return
    if not base_path.is_dir():
        return
    for entry in sorted(base_path.iterdir()):
        if entry.is_dir():
            yield entry


# Skill trust tiers, matching what `skill_scan_entries` yields below.
SKILL_TIERS = ("workspace", "admin", "bundled", "extra")

# Tiers whose skills may GRANT capability: pre-approve tools, anchor a
# `$SKILL_DIR` that a pre-approval expands, have their body injected as
# instructions currently in force, or have their `tools.py` imported (which
# execs module-level code).
#
# An allowlist on purpose. A denylist keyed off the untrusted tiers would fail
# OPEN for any tier nobody thought to enumerate.
#
# NOT the same partition as `schedules._PREAPPROVAL_TIERS`, and the difference
# is load-bearing. That set is {"admin", "bundled"} and describes a *schedule's*
# `task.source`; it excludes "extra" as cheap defense in depth, because a
# contrib SCHEDULE.md is force-disabled at discovery and opting in means copying
# it to the admin dir — which makes its source "admin" anyway, so excluding
# "extra" there costs nothing. Excluding it HERE would cost real function:
# "extra" is where contrib *skills* live, and six ship user-invocable
# `allowed-tools` containing `shell($SKILL_DIR/fetch.sh*)`. Keep this comment
# and the one on `_PREAPPROVAL_TIERS` in sync.
SKILL_CAPABILITY_TIERS = frozenset({"admin", "bundled", "extra"})


def grants_capability(info: SkillInfo) -> bool:
    """True when `info`'s placement makes it trusted to grant capability.

    Placement IS the trust signal: bundled ships with the project, admin was
    placed by hand, extra was configured in. `workspace/skills/` is
    agent-writable, so a workspace skill may be agent-authored.

    Fails closed — an unrecognized tier is simply not in the allowlist.

    Every consumer of `config.discovered_skills` that grants capability must
    route through here rather than spelling out its own tier check;
    `tests/test_discovered_skills_consumers.py` enforces that each consumer
    has made a recorded decision (#741).
    """
    return info.trust_tier in SKILL_CAPABILITY_TIERS


def grants_schedule_capability(info: SkillInfo) -> bool:
    """True when `info` may run on a scheduled (unattended) turn.

    Trusted placement (`grants_capability`) OR an explicit name-based
    promotion: `config.trusted_workspace_skills` lists frontmatter names
    the user trusts to run unattended even though they live in the
    agent-writable `workspace/skills/` (#2099). Promotion is deliberately
    narrow — it covers exactly the two schedule gates (pre-activating a
    schedule's `required-skills` and injecting bodies into
    `<loaded_skills>`) and changes nothing else: interactive activation
    still confirms, `tools.py` is still not imported before activation,
    and `always-loaded`/`auto-approve` stay stripped at workspace tier.

    A typo in the allowlist cannot grant trust to an unexpected skill:
    promotion applies only to skills discovered at the workspace scan
    entry, keyed on their frontmatter `name` (which validation requires),
    so an entry that matches nothing simply promotes nothing — and
    `discover_skills` logs a warning for entries that match nothing.
    """
    return grants_capability(info) or info.promoted


def tools_grant_capability(info: SkillInfo) -> bool:
    """True when info's native tools originate from a trusted tier.

    When a prompt-only skill (such as an admin override) inherits tools.py
    from a bundled or admin skill, the tools themselves are trusted code
    and may be safely inspected during discovery. If the tools originate
    from the workspace tier, they must not be imported before activation.
    """
    tier = info.tools_trust_tier if info.tools_trust_tier is not None else info.trust_tier
    return tier in SKILL_CAPABILITY_TIERS


def _find_inherited_tool_provider(
    name: str, remaining_scan_entries: list[tuple[str, Path]]
) -> tuple[Path, str, list[str]] | None:
    """Find the first lower-precedence skill with the same name that has tools.py."""
    for tier, base_path in remaining_scan_entries:
        for s_dir in _iter_skill_dirs(base_path):
            tools_py = s_dir / "tools.py"
            if not tools_py.is_file():
                continue
            skill_md = s_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            validation = validate_skill_md(skill_md)
            if not validation.ok or not validation.meta:
                continue
            skill_name = validation.meta.get("name") or s_dir.name
            if skill_name == name:
                req_env: list[str] = []
                req = validation.meta.get("requires")
                if isinstance(req, dict):
                    env_list = req.get("env")
                    if isinstance(env_list, list):
                        req_env = [str(x) for x in env_list if x]
                return s_dir, tier, req_env
    return None


def skill_scan_entries(config) -> list[tuple[str, Path]]:
    """The (trust tier, base path) scan entries, in discovery priority order.

    Extracted so `skill_validate` can answer "would discovery even look
    here?" from the same source of truth `discover_skills` walks. A
    hand-copied root list in the validator would rot the moment a scan
    entry is added, and the failure mode is the worst kind: the validator
    reports PASS on a location nothing scans.
    """
    return [
        ("workspace", config.workspace_path / "skills"),
        ("admin", config.agent_path / "skills"),
        ("bundled", _BUNDLED_SKILLS_DIR),
        *(("extra", p) for p in _resolve_extra_skill_paths(config)),
    ]


def is_discoverable_skill_dir(config, skill_dir: Path) -> bool:
    """True when `discover_skills` would consider `skill_dir` a skill directory.

    Mirrors `_iter_skill_dirs`: a scan entry that has SKILL.md at its own
    root IS the skill (and its subdirectories are NOT scanned); otherwise
    each immediate subdirectory is a candidate. Anything nested deeper, or
    outside every scan entry, is invisible to discovery no matter how valid
    its SKILL.md is.
    """
    target = skill_dir.resolve()
    for _tier, base in skill_scan_entries(config):
        base = base.resolve()
        if (base / "SKILL.md").exists():
            if target == base:
                return True
        elif target.parent == base:
            return True
    return False


def find_misplaced_skills(config) -> list[tuple[str, str]]:
    """Find SKILL.md files in the two locations authors actually get wrong.

    Returns ``(found_path, suggested_path)`` pairs, both workspace-relative.

    A skill in an unscanned directory is invisible to `discover_skills` by
    construction — there is no SKILL.md for it to reject, so `refresh_skills`
    reports a normal list with the skill simply missing and no reason why.
    This probes for it directly:

    1. ``workspace/skills/<name>/`` — the redundant-prefix trap. Agent-facing
       paths are already workspace-relative, so a `workspace/` prefix writes
       one level too deep.
    2. ``skills/<group>/<name>/`` — one level too deep. Discovery only walks
       the immediate children of a scan root.

    Deliberately NOT a recursive walk: the workspace can contain checked-out
    repos with `node_modules`, and `refresh_skills` is called often enough
    that an rglob would be a real cost. These two shapes cover the observed
    failures for a handful of stat calls.
    """
    ws = config.workspace_path
    found: list[tuple[str, str]] = []

    def _children_with_skill_md(base: Path) -> list[Path]:
        if not base.is_dir():
            return []
        return [d for d in sorted(base.iterdir()) if d.is_dir() and (d / "SKILL.md").exists()]

    for d in _children_with_skill_md(ws / "workspace" / "skills"):
        found.append((f"workspace/skills/{d.name}/SKILL.md", f"skills/{d.name}"))

    skills_root = ws / "skills"
    if skills_root.is_dir():
        for group in sorted(skills_root.iterdir()):
            if not group.is_dir() or (group / "SKILL.md").exists():
                continue  # a real skill, not a container
            for d in _children_with_skill_md(group):
                found.append(
                    (
                        f"skills/{group.name}/{d.name}/SKILL.md",
                        f"skills/{d.name}",
                    )
                )

    return found


def _skill_config_class(info):
    """Return the skill's SkillConfig class when its tools can grant capabilities.

    Loading tools here is best-effort: a tools.py that fails to import only
    means requires.env cannot be satisfied from config, which the caller
    reports as a missing variable rather than as a load error.
    """
    if not (info.has_native_tools and tools_grant_capability(info)):
        return None
    try:
        from ..tools.skill_tools import _load_native_tools

        _, _, module = _load_native_tools(info)
        return getattr(module, "SkillConfig", None)
    except Exception as exc:
        log.debug(f"Failed to load SkillConfig for '{info.name}': {exc}")
        return None


def _env_satisfied_by_config(v, config, info, skill_config_cls):
    """Return True when a SkillConfig field for this skill supplies env var `v`."""
    if skill_config_cls is None:
        return False
    try:
        from dataclasses import fields as dc_fields

        raw = config.skills.get(info.name, {})
        prefix = f"SKILLS_{info.name.upper().replace('-', '_')}"
        for f in dc_fields(skill_config_cls):
            env_alias = f.metadata.get("env_alias")
            sys_env_name = f"{prefix}_{f.name.upper()}"
            if env_alias == v or sys_env_name == v:
                return f.name in raw and raw[f.name] not in (None, "")
    except Exception as exc:
        log.debug(f"Failed to check SkillConfig for '{info.name}': {exc}")
    return False


def _missing_required_env(info, config, skill_config_cls):
    """Return the requires.env entries this skill does not satisfy."""
    missing = []
    for v in info.requires_env:
        if os.environ.get(v):
            continue
        if _env_satisfied_by_config(v, config, info, skill_config_cls):
            continue
        missing.append(v)
    return missing


def discover_skills(
    config,
    rejections: list | None = None,
    candidates: list[CandidateRecord] | None = None,
    include_drafts: bool = False,
) -> list[SkillInfo]:
    """Scan skill directories and return discovered skills.

    Scan order (highest priority first):
    1. Workspace skills: data/{agent_id}/workspace/skills/
    2. Agent-level skills: data/{agent_id}/skills/
    3. Bundled skills: src/decafclaw/skills/
    4. config.extra_skill_paths (lowest — never shadows bundled)

    Each scan entry is interpreted polymorphically: if the entry path
    itself contains a SKILL.md at its root, it IS the skill (per-skill
    opt-in). Otherwise, each immediate subdirectory with a SKILL.md is
    a discovered skill (directory-of-skills, the original behavior).
    Both forms can be freely mixed in any scan entry — most useful for
    `extra_skill_paths`, where deployments opt into shared skills
    from `contrib/skills/` by referencing them directly.

    Staging lifecycle (#1280): skills whose frontmatter says
    `status: draft` are excluded unless `include_drafts=True` — they are
    skipped before name resolution, so a draft can never shadow an active
    same-name skill, and they stay out of the prompt catalog and tool
    lists. `status: archived` skills are retired and excluded either way.
    Management views (draft inspection, promotion) pass
    `include_drafts=True`; routine conversation turns use the default.

    When `rejections` is provided, SKILL.md files that fail validation
    are appended as SkillRejection(path, reason) instead of being
    silently dropped — surfaced by refresh_skills (#595).

    When `candidates` is provided, one CandidateRecord per considered
    SKILL.md is appended (selected/shadowed/rejected/skipped-env),
    which is what `explain_skill_resolution` renders (#1145). Recording
    is observational: it never changes what discovery selects or grants.
    """
    # Each scan entry carries its trust tier so SkillInfo can record
    # where the skill came from. Extra-paths entries all share the
    # "extra" tier regardless of how many were configured.
    scan_entries: list[tuple[str, Path]] = skill_scan_entries(config)

    seen_skills: dict[str, SkillInfo] = {}
    skills: list[SkillInfo] = []
    promoted_names: set[str] = set()

    for entry_idx, (tier, base_path) in enumerate(scan_entries):
        for skill_dir in _iter_skill_dirs(base_path):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue

            result = validate_skill_md(skill_md)
            if not result.ok:
                reason = result.first_failure or "unknown validation failure"
                log.warning(f"Rejected skill {skill_md}: {reason}")
                if rejections is not None:
                    rejections.append(SkillRejection(path=skill_md, reason=reason))
                if candidates is not None:
                    meta = result.meta or {}
                    candidates.append(
                        CandidateRecord(
                            name=str(meta.get("name") or skill_dir.name),
                            tier=tier,
                            path=skill_dir,
                            outcome="rejected",
                            reason=reason,
                        )
                    )
                continue
            info = build_skill_info(result)

            info.trust_tier = tier

            # Staging lifecycle (#1280): drafts are invisible to routine
            # turns. Filtered BEFORE name resolution, so a draft can never
            # shadow an active same-name skill; management views opt in
            # with include_drafts=True. Archived skills are retired and
            # stay out either way.
            if info.status == "draft" and not include_drafts:
                log.debug(f"Skipping draft skill '{info.name}' at {skill_dir} (status: draft)")
                continue
            if info.status == "archived":
                log.debug(f"Skipping archived skill '{info.name}' at {skill_dir}")
                continue

            # Capability requests the trust policy will deny, recorded for
            # explain_skill_resolution as the strips happen (observational
            # only — the strips themselves are unchanged).
            ignored_requests: list[str] = []

            # auto-approve and always-loaded are allowed for trusted
            # tiers (bundled / admin / extra) but denied for workspace —
            # workspace skills could be agent-authored, so they can't
            # self-approve or force themselves into the system prompt.
            if info.auto_approve and tier == "workspace":
                log.warning(
                    "Ignoring 'auto-approve: true' on workspace skill "
                    "'%s' at %s — workspace skills cannot auto-approve.",
                    info.name,
                    skill_dir,
                )
                info.auto_approve = False
                ignored_requests.append("'auto-approve: true' ignored — workspace-tier skills cannot self-approve")
            if info.always_loaded and tier == "workspace":
                log.warning(
                    "Ignoring 'always-loaded: true' on workspace skill "
                    "'%s' at %s — workspace skills cannot always-load.",
                    info.name,
                    skill_dir,
                )
                info.always_loaded = False
                ignored_requests.append("'always-loaded: true' ignored — workspace-tier skills cannot always-load")

            # `skills_always_loaded` config: opt a trusted-tier skill
            # into always-loaded without editing its SKILL.md. Same
            # workspace restriction applies.
            if info.name in (config.skills_always_loaded or []):
                if tier == "workspace":
                    log.warning(
                        "Ignoring config.skills_always_loaded entry for "
                        "workspace skill '%s' — workspace skills cannot "
                        "always-load.",
                        info.name,
                    )
                    ignored_requests.append(
                        "config.skills_always_loaded entry ignored — workspace-tier skills cannot always-load"
                    )
                else:
                    info.always_loaded = True

            # Promotion allowlist (#2099): a workspace skill whose
            # frontmatter name is listed in config.trusted_workspace_skills
            # may run on scheduled (unattended) turns. Applied AFTER the
            # strips above, so auto-approve/always-loaded stay stripped for
            # workspace placement — promotion must not sneak those in.
            # Keyed on the frontmatter name (validation requires it) and
            # only at the workspace scan entry, so moving a directory
            # cannot silently re-trust a different skill, and a typo'd
            # entry promotes nothing (warned about after the scan).
            if tier == "workspace" and info.name in (config.trusted_workspace_skills or []):
                info.promoted = True
                log.info(
                    "Promoting workspace skill '%s' at %s — trusted to run on "
                    "scheduled turns per config.trusted_workspace_skills",
                    info.name,
                    skill_dir,
                )

            # Name collision: first-found wins (higher precedence)
            if info.name in seen_skills:
                log.debug(f"Skill '{info.name}' at {skill_dir} shadowed by {seen_skills[info.name].location}")
                if candidates is not None:
                    candidates.append(
                        CandidateRecord(
                            name=info.name,
                            tier=tier,
                            path=skill_dir,
                            outcome="shadowed",
                            winner_location=seen_skills[info.name].location,
                        )
                    )
                continue

            # If prompt-only, inherit native tools from a lower-precedence tier before requires.env check
            if not info.has_native_tools:
                provider = _find_inherited_tool_provider(info.name, scan_entries[entry_idx + 1 :])
                if provider is not None:
                    p_dir, p_tier, p_req_env = provider
                    info.has_native_tools = True
                    info.tools_location = p_dir
                    info.tools_trust_tier = p_tier
                    if not info.requires_env and p_req_env:
                        info.requires_env = list(p_req_env)
                    log.debug(f"Skill '{info.name}' at {info.location} inherited tools from {p_dir} ({p_tier})")

            # Check requires.env
            skill_config_cls = _skill_config_class(info)
            missing_env = _missing_required_env(info, config, skill_config_cls)

            if missing_env:
                log.debug(f"Skipping skill '{info.name}': missing env vars {missing_env}")
                if candidates is not None:
                    candidates.append(
                        CandidateRecord(
                            name=info.name,
                            tier=tier,
                            path=skill_dir,
                            outcome="skipped-env",
                            reason=f"missing env vars: {', '.join(missing_env)}",
                        )
                    )
                continue

            seen_skills[info.name] = info
            skills.append(info)
            if candidates is not None:
                candidates.append(
                    CandidateRecord(
                        name=info.name,
                        tier=tier,
                        path=skill_dir,
                        outcome="selected",
                        has_tools=info.has_native_tools,
                        tools_location=info.tools_location,
                        tools_trust_tier=info.tools_trust_tier,
                        tools_inherited=info.tools_trust_tier is not None,
                        grants=grants_capability(info),
                        tools_grant=tools_grant_capability(info),
                        ignored=list(ignored_requests),
                        promoted=info.promoted,
                    )
                )
            if info.promoted:
                promoted_names.add(info.name)

    # A listed name that promoted nothing is almost always a typo — and a
    # silent one otherwise: the schedule just keeps denying the skill with
    # no hint that the allowlist was the intended escape hatch. Warn once
    # per discovery pass. Entries that match a trusted-tier skill (which
    # needs no promotion) are not warned about.
    discovered_names = {s.name for s in skills}
    for entry in config.trusted_workspace_skills or []:
        if entry in promoted_names or entry in discovered_names:
            continue
        log.warning(
            "config.trusted_workspace_skills entry '%s' matched no discovered "
            "workspace skill — check for a typo (promotion applies only to "
            "workspace skills whose frontmatter name matches exactly)",
            entry,
        )

    log.info(f"Discovered {len(skills)} skills: {[s.name for s in skills]}")
    return skills


def mark_quarantined(info: SkillInfo, reason: str) -> None:
    """Mark a workspace-tier skill quarantined after a load failure (#1280).

    Advisory state: the load failure already failed soft (the activation
    caller gets an error result and startup continues), so quarantining
    records that this skill's tools.py could not be imported —
    `refresh_skills` reports it, and the next successful load clears the
    marker. Only the workspace tier is quarantined: trusted tiers are the
    user's own code, and a broken trusted skill should retry loudly every
    time rather than go quiet behind a marker.
    """
    if not info.quarantined:
        log.warning(
            "Quarantining workspace skill '%s' after load failure: %s",
            info.name,
            reason,
        )
    info.quarantined = True


def _set_frontmatter_status(text: str, status: str) -> str | None:
    """Rewrite the frontmatter `status` value in raw SKILL.md text (#1280).

    Returns the updated text, or None when the text has no delimited
    frontmatter block. An existing `status:` key is replaced in place —
    the rest of the file is preserved byte-for-byte — and an absent key is
    inserted directly after the opening `---` delimiter. Line endings of
    the opening delimiter are matched for the inserted line.
    """
    lines = text.splitlines(keepends=True)
    open_idx = next((i for i, line in enumerate(lines) if line.strip() == "---"), None)
    if open_idx is None:
        return None
    close_idx = next((i for i in range(open_idx + 1, len(lines)) if lines[i].strip() == "---"), None)
    if close_idx is None:
        return None

    status_re = re.compile(r"^(\s*status\s*:)(.*)$")
    for i in range(open_idx + 1, close_idx):
        stripped = lines[i].rstrip("\r\n")
        m = status_re.match(stripped)
        if m is not None:
            eol = lines[i][len(stripped) :]  # keep the file's own line ending
            lines[i] = f"{m.group(1)} {status}{eol}"
            return "".join(lines)

    eol = "\r\n" if lines[open_idx].endswith("\r\n") else "\n"
    lines.insert(open_idx + 1, f"status: {status}{eol}")
    return "".join(lines)


def promote_skill(config, name: str) -> str:
    """Promote a staged skill to active and reload the catalog (#1280).

    Finds the first skill directory — in discovery priority order — whose
    frontmatter `name` (or directory name) matches `name`, rewrites its
    SKILL.md frontmatter `status` to `active` (inserting the key when
    absent), and reloads the runtime catalog so subsequent turns see the
    skill. Returns a human-readable result; a missing skill is reported in
    the returned text, not raised.

    Promotion changes staging status only — never the trust tier. A
    promoted workspace skill is still agent-writable: activation keeps
    requiring user confirmation (#649), and it still cannot always-load
    or auto-approve.
    """
    from ..tools.skill_tools import rediscover_skills  # noqa: PLC0415 — breaks skills→tools cycle

    for _tier, base_path in skill_scan_entries(config):
        for skill_dir in _iter_skill_dirs(base_path):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                text = skill_md.read_text()
            except OSError:
                continue  # unreadable: discovery reports it; promotion moves on
            meta, _body = _split_frontmatter(text)
            meta_name = str(meta.get("name", "")) if meta else ""
            if meta_name.strip() != name and skill_dir.name != name:
                continue
            updated = _set_frontmatter_status(text, "active")
            if updated is None:
                return f"[error: {skill_md} has no parseable YAML frontmatter — fix it before promoting]"
            if updated != text:
                skill_md.write_text(updated)
            rediscover_skills(config)
            return (
                f"Promoted skill {name!r} to active ({display_skill_path(config, skill_md)}); "
                f"the catalog was reloaded and the skill is available to subsequent turns."
            )
    return f"[error: no skill named {name!r} was found in the scanned skill directories]"


def explain_skill_resolution(config, name: str | None = None) -> str:
    """Read-only explanation of how skill discovery resolved each name (#1145).

    Runs the same discovery pass (`discover_skills`) into throwaway
    accumulators, so the view is derived from the actual resolution logic
    rather than a parallel directory/precedence list: it names the winning
    definition for each same-name candidate, every shadowed/rejected/
    skipped alternative with an actionable reason, where a winner's native
    tools actually come from (including prompt-only overrides that inherit
    another tier's tools.py), and which capability requests trust policy
    ignored — reported through the existing `grants_capability` /
    `tools_grant_capability` checks, not a new policy.

    Strictly observational: nothing in `config` or the live catalog is
    mutated, no capability is granted, no tool module is imported beyond
    what discovery itself imports (trusted tiers only — shadowed candidates
    never reach the import step), and no configuration secret is echoed
    (paths go through `display_skill_path`, env var NAMES are actionable
    but their values never appear). Because it re-runs the scan, it
    reflects current files without `refresh_skills` having to run first.
    """
    candidates: list[CandidateRecord] = []
    discover_skills(config, candidates=candidates)

    by_name: dict[str, list[CandidateRecord]] = {}
    for rec in candidates:
        by_name.setdefault(rec.name, []).append(rec)

    if name is not None:
        if name not in by_name:
            considered = ", ".join(sorted(by_name)) if by_name else "(none)"
            return f"No skill candidate named '{name}' was considered. Names considered: {considered}."
        names = [name]
    else:
        names = [n for n in sorted(by_name) if _noteworthy(by_name[n])]
        if not names:
            if not by_name:
                return "No skills were discovered — nothing to explain."
            return (
                f"All {len(by_name)} discovered skills resolved without shadowing, "
                "rejections, skipped candidates, inherited tools, or policy denials."
            )

    return "\n\n".join(_explain_skill_block(config, n, by_name[n]) for n in names)


def _noteworthy(records: list[CandidateRecord]) -> bool:
    """True when a skill's resolution has a story worth telling: a non-selected
    candidate, inherited tools, ignored capability requests, or promotion."""
    if any(r.outcome != "selected" for r in records):
        return True
    winner = next((r for r in records if r.outcome == "selected"), None)
    return bool(winner and (winner.tools_inherited or winner.ignored or winner.promoted))


def _explain_skill_block(config, name: str, records: list[CandidateRecord]) -> str:
    lines = [f"skill '{name}':"]
    selected = next((r for r in records if r.outcome == "selected"), None)

    if selected is None:
        lines.append("  selected: none — every candidate was rejected or skipped (see below)")
    else:
        lines.append(f"  selected: {selected.tier} tier — {display_skill_path(config, selected.path)} (prompt body)")
        if not selected.has_tools:
            lines.append("  native tools: none — prompt-only skill")
        elif selected.tools_inherited:
            lines.append(
                f"  native tools: INHERITED — {selected.tools_trust_tier} tier definition at "
                f"{display_skill_path(config, selected.tools_location)} "
                "(the selected prompt body has no tools.py of its own)"
            )
        else:
            lines.append(f"  native tools: own tools.py at {display_skill_path(config, selected.tools_location)}")
        if selected.grants:
            lines.append(
                f"  trust: grants capability — yes ({selected.tier} tier is trusted; activation skips confirmation)"
            )
        else:
            lines.append(
                f"  trust: grants capability — no ({selected.tier} tier is agent-writable; "
                "activation requires user confirmation)"
            )
        if selected.has_tools:
            if selected.tools_grant:
                lines.append("  tool origin trust: trusted — tools.py may be imported before activation")
            else:
                lines.append("  tool origin trust: NOT trusted — tools.py is imported only after activation confirms")
        for msg in selected.ignored:
            lines.append(f"  ignored request: {msg}")
        if selected.promoted:
            lines.append("  note: promoted for scheduled turns via config.trusted_workspace_skills")

    shadowed = [r for r in records if r.outcome == "shadowed"]
    if shadowed:
        lines.append("  shadowed candidates:")
        for r in shadowed:
            lines.append(
                f"    - {r.tier} tier — {display_skill_path(config, r.path)}: "
                f"shadowed by {display_skill_path(config, r.winner_location)}"
            )
    rejected = [r for r in records if r.outcome == "rejected"]
    if rejected:
        lines.append("  rejected candidates:")
        for r in rejected:
            lines.append(f"    - {r.tier} tier — {display_skill_path(config, r.path)}: {r.reason}")
    skipped = [r for r in records if r.outcome == "skipped-env"]
    if skipped:
        lines.append("  skipped candidates:")
        for r in skipped:
            lines.append(f"    - {r.tier} tier — {display_skill_path(config, r.path)}: {r.reason}")

    return "\n".join(lines)


def build_skill_tool_owners(skills: list[SkillInfo]) -> dict[str, str]:
    """Map every skill-provided tool name to its owning skill name.

    Imports each skill's ``tools.py`` (only for skills with
    ``has_native_tools``) and indexes their ``TOOL_DEFINITIONS``. Used
    by the unknown-tool error path and by ``tool_search`` to route
    hidden-tool-name guesses back to the skill that owns the tool.

    Importing tools.py here has a startup cost — the same work
    ``_load_native_tools`` does on the activation path, front-loaded.
    ``init()`` is NOT called during the indexing; only the module is
    imported and ``TOOL_DEFINITIONS`` is read.

    Capability-tier skills only. Importing a module execs its top-level
    code, and the activation path runs that work only *after* a
    confirmation this path has no way to ask for — so indexing an
    agent-authored workspace skill here would front-run the gate rather
    than the cost (#744). Consequence: an unactivated workspace skill's
    tools are absent from this map, so the unknown-tool recovery path in
    ``tools/__init__.py`` can't name their owner. That path already has a
    workspace-specific branch telling the agent to call ``activate_skill``,
    which is the right next step anyway.
    """
    owners: dict[str, str] = {}
    for skill in skills:
        if not skill.has_native_tools:
            continue
        if not tools_grant_capability(skill):
            log.debug("Not indexing tools for %s-tier skill %r", skill.trust_tier, skill.name)
            continue
        try:
            from ..tools.skill_tools import _load_native_tools

            _, tool_defs, _ = _load_native_tools(skill)
        except Exception as exc:
            log.warning(
                "build_skill_tool_owners: failed to import tools.py for skill '%s': %s",
                skill.name,
                exc,
            )
            continue
        for td in tool_defs:
            tool_name = td.get("function", {}).get("name", "")
            if tool_name:
                # First-discovered wins on duplicate names (matches the
                # runtime resolution order).
                owners.setdefault(tool_name, skill.name)
    return owners


def compact_skill_summary(skill: SkillInfo) -> str:
    """Extract a concise single-line summary for the skill catalog.

    If frontmatter provides a `summary:` field (<= 15 words), use it.
    Otherwise, extract the first sentence of `description` and truncate
    to a maximum of 20 words.
    """
    raw_summary = getattr(skill, "summary", "")
    if raw_summary:
        words = str(raw_summary).strip().split()
        if 1 <= len(words) <= 15:
            return " ".join(words)

    desc = getattr(skill, "description", "")
    if not desc:
        return ""
    lines = [line.strip() for line in str(desc).strip().splitlines() if line.strip()]
    if not lines:
        return ""
    joined = " ".join(lines)
    match = re.search(r"^(.*?(?<!\be\.g)(?<!\bi\.e)[.!?])(?:\s+|$)", joined)
    first_sent = match.group(1).strip() if match else joined
    words = first_sent.split()
    if len(words) > 20:
        return " ".join(words[:20])
    return first_sent


def build_catalog_text(skills: list[SkillInfo]) -> str:
    """Build the skill catalog text for injection into the system prompt."""
    if not skills:
        return ""

    # Separate always-loaded skills from on-demand. Always-loaded is
    # available to any trusted-tier skill (bundled / admin / extra);
    # workspace skills have already had the flag stripped at discovery.
    always_loaded = [s for s in skills if s.always_loaded]
    always_loaded_names = {s.name for s in always_loaded}
    on_demand = [s for s in skills if s.name not in always_loaded_names]

    lines = []

    if always_loaded:
        lines.extend(
            [
                "## Active Skills",
                "",
                "The following skills are always active — their tools are available now.",
                "",
            ]
        )
        for skill in always_loaded:
            lines.append(f"- **{skill.name}**: {compact_skill_summary(skill)}")
        lines.append("")

    if on_demand:
        lines.extend(
            [
                "## Available Skills",
                "",
                "The following skills exist but are not yet loaded. Call "
                "activate_skill(name) to load a skill's body and tools — "
                "the tools are not visible until the skill is activated.",
                "",
            ]
        )
        for skill in on_demand:
            lines.append(f"- **{skill.name}**: {compact_skill_summary(skill)}")

    return "\n".join(lines)


async def activate_always_loaded(ctx: "Context") -> None:
    """Activate every always-loaded discovered skill against `ctx`.

    Fail-soft per skill — a failed activation logs but does not block
    the rest. Matches the existing USER-turn behavior verbatim. Skips
    workspace-tier skills (defense in depth; workspace skills can't
    self-mark always-loaded at discovery but the guard preserves the
    invariant). Skips already-activated skills (idempotent).
    """
    from ..tools.skill_tools import SkillActivationResult, activate_skill_internal  # noqa: PLC0415

    for skill_info in ctx.config.discovered_skills:
        if not skill_info.always_loaded or skill_info.name in ctx.skills.activated:
            continue
        if skill_info.trust_tier == "workspace":
            continue
        try:
            result = await activate_skill_internal(ctx, skill_info)
        except Exception as exc:  # noqa: BLE001 — fail-soft per spec
            log.error("Failed to auto-activate skill %r: %s", skill_info.name, exc)
            continue
        if isinstance(result, SkillActivationResult):
            # A tool-load failure is returned, not raised — log it so a broken
            # always-loaded skill is visible instead of silently missing.
            log.error("Failed to auto-activate always-loaded skill %r: %s", skill_info.name, result.text)
            continue
        log.debug("Auto-activated always-loaded skill %r", skill_info.name)


async def activate_skills_for_workflow(
    ctx,
    names: Sequence[str],
) -> None:
    """Activate each named skill against `ctx`. Fail-loud:
    - Unknown name -> WorkflowSkillActivationFailed.
    - Skill's init() raises -> WorkflowSkillActivationFailed (wraps the
      underlying exception via `from exc`).
    Idempotent: skills already in ctx.skills.activated are skipped.
    Workspace-tier skills ARE permitted here — the workflow author
    opted in explicitly by name.
    """
    from ..tools.skill_tools import (  # noqa: PLC0415 — symmetric with activate_always_loaded
        SkillActivationResult,
        activate_skill_internal,
    )
    from ..workflow.errors import WorkflowSkillActivationFailed  # noqa: PLC0415 — break workflow → skills cycle

    by_name = index_skills(ctx.config.discovered_skills)
    for name in names:
        if name in ctx.skills.activated:
            continue
        skill_info = find_skill(by_name, name)
        if skill_info is None:
            raise WorkflowSkillActivationFailed(f"requires_skills entry {name!r} is not a discovered skill")
        try:
            result = await activate_skill_internal(ctx, skill_info)
        except Exception as exc:
            raise WorkflowSkillActivationFailed(f"Skill {name!r} failed to activate: {exc}") from exc
        # A tool-load failure is returned, not raised — it comes back as a
        # SkillActivationResult. Consume that directly instead of inferring
        # failure from ctx.skills.activated, which only the success path sets.
        if isinstance(result, SkillActivationResult):
            raise WorkflowSkillActivationFailed(f"Skill {name!r} failed to activate: {result.text}")
        log.debug("Workflow-activated skill %r", name)


def index_skills(discovered: Iterable[SkillInfo]) -> dict[str, SkillInfo]:
    """Index skills by name.

    First occurrence wins on duplicate names, matching discovery's
    precedence (workspace > agent-level > bundled > extra). A list from
    `discover_skills` is already deduplicated, so this only matters for
    hand-built lists.
    """
    index: dict[str, SkillInfo] = {}
    for skill in discovered:
        if skill.name not in index:
            index[skill.name] = skill
    return index


def find_skill(index: Mapping[str, SkillInfo], name: str) -> SkillInfo | None:
    """Return the skill named `name` from an index built with `index_skills`, or None."""
    return index.get(name)


def find_command(name: str, discovered_skills: list[SkillInfo]) -> SkillInfo | None:
    """Find a user-invokable command by name. Returns first match."""
    skill = find_skill(index_skills(discovered_skills), name)
    if skill is not None and skill.user_invocable:
        return skill
    return None


def list_commands(discovered_skills: list[SkillInfo]) -> list[SkillInfo]:
    """Return all user-invokable commands, sorted by name."""
    return sorted(
        [s for s in discovered_skills if s.user_invocable],
        key=lambda s: s.name,
    )
