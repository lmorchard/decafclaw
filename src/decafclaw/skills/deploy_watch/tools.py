"""Deploy-watch bundled skill — post-deploy health inspection tools (#2334).

The deterministic half of the watch: ``deploy_watch_scan`` reads the
journal window since a deploy timestamp and classifies it into findings
(tracebacks, ERROR/WARNING bursts, PRE_COMPOSE timeouts, malformed or
empty responses, MCP retry churn, restart loops) plus an optional
watchdog state claim. The LLM judges from those findings and alerts via
``send_notification`` only when the window is not clean; the skill
never rolls back or changes code.
"""

import json
import logging
import re
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult
from decafclaw.skill_state import skill_state

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

_TRACEBACK_RE = re.compile(r"Traceback \(most recent call last\)")
_ERROR_RE = re.compile(r"\bERROR\b")
_WARNING_RE = re.compile(r"\bWARNING\b")
_PRE_COMPOSE_RE = re.compile(r"PRE_COMPOSE", re.IGNORECASE)
_TIMEOUT_RE = re.compile(r"timed?\s*out|timeout", re.IGNORECASE)
_MALFORMED_RE = re.compile(r"MALFORMED_RESPONSE|empty[- ]response", re.IGNORECASE)
_MCP_RE = re.compile(r"\bmcp\b", re.IGNORECASE)
_RETRY_RE = re.compile(r"retry|reconnect|backoff", re.IGNORECASE)


@dataclass
class SkillConfig:
    journalctl_bin: str = "journalctl"
    log_unit: str = "decafclaw"
    max_log_lines: int = 4000
    # A finding fires at these counts; single-shot signals (traceback,
    # PRE_COMPOSE timeout, malformed response) fire at one occurrence.
    error_threshold: int = 5
    warning_threshold: int = 10
    mcp_retry_threshold: int = 5
    restart_threshold: int = 3
    sample_limit: int = 3


# Shared state holder (#1373): the dataclass defaults are the fallback until
# init() stores the resolved config, so read sites need no None guards.
_skill_config = skill_state(SkillConfig())


def init(config, skill_config: SkillConfig) -> None:
    """Initialize the deploy_watch skill. Called by the skill loader on activation."""
    _skill_config.init(skill_config)


def read_watchdog_claim(path: str) -> dict | None:
    """Read the last valid JSON claim line from a watchdog state file.

    Fail-open: a missing, unreadable, or junk file yields ``None`` —
    the absence of a watchdog claim is not itself a regression.
    """
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return None
    claim = None
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            claim = parsed
    return claim


def _journal_lines(bin_path: str, unit: str, since: str, max_lines: int) -> list[str] | None:
    """Fetch journal lines for the window; ``None`` when unavailable (fail-open)."""
    cmd = [bin_path, "--user", "-u", unit, "--no-pager", "-o", "short-iso", "-n", str(max_lines)]
    if since:
        cmd += ["--since", since]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        log.info("deploy_watch_scan: journalctl unavailable (%s)", exc)
        return None
    if proc.returncode != 0:
        log.info("deploy_watch_scan: journalctl exited %s: %s", proc.returncode, (proc.stderr or "").strip()[:200])
        return None
    return (proc.stdout or "").splitlines()


def _finding(category: str, matched: list[str], sample_limit: int) -> dict:
    return {
        "category": category,
        "count": len(matched),
        "samples": matched[:sample_limit],
    }


def scan_log_lines(lines: list[str], config: SkillConfig | None = None, watchdog: dict | None = None) -> dict:
    """Classify journal lines from the post-deploy window into findings.

    Pure function — the deterministic half of the watch. Returns
    ``{"clean", "findings", "line_count", "watchdog"}``; a clean window
    has an empty findings list.
    """
    cfg = config or SkillConfig()
    findings: list[dict] = []

    tracebacks = [ln for ln in lines if _TRACEBACK_RE.search(ln)]
    if tracebacks:
        findings.append(_finding("traceback", tracebacks, cfg.sample_limit))

    errors = [ln for ln in lines if _ERROR_RE.search(ln)]
    if len(errors) >= cfg.error_threshold:
        findings.append(_finding("error_burst", errors, cfg.sample_limit))

    warnings = [ln for ln in lines if _WARNING_RE.search(ln)]
    if len(warnings) >= cfg.warning_threshold:
        findings.append(_finding("warning_burst", warnings, cfg.sample_limit))

    pre_compose = [ln for ln in lines if _PRE_COMPOSE_RE.search(ln) and _TIMEOUT_RE.search(ln)]
    if pre_compose:
        findings.append(_finding("pre_compose_timeout", pre_compose, cfg.sample_limit))

    malformed = [ln for ln in lines if _MALFORMED_RE.search(ln)]
    if malformed:
        findings.append(_finding("malformed_response", malformed, cfg.sample_limit))

    mcp_retry = [ln for ln in lines if _MCP_RE.search(ln) and _RETRY_RE.search(ln)]
    if len(mcp_retry) >= cfg.mcp_retry_threshold:
        findings.append(_finding("mcp_retry_churn", mcp_retry, cfg.sample_limit))

    started_re = re.compile(rf"Started .*{re.escape(cfg.log_unit)}")
    starts = [ln for ln in lines if started_re.search(ln)]
    if len(starts) >= cfg.restart_threshold:
        findings.append(_finding("restart_loop", starts, cfg.sample_limit))

    return {
        "clean": not findings,
        "findings": findings,
        "line_count": len(lines),
        "watchdog": watchdog,
    }


def _summarize(result: dict) -> str:
    lines = []
    if result.get("watchdog"):
        lines.append(f"Watchdog claim: {result['watchdog'].get('state', 'unknown')}")
    if result["clean"]:
        lines.append(f"Clean window: no regression patterns in {result['line_count']} journal lines since the deploy.")
    else:
        lines.append(f"Scanned {result['line_count']} journal lines; {len(result['findings'])} finding(s):")
        for finding in result["findings"]:
            samples = "; ".join(repr(s[:160]) for s in finding["samples"][:2])
            lines.append(f"- {finding['category']}: {finding['count']} occurrence(s). Samples: {samples}")
    return "\n".join(lines)


def deploy_watch_scan(ctx: "Context", since: str = "", watchdog_state: str = "") -> ToolResult:
    """Scan the post-deploy window for subtle regressions.

    Reads the journal since ``since`` (an ISO timestamp or journalctl
    ``--since`` value — use the deploy timestamp) and classifies it:
    tracebacks, ERROR/WARNING bursts, PRE_COMPOSE timeouts, malformed or
    empty responses, MCP retry churn, and restart loops. Pass
    ``watchdog_state`` (a state.jsonl path) to include the watchdog's
    latest claim. Returns structured findings plus a human summary; a
    clean window has ``clean: true`` and an empty findings list.
    """
    cfg = _skill_config.get()
    lines = _journal_lines(cfg.journalctl_bin, cfg.log_unit, since.strip(), cfg.max_log_lines)
    if lines is None:
        return ToolResult(
            text=(
                "[note: journalctl unavailable on this host — log inspection was skipped. "
                "Rely on health_status for MCP/connection health and note in any alert that "
                "logs could not be read.]"
            ),
            data={"error": "journal_unavailable"},
        )
    watchdog = read_watchdog_claim(watchdog_state.strip()) if watchdog_state.strip() else None
    result = scan_log_lines(lines, cfg, watchdog=watchdog)
    return ToolResult(text=_summarize(result), data=result)


TOOLS = {
    "deploy_watch_scan": deploy_watch_scan,
}

TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "function": {
            "name": "deploy_watch_scan",
            "description": (
                "Scan the post-deploy window for subtle regressions: reads the journal since "
                "a timestamp and classifies tracebacks, ERROR/WARNING bursts, PRE_COMPOSE "
                "timeouts, malformed/empty responses, MCP retry churn, and restart loops into "
                "structured findings. Call it on a post-deploy health-watch wake turn with "
                "since=<deploy timestamp>; a clean window returns clean=true and an empty "
                "findings list."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "since": {
                        "type": "string",
                        "description": "Window start: the deploy timestamp (ISO-8601 or journalctl --since value). Empty scans the most recent lines.",
                    },
                    "watchdog_state": {
                        "type": "string",
                        "description": "Optional path to a watchdog state.jsonl file; its latest claim is included in the result.",
                    },
                },
                "required": [],
            },
        },
    },
]
