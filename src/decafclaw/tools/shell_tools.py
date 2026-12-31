"""Shell tool with confirmation — requires user approval before execution."""

import asyncio
import codecs
import fnmatch
import io
import json
import keyword
import logging
import math
import os
import re
import shlex
import shutil
import sys
import time
import tokenize
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw import output_redaction
from decafclaw.activity import Activity, derive_activity
from decafclaw.child_env import child_environ
from decafclaw.conversation_paths import conversation_dir
from decafclaw.loop_breaker import fingerprint
from decafclaw.output_truncation import format_size, tail_cut_to_bytes, truncate_tail, truncation_note
from decafclaw.security_monitor import (
    SecurityStatus,
    chain_segments,
    evaluate_command,
    evaluate_command_llm,
    mask_heredoc_bodies,
    venv_executable_path,
)
from decafclaw.shell_judge import AUX_RISK_CATEGORIES, render_aux_approval_prompt
from decafclaw.shell_readonly import is_read_only_command
from decafclaw.stream_outputs import StreamCollector
from decafclaw.subprocess_limits import describe_kill, resource_cap_prefix
from decafclaw.tool_outputs import CAPPED, COMPLETE, format_handle, record_artifact

from ..media import ToolResult, ToolStatus
from .confirmation import publish_approval_event, request_confirmation

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)


def shell_cap_prefix(config, label: str = "shell") -> list[str]:
    """Return the cgroup-limit prefix for a spawned shell command.

    Reads ``config.shell``'s resource-limit settings and delegates to
    :func:`decafclaw.subprocess_limits.resource_cap_prefix`. Returns ``[]``
    when caps are disabled or the host cannot apply them, in which case the
    command runs exactly as it did before.

    An explicit ``resource_limits_enabled = false`` skips the helper entirely
    so an intentional disable logs no "cap unavailable" warning.
    """
    shell_cfg = getattr(config, "shell", None)
    if shell_cfg is None or not getattr(shell_cfg, "resource_limits_enabled", False):
        return []
    return resource_cap_prefix(
        memory_max=getattr(shell_cfg, "memory_max", "") or "",
        memory_high=getattr(shell_cfg, "memory_high", "") or "",
        memory_swap_max=getattr(shell_cfg, "memory_swap_max", "") or "",
        cpu_weight=getattr(shell_cfg, "cpu_weight", None),
        tasks_max=getattr(shell_cfg, "tasks_max", None),
        label=label,
    )


def _allow_patterns_path(config) -> Path:
    """Path to the shell allow patterns file (outside workspace, admin-managed)."""
    return config.agent_path / "shell_allow_patterns.json"


def _load_allow_patterns(config) -> list[str]:
    """Load shell allow patterns from disk. Returns [] if missing or corrupt."""
    try:
        path = _allow_patterns_path(config)
        if not path.exists():
            return []
        data = json.loads(path.read_text())
        if isinstance(data, list):
            return [p for p in data if isinstance(p, str)]
        if isinstance(data, dict):
            raw = data.get("patterns")
            if isinstance(raw, list):
                return [p for p in raw if isinstance(p, str)]
        return []
    except (json.JSONDecodeError, OSError, TypeError, AttributeError) as e:
        log.warning(f"Could not read shell allow patterns: {e}")
        return []


def _save_allow_pattern(config, pattern: str) -> None:
    """Add a pattern to the allow list. The shell_patterns tool is the only
    writer (#2352); human confirmations land in shell_scope_ledger.jsonl
    instead of mutating this operator-managed bypass."""
    path = _allow_patterns_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    patterns = _load_allow_patterns(config)
    if pattern not in patterns:
        patterns.append(pattern)
        path.write_text(json.dumps(patterns, indent=2) + "\n")
        log.info(f"Added shell allow pattern: {pattern}")


# Shell metacharacters that could chain additional commands. This tuple is a
# security boundary, so it is kept as a minimal *covering* set — each entry is
# a substring of every operator it needs to catch:
#   ";"   sequence
#   "&"   background, and covers "&&"
#   "|"   pipe, and covers "||"
#   "`"   command substitution (legacy)
#   "$("  command substitution
#   "<("  process substitution (input)
#   ">("  process substitution (output)
#   "\n"  newline as a statement separator
# Note this covers command *chaining* and execution only. Plain file redirection (`>`, `<`)
# is not blocked: it cannot introduce a command, and rejecting it would break common pipelines.
_SHELL_CHAIN_TOKENS = (";", "&", "|", "`", "$(", "<(", ">(", "\n")
_UNWILDCARDABLE_COMMANDS = {
    "sh",
    "bash",
    "zsh",
    "dash",
    "ksh",
    "csh",
    "tcsh",
    # Shell execution builtins
    "eval",
    "exec",
    "command",
    "builtin",
    # Privilege escalation & execution wrappers
    "sudo",
    "su",
    "doas",
    "env",
    "nohup",
    "xargs",
}
_VAR_ASSIGN_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*=.*$")
# fnmatch wildcards. A pattern containing any of these matches a *class* of
# commands rather than one literal command.
_GLOB_CHARS = ("*", "?", "[")


def _has_shell_metacharacters(command: str) -> bool:
    """Check if a command contains shell chaining/injection tokens.

    Detects command chaining operators (;, &&, ||, |, &, newline) and command
    substitutions (backticks, $()) outside quotes. Newlines and statement
    separators embedded inside quoted arguments ("..." or '...') are treated as
    literal data, not chaining tokens. Command substitution (`...` or $(...))
    inside double quotes is still detected since the shell evaluates it.
    """
    state = "normal"
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]

        if state == "single":
            if ch == "'":
                state = "normal"
            i += 1
            continue

        if state == "double":
            if ch == "\\":
                if i + 1 >= n:
                    return True
                i += 2
                continue
            if ch == '"':
                state = "normal"
                i += 1
                continue
            if ch == "`":
                return True
            if ch in ("$", "<", ">") and i + 1 < n and command[i + 1] == "(":
                return True
            i += 1
            continue

        if ch == "\\":
            if i + 1 >= n:
                return True
            i += 2
            continue

        if ch == "'":
            state = "single"
            i += 1
            continue

        if ch == '"':
            state = "double"
            i += 1
            continue

        if ch in (";", "&", "|", "`", "\n"):
            return True
        if ch in ("$", "<", ">") and i + 1 < n and command[i + 1] == "(":
            return True

        i += 1

    if state != "normal":
        return True

    return False


def _get_first_command_token(command_or_pattern: str) -> str | None:
    """Extract the first command executable name, skipping leading env assignments and quotes."""
    try:
        tokens = shlex.split(command_or_pattern, posix=True)
    except ValueError:
        tokens = command_or_pattern.strip().split()

    if not tokens:
        return None

    for token in tokens:
        if _VAR_ASSIGN_RE.match(token):
            continue
        return Path(token).name

    return None


def _is_glob_pattern(pattern: str) -> bool:
    """Check if a pattern contains fnmatch wildcards."""
    return any(ch in pattern for ch in _GLOB_CHARS)


def _is_ineligible_wildcard_pattern(pattern: str) -> bool:
    """Check if a wildcard pattern is too dangerous to allow class matching (#966).

    Wildcard patterns targeting shell interpreters, execution primitives, or
    privilege wrappers (sh, bash, eval, sudo, env, etc.) are categorically
    ineligible: arbitrary commands must never be auto-approved via wildcards.
    Exact literal patterns (without *, ?, [) remain eligible for specific vetted scripts.
    """
    if not _is_glob_pattern(pattern):
        return False
    exe = _get_first_command_token(pattern)
    return exe in _UNWILDCARDABLE_COMMANDS


def _command_matches_pattern(command: str, patterns: list[str]) -> bool:
    """Check if a command matches any allow pattern (glob-style).

    Wildcard patterns never match a command carrying shell chaining tokens.
    ``_suggest_pattern`` mints wildcarded patterns from a single approved
    command (``python foo.py --a`` -> ``python foo.py *``), and fnmatch's
    ``*`` spans ``;``, ``|``, ``&&``, backticks and newlines — so without
    this guard, approving one command silently approves everything sharing
    its prefix, including ``python foo.py --a; rm -rf ~`` (#649).

    Literal patterns are exempt: they pin the command end to end, so there
    is no wildcard for an attacker-controlled suffix to slip through, and
    a user who allowlists ``git log | head -20`` means exactly that.

    The guard lives here rather than at the call sites so no future caller
    can forget it — the persisted-allowlist branch was missing it while the
    scoped-pattern branch had it.
    """
    chained = _has_shell_metacharacters(command)
    for pattern in patterns:
        if _is_ineligible_wildcard_pattern(pattern):
            continue
        if chained and _is_glob_pattern(pattern):
            continue
        if fnmatch.fnmatch(command, pattern):
            return True
    return False


def _split_raw_tokens(command: str, max_tokens: int = 3) -> list[str]:
    """Split command into up to max_tokens raw token substrings, preserving quotes."""
    tokens = []
    i = 0
    n = len(command)
    while i < n and len(tokens) < max_tokens:
        while i < n and command[i].isspace():
            i += 1
        if i >= n:
            break
        if len(tokens) == max_tokens - 1:
            tokens.append(command[i:].strip())
            break
        start = i
        state = "normal"
        while i < n:
            ch = command[i]
            if state == "single":
                if ch == "'":
                    state = "normal"
                i += 1
                continue
            if state == "double":
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    state = "normal"
                    i += 1
                    continue
                i += 1
                continue
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                state = "single"
                i += 1
                continue
            if ch == '"':
                state = "double"
                i += 1
                continue
            if ch.isspace():
                break
            i += 1
        tokens.append(command[start:i])
    return tokens


def _suggest_pattern(command: str) -> str:
    """Generate a suggested allow pattern from a command.

    Heuristic: keep the executable and script/subcommand path, wildcard the args.
    Preserves raw token substrings so quotes are not stripped in the suggested pattern.
    Shell interpreters and eval are never wildcarded (#966).
    """
    exe = _get_first_command_token(command)
    # Never wildcard interpreters, execution primitives, or wrappers — keep exact command
    if exe in _UNWILDCARDABLE_COMMANDS:
        return command
    raw_tokens = _split_raw_tokens(command, max_tokens=3)
    if not raw_tokens:
        return command

    first = raw_tokens[0]

    # If second part looks like a file path or subcommand, keep it
    if len(raw_tokens) >= 2:
        second = raw_tokens[1]
        # Keep the second part if it looks like a path or known subcommand
        if "/" in second or "." in second:
            if len(raw_tokens) > 2:
                return f"{first} {second} *"
            return f"{first} {second}"
        if len(raw_tokens) <= 2:
            return command
        return f"{first} {second} *"

    return command


def _suggest_aux_approval_pattern(command: str, has_guidance: bool) -> str:
    """Generate cache pattern for aux-LLM approvals.

    When guidance/presets are active, state-changing commands (e.g. git checkout,
    git add, git commit) must not be wildcarded into dangerous catch-alls (like
    'git checkout *' which would auto-approve destructive 'git checkout -- .').
    Safe read-only commands (e.g. pytest, ruff, git status, git diff) can still
    use suggested wildcard patterns.
    """
    if not has_guidance:
        return _suggest_pattern(command)

    safe_wildcard_prefixes = (
        "pytest",
        "ruff check",
        "vitest",
        "npm test",
        "npm run test",
        "cargo test",
        "git status",
        "git diff",
        "git log",
        "git show",
    )
    cmd_stripped = command.strip()
    first_part = cmd_stripped.split()[0] if cmd_stripped.split() else ""
    first_two = " ".join(cmd_stripped.split()[:2]) if len(cmd_stripped.split()) >= 2 else ""

    if first_part in safe_wildcard_prefixes or first_two in safe_wildcard_prefixes:
        return _suggest_pattern(command)

    return cmd_stripped


def resolve_scope_rule_guidance(
    ctx: "Context",
    *,
    command: str = "",
    activity: Activity | None = None,
) -> list[str]:
    """Collect the global scope-keyed rules that apply to this command (#1641 phase 4).

    Approval knowledge now lives only in ``shell_scope_rules.jsonl``. A rule
    for another repo never leaks into the prompt. Callers that omit
    ``command``/``activity`` (tests, listing) get no command-specific guidance.
    """
    guidelines: list[str] = []
    if command and activity is not None:
        from ..shell_scope_rules import matching_rules

        for item in matching_rules(ctx.config, command, activity):
            if item and item not in guidelines:
                guidelines.append(item)
    return guidelines


def _single_line(text: str, limit: int = 500) -> str:
    """Collapse untrusted text to one bounded line (#1559 review).

    The stated purpose is agent-supplied. Injecting it with its newlines intact
    would let it add instruction-shaped lines to the judge prompt or forge lines
    on a confirmation card, so every consumer renders the collapsed form.
    """
    return " ".join(str(text or "").split())[:limit]


# The aux judge may decline only for a concrete, named risk (#1641 Phase 2).
# Style preferences ("use workspace_search instead") are advisory, never a
# decline reason. The category set lives with the prompt in shell_judge.


def _activity_fields(activity: Activity | None) -> dict:
    return {
        "activity": activity.domain if activity else "",
        "activity_established": activity.established if activity else None,
    }


async def _record_approval(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None = None,
    decision: str,
    tier: str,
    reason: str = "",
    rule: str = "",
    tool_name: str = "shell",
    activity: Activity | None = None,
) -> None:
    """Publish one approval decision for the audit log (#1641 Phase 0).

    The shared publisher in ``confirmation.py`` attaches ``conv_id`` and the
    per-invocation ``call_id`` (#2209), so a machine verdict joins deterministically
    to the human's answer on the same tool call.
    """
    await publish_approval_event(
        ctx,
        "approval_decision",
        tool=tool_name,
        command=_single_line(command),
        cwd=_single_line(cwd or ""),
        decision=decision,
        tier=tier,
        reason=_single_line(reason),
        rule=_single_line(rule),
        **_activity_fields(activity),
    )
    if tier == "human":
        # Evidence for the global scope rulebook (#1641 phase 4). Only explicit
        # human verdicts count: judge/read-only allowances are telemetry, not
        # consent. This writes the ledger, never the rulebook.
        from ..shell_scope_rules import record_human_decision

        record_human_decision(
            ctx.config,
            conv_id=getattr(ctx, "conv_id", "") or "",
            command=command,
            cwd=cwd,
            decision=decision,
            activity=activity,
        )


async def record_shell_approval(
    ctx: "Context",
    *,
    command: str,
    risk: str,
    reason: str,
    approved: bool,
    purpose: str = "",
    tool_label: str,
    extra_lines: tuple[str, ...] = (),
) -> None:
    """Write the shell_approval archive entry and publish its event.

    Shared by the aux-LLM allow/decline branches, which otherwise repeat the
    same archive write and publish. ``tool_label`` is the human-facing verdict
    ("shell auto-approval: ALLOWED" / "DECLINED"); ``extra_lines`` are the
    branch-specific additions (advisory, risk category). The archive write is
    skipped when ``ctx.skip_archive``; the publish always runs.
    """
    msg_content = f"Command: {command}\nRisk: {risk}\nReason: {reason}"
    if _single_line(purpose):
        msg_content += f"\nPurpose: {_single_line(purpose)}"
    for line in extra_lines:
        if line:
            msg_content += f"\n{line}"
    if not ctx.skip_archive:
        try:
            from decafclaw.archive import append_message

            append_message(
                ctx.config,
                ctx.conv_id,
                {"role": "shell_approval", "tool": tool_label, "content": msg_content},
            )
        except Exception as e:
            log.error(f"Archive write failed for shell_approval: {e}")
    await ctx.publish(
        "shell_approval",
        command=command,
        risk=risk,
        reason=reason,
        approved=approved,
    )


async def _request_confirmation_timed(
    ctx: "Context",
    *,
    tier: str,
    command: str,
    cwd: str | None,
    activity: Activity | None,
    **kwargs,
) -> dict:
    """Ask the human through the shared path, then record the shell verdict.

    The human verdict telemetry (``approval_human`` with ``call_id``, latency,
    and the prompt tier) is published by :func:`request_confirmation` itself
    (#2209), so every gated tool emits it exactly once. The tier/activity ride
    along as extra event fields so the shared record carries them; this wrapper
    only adds the shell scope-rulebook ledger entry.
    """
    tool_name = kwargs.pop("tool_name", "shell")
    result = await request_confirmation(
        ctx,
        tool_name=tool_name,
        command=command,
        tier=tier,
        activity=activity.domain if activity else "",
        activity_established=activity.established if activity else None,
        **kwargs,
    )
    await _record_approval(
        ctx,
        command=command,
        cwd=cwd,
        decision="allow" if result.get("approved") else "deny",
        tier="human",
        tool_name=tool_name,
        activity=activity,
    )
    return result


def _record_tool_gap(
    ctx: "Context",
    *,
    command: str,
    purpose: str,
    proposed_tool: str,
    rationale: str,
    trigger: str,
) -> None:
    """Append a capability-gap item to the improvement inbox (#1559, #1482).

    Fail-open: the review pipeline has already made its decision, and an inbox
    write failure must not change the command's outcome.
    """
    try:
        from decafclaw.improvement_inbox import append_item, new_item

        title = (
            f"Opportunity for native tool: {proposed_tool}"
            if proposed_tool
            else "Opportunity for native tool: reviewer flagged a missing capability"
        )
        friction = f"Agent executed shell command '{command}'"
        purpose_line = _single_line(purpose)
        if purpose_line:
            friction += f" because no native tool covers: {purpose_line}"
        else:
            friction += " because no native tool covers that operation."
        append_item(
            ctx.config,
            new_item(
                conversation_id=ctx.conv_id,
                trigger=trigger,
                title=title,
                observed_friction=friction,
                suggested_improvement=rationale or "Add a constrained native tool for this operation.",
                subsystem="tools",
                severity="low",
            ),
        )
        log.info(f"[shell] recorded tool gap for {proposed_tool or command!r} in the improvement inbox")
    except Exception as exc:
        log.warning(f"[shell] failed to record tool gap in improvement inbox: {exc}")


def _finalize_denial(ctx: "Context", result: dict, *, command: str, purpose: str, fallback_feedback: str = "") -> dict:
    """Attach feedback to a denied confirmation and log reviewer-flagged tool gaps.

    Shared by the security-monitor ASK branch and the ordinary confirmation
    path: the shell card appears in both, so a reviewer's feedback and
    missing-tool flag must be honored wherever it appears.
    """
    result.setdefault("decision", "allow" if result.get("approved") else "deny")
    result.setdefault("tier", "human")
    if result.get("approved"):
        return result
    human_feedback = _single_line(str(result.get("feedback") or ""), limit=2000)
    feedback = human_feedback or fallback_feedback
    if feedback:
        result["feedback"] = feedback
    data = result.get("data")
    if isinstance(data, dict) and data.get("flag_missing_tool"):
        _record_tool_gap(
            ctx,
            command=command,
            purpose=purpose,
            proposed_tool=str(data.get("proposed_tool") or "").strip(),
            rationale="Reviewer denied the command and flagged a missing native tool.",
            trigger="shell_tool_review",
        )
    return result


# A judge-declined command gets one same-turn redirect before a human is
# interrupted (#1626). The budget is one redirect per (command, purpose)
# fingerprint per turn, with a small total cap as a backstop against a model
# spraying unrelated commands instead of correcting itself.
_MAX_SHELL_REDIRECTS_PER_TURN = 3

# Direct virtualenv binaries are outside the workspace and machine-specific;
# `uv run` executes the same environment through the trusted system binary.
_VENV_REDIRECT_FEEDBACK = (
    "Do not invoke virtualenv binaries directly via absolute paths. "
    "Use 'uv run' (e.g. 'uv run pytest ...' or 'uv run python ...') instead."
)

# Deflecting `shell` back to `shell` is meaningless, and `tool_search` is
# named separately as the way to reach deferred tools.
_NATIVE_INDEX_EXCLUDED = frozenset({"shell", "shell_background_start", "tool_search"})

# Category map for the generated native-tool index (#1626). Unknown tools are
# still listed under "Other": omission, not untidiness, is the failure this
# index exists to prevent. Adding a tool to the registry does not require
# touching this map; it only decides where a known name is grouped.
_NATIVE_TOOL_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "File reading/inspection",
        (
            "workspace_read",
            "workspace_search",
            "workspace_glob",
            "workspace_list",
            "workspace_outline",
            "workspace_diff",
            "workspace_preview_markdown",
            "tool_output_read",
            "list_attachments",
            "get_attachment",
        ),
    ),
    (
        "File editing/mutation",
        (
            "workspace_edit",
            "workspace_write",
            "workspace_append",
            "workspace_insert",
            "workspace_replace_lines",
            "workspace_move",
            "workspace_copy",
            "workspace_mkdir",
            "workspace_delete",
        ),
    ),
    ("Network / HTTP", ("web_fetch", "web_search", "http_request")),
    (
        "Persistent knowledge",
        (
            "vault_read",
            "vault_write",
            "vault_search",
            "vault_list",
            "vault_recent",
            "vault_tags",
            "vault_journal_append",
        ),
    ),
    ("Notes / conversation", ("notes_append", "notes_read", "conversation_search", "conversation_compact")),
    (
        "Administration",
        (
            "admin_read",
            "admin_list",
            "admin_edit",
            "admin_write",
            "admin_replace_lines",
            "admin_delete",
            "admin_restart",
            "update_system_prompt",
        ),
    ),
    (
        "Background jobs",
        ("shell_background_status", "shell_background_stop", "shell_background_list", "delegate_task"),
    ),
    ("System clock", ("current_time",)),
)
_NATIVE_TOOL_CATEGORY_BY_NAME = {name: category for category, names in _NATIVE_TOOL_CATEGORIES for name in names}
_NATIVE_TOOL_CATEGORY_ORDER = tuple(category for category, _ in _NATIVE_TOOL_CATEGORIES)

# Cheap read-command heuristic: when the declined command looks like
# inspection, the inspection tools lead the index so the judge's suggestion is
# the obvious one.
_READ_COMMANDS = frozenset(
    {
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "ack",
        "find",
        "fd",
        "cat",
        "head",
        "tail",
        "ls",
        "tree",
        "wc",
        "less",
        "more",
        "stat",
        "file",
        "sort",
        "uniq",
        "cut",
        "awk",
        "sed",
    }
)


def _command_head(command: str) -> str:
    """First word of a command, with any path prefix removed."""
    stripped = (command or "").strip()
    if not stripped:
        return ""
    return stripped.split(maxsplit=1)[0].rsplit("/", 1)[-1]


def _reachable_tool_names(ctx: "Context") -> tuple[list[str], list[str]]:
    """Names of active and deferred tools the agent can reach this turn.

    ``collect_all_tool_defs`` is the authoritative gatherer (core + activated
    skills + bundled-skill natives + MCP + extra). Deferred members come from
    the turn's budget classification, and the same allowed/disallowed filters
    ``build_tool_list`` applies are applied here — the judge must never be
    told to use a tool this turn cannot reach.
    """
    # Function-level import: decafclaw.tools (which this module is part of)
    # imports shell_tools at package load, so a module-level import cycles.
    from decafclaw.tool_definitions import collect_all_tool_defs

    deferred = {td.get("function", {}).get("name") for td in ctx.tools.deferred_pool}
    allowed = ctx.tools.allowed
    disallowed = ctx.tools.disallowed or set()
    active: list[str] = []
    deferred_names: list[str] = []
    seen: set[str] = set()
    for td in collect_all_tool_defs(ctx):
        name = td.get("function", {}).get("name", "")
        if not name or name in seen or name in _NATIVE_INDEX_EXCLUDED:
            continue
        seen.add(name)
        if allowed is not None and name not in allowed:
            continue
        if name in disallowed:
            continue
        (deferred_names if name in deferred else active).append(name)
    return sorted(active), sorted(deferred_names)


def _group_names_by_category(names: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for name in names:
        category = _NATIVE_TOOL_CATEGORY_BY_NAME.get(name, "Other")
        groups.setdefault(category, []).append(name)
    return groups


def _format_tool_groups(names: list[str], *, read_first: bool) -> list[str]:
    """Render one line per category; every reachable name survives.

    Names are never truncated. The index is bounded by the registry — the
    agent is already shown every one of these tools as a schema — and an
    elided tool is exactly the dead-end redirect this index exists to prevent.
    """
    groups = _group_names_by_category(names)
    order = list(_NATIVE_TOOL_CATEGORY_ORDER)
    if read_first:
        order.remove("File reading/inspection")
        order.insert(0, "File reading/inspection")
    order.append("Other")
    lines: list[str] = []
    for category in order:
        members = groups.pop(category, [])
        if not members:
            continue
        # Registry names are not free text, but a workspace skill controls its
        # own tool names; collapse line breaks so the judge prompt cannot gain
        # instruction-shaped lines (#1626).
        clean = [_single_line(member, limit=200) for member in members]
        lines.append(f"{category}: {', '.join(clean)}")
    return lines


def build_native_tool_index(ctx: "Context", command: str = "") -> str:
    """Render the aux judge's tool index from the live registry (#1626).

    Active tools are grouped by category; deferred tools are listed separately
    so the judge can tell the agent whether a suggestion needs ``tool_search``
    first. Unknown-but-present tools land in "Other" instead of vanishing.
    """
    active, deferred = _reachable_tool_names(ctx)
    read_first = _command_head(command) in _READ_COMMANDS
    lines = _format_tool_groups(active, read_first=read_first)
    if deferred:
        lines.append("Deferred (not loaded yet; call tool_search to fetch):")
        lines.extend(_format_tool_groups(deferred, read_first=read_first))
    return "\n".join(lines)


def _redirect_text(feedback: str, *, unattended: bool = False) -> str:
    """Tool result for a judge redirect (#1626).

    Keeps the ``[error`` prefix: ``agent.py`` classifies tool results that way
    and feeds them to the loop breaker's error accounting. A redirect is a
    failed call the agent should correct, not a success.

    The closing guidance is attendance-aware (#2289): an interactive turn can
    be invited to revise or repeat to ask a human for confirmation, while an
    unattended turn has no human to ask, so repeating must be presented as a
    denial risk instead of a confirmation opportunity.
    """
    feedback_text = _single_line(feedback, limit=2000)
    if unattended:
        return (
            "[error: command not run — approval redirect on an unattended turn. "
            f"Feedback: {feedback_text} "
            "This is the only redirect for this command; no human confirmation is available "
            "on this turn, so repeating the command will be denied unless you revise it per "
            "this feedback or use a native tool instead.]"
        )
    return (
        "[error: command not run — approval redirect. "
        f"Feedback: {feedback_text} "
        "This is the only redirect for this command; revise the command per this feedback, "
        "or repeat it as-is to ask a human for confirmation.]"
    )


def _claim_shell_redirect(ctx: "Context", *, command: str, cwd: str | None, purpose: str) -> bool:
    """Claim this (command, purpose) fingerprint's one redirect for the turn.

    The claim is recorded before returning with no await in between, so two
    concurrent shell calls cannot both claim the same fingerprint. The budget
    object lives on ``ctx.tools`` and is shared by ``fork_for_tool_call``
    children; a new turn builds a new Context, so it starts empty.
    """
    fp = fingerprint(
        "shell",
        {"command": command, "cwd": cwd or "", "purpose": _single_line(purpose)},
    )
    claimed = ctx.tools.shell_redirect_fingerprints
    if fp in claimed or len(claimed) >= _MAX_SHELL_REDIRECTS_PER_TURN:
        return False
    claimed.add(fp)
    return True


def build_aux_approval_prompt(
    ctx: "Context",
    command: str,
    cwd: str | None = None,
    purpose: str = "",
    activity: Activity | None = None,
) -> str:
    """Build the aux-LLM evaluation prompt for shell command auto-approval.

    Direction has already decided *whether* to ask (#1641): this prompt only
    sees commands inside the conversation's established activity, and the judge
    decides whether such a command carries a concrete risk. Style preferences —
    notably "a native tool would fit better" — are advisory feedback on an
    allowed command, never a decline reason.

    The template is external markdown (bundled + optional agent override); this
    wrapper only supplies the live values.
    """
    return render_aux_approval_prompt(
        ctx.config,
        command=command,
        working_dir=cwd or str(ctx.config.workspace_path),
        stated_purpose=_single_line(purpose) or "(none provided)",
        activity=activity,
        native_tool_index=build_native_tool_index(ctx, command),
        guidelines=resolve_scope_rule_guidance(ctx, command=command, activity=activity),
    )


@dataclass
class _AuxOutcome:
    """Result of the aux-LLM judge attempt.

    ``decision`` is a final approval decision to return (an aux allow or an
    aux-judge redirect), or None when the judge declined and the command must
    fall through to a human confirmation. The ``decline_*`` fields carry the
    judge's advice for that fall-through path; they are empty when the judge
    allowed, errored without a named risk, or aux approval is disabled.
    """

    decision: dict | None = None
    decline_reason: str = ""
    decline_risk: str = ""
    decline_feedback: str = ""


async def _approve_by_security_monitor(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    activity: Activity,
    tool_name: str,
) -> dict | None:
    """Tier 1 fast path: block catastrophically dangerous commands.

    Runs the security monitor's synchronous pattern checks before any model
    call, so a catastrophic command never spends LLM latency. Returns the block
    decision, or None when the command is not blocked and evaluation continues
    to the next tier.
    """
    tier1 = evaluate_command(
        command,
        workspace_path=ctx.config.workspace_path,
        is_autonomous=ctx.is_unattended,
        opaque_arg_commands=ctx.config.shell.opaque_arg_commands,
        read_only_allowed_roots=getattr(ctx.config.shell, "read_only_allowed_roots", ()),
        read_only_secret_patterns=getattr(getattr(ctx.config, "secret_policy", None), "refuse_paths", ()),
    )
    if tier1.status != SecurityStatus.BLOCK:
        return None
    log.warning(f"[{tool_name}] blocked by security monitor: {command} (reason: {tier1.reason})")
    await _record_approval(
        ctx,
        command=command,
        cwd=cwd,
        decision="block",
        tier="tier1_block",
        reason=tier1.reason,
        tool_name=tool_name,
        activity=activity,
    )
    return {
        "approved": False,
        "decision": "block",
        "tier": "tier1_block",
        "reason": f"Blocked by security monitor: {tier1.reason}",
    }


async def _approve_by_patterns(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    activity: Activity,
    shell_cwd: Path,
    read_only_enabled: bool,
    tool_name: str,
) -> dict | None:
    """Deterministic allow tiers: explicit patterns, then the read-only tier.

    Explicit allow patterns take precedence and bypass Tier 2 LLM latency
    (#966). The read-only tier runs before the security monitor's soft LLM
    classifier: a provably read-only command whose paths stay inside the
    workspace (or a configured ``shell.read_only_allowed_roots`` directory,
    #2290) never reaches a model. It is gated by ``shell.read_only_enabled``
    (kill switch) — the only tier that executes with no human and no model.
    Returns an allow decision, or None when nothing matched and evaluation
    continues to the next tier.
    """
    if _command_matches_pattern(command, ctx.tools.preapproved_shell_patterns):
        log.info(f"[{tool_name}] pre-approved by scoped pattern: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="allow",
            tier="scoped_pattern",
            tool_name=tool_name,
            activity=activity,
        )
        return {"approved": True, "decision": "allow", "tier": "scoped_pattern"}

    patterns = _load_allow_patterns(ctx.config)
    if _command_matches_pattern(command, patterns):
        log.info(f"[{tool_name}] auto-approved by pattern: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="allow",
            tier="persisted_pattern",
            tool_name=tool_name,
            activity=activity,
        )
        return {"approved": True, "decision": "allow", "tier": "persisted_pattern"}

    if read_only_enabled and is_read_only_command(
        command,
        cwd=shell_cwd,
        workspace=ctx.config.workspace_path,
        read_only_allowed_roots=getattr(ctx.config.shell, "read_only_allowed_roots", ()),
        read_only_secret_patterns=getattr(getattr(ctx.config, "secret_policy", None), "refuse_paths", ()),
    ):
        log.info(f"[{tool_name}] auto-approved as read-only: {command}")
        await _record_approval(
            ctx, command=command, cwd=cwd, decision="allow", tier="read_only", tool_name=tool_name, activity=activity
        )
        return {"approved": True, "decision": "allow", "tier": "read_only"}

    return None


async def _tier2_llm(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    purpose: str,
    activity: Activity,
    message: str,
    tool_name: str,
    cwd_note: str,
    cwd_action: dict,
) -> dict | None:
    """Security monitor evaluation (Tier 1 sensitive patterns + Tier 2 LLM).

    Runs the full security monitor, which re-checks sensitive patterns and then
    classifies ambiguous commands with an LLM. A BLOCK returns a block decision;
    an ASK resolves to a venv redirect, an unattended denial, or a human prompt;
    an ALLOW returns None so evaluation continues to the next tier.
    """
    decision = await evaluate_command_llm(
        command,
        ctx=ctx,
        workspace_path=ctx.config.workspace_path,
        is_autonomous=ctx.is_unattended,
        purpose=purpose,
        read_only_allowed_roots=getattr(ctx.config.shell, "read_only_allowed_roots", ()),
        read_only_secret_patterns=getattr(getattr(ctx.config, "secret_policy", None), "refuse_paths", ()),
    )
    if decision.status == SecurityStatus.BLOCK:
        log.warning(f"[{tool_name}] blocked by security monitor: {command} (reason: {decision.reason})")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="block",
            tier="security_monitor",
            reason=decision.reason,
            tool_name=tool_name,
            activity=activity,
        )
        return {
            "approved": False,
            "decision": "block",
            "tier": "security_monitor",
            "reason": f"Blocked by security monitor: {decision.reason}",
        }

    if decision.status != SecurityStatus.ASK:
        return None

    log.info(f"[{tool_name}] security monitor requires explicit confirmation: {command} (reason: {decision.reason})")
    venv_path = venv_executable_path(command, ctx.config.workspace_path)
    if venv_path and _claim_shell_redirect(ctx, command=command, cwd=cwd, purpose=purpose):
        log.info(f"[{tool_name}] redirecting virtualenv invocation to uv run: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="redirect",
            tier="venv_redirect",
            reason=f"virtualenv binary: {venv_path}",
            tool_name=tool_name,
            activity=activity,
        )
        return {
            "approved": False,
            "decision": "redirect",
            "tier": "venv_redirect",
            "redirected": True,
            "feedback": _VENV_REDIRECT_FEEDBACK,
        }
    if ctx.is_unattended:
        log.warning(f"[{tool_name}] denied on unattended turn (security monitor ASK decision): {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="deny",
            tier="security_monitor_unattended",
            reason=decision.reason,
            tool_name=tool_name,
            activity=activity,
        )
        denial: dict = {
            "approved": False,
            "decision": "deny",
            "tier": "security_monitor_unattended",
            "reason": f"Security monitor requires explicit confirmation: {decision.reason}",
        }
        if venv_path:
            denial["feedback"] = _VENV_REDIRECT_FEEDBACK
        return denial
    suggested_pattern = _suggest_pattern(command)
    ask_message = f"Shell command (security review requested): `{command}`{cwd_note}"
    if decision.reason:
        ask_message += f"\nReason: {decision.reason}"
    if venv_path:
        ask_message += f"\nSuggestion: {_VENV_REDIRECT_FEEDBACK}"
    await _record_approval(
        ctx,
        command=command,
        cwd=cwd,
        decision="prompt",
        tier="security_monitor_ask",
        reason=decision.reason,
        tool_name=tool_name,
        activity=activity,
    )
    action_data = dict(cwd_action.get("action_data", {}))
    action_data.update(
        {
            "tier": "security_monitor_ask",
            "decline_reason": decision.reason,
            "reason": decision.reason,
        }
    )
    result = await _request_confirmation_timed(
        ctx,
        tier="security_monitor_ask",
        command=command,
        cwd=cwd,
        activity=activity,
        tool_name=tool_name,
        message=message or ask_message,
        suggested_pattern=suggested_pattern,
        decline_reason=decision.reason,
        reason=decision.reason,
        purpose=purpose,
        feedback=_VENV_REDIRECT_FEEDBACK if venv_path else "",
        action_data=action_data,
    )
    result.setdefault("tier", "security_monitor_ask")
    return _finalize_denial(
        ctx,
        result,
        command=command,
        purpose=purpose,
        fallback_feedback=_VENV_REDIRECT_FEEDBACK if venv_path else "",
    )


async def _blanket_preapproval(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    activity: Activity,
    tool_name: str,
) -> dict | None:
    """Blanket tool pre-approval (e.g. allowed-tools: shell without scoped patterns).

    Returns an allow decision when the tool is pre-approved, else None.
    """
    if "shell" in ctx.tools.preapproved or tool_name in ctx.tools.preapproved:
        log.info(f"[{tool_name}] pre-approved by command: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="allow",
            tier="blanket_preapproval",
            tool_name=tool_name,
            activity=activity,
        )
        return {"approved": True, "decision": "allow", "tier": "blanket_preapproval"}
    return None


async def _direction_decision(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    purpose: str,
    activity: Activity,
    message: str,
    tool_name: str,
    cwd_note: str,
    cwd_action: dict,
) -> dict | None:
    """Direction (#1641 Phase 3): a command that starts a new activity asks once.

    A command outside the conversation's established activity prompts with the
    direction stated; drift is priced at one prompt, never blocked. Unattended
    turns have nobody to ask, so direction abstains (recording a defer) and the
    command proceeds to the judge, which keeps the last word on risk. Returns the
    prompt result when it asked, or None to continue (established activity, or an
    unattended turn that deferred).
    """
    if not activity.established and not ctx.is_unattended:
        reason = activity.reason()
        suggested_pattern = _suggest_pattern(command)
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="prompt",
            tier="activity_new",
            reason=reason,
            tool_name=tool_name,
            activity=activity,
        )
        prompt_message = f"Shell command: `{command}`{cwd_note}\nActivity: {reason}"
        if _single_line(purpose):
            prompt_message += f"\nPurpose: {_single_line(purpose)}"
        action_data = dict(cwd_action.get("action_data", {}))
        action_data.update(
            {
                "activity": activity.domain,
                "activity_established": False,
                "tier": "activity_new",
                "decline_reason": reason,
                "reason": reason,
            }
        )
        result = await _request_confirmation_timed(
            ctx,
            tier="activity_new",
            command=command,
            cwd=cwd,
            activity=activity,
            tool_name=tool_name,
            message=message or prompt_message,
            suggested_pattern=suggested_pattern,
            decline_reason=reason,
            purpose=purpose,
            action_data=action_data,
        )
        return _finalize_denial(ctx, result, command=command, purpose=purpose)
    if not activity.established:
        # Unattended: record that direction abstained so the audit trail shows
        # the judge, not the operator, carried the decision.
        log.info(f"[{tool_name}] new activity on unattended turn, deferring to judge: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="defer",
            tier="activity_new_unattended",
            reason=activity.reason(),
            tool_name=tool_name,
            activity=activity,
        )
    return None


async def _aux_llm_attempt(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    purpose: str,
    activity: Activity,
    tool_name: str,
) -> _AuxOutcome:
    """The aux-LLM auto-approval judge (#1641 Phase 2).

    Gated by ``shell.aux_approval_enabled``. A command already in the session's
    aux-LLM memory is allowed without a model call; otherwise the judge decides.
    A decline needs a named, concrete risk — a judge that merely prefers a native
    tool is advisory and the command runs. Returns an ``_AuxOutcome``: a final
    decision (aux allow) to return, or the decline advice for the fall-through
    confirmation. A judge error falls through with a synthesized reason.
    """
    if not ctx.config.shell.aux_approval_enabled:
        return _AuxOutcome()

    if _command_matches_pattern(command, ctx.tools.llm_approved_shell_patterns):
        log.info(f"[{tool_name}] auto-approved by session aux-LLM memory: {command}")
        await _record_approval(
            ctx, command=command, cwd=cwd, decision="allow", tier="aux_memory", tool_name=tool_name, activity=activity
        )
        return _AuxOutcome(decision={"approved": True, "decision": "allow", "tier": "aux_memory"})

    decline_reason = ""
    try:
        had_guidance = bool(resolve_scope_rule_guidance(ctx, command=command, activity=activity))
        prompt = build_aux_approval_prompt(ctx, command, cwd=cwd, purpose=purpose, activity=activity)
        messages = [{"role": "user", "content": prompt}]
        response = await ctx.aux_approval_llm()(messages)
        raw_text = response.get("content", "").strip()

        if "```" in raw_text:
            raw_text = re.sub(r"^```(?:json)?\n?", "", raw_text, flags=re.MULTILINE)
            raw_text = re.sub(r"```$", "", raw_text, flags=re.MULTILINE).strip()

        data = json.loads(raw_text)

        # A decline needs a named, concrete risk (#1641 Phase 2). A judge that
        # merely prefers a native tool returns auto_approve false with no risk
        # category; that is advisory, and the command runs.
        raw_category = str(data.get("risk_category") or "").strip().lower()
        risk_category = raw_category if raw_category in AUX_RISK_CATEGORIES else ""
        advisory = str(data.get("feedback") or "").strip()

        # Record a capability gap only when the judge declined on a named,
        # concrete risk (#2078 follow-up). A judge that merely *prefers* a
        # native tool returns no risk_category and lets the command run; those
        # advisory-allowed commands are the shell working as designed, and
        # recording them logged the tool surface's base rate rather than any
        # obstruction. 585 of 1053 inbox records (56%) were that noise, at
        # roughly one per shell invocation.
        #
        # The human-flag path (_finalize_denial, shell_tools.py) is unaffected:
        # a reviewer explicitly ticking "missing tool" is a real signal and
        # keeps recording.
        gap = data.get("tool_gap")
        if risk_category and isinstance(gap, dict) and str(gap.get("proposed_tool") or "").strip():
            _record_tool_gap(
                ctx,
                command=command,
                purpose=purpose,
                proposed_tool=str(gap.get("proposed_tool")).strip(),
                rationale=str(gap.get("rationale") or "").strip(),
                trigger="shell_tool_review",
            )

        if not risk_category:
            log.info(
                f"[{tool_name}] auto-approved by aux LLM (risk: {data.get('risk')}): {command} - {data.get('reason')}"
            )
            suggested_pattern = _suggest_aux_approval_pattern(command, has_guidance=had_guidance)
            ctx.tools.llm_approved_shell_patterns.append(suggested_pattern)

            extra_lines = (f"Advisory: {advisory}",) if advisory else ()
            await record_shell_approval(
                ctx,
                command=command,
                risk=data.get("risk", ""),
                reason=data.get("reason", ""),
                approved=True,
                purpose=purpose,
                tool_label="shell auto-approval: ALLOWED",
                extra_lines=extra_lines,
            )
            await _record_approval(
                ctx,
                command=command,
                cwd=cwd,
                decision="allow",
                tier="aux_allow",
                tool_name=tool_name,
                activity=activity,
            )

            allowed: dict = {"approved": True, "decision": "allow", "tier": "aux_allow"}
            if advisory:
                allowed["advisory"] = advisory
            return _AuxOutcome(decision=allowed)

        log.info(f"[{tool_name}] aux LLM declined auto-approval ({risk_category}): {command} - {data.get('reason')}")

        decline_reason = str(data.get("reason") or "").strip()
        decline_risk = str(data.get("risk") or "").strip()
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="decline",
            tier="aux_decline",
            reason=decline_reason or risk_category,
            tool_name=tool_name,
            activity=activity,
        )

        extra_lines = (f"Risk category: {risk_category}",) if risk_category else ()
        await record_shell_approval(
            ctx,
            command=command,
            risk=data.get("risk", ""),
            reason=data.get("reason", ""),
            approved=False,
            purpose=purpose,
            tool_label="shell auto-approval: DECLINED",
            extra_lines=extra_lines,
        )
        return _AuxOutcome(
            decline_reason=decline_reason,
            decline_risk=decline_risk,
            decline_feedback=advisory,
        )
    except Exception as e:
        log.warning(f"[{tool_name}] aux LLM approval failed, falling through: {e}")
        if not decline_reason:
            decline_reason = f"Auto-approval judge error ({e}); confirmation requested"
        return _AuxOutcome(decline_reason=decline_reason)


async def _final_confirmation(
    ctx: "Context",
    *,
    command: str,
    cwd: str | None,
    purpose: str,
    activity: Activity,
    message: str,
    tool_name: str,
    cwd_note: str,
    cwd_action: dict,
    decline_reason: str,
    decline_risk: str,
    decline_feedback: str,
) -> dict:
    """Last-resort confirmation after every auto-approval tier has passed.

    A judge decline carrying actionable advice returns a redirect instead of
    prompting (one per command/purpose fingerprint per turn, #1626). Unattended
    turns deny rather than block on a prompt. Otherwise the human is asked, with
    the judge's risk/reason/feedback surfaced; a denial keeps the human's
    feedback, falling back to the judge's advice.
    """
    if decline_feedback and _claim_shell_redirect(ctx, command=command, cwd=cwd, purpose=purpose):
        log.info(f"[{tool_name}] redirecting agent after aux-judge decline: {command}")
        await _record_approval(
            ctx,
            command=command,
            cwd=cwd,
            decision="redirect",
            tier="aux_redirect",
            tool_name=tool_name,
            activity=activity,
        )
        return {
            "approved": False,
            "decision": "redirect",
            "tier": "aux_redirect",
            "redirected": True,
            "feedback": _single_line(decline_feedback, limit=2000),
        }

    suggested_pattern = _suggest_pattern(command)
    if ctx.is_unattended:
        # Nobody can answer a prompt on this turn: it would block for the 60s
        # timeout and then be synthesized into this same denial. Deny now, and
        # say why rather than letting it look like a user decision.
        log.warning(f"[{tool_name}] denied on unattended turn (task_mode={ctx.task_mode.value}): {command}")
        await _record_approval(
            ctx, command=command, cwd=cwd, decision="deny", tier="unattended", tool_name=tool_name, activity=activity
        )
        denial: dict = {
            "approved": False,
            "decision": "deny",
            "tier": "unattended",
            "reason": "unattended turn: command matches no allow pattern",
        }
        if decline_feedback:
            denial["feedback"] = decline_feedback
        return denial

    prompt_message = f"Shell command: `{command}`{cwd_note}"
    if _single_line(purpose):
        prompt_message += f"\nPurpose: {_single_line(purpose)}"
    if decline_risk:
        prompt_message += f"\nRisk: {decline_risk}"
    if decline_reason:
        prompt_message += f"\nReason: {decline_reason}"
    await _record_approval(
        ctx,
        command=command,
        cwd=cwd,
        decision="prompt",
        tier="aux_decline_prompt",
        tool_name=tool_name,
        activity=activity,
    )
    action_data = dict(cwd_action.get("action_data", {}))
    action_data.update(
        {
            "activity": activity.domain,
            "activity_established": activity.established,
            "tier": "aux_decline_prompt",
            "decline_reason": decline_reason,
            "reason": decline_reason,
        }
    )
    result = await _request_confirmation_timed(
        ctx,
        tier="aux_decline_prompt",
        command=command,
        cwd=cwd,
        activity=activity,
        tool_name=tool_name,
        message=message or prompt_message,
        suggested_pattern=suggested_pattern,
        decline_reason=decline_reason,
        purpose=purpose,
        feedback=decline_feedback,
        action_data=action_data,
    )
    result.setdefault("tier", "aux_decline_prompt")
    if result.get("approved"):
        return result
    # A human's denial feedback wins; otherwise pass along the judge's
    # safer-alternative advice so the agent can self-correct.
    return _finalize_denial(ctx, result, command=command, purpose=purpose, fallback_feedback=decline_feedback)


async def check_shell_approval(
    ctx: "Context",
    command: str,
    tool_name: str = "shell",
    message: str = "",
    cwd: str | None = None,
    purpose: str = "",
) -> dict:
    """Check whether a shell command is approved (shared by shell + background tools).

    ``cwd`` is the directory the command will run in, when known. It does not
    change the workspace boundary the security monitor enforces; it is shown to
    the auto-approval judge and the human so the same command text in a
    different directory is evaluated in context.

    ``purpose`` is the agent's stated intent (#1559). It is untrusted metadata:
    Tier 1 blocks ignore it, the Tier 2 classifier and the aux auto-approval
    judge use it to check command/purpose congruence, and the confirmation card
    shows it to the human. A denial may carry ``feedback`` — the aux judge's
    safer-alternative advice or the human reviewer's — which the tool result
    surfaces back to the agent.

    Optional return ``{"approved": False, "redirected": True, "feedback": ...}``
    means the aux judge declined with actionable advice and nobody was
    prompted: the caller must return the redirect text, not execute the
    command. Everything else is ``{"approved": True}`` or the user's
    confirmation result.
    """
    # Show the working directory only when it differs from the workspace root:
    # the same command text means something different in a subproject. It rides
    # in the message for transports that show it, and in action_data so the web
    # and Mattermost confirm cards can render it next to the command.
    cwd_note = ""
    cwd_action: dict = {}
    if cwd:
        try:
            differs = Path(cwd).resolve() != ctx.config.workspace_path.resolve()
        except OSError:
            differs = True
        if differs:
            cwd_note = f"\nWorking directory: `{cwd}`"
            cwd_action = {"action_data": {"cwd": cwd}}

    # Direction is derived once for every decision below so audit events carry
    # it and the judge sees the same activity the read-only/ask tiers did.
    activity = derive_activity(ctx, command, cwd)
    try:
        shell_cwd = _resolve_shell_cwd(ctx, cwd) if cwd else ctx.config.workspace_path.resolve()
    except ValueError:
        shell_cwd = ctx.config.workspace_path.resolve()
    # Kill switch for the silent read-only tier. Defaults to enabled when the
    # key is absent or unreadable, but an explicit False always wins — an
    # operator turning this off must never be overridden by a config typo.
    read_only_enabled = getattr(ctx.config.shell, "read_only_enabled", True) is not False

    # 1. Tier 1 fast path: block catastrophically dangerous commands before any
    # model call, so they never spend LLM latency.
    if decision := await _approve_by_security_monitor(
        ctx, command=command, cwd=cwd, activity=activity, tool_name=tool_name
    ):
        return decision

    # 2-3. Deterministic allow tiers: explicit patterns, then the read-only tier.
    if decision := await _approve_by_patterns(
        ctx,
        command=command,
        cwd=cwd,
        activity=activity,
        shell_cwd=shell_cwd,
        read_only_enabled=read_only_enabled,
        tool_name=tool_name,
    ):
        return decision

    # 4. Security monitor evaluation (sensitive patterns + LLM classification).
    if decision := await _tier2_llm(
        ctx,
        command=command,
        cwd=cwd,
        purpose=purpose,
        activity=activity,
        message=message,
        tool_name=tool_name,
        cwd_note=cwd_note,
        cwd_action=cwd_action,
    ):
        return decision

    # 5. Blanket tool pre-approval (e.g. allowed-tools: shell without scoped patterns).
    if decision := await _blanket_preapproval(ctx, command=command, cwd=cwd, activity=activity, tool_name=tool_name):
        return decision

    # 6. Direction (#1641 Phase 3): a command that starts a new activity asks once.
    if decision := await _direction_decision(
        ctx,
        command=command,
        cwd=cwd,
        purpose=purpose,
        activity=activity,
        message=message,
        tool_name=tool_name,
        cwd_note=cwd_note,
        cwd_action=cwd_action,
    ):
        return decision

    # 7. Aux-LLM auto-approval judge (#1641 Phase 2).
    outcome = await _aux_llm_attempt(
        ctx, command=command, cwd=cwd, purpose=purpose, activity=activity, tool_name=tool_name
    )
    if outcome.decision is not None:
        return outcome.decision

    # 8. Last-resort confirmation (redirect / unattended denial / human prompt).
    return await _final_confirmation(
        ctx,
        command=command,
        cwd=cwd,
        purpose=purpose,
        activity=activity,
        message=message,
        tool_name=tool_name,
        cwd_note=cwd_note,
        cwd_action=cwd_action,
        decline_reason=outcome.decline_reason,
        decline_risk=outcome.decline_risk,
        decline_feedback=outcome.decline_feedback,
    )


def _resolve_shell_cwd(ctx: "Context", cwd: str | None) -> Path:
    """Resolve an optional shell working directory inside the workspace.

    ``cwd`` is interpreted relative to the workspace root; an absolute path is
    accepted only when it stays inside the workspace. The workspace itself is
    the default. Raises ``ValueError`` with a user-facing message when the path
    is unusable, before any approval or execution happens.
    """
    workspace = ctx.config.workspace_path.resolve()
    if not cwd:
        return workspace
    candidate = Path(cwd)
    target = (candidate if candidate.is_absolute() else workspace / candidate).resolve()
    if not target.is_relative_to(workspace):
        raise ValueError(f"cwd is outside the workspace: {cwd}")
    if not target.exists():
        raise ValueError(f"cwd does not exist: {cwd}")
    if not target.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")
    return target


_CD_CHAIN_PATTERN = re.compile(
    r"""^\s*cd(?:\s+(?:-[A-Za-z]+|--))*\s*(?P<dir>'[^']*'|"[^"]*"|[^\s;&|\n]+)?\s*(?:&&|;|\|\||\n)\s*(?P<cmd>.*)$""",
    re.DOTALL,
)
_CD_SOLO_PATTERN = re.compile(
    r"""^\s*cd(?:\s+(?:-[A-Za-z]+|--))*\s*(?P<dir>'[^']*'|"[^"]*"|[^\s;&|\n]+)?\s*$""",
    re.DOTALL,
)


def _check_cd_rejection(command: str) -> str | None:
    """Reject commands starting with 'cd' and advise using 'cwd' instead (#1467).

    LLMs have a strong pre-training bias toward ``cd <dir> && <command>`` chaining.
    In decafclaw, shell commands execute in subshells and the ``cwd`` parameter
    should be used instead.
    """
    if m := _CD_CHAIN_PATTERN.match(command):
        target_dir = (m.group("dir") or "").strip("'\"")
        rest_cmd = (m.group("cmd") or "").strip()
        if target_dir and rest_cmd:
            return f"Shell commands must not use 'cd ... &&'. Set cwd='{target_dir}' and command='{rest_cmd}' instead."
        if target_dir:
            return (
                f"Shell commands cannot change directory with 'cd' because each "
                f"invocation runs in a new subshell. Set cwd='{target_dir}' on the "
                f"command you want to run instead."
            )
        return "Shell commands must not use 'cd ... &&'. Use the 'cwd' parameter instead."
    if m := _CD_SOLO_PATTERN.match(command):
        target_dir = (m.group("dir") or "").strip("'\"")
        if target_dir:
            return (
                f"Shell commands cannot change directory with 'cd' because each "
                f"invocation runs in a new subshell. Set cwd='{target_dir}' on the "
                f"command you want to run instead."
            )
        return (
            "Shell commands cannot change directory with 'cd' because each "
            "invocation runs in a new subshell. Use the 'cwd' parameter to set a "
            "working directory."
        )
    return None


# A leading `cd <dir> && <cmd>` is rewritten instead of rejected (#1751).
# Anchored and `&&`-only: `;`, `||`, newline, and mid-chain shapes still fall
# through to the rejection, because a half-converted chain is worse than a
# rejected one.
_CD_AND_CHAIN_PATTERN = re.compile(
    r"""^\s*cd(?:\s+(?:-[A-Za-z]+|--))*\s*(?P<dir>'[^']*'|"[^"]*"|[^\s;&|\n]+)\s*&&\s*(?P<cmd>\S.*)$""",
    re.DOTALL,
)


def _rewrite_cd_chain(command: str, cwd: str | None) -> tuple[str, str] | None:
    """Rewrite ``cd <dir> && <cmd>`` to ``(cmd, dir)``; return None otherwise.

    Only a leading ``&&`` chain with a cleanly captured directory and command
    is rewritten. An existing ``cwd`` is left alone: the caller already set a
    working directory, so the chain is ambiguous and the rejection is safer.
    """
    if cwd:
        return None
    match = _CD_AND_CHAIN_PATTERN.match(command)
    if not match:
        return None
    target_dir = (match.group("dir") or "").strip("'\"")
    rest = (match.group("cmd") or "").strip()
    if not target_dir or not rest:
        return None
    return rest, target_dir


def _blank_ansi_c_quotes(command: str) -> str:
    """Blank ``$'...'`` spans so a plain quote scan does not desynchronise (#2108).

    The scanners in this module end a quote at its own character, but an
    ANSI-C string lets a backslash escape the closing quote, so its text leaks
    into the following scan. Blanking the whole span keeps a ``;`` that
    separates commands visible and keeps one inside the string hidden. This
    mask only decides what counts as a semicolon; ANSI-C quoting itself stays
    a bash-only construct (#2081) and still reaches its own rejection.
    """
    masked: list[str] = []
    index = 0
    length = len(command)
    while index < length:
        if command.startswith("$'", index):
            end = index + 2
            while end < length and command[end] != "'":
                # Backslash escapes the next character, including the quote.
                end += 2 if command[end] == "\\" else 1
            if end < length:
                # Keep length identical so any index-based caller stays aligned.
                masked.append(" " * (end + 1 - index))
                index = end + 1
                continue
        masked.append(command[index])
        index += 1
    return "".join(masked)


# Compound-command keywords that change the nesting depth of a ``;`` (#2472).
# Inside a compound command, ``;`` separates the construct's own statements
# (``for f in a b; do echo "$f"; done``); only a ``;`` at depth zero chains
# two top-level commands, which is the #1751 hazard this guard exists for.
# The openers are the keywords that *start* a construct — the ``;`` that ends
# a ``for``/``while``/``if`` header sits inside the construct, not at depth
# zero. Quoted words never count (``echo "done"`` is an argument, not a
# terminator). The scan can only ever under-count (an argument that looks
# like a keyword relaxes the guard, which is guidance, not a boundary);
# over-counting would reject valid shell, the #2472 defect.
_COMPOUND_OPENERS = frozenset({"for", "while", "until", "select", "if", "case", "{"})
_COMPOUND_CLOSERS = frozenset({"done", "fi", "esac", "}"})

# Characters that end an unquoted word: whitespace and control operators.
_WORD_BREAKS = frozenset(" \t\r\n;|&()<>()")


def _semicolon_depths(command: str) -> list[int]:
    """Return the compound-nesting depth of every unquoted ``;`` in ``command``.

    Depth 0 is a top-level chain (the #1751 hazard). Depth > 0 is inside a
    compound command (``for``/``while``/``until``/``select``/``if``/``case``/
    ``{``), where ``;`` separates statements within the construct (#2472).
    Heredoc bodies and ANSI-C strings are masked first, so their text is not
    read as syntax (#2080, #2108).
    """
    command = _blank_ansi_c_quotes(mask_heredoc_bodies(command))
    depths: list[int] = []
    depth = 0
    quote = ""
    escaped = False
    word = ""
    quoted_word = False  # a quoted span was seen: never a keyword (#2472)

    def flush() -> None:
        nonlocal word, quoted_word, depth
        if word and not quoted_word:
            if word in _COMPOUND_OPENERS:
                depth += 1
            elif word in _COMPOUND_CLOSERS:
                depth = max(0, depth - 1)
        word = ""
        quoted_word = False

    for char in command:
        if escaped:
            escaped = False
            word += char
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = ""
            else:
                word += char
            quoted_word = True
            continue
        if char in "'\"":
            quote = char
            quoted_word = True
            continue
        if char == ";":
            flush()
            depths.append(depth)
            continue
        if char in _WORD_BREAKS:
            flush()
            continue
        word += char
    flush()
    return depths


_SEMICOLON_SAFE_JOINERS = frozenset({";", "\n", "&&"})


def _semicolon_chunk_spans(spans: list[tuple[int, int]], splits: list[bool]) -> list[tuple[int, int]]:
    """Group chain segments at top-level ``;`` boundaries, keeping pipes and
    compound-internal ``;`` inside a group.

    ``splits`` aligns with ``spans``: True marks the segment that follows a
    top-level ``;`` (a new chunk). A ``;`` inside a compound command keeps its
    segment in the current chunk, so the chunk stays one valid command and the
    suggested rewrite stays valid shell (#2472). Chunks are source ranges, so
    operators between segments keep their exact spelling instead of being
    rejoined with spaces (#2850).
    """
    if not spans:
        return []
    chunks = [list(spans[0])]
    for (start, end), split in zip(spans[1:], splits[1:]):
        if split:
            chunks.append([start, end])
        else:
            chunks[-1][1] = end
    return [(start, end) for start, end in chunks]


def _bounded(text: str, limit: int = 200) -> tuple[str, bool]:
    """Collapse to one line and bound it, reporting whether it was cut (#2850)."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed, False
    return collapsed[: limit - 1] + "…", True


_COSMETIC_HEADER_RE = re.compile(r"^(?:echo|printf)\b[^|&<>;]*$")


def _check_semicolon_rejection(command: str) -> str | None:
    """Reject top-level ``;`` chaining: a later command runs even when an
    earlier fails (#1751).

    Only a ``;`` at compound-nesting depth zero is a chain: inside a compound
    command (``for``/``while``/``if``/``case``/``{``) it separates the
    construct's own statements and must not be rejected (#2472). The rejection
    names the first segment after the chain separator and spells out the split
    (#2080), so the agent can retry from the message instead of abandoning the
    whole batch. A chain containing pipes is listed as separate calls rather
    than rewritten with ``&&``, which would change its meaning. Segment text
    comes from the same ANSI-C mask as the scan, so both agree on quoting
    (#2108), and chunks keep compound commands intact, so the suggested
    rewrite is always valid shell (#2472). The cursor skips each pair's
    preceding operator by its own length, so two-character operators
    (``&&``, ``||``) stay whole in the segments (#2776).
    """
    depths = _semicolon_depths(command)
    if not any(depth == 0 for depth in depths):
        return None
    # Blanking keeps length, so each masked segment maps back to the command
    # text the user wrote, even where the splitter cannot read the quoting.
    masked = _blank_ansi_c_quotes(mask_heredoc_bodies(command))
    spans: list[tuple[int, int]] = []  # source offset of each segment's text
    seps: list[str] = []  # operator before each segment
    splits: list[bool] = []  # True = new chunk after a top-level ';'
    depth_iter = iter(depths)
    cursor = 0
    for segment, separator in chain_segments(masked):
        # ``separator`` is the operator that *precedes* this segment in the
        # command text, and it is not always one character: ``&&`` and ``||``
        # span two. Advancing past a fixed ``+ 1`` instead would leave the
        # cursor on the operator's last character, so the next segment would
        # absorb a stray ``&``/``|`` and the rewrite would emit unparseable
        # ``&& &`` / ``|| |`` (#2776). Skip exactly the operator's length.
        cursor += len(separator)
        seps.append(separator)
        spans.append((cursor, cursor + len(segment)))
        cursor += len(segment)
        # Scan order matches the ``;`` order; empty segments consume a depth.
        splits.append(separator == ";" and next(depth_iter, 0) == 0)
    separators = seps[1:]

    # Chunk text comes from the source range, so a ``$(...)`` or a quoted
    # argument keeps its exact spelling (#2850).
    chunks = [command[start:end].strip() for start, end in _semicolon_chunk_spans(spans, splits)]
    message = "Shell commands must not use ';' chaining: a later command runs even when an earlier one fails. "
    if len(chunks) > 1:
        text, cut = _bounded(chunks[1])
        message += f"The segment after ';' is `{text}`{' (shortened)' if cut else ''}. "
    bounded = [_bounded(chunk) for chunk in chunks]
    if any(cut for _, cut in bounded):
        # Restating it would cut mid-token, and a cut command cannot be pasted.
        return message + "Split it into separate shell calls."
    if len(chunks) > 1 and all(separator in _SEMICOLON_SAFE_JOINERS for separator in separators):
        split = " && ".join(text for text, _ in bounded)
        return (
            message + "Split it into separate shell calls, or join the steps with '&&' "
            f"if each should run only after the previous succeeds: `{split}`."
        )
    # An ``echo`` header styles the next call's output; listing it as its own
    # call burns a turn on cosmetics (#2850).
    grouped: list[str] = []
    for text, _ in bounded:
        if grouped and _COSMETIC_HEADER_RE.match(grouped[-1]):
            grouped[-1] = f"{grouped[-1]} && {text}"
        else:
            grouped.append(text)
    if len(grouped) > 1:
        listed = ", then ".join(f"`{text}`" for text in grouped)
        return message + f"Run these as separate shell calls: {listed}."
    if len(grouped) == 1 and len(chunks) > 1:
        return message + f"Run it as one call: `{grouped[0]}`."
    return message + "Remove the trailing ';' or run separate shell calls."


# --- Inline-code transport (#2082) -----------------------------------------
#
# Quoting is the wrong transport for source code: an escape chosen on the way
# in can be one the target language cannot read. ``shell(code=...,
# interpreter=...)`` writes the payload to a temp file and runs the interpreter
# on it, so the source never passes through a shell. The command path still
# exists, so the two deterministic hazards from #2082 are refused up front
# rather than reported as an interpreter-level syntax error that blames the
# agent's code.

# A source string handed to Python with ``-c`` (also matches ``uv run python -c``
# and versioned interpreters such as ``python3.13 -c``). Options before ``-c``
# are allowed, but a ``-m`` module invocation is not: everything after ``-m`` is
# module argv, so a later ``-c`` (``pytest -c pyproject.toml``) is not source.
_PYTHON_C_PATTERN = re.compile(r"\bpython[0-9.]*(?:\s+-[A-Za-z]+)*\s+-c(?=[\s'\"]|$)")

# The import the wrong-interpreter hazard is about. A bare ``"decafclaw" in
# command`` also matches a checkout path passed as an argument, which is not an
# import (#2082 review).
_DECAFCLAW_IMPORT_PATTERN = re.compile(r"\b(?:import|from)\s+decafclaw\b")

# Leading ``NAME=value`` assignments do not change which word is the command.
_ENV_ASSIGNMENT_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")

# Command separators that start a new command word position.
_COMMAND_SEPARATORS = ("&&", "||", "|", ";", "&", "(", "{", "\n")

# The escape artifacts the transport introduces: ``\x27``/``\x22`` stood in for
# quotes (Python has no such escape in expression position) and ``\x5c`` for a
# backslash. Only the mangled-quote shape matches: the escape followed by an
# identifier, as when a quote delimiter inside an f-string expression became
# ``\x27LINKDING_TOKEN``. A deliberate ``'\\x27'`` inside a string literal is
# valid Python and is left alone.
_TRANSPORT_ESCAPE_PATTERN = re.compile(r"\\x(?:27|22|5c)(?=[A-Za-z_])", re.IGNORECASE)

# Interpreter names the code path accepts, mapped to their source extension.
_CODE_INTERPRETER_EXTENSIONS = {
    "python": ".py",
    "python3": ".py",
    "bash": ".sh",
    "sh": ".sh",
}

_CODE_HEREDOC_BASE = "DECAFCLAW_CODE"


def _command_segment_before(command: str, index: int) -> str:
    """Return the text of the command segment that ends at ``index``."""
    start = 0
    for separator in _COMMAND_SEPARATORS:
        position = command.rfind(separator, 0, index)
        if position != -1:
            start = max(start, position + len(separator))
    return command[start:index]


def _is_path_invocation(command: str, start: int) -> bool:
    """True when the ``python`` at ``start`` is part of a path or longer word.

    ``/usr/bin/python3`` and ``my-python3`` name a specific executable; only a
    bare command word goes through ``PATH`` resolution.
    """
    if start == 0:
        return False
    return command[start - 1].isalnum() or command[start - 1] in "/\\._-"


def _path_resolved_python(command: str, match: "re.Match[str]") -> tuple[str, str] | None:
    """Return ``(name, resolved)`` when a bare ``python`` command word misses the checkout.

    Exempt are interpreters named by path (``/usr/bin/python3`` or
    ``<sys.executable>``), inline scripts under ``uv run`` (which uses the
    project environment), and any word that is not the command word at all
    (``echo python3 -c ...``). These are checks the refusal must not
    contradict: it tells the caller to use ``<sys.executable> -c`` and
    ``code=``, and ``uv run python -c`` is the project's canonical form
    (#2082 review).
    """
    name = match.group(0).split(maxsplit=1)[0]
    if _is_path_invocation(command, match.start()):
        return None
    words = _command_segment_before(command, match.start()).split()
    words = [word for word in words if not _ENV_ASSIGNMENT_PATTERN.fullmatch(word)]
    if words:
        # ``uv run python -c`` and every other prefixed form are not the bare
        # PATH lookup this check is about.
        return None
    resolved = shutil.which(name)
    if resolved is None:
        return None
    if Path(resolved).resolve() == Path(sys.executable).resolve():
        return None
    return name, resolved


def _check_shell_transport_rejection(command: str) -> str | None:
    """Refuse ``python -c`` payloads the quoting layer has already damaged.

    Two deterministic failures from #2082 are caught before approval, so the
    aux judge never reports a doomed command as "acceptable as-is":

    * An escape artifact (``\\x27``) Python cannot parse, which produces a
      ``SyntaxError`` pointing at the caller's source instead of the transport.
    * A bare ``python3 -c`` that resolves through ``PATH`` to an interpreter
      without this checkout, so ``import decafclaw`` silently confirms the
      wrong package. An explicit interpreter path and ``uv run`` are exempt:
      the refusal itself recommends them, and they name where they run.

    Both name the fix: pass the source verbatim through ``code=``.
    """
    matches = list(_PYTHON_C_PATTERN.finditer(command))
    if not matches:
        return None
    if escape := _TRANSPORT_ESCAPE_PATTERN.search(command):
        return (
            f"the python -c payload contains {escape.group(0)!r}, an escape the quoting "
            "layer produced and Python cannot read; running it would fail with a "
            "SyntaxError that blames your source. Pass the source verbatim with "
            'shell(code=..., interpreter="python3") instead.'
        )
    if not _DECAFCLAW_IMPORT_PATTERN.search(command):
        return None
    for match in matches:
        found = _path_resolved_python(command, match)
        if found is not None:
            name, resolved = found
            return (
                f"{name} -c would run {resolved} and import the installed 'decafclaw' "
                f"package instead of this checkout. Use shell(code=..., "
                f'interpreter="python3"), which runs {sys.executable}, or invoke '
                f"{sys.executable} -c (or 'uv run {name} -c') explicitly."
            )
    return None


# -- pre-flight shell-syntax detection for python payloads (#2500) --------------
#
# ``code`` defaults to interpreter="python3". Agents that paste shell command
# lines into it — curl one-liners, ``cd x && y`` chains, heredocs — burned an
# execution turn on a SyntaxError that was preventable before dispatch. The
# command path refuses its deterministic hazards up front (#2082); the code
# path now does the same: compile the payload as Python before any subprocess
# runs, and refuse with the two fixes named (``command=...`` for a command
# line, ``interpreter="bash"`` for a shell script).

# Shell command words whose name in a statement's first word position means
# the payload is a command line, not Python source. Only consulted for
# python/python3 payloads, and only when the name is followed by a token that
# cannot be Python's own continuation of that name (call, assignment,
# annotation, attribute access, operator, or keyword).
_SHELL_COMMAND_WORDS = frozenset(
    "apt apt-get brew cat cd chmod chown cp curl df docker du echo find gh git head kill kubectl ls "
    "make mkdir mv node nohup npm npx pip pip3 podman ps rm rsync scp sleep sort ssh tar top touch "
    "uniq uv watch wc wget xargs".split()
)

# Tokens that, directly following a command word on the same line, make the
# payload Python's own syntax — a call, subscript, assignment, annotation,
# attribute access, or operator applied to a variable — rather than a command
# line with arguments. A name followed by one of these is not an invocation.
_PYTHON_CONTINUATION_TOKENS = frozenset({"(", "[", "{", "=", "==", ":=", ".", ",", ":", "*", "**", "%", "//", "+"})


def _leading_shell_command_word(code: str) -> str | None:
    """Return the shell command word that starts a statement, else ``None``.

    Catches payloads that parse as Python but are command lines: ``cd /tmp``
    divides two names, ``curl -s`` subtracts them. Only the first word of a
    statement counts — at bracket depth zero, at the start of its line — and
    only when the following token cannot be Python's own continuation of that
    name. Strings and comments carry no tokens here, so shell text stored as
    data never triggers the guard.
    """
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None  # compile() already refused such a payload, with more detail
    significant = [
        t
        for t in tokens
        if t.type
        not in (tokenize.NEWLINE, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT, tokenize.ENDMARKER)
    ]
    depth = 0
    for index, tok in enumerate(significant):
        if tok.type == tokenize.OP:
            if tok.string in "([{":
                depth += 1
                continue
            if tok.string in ")]}":
                depth = max(depth - 1, 0)
                continue
        if depth or tok.type != tokenize.NAME or tok.string not in _SHELL_COMMAND_WORDS:
            continue
        previous = significant[index - 1] if index else None
        if previous is not None and previous.end[0] == tok.start[0]:
            continue  # mid-line: not the statement's first word
        if index + 1 >= len(significant):
            continue  # a lone name statement, not a command with arguments
        following = significant[index + 1]
        if following.start[0] != tok.end[0]:
            continue  # the name ends its line; the next token opens a new one
        if following.string in _PYTHON_CONTINUATION_TOKENS or keyword.iskeyword(following.string):
            continue  # Python's own syntax continues the name, not an argument
        return tok.string
    return None


def _check_python_payload(code: str) -> str | None:
    """Refuse a python payload that is really a shell command line (#2500).

    Returns the refusal text when running ``python3`` on ``code`` would fail
    before doing any work, else ``None``. Two detectors, in order of
    confidence:

    * ``compile`` — shell constructs (``&&``/``||`` chains, pipes, heredocs,
      bare ``curl``/``git``/``gh`` words, JavaScript) are not valid Python;
      executing the payload would die with a SyntaxError that blames the
      caller's source.
    * A leading shell command word — ``cd /tmp`` and ``curl -s`` parse as
      Python (division and subtraction of names) but fail at runtime; the
      agent meant a command line.

    Both name the fixes: ``command=...`` for a command line, or
    ``interpreter="bash"`` for a shell script.
    """
    try:
        compile(code, "<code>", "exec")
    except SyntaxError as exc:
        detail = f"{exc.msg} on line {exc.lineno}" if exc.lineno else exc.msg
        return (
            f"the `code` payload is not valid Python ({detail}), so "
            'interpreter="python3" would fail with a SyntaxError before running '
            "anything. A shell command line belongs in `command=...`; a "
            "multi-line shell script can be passed as `code` with "
            'interpreter="bash". If this is meant to be Python, fix the syntax '
            "and retry."
        )
    word = _leading_shell_command_word(code)
    if word is not None:
        return (
            f"the `code` payload starts with the shell command {word!r}, which "
            "Python cannot execute as a command line. Pass it as `command=...`, "
            'or as `code` with interpreter="bash".'
        )
    return None


def _resolve_code_interpreter(interpreter: str) -> tuple[Path, str] | str:
    """Resolve a ``code`` payload's interpreter, returning ``(path, extension)``.

    Python always means the interpreter running this process: DecafClaw runs
    from the checkout's virtualenv, so its ``sys.executable`` imports the
    checkout rather than an installed copy (#2082). Other interpreters resolve
    through ``PATH``. An unusable name returns a user-facing error string.
    """
    name = (interpreter or "python3").strip().lower()
    extension = _CODE_INTERPRETER_EXTENSIONS.get(name)
    if extension is None:
        supported = ", ".join(sorted(_CODE_INTERPRETER_EXTENSIONS))
        return f"unsupported interpreter {interpreter!r}; use one of: {supported}"
    if name in ("python", "python3"):
        return Path(sys.executable), extension
    resolved = shutil.which(name)
    if resolved is None:
        return f"interpreter not found on PATH: {name}"
    return Path(resolved), extension


def _render_code_command(interpreter: str, code: str) -> str:
    """Render the approval subject for a code payload as a quoted heredoc.

    The human and the approval tiers see the exact source that will run. The
    delimiter never appears in the body, so the rendering is unambiguous.
    Execution itself never uses this string: the payload goes to a temp file,
    bypassing shell quoting entirely.

    The interpreter appears by name, not by absolute path: the venv lives
    outside the agent workspace, and an out-of-workspace venv executable in a
    command is routed to the ``uv run`` redirect rather than approved.
    """
    delimiter = _CODE_HEREDOC_BASE
    while delimiter in code:
        delimiter += "_"
    body = code if code.endswith("\n") else f"{code}\n"
    return f"{interpreter} - <<'{delimiter}'\n{body}{delimiter}"


# -- shell dialect (#2081) ------------------------------------------------------
#
# Commands run under /bin/sh (POSIX sh, dash on Debian/Ubuntu), never bash. A
# bash-only construct therefore reaches a shell that cannot parse it, and the
# failure does not say so: `[[ ... ]]` in an `if` condition becomes
# "command not found", the condition evaluates false, and the command exits 0
# having silently done nothing. Name the construct before approval, and name
# the interpreter plus echo the command when a parse failure slips through.

_SHELL_INTERPRETER = "/bin/sh (POSIX sh)"

# Constructs worth naming explicitly, in the order they are reported: the first
# one present usually explains the failure, and `[[ ... ]]` reads clearest.
_BASH_ONLY_CONSTRUCT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[[ ]]", re.compile(r"\[\[(?=\s|$)")),
    ("<<<", re.compile(r"<<<")),
    ("<(...)", re.compile(r"[<>]\(")),
    ("set -o pipefail", re.compile(r"\bset\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*o[A-Za-z]*\s+pipefail\b")),
    ("array assignment", re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=\(")),
)

# Heredoc declarations whose bodies are data, not shell syntax. Identifier-like
# delimiters only, so arithmetic `$((1 << 2))` is not read as a heredoc.
_HEREDOC_DECL_RE = re.compile(
    r"(?<!<)<<(?P<strip>-?)\s*(?P<quote>['\"]?)(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
)


def _mask_unquoted_regions(command: str) -> str:
    """Blank quoted text and comments, keeping line breaks.

    What a construct scan sees must be what the interpreter would act on:
    ``bash -c '[[ ... ]]'`` and ``grep 'set -o pipefail' file`` carry the text
    inside quotes, where it is data.
    """
    masked: list[str] = []
    quote = ""
    escaped = False
    comment = False
    word_start = True
    for char in command:
        if comment:
            comment = char != "\n"
            masked.append("\n" if char == "\n" else " ")
            if not comment:
                word_start = True
            continue
        if escaped:
            escaped = False
            masked.append("\n" if char == "\n" else " ")
            word_start = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            masked.append(" ")
            continue
        if quote:
            if char == quote:
                quote = ""
            masked.append("\n" if char == "\n" else " ")
            continue
        if char in "'\"":
            quote = char
            masked.append(" ")
            word_start = False
            continue
        if char == "#" and word_start:
            comment = True
            masked.append(" ")
            continue
        masked.append(char)
        word_start = char in " \t\n;&|("
    return "".join(masked)


def _mask_arithmetic_bodies(masked: str) -> str:
    """Blank ``$(( ... ))`` arithmetic bodies, keeping line breaks.

    Inside arithmetic, ``(``, ``<`` and ``>`` are operators, not shell syntax:
    ``$((x=(1+2)*3))`` and ``$((a<(b)))`` are POSIX and dash runs them. The
    input is already quote-masked, so parentheses inside quoted strings are
    blanks and cannot close the span early.
    """
    chars = list(masked)
    index = 0
    while index < len(masked) - 2:
        if masked[index : index + 3] != "$((":
            index += 1
            continue
        depth = 0
        end = index + 2
        while end < len(masked):
            if masked[end] == "(":
                depth += 1
            elif masked[end] == ")":
                depth -= 1
                if depth == 0:
                    break
            end += 1
        if depth != 0:
            # Unbalanced: leave the text alone and let the construct scan see it.
            break
        for position in range(index + 3, end):
            if chars[position] != "\n":
                chars[position] = " "
        index = end + 1
    return "".join(chars)


def _mask_heredoc_bodies(command: str) -> str:
    """Blank heredoc body lines: they are data for the command that reads them."""
    masked: list[str] = []
    pending: list[tuple[str, bool]] = []
    for line in command.split("\n"):
        if pending:
            delimiter, strip_tabs = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter:
                pending.pop(0)
            masked.append("")
            continue
        # Only an unquoted ``<<`` declares a heredoc; run the original line
        # through the quote masker to tell the two apart (masking preserves
        # length, so indexes line up).
        visible = _mask_unquoted_regions(line)
        pending.extend(
            (match.group("delimiter"), bool(match.group("strip")))
            for match in _HEREDOC_DECL_RE.finditer(line)
            if visible[match.start() : match.start() + 2] == "<<"
        )
        masked.append(line)
    return "\n".join(masked)


def _bash_only_construct(command: str) -> str | None:
    """Name the first bash-only construct in ``command``, if any."""
    syntax = _mask_arithmetic_bodies(_mask_unquoted_regions(_mask_heredoc_bodies(command)))
    for construct, pattern in _BASH_ONLY_CONSTRUCT_PATTERNS:
        if pattern.search(syntax):
            return construct
    return None


def _check_bash_only_construct(command: str) -> str | None:
    """Refuse bash-only syntax before approval, naming the construct (#2081)."""
    construct = _bash_only_construct(command)
    if construct is None:
        return None
    return (
        f"bash-only syntax: {construct}. Commands run under {_SHELL_INTERPRETER}, not bash, "
        "so the shell cannot parse this and the command would fail or silently do nothing. "
        "Retry as `bash -c '...'`, or rewrite the construct for POSIX sh."
    )


# Output markers that mean the shell could not parse the command, not that the
# command ran and failed. `set -o pipefail` is an option error; the rest are
# dash/bash parse diagnostics.
_SHELL_PARSE_ERROR_MARKERS = ("syntax error", "illegal option", "bad substitution")

# A shell diagnostic starts its line with the interpreter's name (`sh: 1: ...`
# under dash, `sh: line 1: ...` under bash invoked as sh). A program's own
# "syntax error" output (`psql -c 'selec 1'`) must not be blamed on the shell.
_SHELL_DIAGNOSTIC_LINE = re.compile(r"^(?:[^\s:]*/)?sh(?:\s+-c)?:\s", re.IGNORECASE)


def _shell_parse_error_note(command: str, exit_code: int | None, stderr_text: str) -> str:
    """Name the interpreter and echo the command when it failed to parse (#2081)."""
    if not exit_code or not stderr_text:
        return ""
    reported = any(
        _SHELL_DIAGNOSTIC_LINE.match(line) and any(marker in line.lower() for marker in _SHELL_PARSE_ERROR_MARKERS)
        for line in stderr_text.splitlines()
    )
    if not reported:
        return ""
    excerpt = _single_line(command, limit=200)
    return (
        f"\n[shell: {_SHELL_INTERPRETER} could not parse this command — bash-only syntax "
        "(such as [[ ]], <<<, <(...), arrays, or set -o pipefail) needs bash. "
        f"Retry as `bash -c '...'`. Command: {excerpt}]"
    )


# Native-tool redirects only fire for simple, unambiguous command shapes. Any
# shell metacharacter falls back to the normal approval path rather than
# guessing at semantics.
_NATIVE_REDIRECT_METACHARS = ("|", "&", ";", "<", ">", "`", "$(")


def _join_cwd(cwd: str | None, path: str) -> str:
    if not cwd or path.startswith("/"):
        return path
    return f"{cwd.rstrip('/')}/{path}"


def _parse_head_tail(args: list[str]) -> tuple[str, int] | None:
    count = 10
    path = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-n" and index + 1 < len(args):
            raw_count = args[index + 1]
            if raw_count.startswith("+"):
                return None
            try:
                count = int(raw_count)
            except ValueError:
                return None
            index += 2
            continue
        if re.fullmatch(r"-\d+", arg):
            count = int(arg[1:])
            index += 1
            continue
        if arg.startswith("-"):
            return None
        if path is not None:
            return None
        path = arg
        index += 1
    if path is None or count <= 0:
        return None
    return path, count


def _parse_grep(args: list[str]) -> tuple[str, str] | None:
    flags: list[str] = []
    pattern = None
    path = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            if arg in ("-n", "-i", "-r", "-R", "-E", "-F"):
                flags.append(arg)
                index += 1
                continue
            if set(arg[1:]) <= set("niREFr"):
                flags.extend("-" + char for char in arg[1:])
                index += 1
                continue
            return None
        if pattern is None:
            pattern = arg
        elif path is None:
            path = arg
        else:
            return None
        index += 1
    if pattern is None:
        return None
    if "-F" in flags:
        pattern = re.escape(pattern)
    if "-i" in flags:
        pattern = f"(?i){pattern}"
    return pattern, path or "."


def _tail_start_line(ctx: "Context", path: str, count: int) -> int | None:
    from ..web.workspace_paths import PathContainmentError, resolve_contained

    try:
        resolved = resolve_contained(ctx.config.workspace_path, path, label="the workspace")
        lines = resolved.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError, PathContainmentError):
        return None
    return max(1, len(lines) - count + 1)


def _native_read_spec(ctx: "Context", cwd: str | None, head: str, args: list[str]) -> tuple[str, dict] | None:
    if head == "cat" and len(args) == 1 and not args[0].startswith("-"):
        return "workspace_read", {"path": _join_cwd(cwd, args[0])}
    if head in ("head", "tail"):
        parsed = _parse_head_tail(args)
        if parsed is None:
            return None
        path, count = parsed
        full_path = _join_cwd(cwd, path)
        if head == "head":
            return "workspace_read", {"path": full_path, "end_line": count}
        start = _tail_start_line(ctx, full_path, count)
        if start is None:
            return None
        return "workspace_read", {"path": full_path, "start_line": start}
    if head in ("grep", "rg"):
        parsed = _parse_grep(args)
        if parsed is None:
            return None
        pattern, path = parsed
        return "workspace_search", {"pattern": pattern, "path": _join_cwd(cwd, path)}
    return None


def _native_read_redirect(ctx: "Context", command: str, cwd: str | None) -> ToolResult | None:
    """Run a simple ``cat``/``head``/``tail``/``grep`` via the native tool (#1751).

    The substitution is visible in the result. It is also budgeted: one
    redirect per (command, purpose) fingerprint per turn (#1626), so a repeat
    falls through to the normal approval path.
    """
    if any(token in command for token in _NATIVE_REDIRECT_METACHARS):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens:
        return None
    spec = _native_read_spec(ctx, cwd, tokens[0], tokens[1:])
    if spec is None:
        return None
    tool_name, kwargs = spec
    if not _claim_shell_redirect(ctx, command=command, cwd=cwd, purpose="native_tool"):
        return None
    from .workspace_tools import tool_workspace_read, tool_workspace_search

    if tool_name == "workspace_read":
        result = tool_workspace_read(ctx, **kwargs)
    else:
        result = tool_workspace_search(ctx, **kwargs)
    text = result.text if isinstance(result, ToolResult) else result
    prefix = f"(ran as {tool_name})\n"
    if isinstance(result, ToolResult):
        result.text = prefix + text
        return result
    return ToolResult(text=prefix + text)


# --- Read-only shell gate (#87) -------------------------------------------
#
# A read-only child keeps `shell`, because `gh`, `git`, and `grep` live there and
# the tool's single `writes: True` flag cannot express "read-only use". The flag
# is coarse by necessity, so the gate below decides per command.
#
# Design stance: deny by default. A command that is not recognised as a known
# read-only form is refused, so a new tool or an unusual flag combination fails
# closed rather than slipping through. The cost is over-blocking a legitimate
# read; a read-only child can still fall back to workspace_read/workspace_search.

# Whole commands that only ever inspect. Matched on the first word.
_READ_ONLY_VERBS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "wc",
        "ls",
        "find",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "ag",
        "which",
        "whoami",
        "pwd",
        "date",
        "basename",
        "dirname",
        "realpath",
        "stat",
        "file",
        "du",
        "df",
        "sort",
        "uniq",
        "cut",
        "tr",
        "jq",
        "diff",
        "comm",
        "join",
        "column",
        "tree",
        "less",
        "more",
        "md5sum",
        "sha1sum",
        "sha256sum",
        "readlink",
        "nl",
        "awk",
        "sed",
    }
)

# `sed`/`awk` are only read-only without an in-place / write form.
_READ_ONLY_SED_FORBIDDEN = ("-i", "--in-place")
_READ_ONLY_AWK_FORBIDDEN = ("-i", "--in-place")

# git subcommands that only inspect history/state.
_READ_ONLY_GIT = frozenset(
    {
        "log",
        "show",
        "status",
        "diff",
        "blame",
        "grep",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "rev-list",
        "cat-file",
        "describe",
        "shortlog",
        "show-ref",
        "branch",
        "tag",
        "remote",
        "config",
        "whatchanged",
        "for-each-ref",
        "merge-base",
        "name-rev",
        "symbolic-ref",
        "count-objects",
        "fsck",
    }
)
# git subcommands that write, even though some spellings look like reads.
_GIT_WRITES = frozenset(
    {
        "commit",
        "push",
        "pull",
        "fetch",
        "merge",
        "rebase",
        "reset",
        "checkout",
        "switch",
        "restore",
        "clean",
        "add",
        "rm",
        "mv",
        "apply",
        "am",
        "cherry-pick",
        "revert",
        "stash",
        "tag",
        "gc",
        "prune",
        "update-ref",
        "filter-branch",
        "init",
        "clone",
        "worktree",
        "submodule",
        "notes",
        "bisect",
        "replace",
    }
)
# `git branch`, `git tag`, `git remote`, `git config` are reads only in their
# listing forms; any argument that adds/removes/deletes is a write.
_GIT_WRITE_FLAGS = frozenset(
    {
        "-d",
        "-D",
        "--delete",
        "-m",
        "-M",
        "--move",
        "-c",
        "-C",
        "--copy",
        "-f",
        "--force",
        "-u",
        "--unset",
        "--add",
        "--replace-all",
        "--edit",
        "-e",
        "--rename",
        "--set-upstream-to",
        "--set",
        "--global",
        "--system",
        "--local",
        "-a",
        "--append",
        "--create",
        "--annotate",
        "--sign",
    }
)

# gh subcommands that write. `gh api` is handled separately by method.
_GH_WRITES = frozenset(
    {
        "close",
        "reopen",
        "edit",
        "create",
        "delete",
        "merge",
        "comment",
        "review",
        "lock",
        "unlock",
        "transfer",
        "pin",
        "unpin",
        "approve",
        "ready",
        "draft",
        "rerun",
        "cancel",
        "upload",
        "release",
        "set",
        "add",
        "remove",
        "sync",
        "fork",
        "clone",
        "rename",
        "archive",
        "unarchive",
        "restore",
        "watch",
        "unwatch",
        "subscribe",
        "unsubscribe",
        "disable",
        "enable",
        "download",
    }
)
# `gh <group> <verb>` pairs where the verb is the third word.
_GH_WRITE_PAIRS = {
    ("pr", "merge"),
    ("pr", "create"),
    ("pr", "edit"),
    ("pr", "close"),
    ("pr", "reopen"),
    ("pr", "review"),
    ("pr", "comment"),
    ("pr", "ready"),
    ("pr", "lock"),
    ("pr", "unlock"),
    ("pr", "checkout"),
    ("pr", "update-branch"),
    ("issue", "create"),
    ("issue", "edit"),
    ("issue", "close"),
    ("issue", "reopen"),
    ("issue", "comment"),
    ("issue", "delete"),
    ("issue", "transfer"),
    ("issue", "lock"),
    ("issue", "unlock"),
    ("issue", "pin"),
    ("issue", "unpin"),
    ("label", "create"),
    ("label", "edit"),
    ("label", "delete"),
    ("label", "clone"),
    ("project", "create"),
    ("project", "edit"),
    ("project", "delete"),
    ("project", "item-add"),
    ("project", "item-edit"),
    ("project", "item-archive"),
    ("project", "field-create"),
    ("project", "field-delete"),
    ("run", "rerun"),
    ("run", "cancel"),
    ("run", "delete"),
    ("repo", "create"),
    ("repo", "delete"),
    ("repo", "edit"),
    ("repo", "fork"),
    ("release", "create"),
    ("release", "edit"),
    ("release", "delete"),
    ("release", "upload"),
    ("gist", "create"),
    ("gist", "edit"),
    ("gist", "delete"),
    ("secret", "set"),
    ("secret", "remove"),
    ("variable", "set"),
    ("variable", "remove"),
    ("workflow", "enable"),
    ("workflow", "disable"),
    ("auth", "login"),
    ("auth", "logout"),
    ("auth", "switch"),
    ("cache", "delete"),
    ("extension", "install"),
    ("extension", "remove"),
}

# Separators that introduce another command in the same string. A read-only
# child may pipe between read-only verbs; anything that sequences commands is
# refused, because the second half is not inspected deeply enough to trust.
_SEQUENCING_SEPARATORS = (";", "&&", "||", "&", "\n", "`", "$(", ">", "<")

# A redirection into a file is a write. `>&` / `2>` also. `<<` heredoc feeds a
# command but does not itself modify the filesystem, yet a heredoc usually
# accompanies a write, so it is refused as well.
_WRITE_REDIRECT_RE = re.compile(r"(?:^|[^0-9])>{1,2}|>>|<{2}|\btee\b")


def _read_only_denial(command: str) -> str | None:
    """Return a denial reason when ``command`` may mutate; None when it is a read.

    Deny-by-default: only explicitly recognised read-only shapes pass. Anything
    that sequences commands, redirects to a file, or names an unknown verb is
    refused, so an unrecognised command fails closed.
    """
    text = (command or "").strip()
    if not text:
        return "read-only mode: empty command"

    # A pipe is allowed only when every segment is itself read-only.
    if "|" in text and not any(sep in text for sep in _SEQUENCING_SEPARATORS):
        segments = [part.strip() for part in text.split("|")]
        for segment in segments:
            reason = _read_only_segment_denial(segment)
            if reason:
                return reason
        return None

    if any(sep in text for sep in _SEQUENCING_SEPARATORS):
        return (
            "read-only mode: command chaining, redirection, and substitution are "
            "not permitted; run a single read-only command"
        )

    return _read_only_segment_denial(text)


def _read_only_segment_denial(segment: str) -> str | None:
    """Decide whether one command segment (no pipes, no sequencing) is a read."""
    segment = segment.strip()
    if not segment:
        return "read-only mode: empty command segment"
    if _WRITE_REDIRECT_RE.search(segment):
        return "read-only mode: output redirection is not permitted"

    try:
        words = shlex.split(segment)
    except ValueError:
        return "read-only mode: command could not be parsed safely"
    if not words:
        return "read-only mode: empty command segment"

    # Strip a leading `sudo`/`env VAR=x` style prefix; both are refused unless
    # the underlying verb is read-only, and `sudo` itself is never read-only.
    while words and words[0] in ("sudo", "doas", "nice", "time"):
        words = words[1:]
        if not words:
            return "read-only mode: privilege or timing wrapper with no command"
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
        if not words:
            return "read-only mode: environment assignment with no command"

    verb = os.path.basename(words[0])
    args = words[1:]

    if verb == "git":
        return _read_only_git_denial(args)
    if verb == "gh":
        return _read_only_gh_denial(args)
    if verb == "sed":
        if any(flag in args for flag in _READ_ONLY_SED_FORBIDDEN):
            return "read-only mode: `sed -i` modifies files"
        return None
    if verb == "awk":
        if any(flag in args for flag in _READ_ONLY_AWK_FORBIDDEN):
            return "read-only mode: `awk -i` modifies files"
        return None
    if verb in _READ_ONLY_VERBS:
        return None

    return f"read-only mode: `{verb}` is not recognised as read-only; use a read-only verb or a read-only tool instead"


def _read_only_git_denial(args: list[str]) -> str | None:
    if not args:
        return "read-only mode: bare `git` is ambiguous"
    # Skip global options like `-C <dir>` / `--no-pager`.
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        if args[idx] in ("-C", "-c"):
            idx += 2
        else:
            idx += 1
    if idx >= len(args):
        return "read-only mode: `git` with only global options"
    sub = args[idx]
    if sub in _GIT_WRITES:
        if sub in ("branch", "tag", "remote", "config"):
            pass  # handled below, but they are in both sets; decide by flags
        else:
            return f"read-only mode: `git {sub}` modifies the repository"
    if sub not in _READ_ONLY_GIT:
        return f"read-only mode: `git {sub}` is not recognised as read-only"
    rest = args[idx + 1 :]
    if sub in ("branch", "tag", "remote", "config"):
        for token in rest:
            if token in _GIT_WRITE_FLAGS:
                return f"read-only mode: `git {sub} {token}` modifies state"
    return None


def _read_only_gh_denial(args: list[str]) -> str | None:
    if not args:
        return "read-only mode: bare `gh` is ambiguous"
    group = args[0]
    if group.startswith("-"):
        return "read-only mode: `gh` with only flags"

    if group == "api":
        # `gh api` defaults to GET. It is a read unless a method or request
        # body is named, so the absence of a write indicator is what makes it
        # safe — the default is not a guess about intent.
        rest = args[1:]
        for index, token in enumerate(rest):
            if token in ("-X", "--method"):
                if index + 1 >= len(rest):
                    return "read-only mode: `gh api` with a dangling method flag"
                method = rest[index + 1].upper()
                if method and method != "GET":
                    return "read-only mode: `gh api` non-GET method may write"
                continue
            if token.startswith("--method="):
                method = token.split("=", 1)[1].upper()
                if method and method != "GET":
                    return "read-only mode: `gh api` non-GET method may write"
                continue
            if token.startswith("-X") and len(token) > 2:
                method = token[2:].lstrip("=").upper()
                if method and method != "GET":
                    return "read-only mode: `gh api` non-GET method may write"
                continue
            if token in ("-f", "--field", "-F", "--raw-field", "--input", "--raw-field=", "--field="):
                return "read-only mode: `gh api` with a request body may write"
        return None
    if group == "search" or group == "browse":
        return None
    if group == "auth" and len(args) > 1 and args[1] == "status":
        return None
    if group == "config" and len(args) > 1 and args[1] in ("get", "list"):
        return None
    if group == "status":
        return None
    if len(args) > 1 and (group, args[1]) in _GH_WRITE_PAIRS:
        return f"read-only mode: `gh {group} {args[1]}` modifies GitHub state"
    if group in _GH_WRITES:
        return f"read-only mode: `gh {group}` may modify GitHub state"

    # `gh pr view`, `gh issue view`, `gh run list`, etc.
    if len(args) > 1 and args[1] in ("view", "list", "diff", "checks", "status", "get"):
        return None
    if len(args) > 1 and args[1] in (
        "merge",
        "create",
        "edit",
        "close",
        "reopen",
        "comment",
        "delete",
        "review",
        "ready",
        "draft",
        "rerun",
        "cancel",
        "upload",
        "set",
        "add",
        "remove",
    ):
        return f"read-only mode: `gh {group} {args[1]}` modifies GitHub state"
    if len(args) == 1:
        # A bare group such as `gh pr` prints help; harmless, treat as read.
        return None
    return f"read-only mode: `gh {group} {args[1]}` is not recognised as read-only"


async def _approval_gate(
    ctx: "Context", *, command: str, cwd: Path, purpose: str
) -> tuple[ToolResult | None, dict, str]:
    """Run the shared approval pipeline for one command or code payload.

    Returns ``(early_result, details, advisory)``. A non-None ``early_result``
    is a redirect or denial the caller must return unchanged; ``advisory`` is
    the native-tool suggestion to surface after a successful run.
    """
    log.info(f"[tool:shell] requesting confirmation for: {command} (cwd: {cwd})")
    result = await check_shell_approval(ctx, command, tool_name="shell", cwd=str(cwd), purpose=purpose)
    details = {
        "purpose": _single_line(purpose),
        "approval": {
            "decision": result.get("decision")
            or ("redirect" if result.get("redirected") else ("allow" if result.get("approved") else "deny")),
            "tier": result.get("tier", ""),
            "reason": _single_line(str(result.get("reason") or result.get("feedback") or ""), limit=500),
        },
    }
    if result.get("redirected"):
        log.info(f"[tool:shell] redirecting instead of prompting: {command}")
        return (
            ToolResult(
                text=_redirect_text(str(result.get("feedback") or ""), unattended=ctx.is_unattended), details=details
            ),
            details,
            "",
        )
    if not result.get("approved"):
        reason = result.get("reason") or "denied by user"
        feedback = str(result.get("feedback") or "").strip()
        log.info(f"[tool:shell] command denied: {command} (reason: {reason})")
        text = f"[error: command denied: {reason}]"
        if feedback:
            text = f"[error: command denied: {reason}. Feedback: {feedback}]"
        return ToolResult(text=text, details=details), details, ""
    return None, details, _single_line(result.get("advisory") or "")


async def _run_code_payload(
    ctx: "Context", *, code: str, interpreter_path: Path, extension: str, cwd: Path, details: dict
) -> ToolResult:
    """Write a code payload to a temp file and run the interpreter on it.

    The payload never passes through a shell, so quotes, backslashes, newlines,
    and f-string expressions arrive exactly as written (#2082). The temp file
    lives in the conversation's tool_code directory and is removed afterwards.
    """
    tool_code_dir = conversation_dir(ctx.config, ctx.conv_id, create=True) / "tool_code"
    tool_code_dir.mkdir(parents=True, exist_ok=True)
    tag = ctx.tools.current_call_id or uuid.uuid4().hex[:8]
    script_path = tool_code_dir / f"{tag}{extension}"
    script_path.write_text(code, encoding="utf-8")
    try:
        run_command = f"{shlex.quote(str(interpreter_path))} {shlex.quote(str(script_path))}"
        output = await _execute_command(ctx, run_command, timeout=ctx.config.shell.max_runtime_sec, cwd=str(cwd))
    finally:
        script_path.unlink(missing_ok=True)
    output.details = details
    return output


async def tool_shell(
    ctx: "Context",
    command: str | None = None,
    cwd: str | None = None,
    purpose: str = "",
    code: str | None = None,
    interpreter: str | None = None,
) -> ToolResult:
    """Run a shell command (or an inline code payload) after user confirmation."""
    if code is not None and command:
        return ToolResult(
            text="[error: pass either `command` or `code`, not both. Use `code` for source text and `command` for a shell command line.]"
        )
    if code is not None:
        return await _tool_shell_code(ctx, code=code, interpreter=interpreter, cwd=cwd, purpose=purpose)
    if not command:
        return ToolResult(text="[error: missing `command` (or pass `code` with `interpreter` for an inline script)]")

    if getattr(ctx.tools, "read_only", False):
        denial = _read_only_denial(command)
        if denial:
            log.info(f"[tool:shell] denied by read-only gate: {command} ({denial})")
            return ToolResult(text=f"[error: {denial}]")

    if rewritten := _rewrite_cd_chain(command, cwd):
        command, cwd = rewritten
        log.info(f"[tool:shell] rewrote cd chain to cwd={cwd}: {command}")

    if cd_err := _check_cd_rejection(command):
        log.info(f"[tool:shell] rejected command {command}: {cd_err}")
        return ToolResult(text=f"[error: {cd_err}]", status=ToolStatus.REFUSED)

    if semicolon_err := _check_semicolon_rejection(command):
        log.info(f"[tool:shell] rejected command {command}: {semicolon_err}")
        return ToolResult(text=f"[error: {semicolon_err}]", status=ToolStatus.REFUSED)

    if transport_err := _check_shell_transport_rejection(command):
        log.info(f"[tool:shell] rejected command {command}: {transport_err}")
        return ToolResult(text=f"[error: {transport_err}]", status=ToolStatus.REFUSED)

    if dialect_err := _check_bash_only_construct(command):
        log.info(f"[tool:shell] rejected command {command}: {dialect_err}")
        return ToolResult(text=f"[error: {dialect_err}]", status=ToolStatus.REFUSED)

    try:
        workdir = _resolve_shell_cwd(ctx, cwd)
    except ValueError as exc:
        log.info(f"[tool:shell] rejected command {command}: {exc}")
        return ToolResult(text=f"[error: {exc}]")

    workspace = ctx.config.workspace_path.resolve()
    rel_cwd = "" if workdir == workspace else workdir.relative_to(workspace).as_posix()
    if redirected := _native_read_redirect(ctx, command, rel_cwd):
        log.info(f"[tool:shell] redirected to a native read tool: {command}")
        return redirected

    early, details, advisory = await _approval_gate(ctx, command=command, cwd=workdir, purpose=purpose)
    if early is not None:
        return early

    budget = ctx.config.shell.foreground_wait_budget_sec
    if budget is not None and budget > 0:
        output = await _execute_command_with_handoff(ctx, command, cwd=str(workdir))
    else:
        output = await _execute_command(ctx, command, timeout=ctx.config.shell.max_runtime_sec, cwd=str(workdir))
    if isinstance(output, ToolResult):
        output.details = details
    if advisory:
        # A native-tool suggestion is advice on an allowed command (#1641
        # Phase 2), never a denial. Surface it after the output so the agent
        # can prefer the tool next time without losing this result.
        output.text = f"{output.text}\n\n[advisory: {advisory}]"
    return output


async def _tool_shell_code(
    ctx: "Context", *, code: str, interpreter: str | None, cwd: str | None, purpose: str
) -> ToolResult:
    """Run an inline source payload without passing it through shell quoting."""
    if getattr(ctx.tools, "read_only", False):
        denial = "inline code execution is not available in read-only mode"
        log.info(f"[tool:shell] denied code payload by read-only gate: {denial}")
        return ToolResult(text=f"[error: {denial}]")

    name = (interpreter or "python3").strip().lower()
    resolved = _resolve_code_interpreter(name)
    if isinstance(resolved, str):
        log.info(f"[tool:shell] rejected code payload: {resolved}")
        return ToolResult(text=f"[error: {resolved}]")
    interpreter_path, extension = resolved

    # Shell-syntax payloads must not reach the interpreter: python3 would die
    # with a SyntaxError that blames the agent's source (#2500). The refusal
    # is deterministic, so it is classified REFUSED and moves no breaker
    # counter — the guard fired; the tool did not break.
    if name in ("python", "python3") and (syntax_err := _check_python_payload(code)):
        log.info(f"[tool:shell] rejected code payload: {syntax_err}")
        return ToolResult(text=f"[error: {syntax_err}]", status=ToolStatus.REFUSED)

    try:
        workdir = _resolve_shell_cwd(ctx, cwd)
    except ValueError as exc:
        log.info(f"[tool:shell] rejected code payload: {exc}")
        return ToolResult(text=f"[error: {exc}]")

    # The approval subject is the source itself as a quoted heredoc, so the
    # human and the approval tiers see exactly what will run.
    display = _render_code_command(name, code)
    early, details, advisory = await _approval_gate(ctx, command=display, cwd=workdir, purpose=purpose)
    if early is not None:
        return early

    output = await _run_code_payload(
        ctx,
        code=code,
        interpreter_path=interpreter_path,
        extension=extension,
        cwd=workdir,
        details=details,
    )
    if advisory:
        output.text = f"{output.text}\n\n[advisory: {advisory}]"
    return output


# Foreground shell total runtime limit (seconds). #1136 makes this
# configurable via shell.max_runtime_sec; until it lands, keep the historical
# hardcoded 30s. The ``timeout`` parameter on _execute_command is a test seam.
_DEFAULT_TIMEOUT_SEC = 30.0

# How long to wait for output readers after the process exits. A grandchild
# can hold a pipe open past its parent's exit; we don't block the turn on that
# — proceed with whatever was captured (same bound as #1136's drain).
_DRAIN_TIMEOUT_SEC = 5.0


async def _kill_process_group(process: asyncio.subprocess.Process) -> None:
    """Terminate the command's process group (SIGTERM, grace period, SIGKILL).

    Reuses the background skill's _kill_process (function-level import —
    module-level would cycle: that module imports check_shell_approval from
    here). Falls back to a plain kill if the skill is unavailable.
    """
    try:
        from decafclaw.skills.background.tools import _kill_process
    except Exception as exc:  # noqa: BLE001 - bundled skill should always import
        log.warning(f"[tool:shell] background _kill_process unavailable ({exc}); using plain kill")
        if process.returncode is None:
            process.kill()
        await process.wait()
        return
    await _kill_process(process)


def _close_transport(process: asyncio.subprocess.Process) -> None:
    """Deterministically close the subprocess transport (the background skill's
    _close_transport pattern): Process.wait() reaps the child but never closes
    the transport; asyncio only does that when the Process is GC'd, which can
    land on a dead event loop and surface as PytestUnraisableExceptionWarning.
    """
    transport = getattr(process, "_transport", None)
    if transport is not None:
        try:
            transport.close()
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            log.debug(f"[tool:shell] closing subprocess transport failed: {exc}")


async def _execute_command(
    ctx: "Context", command: str, timeout: float = _DEFAULT_TIMEOUT_SEC, cwd: str | None = None
) -> ToolResult:
    """Execute a shell command and return the output.

    Streams stdout/stderr with bounded in-memory previews (#922): each stream
    keeps a rolling tail of at most ``max_tool_output_bytes`` and spills the
    full output to the conversation's tool_outputs/ artifact as it streams, so
    memory stays bounded regardless of output size. On timeout or cancellation
    the whole process group is killed and readers/files are closed cleanly.
    """
    log.info(f"[tool:shell] executing command: {command}")
    # Expose the runtime workspace explicitly so skill scripts can place
    # state there rather than guessing from $0. The cwd is already the
    # workspace (see docs/skills/overview.md), but a named env var is unambiguous and
    # survives manual/out-of-cwd invocation. Sits alongside DECAFCLAW_REPO /
    # CONTRIB, which the skill loader sets the same way.
    env = child_environ({"DECAFCLAW_WORKSPACE": str(ctx.config.workspace_path)})
    max_bytes = ctx.config.max_tool_output_bytes
    if max_bytes is None:  # collection bounding is a safety property, not a display preference
        max_bytes = 51200
    max_lines = ctx.config.max_tool_output_lines
    disk_cap = ctx.config.max_tool_output_disk_bytes

    # Artifact naming: the per-call id in production; a short uuid when called
    # directly (tests) without a forked tool-call context.
    call_id = ctx.tools.current_call_id or uuid.uuid4().hex[:8]
    tool_outputs_dir = conversation_dir(ctx.config, ctx.conv_id, create=True) / "tool_outputs"
    # #2444: the runtime's own secret values (env section + secret-annotated
    # config fields) are matched against the spilled artifacts on close, so a
    # command that echoes a token never persists it to disk.
    secret_values = output_redaction.runtime_secret_values(ctx.config)
    stdout_collector = StreamCollector(
        tool_outputs_dir / f"{call_id}.stdout.txt", max_bytes, disk_cap, max_lines, secret_values=secret_values
    )
    stderr_collector = StreamCollector(
        tool_outputs_dir / f"{call_id}.stderr.txt", max_bytes, disk_cap, max_lines, secret_values=secret_values
    )

    # Run the command under a transient cgroup scope when caps are available:
    # the kernel then kills this command instead of the daemon when it outgrows
    # its memory or pid budget. An empty prefix means "no caps available" and
    # the command runs exactly as before.
    #
    # Argument escaping: in systemd < 256 (e.g. Debian 12 / Ubuntu 24.04), the
    # service manager expands environment variables and specifiers on every
    # argument in ExecStart, unescaping "$$" to "$" and expanding "$VAR". Passing
    # an arbitrary shell command directly on systemd-run's argv would corrupt
    # script text (e.g. `echo $$` becoming `echo $`).
    #
    # We bounce through a one-line Python launcher that reads the command from
    # the process environment (DECAFCLAW_SHELL_CMD) and execl()s /bin/sh in place.
    # Systemd-run's argv stays fixed and free of "$", while execl keeps the same
    # PID, process group, cgroup, and file descriptors.
    cap_prefix = shell_cap_prefix(ctx.config, label="shell")
    if cap_prefix:
        env["DECAFCLAW_SHELL_CMD"] = command
        spawn_args = [
            *cap_prefix,
            sys.executable,
            "-c",
            "import os; os.execl('/bin/sh', 'sh', '-c', os.environ['DECAFCLAW_SHELL_CMD'])",
        ]
    else:
        spawn_args = ["/bin/sh", "-c", command]

    # Spawn in a task and shield the await: a cancellation can arrive while
    # create_subprocess_exec is still suspended, after the child has already
    # started. Awaiting the shielded task in the cancellation path recovers the
    # Process handle so the group is killed instead of leaking (#1584).
    spawn_task = asyncio.create_task(
        asyncio.create_subprocess_exec(
            *spawn_args,
            cwd=cwd or str(ctx.config.workspace_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # own process group — timeout/cancel kills the whole tree
            env=env,
        )
    )
    try:
        process = await asyncio.shield(spawn_task)
    except asyncio.CancelledError:
        try:
            process = await spawn_task
        except Exception as exc:  # noqa: BLE001 - spawn failed while cancelling
            log.debug(f"[tool:shell] spawn failed during cancellation: {exc}")
            process = None
        if process is not None:
            await _kill_process_group(process)
        raise

    async def _read(stream: asyncio.StreamReader | None, collector: StreamCollector) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                collector.feed(chunk)
            collector.finish()
        except Exception as exc:  # noqa: BLE001 - a reader error must not kill the turn
            log.debug(f"[tool:shell] output reader ended with error: {exc}")

    # Two concurrent readers — sequential draining deadlocks on full pipes.
    stdout_task = asyncio.create_task(_read(process.stdout, stdout_collector))
    stderr_task = asyncio.create_task(_read(process.stderr, stderr_collector))

    timed_out = False
    try:
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            timed_out = True
            log.info(f"[tool:shell] command timed out after {timeout:.0f}s; killing process group")
            await _kill_process_group(process)
        except asyncio.CancelledError:
            # Turn cancelled mid-command: kill the process group so nothing is
            # left unmanaged, then propagate (execute_single_tool produces the
            # "[cancelled: shell]" result).
            await _kill_process_group(process)
            raise

        # Drain both readers (bounded — a grandchild can hold a pipe open past
        # exit; proceed with what was captured).
        for task in (stdout_task, stderr_task):
            try:
                await asyncio.wait_for(task, timeout=_DRAIN_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                log.debug("[tool:shell] output drain timed out; proceeding with captured buffers")
            except asyncio.CancelledError:
                raise  # finally closes everything; wait_for already cancelled the reader
    finally:
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        for task in (stdout_task, stderr_task):
            try:
                await task
            except asyncio.CancelledError:
                pass  # expected for cancelled readers; the stream is released below
            except Exception as exc:  # noqa: BLE001 - reader errors are logged in _read
                log.debug(f"[tool:shell] output reader ended with error: {exc}")
        # Flush any partially-redrawn trailing line (#2777): a cancelled or
        # timed-out reader never reached its own finish() call.
        stdout_collector.finish()
        stderr_collector.finish()
        stdout_collector.close()
        stderr_collector.close()
        _close_transport(process)

    exit_code = process.returncode
    stdout_text = truncate_tail(stdout_collector.tail, max_lines=max_lines, max_bytes=max_bytes).content
    stderr_text = truncate_tail(stderr_collector.tail, max_lines=max_lines, max_bytes=max_bytes).content

    output = stdout_text
    if stderr_text:
        output += f"\n[stderr]\n{stderr_text}"
    if not timed_out and exit_code is not None and exit_code != 0:
        output += f"\n[exit code: {exit_code}]"
        output += _shell_parse_error_note(command, exit_code, stderr_text)

    for label, collector in (("stdout", stdout_collector), ("stderr", stderr_collector)):
        exceeded = collector.total_bytes > max_bytes or collector.total_lines > max_lines
        if not exceeded:
            continue
        path = collector.spilled_path
        if path is not None:
            log.info(
                f"[tool:shell] {label} truncated: {format_size(collector.total_bytes)} -> "
                f"{format_size(len(collector.tail.encode('utf-8')))} preview, full output at {path}"
            )
            handle = format_handle(ctx.conv_id, path.name) if ctx.conv_id else None
            if handle is not None:
                try:
                    stored_bytes = path.stat().st_size
                except OSError:
                    stored_bytes = 0
                record_artifact(
                    ctx.config,
                    ctx.conv_id,
                    path.name,
                    state=CAPPED if collector.disk_capped else COMPLETE,
                    total_bytes=collector.total_bytes,
                    stored_bytes=stored_bytes,
                    tool="shell",
                    tool_call_id=call_id,
                )
            output += truncation_note(str(path), handle=handle)
        else:  # a limit was exceeded but the spill file could not be opened
            output += f"\n\n[Output truncated. Full {label} could not be saved ({format_size(collector.total_bytes)}).]"

    if timed_out:
        prefix = f"[error: command timed out after {timeout:.0f} seconds]"
        return ToolResult(text=f"{prefix}\n\n{output}" if output else prefix)

    # A cap that fires should say so: a bare "-9" reads as a mystery crash.
    # Outside a capped scope the kernel can still pick this command (or something
    # in its tree) as an OOM victim when the whole host is short, so this note is
    # useful either way.
    if cap_prefix:
        kill_note = describe_kill(exit_code, label="command")
        if kill_note:
            return ToolResult(text=f"[error: {kill_note}]\n\n{output}" if output else f"[error: {kill_note}]")

    return ToolResult(text=output or "(no output)")


# How long to wait for the output reader after a foreground command exits. A
# grandchild process can hold the pipes open past the parent's exit; we don't
# block the turn on that — proceed with whatever was captured (#1136).
_FOREGROUND_DRAIN_TIMEOUT_SEC = 5.0


async def _execute_command_with_handoff(ctx: "Context", command: str, cwd: str | None = None) -> ToolResult:
    """Run a command through the shared background-job runner, waiting up to
    the configured foreground budget (#1136).

    - Exits within the budget -> ordinary foreground result (same text shape as
      ``_execute_command``); the job is dropped without a completion record.
    - Budget expires -> the SAME process continues as a managed background job;
      returns its job handle. The existing completion path (archive record +
      notification + wake) fires exactly once when it exits.
    - Turn cancelled before the handoff -> the process is killed so nothing is
      left unmanaged, and the CancelledError propagates.

    Approval already happened in ``tool_shell``; this never re-approves.
    """
    # Function-level imports: decafclaw.skills.background.tools imports
    # check_shell_approval from this module, so a module-level import would
    # cycle. The job registry itself lives in _registry — a canonical module
    # the skill loader never re-execs — so every module object (including the
    # skill-loaded one) shares one _managers dict (#2271).
    try:
        from decafclaw.skills.background._registry import _get_job_manager
        from decafclaw.skills.background.tools import JobStatus
    except Exception as exc:  # noqa: BLE001 - fail open to the legacy path
        log.warning(f"[tool:shell] background runner unavailable ({exc}); using blocking execution")
        return await _execute_command(ctx, command, timeout=ctx.config.shell.max_runtime_sec, cwd=cwd)

    budget = ctx.config.shell.foreground_wait_budget_sec
    # A handed-off command gets the background lifetime, not the foreground
    # runtime limit (#1838). max_runtime_sec bounds the blocking path only.
    default_lifetime = ctx.config.background.default_max_lifetime_sec
    max_lifetime = math.inf if default_lifetime == 0 else default_lifetime
    env = child_environ({"DECAFCLAW_WORKSPACE": str(ctx.config.workspace_path)})

    manager = _get_job_manager(ctx)
    try:
        job = await manager.start(
            command,
            cwd or str(ctx.config.workspace_path),
            max_lifetime=max_lifetime,
            config=ctx.config,
            conv_id=ctx.conv_id,
            event_bus=ctx.event_bus,
            attended=not ctx.is_unattended,
            completion_tail_lines=ctx.config.background.default_completion_tail_lines,
            manager=ctx.manager,
            env=env,
            # No pre-dispatch journal (#2212): this command is claimed as
            # foreground and may be aborted before it ever runs as a
            # background job (#1136). Journaling it would leave a dangling
            # "unknown" intent for work that never happened.
            journal=False,
        )
    except Exception as e:  # noqa: BLE001 - spawn failure must not escape
        return ToolResult(text=f"[error: failed to start command: {e}]")

    # Claim the job as foreground BEFORE waiting. While this is True the
    # reader's finally skips _finalize_job, so a command that settles as a
    # foreground result never also fires the background completion sequence.
    job.foreground = True

    try:
        await asyncio.wait_for(job.process.wait(), timeout=budget)
    except asyncio.TimeoutError:
        # Budget expired: hand off. Clearing the claim synchronously (no await
        # between read and write) means the reader's later finally sees
        # foreground=False and runs _finalize_job exactly once.
        job.foreground = False
        # Start the lifetime clock at the handoff, not at spawn: the time spent
        # in the foreground must not eat into the job's budget (#1838).
        job.lifetime_started_at = time.monotonic()
        log.info(
            f"[tool:shell] command exceeded the {budget:.0f}s foreground budget; "
            f"handed off to background job {job.job_id} (pid={job.pid})"
        )
        return ToolResult(
            text=(
                f"Command exceeded the {budget:.0f}s foreground budget and was moved to "
                f"the background — the same process is still running.\n"
                f"- **Job ID:** `{job.job_id}`\n"
                f"- **PID:** {job.pid}\n"
                f"- **Command:** `{command}`\n"
                "Check progress with `shell_background_status` and stop it with "
                "`shell_background_stop`. You will be woken when it completes."
            ),
            data={"job_id": job.job_id, "status": JobStatus.RUNNING, "command": command, "pid": job.pid},
        )
    except asyncio.CancelledError:
        # Turn cancelled before the handoff: kill the process so nothing is left
        # unmanaged, then propagate. No archive record / notification / wake.
        await manager.abort(job.job_id)
        raise

    # Process exited within the budget: drain the reader so the output deques
    # are complete, then settle as an ordinary foreground result.
    if job.reader_task is not None and not job.reader_task.done():
        try:
            await asyncio.wait_for(job.reader_task, timeout=_FOREGROUND_DRAIN_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            # A grandchild can hold the output pipes open past process exit;
            # proceed with whatever was captured. wait_for already cancelled the
            # reader, whose finally skips finalize and closes the transport.
            log.debug(f"[tool:shell] output drain timed out for {job.job_id}; proceeding with captured buffers")
        except asyncio.CancelledError:
            # Turn cancelled while draining after the process exited. The command
            # did not hand off; abort drops it without a completion record.
            await manager.abort(job.job_id)
            raise

    # The reader may not have recorded the exit code (drain timeout); the
    # process is reaped, so returncode is authoritative.
    if job.exit_code is None:
        job.exit_code = job.process.returncode

    stdout_text = "\n".join(job.stdout_buffer)
    stderr_text = "\n".join(job.stderr_buffer)
    output = stdout_text
    if stderr_text:
        output += f"\n[stderr]\n{stderr_text}"
    if job.exit_code is not None and job.exit_code != 0:
        output += f"\n[exit code: {job.exit_code}]"
        output += _shell_parse_error_note(command, job.exit_code, stderr_text)

    # Drop the job without settling it: it was never a background job. abort()
    # is idempotent — the kill and reader-cancel are no-ops here, and it pops
    # the job so nothing leaks in the manager.
    await manager.abort(job.job_id)
    return ToolResult(text=output or "(no output)")


async def tool_shell_patterns(ctx: "Context", action: str = "list", pattern: str = "") -> str | ToolResult:
    """Manage shell command allow patterns."""
    log.info(f"[tool:shell_patterns] action={action} pattern={pattern}")

    if action == "list":
        patterns = _load_allow_patterns(ctx.config)
        if not patterns:
            return "No shell allow patterns configured."
        lines = ["**Shell allow patterns:**\n"]
        for p in patterns:
            lines.append(f"- `{p}`")
        return "\n".join(lines)

    elif action == "add" and pattern:
        # This requires confirmation — we're modifying admin config
        result = await request_confirmation(
            ctx,
            tool_name="shell_patterns",
            command=f"Add shell allow pattern: {pattern}",
            message=f"Add shell allow pattern: `{pattern}`",
            force=True,
        )

        if not result.get("approved"):
            return ToolResult(text="[error: denied]")

        _save_allow_pattern(ctx.config, pattern)
        return f"Added shell allow pattern: `{pattern}`"
    elif action == "remove" and pattern:
        patterns = _load_allow_patterns(ctx.config)
        if pattern not in patterns:
            return f"Pattern `{pattern}` not found."
        patterns.remove(pattern)
        path = _allow_patterns_path(ctx.config)
        path.write_text(json.dumps(patterns, indent=2) + "\n")
        return f"Removed shell allow pattern: `{pattern}`"

    return ToolResult(text="[error: invalid action. Use 'list', 'add', or 'remove'.]")


async def tool_shell_guidance(
    ctx: "Context",
    action: str = "list",
) -> str | ToolResult:
    """Inspect and draft the global shell scope rulebook."""
    log.info(f"[tool:shell_guidance] action={action}")

    if action == "list":
        from ..shell_scope_rules import format_rules_summary

        return format_rules_summary(ctx.config)

    if ctx.is_unattended:
        log.warning(f"[tool:shell_guidance] denied on unattended turn (task_mode={ctx.task_mode.value})")
        return ToolResult(
            text="[error: denied on unattended turn: modifying approval rules requires user confirmation]"
        )

    if action == "promote_scope_rules":
        # Read-only proposal. The rulebook is policy and is written only by the
        # admin_* tools after an interactive human confirmation (#1641 phase 4).
        from ..shell_scope_rules import promotion_proposal, scope_rules_path

        candidates, content = promotion_proposal(ctx.config)
        if not candidates:
            return "No global scope-rule promotion candidates at the current thresholds."
        path = scope_rules_path(ctx.config)
        preview = "\n".join(
            f"- `{rule.scope}` · `{rule.pattern}` ({rule.approvals} approvals, {rule.denials} denials)"
            for rule in candidates
        )
        return ToolResult(
            text=(
                f"{len(candidates)} promotion candidate(s) from the decision ledger.\n{preview}\n\n"
                f"Nothing was written. To apply, call admin_write(path={path.name!r}, content=<the "
                '"content" field>) — that requires human confirmation and a diff preview.'
            ),
            data={
                "path": str(path),
                "content": content,
                "candidates": [
                    {"scope": rule.scope, "pattern": rule.pattern, "approvals": rule.approvals, "denials": rule.denials}
                    for rule in candidates
                ],
            },
        )

    elif action == "condense_scope_rules":
        # Draft-only proposal: the model's output lands in a rulebook the human
        # applies via admin_write.
        from ..model_catalog import effective_active_model
        from ..shell_scope_rules import (
            ScopeRule,
            build_scope_condense_prompt,
            load_scope_rules,
            render_scope_rules,
            scope_rules_path,
        )

        existing = load_scope_rules(ctx.config).rules
        if len(existing) < 2:
            return "Need at least two global scope rules to condense."

        from ..llm import call_llm

        model_name = effective_active_model(ctx.config, getattr(ctx, "active_model", "") or "")
        try:
            response = await call_llm(
                ctx.config,
                [{"role": "user", "content": build_scope_condense_prompt(existing)}],
                model_name=model_name,
            )
        except Exception as exc:
            log.warning(f"[tool:shell_guidance] scope-rule condensation failed: {exc}")
            return ToolResult(text=f"[error: condensation failed: {exc}]")

        raw_text = (response.get("content") or "").strip()
        if "```" in raw_text:
            raw_text = re.sub(r"^```(?:json)?\n?", "", raw_text, flags=re.MULTILINE)
            raw_text = re.sub(r"```$", "", raw_text, flags=re.MULTILINE).strip()
        try:
            data = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            return ToolResult(text="[error: condensation returned unparseable output; nothing written]")
        proposed_raw = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(proposed_raw, list):
            return ToolResult(text="[error: condensation response missing a 'rules' list; nothing written]")
        proposed: list[ScopeRule] = []
        for item in proposed_raw:
            if not isinstance(item, dict):
                continue
            scope = str(item.get("scope") or "").strip()
            pattern = str(item.get("pattern") or "").strip()
            text = str(item.get("rule") or "").strip()
            if scope and pattern and text:
                proposed.append(ScopeRule(scope=scope, pattern=pattern, rule=text))
        if not proposed:
            return ToolResult(text="[error: condensation returned no usable rules; nothing written]")

        path = scope_rules_path(ctx.config)
        content = render_scope_rules(proposed)
        return ToolResult(
            text=(
                f"Proposed {len(proposed)} rule(s) from {len(existing)} (draft only; nothing written). "
                f'To apply, call admin_write(path={path.name!r}, content=<the "content" field>) — '
                "that requires human confirmation and a diff preview."
            ),
            data={"path": str(path), "content": content, "before": len(existing), "after": len(proposed)},
        )

    return ToolResult(text=("[error: invalid action. Use 'list', 'promote_scope_rules', or 'condense_scope_rules'.]"))


SHELL_TOOLS = {
    "shell": tool_shell,
    "shell_patterns": tool_shell_patterns,
    "shell_guidance": tool_shell_guidance,
}

SHELL_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "writes": True,
        "summary": "Manage shell command allow patterns.",
        "function": {
            "name": "shell_patterns",
            "description": (
                "Manage shell command allow patterns. Patterns auto-approve matching "
                "shell commands without confirmation. Use 'list' to see current patterns, "
                "'add' to add a new pattern (requires confirmation), 'remove' to remove one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "remove"],
                        "description": "Action to perform (default: list)",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern (for add/remove). Example: 'python scripts/*.py *'",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "low",
        "timeout": None,
        "writes": True,
        "summary": "Inspect and refine the global shell scope rulebook.",
        "function": {
            "name": "shell_guidance",
            "description": (
                "Inspect and refine the global shell scope rulebook. The rulebook is keyed by "
                "(activity scope, command shape) from the decision ledger of human approvals and "
                "denials, and is the sole mechanism for accumulating cross-conversation approval "
                "knowledge. Use 'list' to view current rules. "
                "Use 'promote_scope_rules' to draft rules from repeated human approvals in the "
                "evidence ledger; use 'condense_scope_rules' to merge the global rulebook into "
                "fewer rules. Both are draft-only: apply the returned content with admin_write, "
                "which requires human confirmation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "list",
                            "promote_scope_rules",
                            "condense_scope_rules",
                        ],
                        "description": "Action to perform (default: list)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "priority": "critical",
        "timeout": None,
        "writes": True,
        "loop_reads": "local",
        "loop_mutates": "local",
        "function": {
            "name": "shell",
            "description": (
                "Run a shell command. REQUIRES USER CONFIRMATION before execution "
                "unless the command matches an admin-configured allow pattern. "
                "Commands run under `/bin/sh` (POSIX sh), not bash: bash-only syntax "
                "such as `[[ ]]`, `<<<`, `<(...)`, array assignments, and "
                "`set -o pipefail` is refused before execution with the construct named. "
                "Wrap bash-only syntax as `bash -c '...'`. "
                "The command runs in the workspace directory, or in the `cwd` "
                "subdirectory when given. Use `cwd` instead of `cd <path> && ...` "
                "so the command stays a single atomic invocation. Do not chain with "
                "';': it runs the next segment even when the first fails and is "
                "rejected. Join safe steps with '&&' only when each should run after "
                "the previous succeeds, or make separate shell calls. Read-only "
                "chains may run unconfirmed; a chain that needs review is denied in "
                "unattended turns, so split it and retry the safe segments. Use for tasks that "
                "need system interaction: checking disk space, running scripts, "
                "installing packages, etc. The user will see the command and must "
                "approve it before it runs. If a foreground time budget is configured, "
                "a command that exceeds it is automatically moved to the background: "
                "you receive a job ID and can inspect or stop it with "
                "shell_background_status / shell_background_stop — you do not need to "
                "predict whether a command will run long. Always fill `purpose` with what "
                "you are trying to accomplish; the security and auto-approval evaluators "
                "use it, and the user sees it on the confirmation prompt. If a command is "
                "denied with feedback, read the feedback carefully, revise your approach "
                "to address the concern, and execute the safer alternative. "
                "For an inline script (Python, bash, sh), prefer `code` + `interpreter` "
                "over quoting source into `command`: the payload is written to a temp "
                "file and run directly, so quotes, backslashes, newlines, and f-strings "
                'arrive exactly as written. `interpreter="python3"` runs the project '
                "interpreter, so `import decafclaw` loads this checkout rather than an "
                "installed copy."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cwd": {
                        "type": "string",
                        "description": (
                            "Optional working directory, relative to the workspace root "
                            "(an absolute path inside the workspace also works). Must be "
                            "an existing directory inside the workspace. Defaults to the "
                            "workspace root."
                        ),
                    },
                    "command": {
                        "type": "string",
                        "description": ("The shell command to execute. Omit when passing `code`."),
                    },
                    "code": {
                        "type": "string",
                        "description": (
                            "Inline source text to run, written verbatim to a temp file "
                            "and executed by `interpreter`. Use instead of quoting a "
                            "script into `command`. Omit when passing `command`."
                        ),
                    },
                    "interpreter": {
                        "type": "string",
                        "enum": ["python3", "python", "bash", "sh"],
                        "description": (
                            "Interpreter for `code` (default: python3). Python resolves "
                            "to the project interpreter; `bash`/`sh` resolve on PATH."
                        ),
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "Brief explanation of what you intend to accomplish with this "
                            "command and why it is needed. Used by the security and "
                            "auto-approval evaluators, and shown to the user on confirmation."
                        ),
                    },
                },
                "required": [],
            },
        },
    },
]
