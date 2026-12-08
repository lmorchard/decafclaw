"""Deterministic "Mise en Place" state collector (#2161).

Autonomous turns currently start blind, probing GitHub, inboxes, the vault,
host capacity, and the calendar with a handful of exploratory tool calls just
to learn whether there is work to do. This module compiles that picture once,
without an LLM, into a :class:`MiseSnapshot` that orchestration can inject
before a wake turn.

Design rules:

* **Zero LLM calls.** Every field comes from a local file, ``/proc``, or a
  single bounded command. Nothing in this module imports the agent loop or an
  LLM provider.
* **Fail open per source.** An unreachable GitHub API, a missing inbox, or a
  bad fleet file degrades its own section (usually to zero counts plus an
  error string) and never prevents the rest of the snapshot from rendering.
* **Aggressive timeouts.** External probes use short subprocess/socket
  timeouts so an idle queue cannot turn a scheduled wake into a hang.

The CLI entry point is ``decafclaw mise [--json]``. ``write_mise_json()``
persists the same document as ``mise.json`` for callers that want the file
artifact described by the parent epic (#2160).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import httpx

from . import host_metrics
from .improvement_inbox import read_items as read_improvement_items

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SEC = 1.5
MISE_FILENAME = "mise.json"

# The command surfaces exist in the operator's deployment too; keep the
# window short enough that a dead network cannot dominate a 1.5 s budget.
_GH_TIMEOUT_SEC = 0.75
_GIT_TIMEOUT_SEC = 0.25

# Repository scope, in precedence order. The explicit collector argument wins.
_REPO_ENV_KEYS = ("DECAFCLAW_MISE_REPO", "GHFLOW_REPO", "GH_REPO")

# Labels that make an open issue part of the ready queue. This mirrors the
# board's triage vocabulary without requiring a project-board API round trip.
_READY_LABELS = frozenset({"triage:ready", "ready", "status:ready", "queue:ready"})
_NEEDS_ATTENTION_LABELS = frozenset({"triage:needs-attention", "needs-attention", "needs_attention"})
_BLOCKED_LABEL_MARKERS = ("block", "on-hold", "waiting")

# Top-level snapshot sections. ``metadata`` is implicit; callers can request the
# named collector slices independently with ``--section``.
SECTION_NAMES = (
    "backlog",
    "inboxes",
    "vault_cadence",
    "resources",
    "temporal",
    "overnight_faults",
    "latest_newsletter",
    "briefing_queues",
    "homelab_vitals",
)
_METADATA_KEYS = ("generated_at", "duration_ms", "schema_version", "warnings")


# ---------------------------------------------------------------------------
# Snapshot schema
# ---------------------------------------------------------------------------


@dataclass
class BacklogSnapshot:
    """GitHub work-queue counts for the open repository."""

    untriaged_issues: int = 0
    ready_queue_items: int = 0
    needs_attention_issues: int = 0
    unreviewed_prs: int = 0
    blocked_issues: int = 0
    source: str = "unavailable"
    error: str | None = None
    summary: str = ""
    # Bounded samples for terminal/UI inspection; not intended as a full dump.
    items: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def total_actionable(self) -> int:
        return (
            self.untriaged_issues
            + self.ready_queue_items
            + self.needs_attention_issues
            + self.unreviewed_prs
            + self.blocked_issues
        )

    # Readable aliases for callers that mirror the issue's shorthand.
    @property
    def untriaged(self) -> int:
        return self.untriaged_issues

    @property
    def ready_issues(self) -> int:
        return self.ready_queue_items

    @property
    def needs_attention(self) -> int:
        return self.needs_attention_issues

    @property
    def blocked(self) -> int:
        return self.blocked_issues


@dataclass
class InboxSnapshot:
    """Counts for the operator's inbound ingestion queues."""

    unread_email_items: int = 0
    improvement_inbox_entries: int = 0
    uningested_linkding_entries: int = 0
    uningested_mastodon_entries: int = 0
    source: str = "local"
    errors: dict[str, str] = field(default_factory=dict)
    summary: str = ""

    @property
    def total_pending(self) -> int:
        return (
            self.unread_email_items
            + self.improvement_inbox_entries
            + self.uningested_linkding_entries
            + self.uningested_mastodon_entries
        )

    @property
    def unread_emails(self) -> int:
        return self.unread_email_items

    @property
    def improvement_entries(self) -> int:
        return self.improvement_inbox_entries


@dataclass
class CadenceEntry:
    """Last-run age for one autonomous pass."""

    name: str
    last_run_at: str | None = None
    last_run_ts: float | None = None
    elapsed_seconds: float | None = None
    elapsed_hours: float | None = None
    error: str | None = None


@dataclass
class VaultCadenceSnapshot:
    """Vault maintenance cadence and unprocessed journal depth."""

    dream: CadenceEntry = field(default_factory=lambda: CadenceEntry("dream"))
    garden: CadenceEntry = field(default_factory=lambda: CadenceEntry("garden"))
    people_scout: CadenceEntry = field(default_factory=lambda: CadenceEntry("people-scout"))
    meta_ingest: CadenceEntry = field(default_factory=lambda: CadenceEntry("meta-ingest"))
    newsletter: CadenceEntry = field(default_factory=lambda: CadenceEntry("newsletter"))
    unprocessed_journal_entries: int = 0
    source: str = "local"
    error: str | None = None
    summary: str = ""

    @property
    def people_scout_run(self) -> CadenceEntry:
        return self.people_scout


@dataclass
class ScavengerSnapshot:
    """LAN scavenger fleet capacity, read from the local caches."""

    workers_total: int = 0
    workers_busy: int = 0
    workers_available: int = 0
    active_environments: int = 0
    hosts: list[str] = field(default_factory=list)
    source: str = "unavailable"
    error: str | None = None


@dataclass
class ResourcesSnapshot:
    """Local VM headroom plus background and scavenger capacity."""

    cpu_count: int | None = None
    load_1m: float | None = None
    load_5m: float | None = None
    load_15m: float | None = None
    memory_total_bytes: int | None = None
    memory_available_bytes: int | None = None
    memory_used_percent: float | None = None
    active_background_jobs: int = 0
    background_jobs: list[dict[str, Any]] = field(default_factory=list)
    scavenger: ScavengerSnapshot = field(default_factory=ScavengerSnapshot)
    source: str = "local"
    error: str | None = None
    summary: str = ""


@dataclass
class TemporalSnapshot:
    """Clock context and upcoming calendar wakes."""

    now: str = ""
    timezone: str = ""
    utc_offset: str = ""
    quiet_hours_active: bool = False
    quiet_hours: str | None = None
    upcoming_calendar_wake_events: list[dict[str, Any]] = field(default_factory=list)
    next_wake_at: str | None = None
    source: str = "local"
    error: str | None = None
    summary: str = ""

    @property
    def current_time(self) -> str:
        return self.now

    @property
    def active_quiet_hours(self) -> bool:
        return self.quiet_hours_active


@dataclass
class OvernightFaultsSnapshot:
    """Degraded or failed scheduled runs since the previous briefing."""

    window_hours: int = 24
    degraded_runs: int = 0
    failed_runs: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)
    source: str = "local"
    error: str | None = None
    summary: str = ""


@dataclass
class LatestNewsletterSnapshot:
    """Pointer to the newest newsletter plus its Tier-1 headings."""

    date: str | None = None
    vault_path: str | None = None
    archive_path: str | None = None
    title: str | None = None
    tier1_items: list[str] = field(default_factory=list)
    source: str = "local"
    error: str | None = None
    summary: str = ""


@dataclass
class BriefingQueuesSnapshot:
    """Morning-briefing handoff queues (people-scout, burndown, drafts)."""

    people_scout_clarifications: int = 0
    people_scout_rhyme_signals: int = 0
    overnight_burndown_status: str | None = None
    overnight_burndown: dict[str, Any] = field(default_factory=dict)
    pending_blog_drafts: int = 0
    paths: dict[str, str | None] = field(default_factory=dict)
    source: str = "local"
    errors: dict[str, str] = field(default_factory=dict)
    summary: str = ""


@dataclass
class HomelabVitalsSnapshot:
    """Firing alerts, down targets, probe failures, and stale backups.

    Every remote probe is opt-in: with no Alertmanager/Prometheus URL or Kopia
    status path configured the section is ``unconfigured`` rather than an error,
    so a deployment without a homelab monitor still renders a calm snapshot.
    """

    firing_alerts: int = 0
    down_targets: int = 0
    probe_failures: int = 0
    stale_kopia_snapshots: int = 0
    alerts: list[dict[str, Any]] = field(default_factory=list)
    down_target_items: list[dict[str, Any]] = field(default_factory=list)
    source: str = "unconfigured"
    error: str | None = None
    summary: str = ""


@dataclass
class MiseSnapshot:
    """The full pre-computed state document consumed by orchestration."""

    generated_at: str
    duration_ms: float = 0.0
    schema_version: int = SCHEMA_VERSION
    backlog: BacklogSnapshot = field(default_factory=BacklogSnapshot)
    inboxes: InboxSnapshot = field(default_factory=InboxSnapshot)
    vault_cadence: VaultCadenceSnapshot = field(default_factory=VaultCadenceSnapshot)
    resources: ResourcesSnapshot = field(default_factory=ResourcesSnapshot)
    temporal: TemporalSnapshot = field(default_factory=TemporalSnapshot)
    overnight_faults: OvernightFaultsSnapshot = field(default_factory=OvernightFaultsSnapshot)
    latest_newsletter: LatestNewsletterSnapshot = field(default_factory=LatestNewsletterSnapshot)
    briefing_queues: BriefingQueuesSnapshot = field(default_factory=BriefingQueuesSnapshot)
    homelab_vitals: HomelabVitalsSnapshot = field(default_factory=HomelabVitalsSnapshot)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self, sections: Sequence[str] | None = None) -> dict[str, Any]:
        """Return a JSON-ready dict, optionally restricted to selected sections."""
        full = asdict(self)
        selected = normalize_sections(sections)
        if selected is None:
            return full
        projected = {key: full[key] for key in _METADATA_KEYS if key in full}
        for name in selected:
            if name in full:
                projected[name] = full[name]
        return projected

    def to_json(self, *, indent: int | None = 2, sections: Sequence[str] | None = None) -> str:
        return json.dumps(self.to_dict(sections), indent=indent, sort_keys=False)

    def project(self, sections: Sequence[str]) -> dict[str, Any]:
        """Return a scoped view for lightweight callers such as Heartbeat."""
        return self.to_dict(sections)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _aware_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now().astimezone()
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return now


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _deadline(timeout: float | None) -> float:
    if timeout is None:
        return float("inf")
    return time.monotonic() + max(0.0, timeout)


def _remaining(deadline: float, cap: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        return 0.05
    return max(0.05, min(cap, left))


def _add_warning(warnings: list[str], message: str) -> None:
    log.warning("mise: %s", message)
    warnings.append(message)


_SECTION_ALIASES = {
    "vault": "vault_cadence",
    "cadence": "vault_cadence",
    "scavenger": "resources",
    "faults": "overnight_faults",
    "newsletter": "latest_newsletter",
    "briefing": "briefing_queues",
    "homelab": "homelab_vitals",
}


def normalize_sections(sections: Sequence[str] | None) -> tuple[str, ...] | None:
    """Normalize ``--section`` names, returning ``None`` for "everything"."""
    if sections is None:
        return None
    requested: list[str] = []
    for raw in sections:
        for token in str(raw).split(","):
            name = _SECTION_ALIASES.get(token.strip().lower(), token.strip().lower())
            if not name or name in ("all", "full", "everything"):
                return None
            if name not in SECTION_NAMES:
                raise ValueError(f"unknown mise section {token!r}; choose from {', '.join(SECTION_NAMES)}")
            if name not in requested:
                requested.append(name)
    return tuple(requested) or None


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _label_names(record: dict[str, Any]) -> list[str]:
    labels = record.get("labels") or []
    names: list[str] = []
    for label in labels:
        if isinstance(label, dict):
            name = label.get("name")
        else:
            name = label
        if name:
            names.append(str(name).strip().lower())
    return names


def _brief_item(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": record.get("number"),
        "title": record.get("title", ""),
        "url": record.get("url", ""),
        "labels": [label for label in _label_names(record)],
    }


# ---------------------------------------------------------------------------
# GitHub backlog
# ---------------------------------------------------------------------------


def _setting(config: Any, name: str) -> str:
    env = getattr(config, "env", {}) or {}
    return str(env.get(name) or os.environ.get(name) or "").strip()


def resolve_github_repo(config: Any, explicit: str | None = None) -> str | None:
    """Resolve an ``owner/repo`` scope without requiring the caller to pass one.

    Precedence: explicit argument, deployment env (``GH_REPO`` etc.), then the
    ``origin`` remote of the current checkout. Returns ``None`` when nothing
    identifies a repo; ``gh`` may still resolve one from its own cwd context.
    """
    if explicit:
        return explicit.strip() or None
    configured = str(getattr(getattr(config, "mise", None), "repo", "") or "").strip()
    if configured:
        return configured
    for key in _REPO_ENV_KEYS:
        value = _setting(config, key)
        if value:
            return value

    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", result.stdout.strip())
    return match.group(1) if match else None


def _run_gh_json(args: Sequence[str], *, timeout: float) -> tuple[Any | None, str | None]:
    """Run one bounded ``gh ... --json`` query.

    Returns ``(payload, error)``. A missing binary, timeout, non-zero exit, or
    malformed JSON all become an error string instead of an exception so the
    snapshot remains complete.
    """
    cmd = ["gh", *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(0.05, timeout),
            check=False,
        )
    except FileNotFoundError:
        return None, "gh CLI is not installed"
    except subprocess.TimeoutExpired:
        return None, f"gh {' '.join(args[:3])} timed out after {timeout:.2f}s"
    except Exception as exc:  # missing binary, OS, or a mocked/odd runner
        return None, f"gh failed: {exc}"

    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit {result.returncode}"
        return None, f"gh {' '.join(args[:3])}: {reason}"
    try:
        return json.loads(result.stdout or "null"), None
    except (json.JSONDecodeError, TypeError) as exc:
        return None, f"gh returned malformed JSON: {exc}"


def _issue_untriaged(labels: Sequence[str]) -> bool:
    return not any(label.startswith("triage:") or label in ("triaged", "triage") for label in labels)


def _issue_ready(labels: Sequence[str]) -> bool:
    return any(label in _READY_LABELS for label in labels)


def _issue_needs_attention(labels: Sequence[str]) -> bool:
    return any(label in _NEEDS_ATTENTION_LABELS or "needs-attention" in label for label in labels)


def _issue_blocked(labels: Sequence[str]) -> bool:
    return any(any(marker in label for marker in _BLOCKED_LABEL_MARKERS) for label in labels)


def _pr_unreviewed(pr: dict[str, Any]) -> bool:
    if pr.get("isDraft"):
        return False
    decision = str(pr.get("reviewDecision") or "").upper()
    # No decision means nobody has reviewed it yet. CHANGES_REQUESTED and
    # APPROVED both represent a completed review, even if more work follows.
    return decision in ("", "REVIEW_REQUIRED")


def collect_backlog(
    config: Any,
    *,
    repo: str | None = None,
    timeout: float = _GH_TIMEOUT_SEC,
    warnings: list[str] | None = None,
) -> BacklogSnapshot:
    """Collect GitHub backlog counts, degrading to an error snapshot on failure."""
    warnings = warnings if warnings is not None else []
    scope = resolve_github_repo(config, repo)
    base = ["--limit", "200", "--state", "open"]
    if scope:
        base.extend(["--repo", scope])

    issue_fields = "number,title,url,labels"
    pr_fields = "number,title,url,isDraft,reviewDecision,labels"

    deadline = _deadline(timeout)
    issues, issue_error = _run_gh_json(
        ["issue", "list", *base, "--json", issue_fields], timeout=_remaining(deadline, timeout)
    )
    prs, pr_error = _run_gh_json(["pr", "list", *base, "--json", pr_fields], timeout=_remaining(deadline, timeout))

    if issue_error:
        _add_warning(warnings, issue_error)
    if pr_error:
        _add_warning(warnings, pr_error)

    if issues is None and prs is None:
        return BacklogSnapshot(error=issue_error or pr_error or "GitHub unavailable", source="unavailable")

    issue_records = [item for item in (issues or []) if isinstance(item, dict)]
    pr_records = [item for item in (prs or []) if isinstance(item, dict)]

    untriaged = [item for item in issue_records if _issue_untriaged(_label_names(item))]
    ready = [item for item in issue_records if _issue_ready(_label_names(item))]
    needs_attention = [item for item in issue_records if _issue_needs_attention(_label_names(item))]
    blocked = [item for item in issue_records if _issue_blocked(_label_names(item))]
    unreviewed = [item for item in pr_records if _pr_unreviewed(item)]

    items = {
        "untriaged_issues": [_brief_item(item) for item in untriaged[:25]],
        "ready_queue_items": [_brief_item(item) for item in ready[:25]],
        "needs_attention_issues": [_brief_item(item) for item in needs_attention[:25]],
        "unreviewed_prs": [_brief_item(item) for item in unreviewed[:25]],
        "blocked_issues": [_brief_item(item) for item in blocked[:25]],
    }
    summary = (
        f"{len(untriaged)} untriaged issue(s), {len(ready)} ready, "
        f"{len(needs_attention)} needing attention, {len(unreviewed)} unreviewed PR(s), "
        f"{len(blocked)} blocked"
    )
    return BacklogSnapshot(
        untriaged_issues=len(untriaged),
        ready_queue_items=len(ready),
        needs_attention_issues=len(needs_attention),
        unreviewed_prs=len(unreviewed),
        blocked_issues=len(blocked),
        source="github" if not (issue_error or pr_error) else "partial",
        error="; ".join(error for error in (issue_error, pr_error) if error) or None,
        summary=summary,
        items=items,
    )


# ---------------------------------------------------------------------------
# Inbox counts
# ---------------------------------------------------------------------------


def _email_settings(config: Any) -> dict[str, Any]:
    """Read IMAP settings from the email-ingest skill config or env."""
    skill_cfg: dict[str, Any] = {}
    raw_skills = getattr(config, "skills", {}) or {}
    for name in ("email-ingest", "email_ingest"):
        candidate = raw_skills.get(name)
        if isinstance(candidate, dict):
            skill_cfg = candidate
            break

    def pick(env_name: str, *keys: str, default: Any = "") -> Any:
        for key in keys:
            if skill_cfg.get(key) not in (None, ""):
                return skill_cfg[key]
        env = getattr(config, "env", {}) or {}
        return env.get(env_name) or os.environ.get(env_name) or default

    return {
        "host": pick("IMAP_HOST", "imap_host"),
        "port": _safe_int(pick("IMAP_PORT", "imap_port", default=993)) or 993,
        "username": pick("IMAP_USERNAME", "imap_username"),
        "password": pick("IMAP_PASSWORD", "imap_password"),
        "folder": pick("IMAP_FOLDER", "folder", default="Agent/Inbox"),
    }


def _count_unread_email(config: Any, *, timeout: float) -> tuple[int, str | None, bool]:
    """Return ``(unread_count, error, configured)`` from IMAP.

    Only contacts the network when credentials are configured. A missing
    configuration is not an error: it just means this deployment does not use
    the email-ingest skill.
    """
    settings = _email_settings(config)
    host = str(settings["host"] or "").strip()
    username = str(settings["username"] or "").strip()
    password = str(settings["password"] or "")
    if not host or not username or not password:
        return 0, None, False

    import imaplib

    client = None
    try:
        client = imaplib.IMAP4_SSL(host, int(settings["port"]), timeout=max(0.1, timeout))
        client.login(username, password)
        folder = str(settings["folder"] or "Agent/Inbox")
        result, _ = client.select(f'"{folder}"', readonly=True)
        if result != "OK":
            return 0, f"cannot select IMAP folder {folder!r}", True
        result, data = client.search(None, "UNSEEN")
        if result != "OK":
            return 0, "IMAP UNSEEN search failed", True
        raw = data[0] if data else b""
        return len(raw.split()), None, True
    except Exception as exc:  # network, auth, protocol, TLS — all fail open
        return 0, f"IMAP unread count failed: {exc}", True
    finally:
        if client is not None:
            try:
                client.logout()
            except Exception:
                pass


def _improvement_pending(config: Any) -> int:
    items = read_improvement_items(config)
    return sum(1 for item in items if item.get("status") == "pending")


def _skill_last_run(config: Any, skill: str) -> datetime | None:
    """Read a fetch script's ``last-run-time.txt`` (UTC ISO-8601)."""
    path = Path(getattr(config, "workspace_path")) / "skill-state" / skill / "last-run-time.txt"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _since_iso(config: Any, skill: str, *, now: datetime, default_age: timedelta) -> str:
    last = _skill_last_run(config, skill)
    if last is None:
        last = now - default_age
    return last.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _count_linkding(config: Any, *, now: datetime, timeout: float) -> tuple[int, str | None, bool]:
    """Count bookmarks added since the last successful Linkding ingest."""
    url = _setting(config, "LINKDING_URL").rstrip("/")
    token = _setting(config, "LINKDING_TOKEN")
    if not url or not token:
        return 0, None, False
    since = _since_iso(config, "linkding-ingest", now=now, default_age=timedelta(days=1))
    try:
        response = httpx.get(
            f"{url}/api/bookmarks/",
            params={"added_since": since, "limit": 1},
            headers={"Authorization": f"Token {token}"},
            timeout=max(0.1, timeout),
        )
        response.raise_for_status()
        payload = response.json()
        return _safe_int(payload.get("count")), None, True
    except Exception as exc:
        return 0, f"Linkding unread count failed: {exc}", True


def _count_mastodon(config: Any, *, now: datetime, timeout: float) -> tuple[int, str | None, bool]:
    """Count home-timeline statuses newer than the last successful ingest.

    The API exposes no server-side "newer than" count, so this reads one
    bounded page and counts by timestamp. The collector favors a fast,
    approximate count over paginating an unbounded timeline.
    """
    server = _setting(config, "MASTODON_SERVER").rstrip("/")
    token = _setting(config, "MASTODON_ACCESS_TOKEN")
    if not server or not token:
        return 0, None, False
    since = _skill_last_run(config, "mastodon-ingest") or (now - timedelta(hours=24))
    try:
        response = httpx.get(
            f"{server}/api/v1/timelines/home",
            params={"limit": 40},
            headers={"Authorization": f"Bearer {token}"},
            timeout=max(0.1, timeout),
        )
        response.raise_for_status()
        statuses = response.json()
        if not isinstance(statuses, list):
            return 0, "Mastodon returned an unexpected payload", True
        count = 0
        for status in statuses:
            if not isinstance(status, dict):
                continue
            try:
                created = datetime.fromisoformat(str(status.get("created_at", "")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created >= since:
                count += 1
        return count, None, True
    except Exception as exc:
        return 0, f"Mastodon unread count failed: {exc}", True


def collect_inboxes(config: Any, *, now: datetime, timeout: float, warnings: list[str] | None = None) -> InboxSnapshot:
    """Count local and optionally remote inbox depth."""
    warnings = warnings if warnings is not None else []
    errors: dict[str, str] = {}
    deadline = _deadline(timeout)

    try:
        improvement = _improvement_pending(config)
    except Exception as exc:
        improvement = 0
        errors["improvement_inbox"] = str(exc)
        _add_warning(warnings, f"improvement inbox unreadable: {exc}")

    email_count, email_error, email_configured = _count_unread_email(config, timeout=_remaining(deadline, 0.5))
    if email_error:
        errors["email"] = email_error
        _add_warning(warnings, email_error)

    linkding_count, linkding_error, linkding_configured = _count_linkding(
        config, now=now, timeout=_remaining(deadline, 0.35)
    )
    if linkding_error:
        errors["linkding"] = linkding_error
        _add_warning(warnings, linkding_error)

    mastodon_count, mastodon_error, mastodon_configured = _count_mastodon(
        config, now=now, timeout=_remaining(deadline, 0.35)
    )
    if mastodon_error:
        errors["mastodon"] = mastodon_error
        _add_warning(warnings, mastodon_error)

    summary = (
        f"{email_count} unread email(s), {improvement} improvement item(s), "
        f"{linkding_count} Linkding bookmark(s), {mastodon_count} Mastodon post(s)"
    )
    remote = email_configured or linkding_configured or mastodon_configured
    return InboxSnapshot(
        unread_email_items=email_count,
        improvement_inbox_entries=improvement,
        uningested_linkding_entries=linkding_count,
        uningested_mastodon_entries=mastodon_count,
        source="mixed" if remote else "local",
        errors=errors,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Vault cadence
# ---------------------------------------------------------------------------


def _workspace_newsletter_last_run(config: Any) -> float | None:
    """Fallback for the newsletter, which records ``workspace/newsletter/last_run.json``."""
    path = Path(getattr(config, "workspace_path")) / "newsletter" / "last_run.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw = payload.get("last_run_utc") if isinstance(payload, dict) else None
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _cadence_entry(config: Any, name: str, now: datetime) -> CadenceEntry:
    from .schedules import read_last_run

    try:
        last_ts = read_last_run(config, name)
    except Exception as exc:
        return CadenceEntry(name=name, error=str(exc))
    if not last_ts and name == "newsletter":
        last_ts = _workspace_newsletter_last_run(config)
    if not last_ts:
        return CadenceEntry(name=name)
    last_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc)
    elapsed = max(0.0, now.timestamp() - last_ts)
    return CadenceEntry(
        name=name,
        last_run_at=last_dt.isoformat(),
        last_run_ts=last_ts,
        elapsed_seconds=round(elapsed, 1),
        elapsed_hours=round(elapsed / 3600.0, 2),
    )


def _journal_entry_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def count_unprocessed_journal_entries(config: Any, *, dream_ts: float | None) -> int:
    """Count daily journal files written since the last dream pass.

    A missing journal directory is an empty queue, not an error. When dream has
    never run every entry is unprocessed by definition.
    """
    journal_dir = Path(getattr(config, "vault_agent_journal_dir"))
    if not journal_dir.exists():
        return 0
    count = 0
    try:
        paths = sorted(journal_dir.glob("*.md"))
    except OSError:
        return 0
    for path in paths:
        if not path.is_file():
            continue
        if dream_ts is None or _journal_entry_mtime(path) > dream_ts:
            count += 1
    return count


def collect_vault_cadence(
    config: Any,
    *,
    now: datetime,
    warnings: list[str] | None = None,
) -> VaultCadenceSnapshot:
    warnings = warnings if warnings is not None else []
    dream = _cadence_entry(config, "dream", now)
    garden = _cadence_entry(config, "garden", now)
    people_scout = _cadence_entry(config, "people-scout", now)
    meta_ingest = _cadence_entry(config, "meta-ingest", now)
    newsletter = _cadence_entry(config, "newsletter", now)

    for entry in (dream, garden, people_scout, meta_ingest, newsletter):
        if entry.error:
            _add_warning(warnings, f"{entry.name} last-run failed: {entry.error}")

    try:
        unprocessed = count_unprocessed_journal_entries(config, dream_ts=dream.last_run_ts)
    except Exception as exc:
        _add_warning(warnings, f"journal scan failed: {exc}")
        return VaultCadenceSnapshot(
            dream=dream,
            garden=garden,
            people_scout=people_scout,
            meta_ingest=meta_ingest,
            newsletter=newsletter,
            error=str(exc),
            summary="journal depth unavailable",
        )

    summary = (
        f"dream {_age_label(dream)}, garden {_age_label(garden)}, "
        f"people-scout {_age_label(people_scout)}, meta-ingest {_age_label(meta_ingest)}, "
        f"newsletter {_age_label(newsletter)}, {unprocessed} unprocessed journal entr(ies)"
    )
    return VaultCadenceSnapshot(
        dream=dream,
        garden=garden,
        people_scout=people_scout,
        meta_ingest=meta_ingest,
        newsletter=newsletter,
        unprocessed_journal_entries=unprocessed,
        summary=summary,
    )


def _age_label(entry: CadenceEntry) -> str:
    if entry.last_run_at is None:
        return "never"
    if entry.elapsed_hours is None:
        return "unknown"
    if entry.elapsed_hours < 1:
        return f"{entry.elapsed_seconds or 0:.0f}s ago"
    return f"{entry.elapsed_hours:.1f}h ago"


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


def _background_jobs() -> list[dict[str, Any]]:
    """Read the in-process background manager registry without a Context.

    The registry is a process-wide dict keyed by conversation (#2271), exactly
    what an out-of-band snapshot needs. ``shell_background_list`` is a tool and
    requires a Context, so this reads the same source it does.
    """
    try:
        from .skills.background import _registry
    except Exception:
        return []

    jobs: list[dict[str, Any]] = []
    now = time.monotonic()
    for conv_id, manager in list(getattr(_registry, "_managers", {}).items()):
        for job in list(getattr(manager, "jobs", {}).values()):
            status = str(getattr(job, "status", ""))
            if status != "running":
                continue
            started = getattr(job, "started_at", None)
            jobs.append(
                {
                    "job_id": getattr(job, "job_id", ""),
                    "conv_id": conv_id,
                    "command": getattr(job, "command", ""),
                    "pid": getattr(job, "pid", None),
                    "status": status,
                    "elapsed_seconds": round(max(0.0, now - started), 1) if started else None,
                }
            )
    return jobs


def _scavenger_paths() -> tuple[Path, Path]:
    home = Path.home()
    fleet = Path(os.environ.get("SCAVENGER_FLEET_CONFIG") or home / ".config" / "scavenger" / "fleet.json")
    leases = Path(os.environ.get("SCAVENGER_LEASES_FILE") or home / ".config" / "scavenger" / "leases.json")
    return fleet, leases


def _load_json_file(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("mise: cannot read %s: %s", path, exc)
        return None


def collect_scavenger(*, now: datetime) -> ScavengerSnapshot:
    """Summarize fleet capacity from the local config and lease cache.

    Deliberately does not SSH-probe hosts: ``scavenger_probe`` can block for
    seconds per host, while a snapshot must finish in a small fixed budget.
    """
    fleet_path, leases_path = _scavenger_paths()
    fleet_data = _load_json_file(fleet_path)
    lease_data = _load_json_file(leases_path)

    if fleet_data is None and lease_data is None:
        return ScavengerSnapshot(source="unavailable", error="no scavenger fleet configuration")

    hosts: list[str] = []
    if isinstance(fleet_data, dict):
        raw_hosts = fleet_data.get("hosts", [])
        if isinstance(raw_hosts, dict):
            hosts = sorted(str(name) for name in raw_hosts)
        elif isinstance(raw_hosts, list):
            hosts = sorted(str(host.get("name")) for host in raw_hosts if isinstance(host, dict) and host.get("name"))

    active_hosts: set[str] = set()
    active_environments = 0
    if isinstance(lease_data, dict):
        for lease in lease_data.values():
            if not isinstance(lease, dict):
                continue
            try:
                expires = float(lease.get("expires_at", 0))
            except (TypeError, ValueError):
                expires = 0.0
            if expires <= now.timestamp():
                continue
            active_environments += 1
            host = lease.get("host")
            if host:
                active_hosts.add(str(host))

    if not hosts:
        hosts = sorted(active_hosts)
    busy = len(active_hosts)
    return ScavengerSnapshot(
        workers_total=len(hosts),
        workers_busy=busy,
        workers_available=max(0, len(hosts) - busy),
        active_environments=active_environments,
        hosts=hosts,
        source="cache" if fleet_data is not None else "leases-only",
    )


def collect_resources(
    config: Any,
    *,
    now: datetime,
    warnings: list[str] | None = None,
) -> ResourcesSnapshot:
    warnings = warnings if warnings is not None else []
    memory = host_metrics.read_memory()
    load = host_metrics.read_load()
    cpu_count = host_metrics.read_cpu_count()

    jobs = _background_jobs()
    try:
        scavenger = collect_scavenger(now=now)
    except Exception as exc:
        _add_warning(warnings, f"scavenger capacity failed: {exc}")
        scavenger = ScavengerSnapshot(error=str(exc))

    summary = (
        f"{cpu_count or '?'} CPU, load {load['one'] if load else '?'}, "
        f"RAM {memory['used_percent'] if memory else '?'}% used, "
        f"{len(jobs)} background job(s), "
        f"{scavenger.workers_available}/{scavenger.workers_total} scavenger worker(s) available"
    )
    return ResourcesSnapshot(
        cpu_count=cpu_count,
        load_1m=load["one"] if load else None,
        load_5m=load["five"] if load else None,
        load_15m=load["fifteen"] if load else None,
        memory_total_bytes=memory["total_bytes"] if memory else None,
        memory_available_bytes=memory["available_bytes"] if memory else None,
        memory_used_percent=memory["used_percent"] if memory else None,
        active_background_jobs=len(jobs),
        background_jobs=jobs,
        scavenger=scavenger,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Temporal context
# ---------------------------------------------------------------------------


_QUIET_HOURS_RE = re.compile(
    r"^\s*(\d{1,2})(?::(\d{2}))?\s*(?:-|–|to)\s*(\d{1,2})(?::(\d{2}))?\s*$",
    re.IGNORECASE,
)


def parse_quiet_hours(value: str | None) -> tuple[int, int] | None:
    """Parse ``"22:00-07:00"`` into start/end minutes after midnight."""
    if not value:
        return None
    match = _QUIET_HOURS_RE.match(value)
    if not match:
        return None
    start_h, start_m, end_h, end_m = match.groups()
    start = int(start_h) * 60 + int(start_m or 0)
    end = int(end_h) * 60 + int(end_m or 0)
    if not (0 <= start < 24 * 60 and 0 <= end < 24 * 60):
        return None
    return start, end


def quiet_hours_active(now: datetime, specification: str | None) -> bool:
    window = parse_quiet_hours(specification)
    if window is None:
        return False
    start, end = window
    minute = now.hour * 60 + now.minute
    if start == end:
        return False
    if start < end:
        return start <= minute < end
    # Overnight window, e.g. 22:00-07:00.
    return minute >= start or minute < end


def _upcoming_calendar_events(config: Any, now: datetime) -> list[dict[str, Any]]:
    from .calendar_events import load_all_calendar_events

    events = load_all_calendar_events(config)
    upcoming: list[dict[str, Any]] = []
    now_ts = now.timestamp()
    for event in events:
        if event.status != "pending" or not event.fire_at_ts:
            continue
        if event.fire_at_ts < now_ts:
            continue
        upcoming.append(
            {
                "event_id": event.event_id,
                "title": event.title,
                "fire_at": event.fire_at,
                "conv_id": event.target_conv_id or event.conv_id,
                "recurrence": event.recurrence,
                "in_seconds": round(event.fire_at_ts - now_ts, 1),
            }
        )
    upcoming.sort(key=lambda item: item["in_seconds"])
    return upcoming


def collect_temporal(
    config: Any,
    *,
    now: datetime,
    warnings: list[str] | None = None,
) -> TemporalSnapshot:
    warnings = warnings if warnings is not None else []
    quiet_spec = str(getattr(getattr(config, "mise", None), "quiet_hours", "") or "").strip() or None
    if quiet_spec is None:
        env = getattr(config, "env", {}) or {}
        quiet_spec = str(env.get("MISE_QUIET_HOURS") or os.environ.get("MISE_QUIET_HOURS") or "").strip() or None

    try:
        upcoming = _upcoming_calendar_events(config, now)
    except Exception as exc:
        _add_warning(warnings, f"calendar scan failed: {exc}")
        return TemporalSnapshot(
            now=_iso(now),
            timezone=now.tzname() or "",
            utc_offset=_offset_label(now),
            quiet_hours=quiet_spec,
            quiet_hours_active=quiet_hours_active(now, quiet_spec),
            error=str(exc),
            summary="calendar events unavailable",
        )

    next_wake = upcoming[0]["fire_at"] if upcoming else None
    active = quiet_hours_active(now, quiet_spec)
    summary = f"now {_iso(now)} ({now.tzname() or 'local'}), quiet hours {'on' if active else 'off'}"
    if next_wake:
        summary += f", next calendar wake {next_wake}"
    else:
        summary += ", no upcoming calendar wakes"
    return TemporalSnapshot(
        now=_iso(now),
        timezone=now.tzname() or "",
        utc_offset=_offset_label(now),
        quiet_hours_active=active,
        quiet_hours=quiet_spec,
        upcoming_calendar_wake_events=upcoming,
        next_wake_at=next_wake,
        summary=summary,
    )


def _offset_label(dt: datetime) -> str:
    offset = dt.utcoffset()
    if offset is None:
        return ""
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return f"{sign}{hours:02d}:{minutes:02d}"


# ---------------------------------------------------------------------------
# Morning handoff: faults, newsletter, briefing queues, homelab vitals
# ---------------------------------------------------------------------------


def _read_json_file(path: Path) -> Any | None:
    """Read JSON if present; a missing file is ``None``, not an error."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("mise: cannot read %s: %s", path, exc)
        return None


def _workspace(config: Any) -> Path:
    return Path(getattr(config, "workspace_path", "."))


def _vault_root(config: Any) -> Path:
    try:
        return Path(getattr(config, "vault_root"))
    except Exception:
        return Path(".")


def collect_overnight_faults(
    config: Any,
    *,
    now: datetime,
    hours: int = 24,
    warnings: list[str] | None = None,
) -> OvernightFaultsSnapshot:
    """Summarize degraded and failed scheduled runs since the last briefing."""
    warnings = warnings if warnings is not None else []
    try:
        from .scheduled_activity import collect_scheduled_activity

        activity = collect_scheduled_activity(config, hours=hours)
    except Exception as exc:
        _add_warning(warnings, f"scheduled activity scan failed: {exc}")
        return OvernightFaultsSnapshot(window_hours=hours, error=str(exc), summary="scheduled runs unavailable")

    degraded = [item for item in activity if item.get("degraded")]
    failed = [item for item in activity if item.get("has_error") and not item.get("degraded")]
    items: list[dict[str, Any]] = []
    for item in sorted(
        degraded + failed,
        key=lambda entry: str(entry.get("started_at") or ""),
        reverse=True,
    )[:25]:
        items.append(
            {
                "skill_name": item.get("skill_name"),
                "conv_id": item.get("conv_id"),
                "started_at": item.get("started_at"),
                "degraded": bool(item.get("degraded")),
                "has_error": bool(item.get("has_error")),
                "errors": list(item.get("errors") or [])[:3],
                "final_message": str(item.get("final_message") or "").strip()[:200],
            }
        )
    summary = f"{len(degraded)} degraded run(s), {len(failed)} failed run(s) in the last {hours}h"
    return OvernightFaultsSnapshot(
        window_hours=hours,
        degraded_runs=len(degraded),
        failed_runs=len(failed),
        items=items,
        summary=summary,
    )


_TIER1_HEADING_MARKERS = ("on the bench", "needs review", "degraded", "fault")


def _extract_tier1_items(text: str, *, limit: int = 20) -> list[str]:
    """Extract bullet items under ``On the Bench`` / ``Needs review`` headings."""
    items: list[str] = []
    active = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip().lower()
            active = any(marker in heading for marker in _TIER1_HEADING_MARKERS)
            continue
        if not active or not stripped:
            continue
        if stripped.startswith(("- ", "* ", "+ ")):
            item = stripped[2:].strip()
            if item:
                items.append(item[:300])
        elif stripped.startswith("[ ]") or stripped.startswith("[x]"):
            items.append(stripped[3:].strip()[:300])
        if len(items) >= limit:
            break
    return items


def _latest_newsletter_file(config: Any) -> Path | None:
    candidates: list[Path] = []
    for directory in (
        _vault_root(config) / "agent" / "journal" / "newsletters",
        _workspace(config) / "newsletter" / "archive",
    ):
        try:
            candidates.extend(path for path in directory.glob("*.md") if path.is_file())
        except OSError:
            continue
    if not candidates:
        return None
    # Date-named files sort chronologically; mtime is the tiebreaker for the
    # collision-suffixed archive names (2026-12-01-1.md).
    return max(candidates, key=lambda path: (path.stem, _journal_entry_mtime(path)))


def collect_latest_newsletter(
    config: Any,
    *,
    now: datetime,
    warnings: list[str] | None = None,
) -> LatestNewsletterSnapshot:
    """Point at the newest newsletter and pull its actionable headings."""
    warnings = warnings if warnings is not None else []
    path = _latest_newsletter_file(config)
    if path is None:
        return LatestNewsletterSnapshot(source="missing", summary="no newsletter archive found")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        _add_warning(warnings, f"newsletter read failed: {exc}")
        return LatestNewsletterSnapshot(source="unavailable", error=str(exc), summary="newsletter unreadable")

    try:
        relative = path.relative_to(_vault_root(config)).as_posix()
        vault_path = f"[[{relative}]]"
        archive_path = None
    except ValueError:
        vault_path = None
        try:
            archive_path = str(path.relative_to(_workspace(config)))
        except ValueError:
            archive_path = str(path)

    date = None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", path.stem)
    if match:
        date = match.group(1)
    title = next(
        (line.lstrip("#").strip() for line in text.splitlines() if line.strip().startswith("#")),
        path.stem,
    )
    tier1 = _extract_tier1_items(text)
    summary = f"latest newsletter {date or path.stem}"
    if tier1:
        summary += f", {len(tier1)} Tier-1 item(s)"
    else:
        summary += ", no Tier-1 items"
    return LatestNewsletterSnapshot(
        date=date,
        vault_path=vault_path,
        archive_path=archive_path,
        title=title,
        tier1_items=tier1,
        summary=summary,
    )


def _queue_length(payload: Any) -> int:
    if payload is None:
        return 0
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("items", "queue", "entries", "signals", "clarifications"):
            value = payload.get(key)
            if isinstance(value, list):
                return len(value)
        if all(not isinstance(value, (dict, list)) for value in payload.values()):
            return len(payload)
    return 0


def _find_queue_file(config: Any, filename: str) -> Path | None:
    roots = [_workspace(config), _vault_root(config)]
    for root in roots:
        for candidate in (root / "people-scout" / filename, root / "agent" / "people-scout" / filename):
            if candidate.is_file():
                return candidate
    return None


def _find_overnight_state(config: Any) -> Path | None:
    override = _setting(config, "GHFLOW_OVERNIGHT_STATE") or _setting(config, "MISE_GHFLOW_OVERNIGHT_STATE")
    if override:
        path = Path(override)
        return path if path.is_file() else None
    for root in (_workspace(config), Path.cwd()):
        candidate = root / "tmp" / "ghflow-overnight" / "latest.json"
        if candidate.is_file():
            return candidate
    return None


def collect_briefing_queues(
    config: Any,
    *,
    now: datetime,
    warnings: list[str] | None = None,
) -> BriefingQueuesSnapshot:
    """Count people-scout, overnight burndown, and blog-draft handoff queues."""
    warnings = warnings if warnings is not None else []
    errors: dict[str, str] = {}
    paths: dict[str, str | None] = {}
    counts = {"clarifications": 0, "rhymes": 0}

    for filename, key in (("clarification-queue.json", "clarifications"), ("rhyme-signals.json", "rhymes")):
        path = _find_queue_file(config, filename)
        paths[filename] = str(path) if path else None
        if path is None:
            continue
        try:
            counts[key] = _queue_length(_read_json_file(path))
        except Exception as exc:  # pragma: no cover - _read_json_file is defensive
            errors[filename] = str(exc)
            _add_warning(warnings, f"{filename} unreadable: {exc}")

    overnight_path = _find_overnight_state(config)
    paths["ghflow-overnight/latest.json"] = str(overnight_path) if overnight_path else None
    overnight: dict[str, Any] = {}
    if overnight_path is not None:
        payload = _read_json_file(overnight_path)
        if isinstance(payload, dict):
            overnight = {
                key: payload[key]
                for key in ("status", "state", "result", "summary", "started_at", "finished_at", "failed", "pending")
                if key in payload
            }
        elif isinstance(payload, list):
            overnight = {"status": f"{len(payload)} item(s)"}

    drafts_dir = _vault_root(config) / "blog" / "drafts"
    try:
        pending_drafts = sum(1 for path in drafts_dir.glob("*.md") if path.is_file())
    except OSError:
        pending_drafts = 0
    paths["blog/drafts"] = str(drafts_dir) if drafts_dir.exists() else None

    status = str(overnight.get("status") or overnight.get("state") or overnight.get("result") or "") or None
    summary = (
        f"{counts['clarifications']} clarification(s), {counts['rhymes']} rhyme signal(s), "
        f"burndown {status or 'unknown'}, {pending_drafts} pending blog draft(s)"
    )
    return BriefingQueuesSnapshot(
        people_scout_clarifications=counts["clarifications"],
        people_scout_rhyme_signals=counts["rhymes"],
        overnight_burndown_status=status,
        overnight_burndown=overnight,
        pending_blog_drafts=pending_drafts,
        paths=paths,
        source="local",
        errors=errors,
        summary=summary,
    )


def _mise_setting(config: Any, field: str, *env_names: str) -> str:
    value = str(getattr(getattr(config, "mise", None), field, "") or "").strip()
    if value:
        return value
    for name in env_names:
        configured = _setting(config, name)
        if configured:
            return configured
    return ""


def _count_stale_kopia(payload: Any, *, now: datetime, stale_hours: float) -> int:
    if payload is None:
        return 0
    entries: Any = payload
    if isinstance(payload, dict):
        for key in ("snapshots", "entries", "items"):
            if isinstance(payload.get(key), list):
                entries = payload[key]
                break
        else:
            entries = list(payload.values())
    if not isinstance(entries, list):
        return 0
    cutoff = now.timestamp() - stale_hours * 3600
    stale = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("stale") is True:
            stale += 1
            continue
        raw = entry.get("timestamp") or entry.get("time") or entry.get("created_at")
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        if parsed.timestamp() < cutoff:
            stale += 1
    return stale


def collect_homelab_vitals(
    config: Any,
    *,
    now: datetime,
    timeout: float = 0.5,
    warnings: list[str] | None = None,
) -> HomelabVitalsSnapshot:
    """Probe optional homelab monitoring endpoints with a hard timeout."""
    warnings = warnings if warnings is not None else []
    alertmanager = _mise_setting(config, "alertmanager_url", "MISE_ALERTMANAGER_URL", "ALERTMANAGER_URL").rstrip("/")
    prometheus = _mise_setting(config, "prometheus_url", "MISE_PROMETHEUS_URL", "PROMETHEUS_URL").rstrip("/")
    kopia_path = _mise_setting(config, "kopia_status_file", "MISE_KOPIA_STATUS_FILE", "KOPIA_STATUS_FILE")
    stale_hours = float(getattr(getattr(config, "mise", None), "kopia_stale_hours", 48) or 48)

    if not (alertmanager or prometheus or kopia_path):
        return HomelabVitalsSnapshot(summary="homelab monitoring not configured")

    errors: list[str] = []
    sources: list[str] = []
    alerts: list[dict[str, Any]] = []
    down_items: list[dict[str, Any]] = []
    firing = 0
    down = 0
    probe_failures = 0
    deadline = _deadline(timeout)

    if alertmanager:
        sources.append("alertmanager")
        try:
            response = httpx.get(
                f"{alertmanager}/api/v2/alerts",
                params={"active": "true", "silenced": "false", "inhibited": "false"},
                timeout=_remaining(deadline, timeout),
            )
            response.raise_for_status()
            payload = response.json()
            raw_alerts = payload if isinstance(payload, list) else payload.get("alerts", [])
            for alert in raw_alerts or []:
                if not isinstance(alert, dict):
                    continue
                state = str((alert.get("status") or {}).get("state") or "active").lower()
                if state != "active":
                    continue
                firing += 1
                alerts.append(
                    {
                        "name": (alert.get("labels") or {}).get("alertname"),
                        "severity": (alert.get("labels") or {}).get("severity"),
                        "summary": (alert.get("annotations") or {}).get("summary"),
                    }
                )
        except Exception as exc:
            errors.append(f"Alertmanager: {exc}")

    if prometheus:
        sources.append("prometheus")
        try:
            response = httpx.get(
                f"{prometheus}/api/v1/targets",
                params={"state": "active"},
                timeout=_remaining(deadline, timeout),
            )
            response.raise_for_status()
            payload = response.json()
            targets = ((payload.get("data") or {}).get("activeTargets") if isinstance(payload, dict) else None) or []
            for target in targets:
                if not isinstance(target, dict):
                    continue
                health = str(target.get("health") or "").lower()
                if health == "up":
                    continue
                down += 1
                labels = target.get("labels") or {}
                job = str(labels.get("job") or "").lower()
                scrape_url = str(target.get("scrapeUrl") or "").lower()
                if "probe" in job or "probe" in scrape_url or target.get("lastError"):
                    probe_failures += 1
                down_items.append(
                    {
                        "job": labels.get("job"),
                        "instance": labels.get("instance"),
                        "health": health or "unknown",
                        "last_error": target.get("lastError"),
                    }
                )
        except Exception as exc:
            errors.append(f"Prometheus: {exc}")

    stale_kopia = 0
    if kopia_path:
        sources.append("kopia")
        payload = _read_json_file(Path(kopia_path))
        if payload is None:
            errors.append(f"Kopia status file unreadable: {kopia_path}")
        else:
            stale_kopia = _count_stale_kopia(payload, now=now, stale_hours=stale_hours)

    for error in errors:
        _add_warning(warnings, f"homelab vitals: {error}")
    summary = (
        f"{firing} firing alert(s), {down} down target(s), {probe_failures} probe failure(s), "
        f"{stale_kopia} stale Kopia snapshot(s)"
    )
    if errors:
        summary += f" ({len(errors)} source error(s))"
    return HomelabVitalsSnapshot(
        firing_alerts=firing,
        down_targets=down,
        probe_failures=probe_failures,
        stale_kopia_snapshots=stale_kopia,
        alerts=alerts[:25],
        down_target_items=down_items[:25],
        source=",".join(sources),
        error="; ".join(errors) or None,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Collector entry points
# ---------------------------------------------------------------------------


def collect_mise(
    config: Any,
    *,
    now: datetime | None = None,
    timeout: float | None = None,
    repo: str | None = None,
    write: bool = False,
    sections: Sequence[str] | None = None,
) -> MiseSnapshot:
    """Collect a full snapshot in one bounded, LLM-free pass.

    ``timeout`` is the total wall-clock budget; individual probes are capped at
    whatever remains. A source that fails is represented in its section with an
    error string plus a top-level warning, never raised to the caller.

    ``sections`` selects a scoped view (``"resources"``, ``"temporal"``, …);
    unselected collectors are not run, keeping lightweight callers fast.

    ``write=True`` persists the result to ``workspace/mise.json`` (the artifact
    named by epic #2160) in addition to returning it.
    """
    started = time.monotonic()
    reference = _aware_now(now)
    selected = normalize_sections(sections)
    mise_config = getattr(config, "mise", None)
    if timeout is None:
        timeout = float(getattr(mise_config, "timeout_sec", DEFAULT_TIMEOUT_SEC) or DEFAULT_TIMEOUT_SEC)
    if repo is None:
        repo = str(getattr(mise_config, "repo", "") or "") or None
    deadline = _deadline(timeout)
    warnings: list[str] = []

    def wants(name: str) -> bool:
        return selected is None or name in selected

    backlog = BacklogSnapshot()
    if wants("backlog"):
        try:
            backlog = collect_backlog(
                config, repo=repo, timeout=_remaining(deadline, _GH_TIMEOUT_SEC), warnings=warnings
            )
        except Exception as exc:
            _add_warning(warnings, f"backlog collector failed: {exc}")
            backlog = BacklogSnapshot(error=str(exc))

    inboxes = InboxSnapshot()
    if wants("inboxes"):
        try:
            inboxes = collect_inboxes(
                config,
                now=reference,
                timeout=_remaining(deadline, 0.5),
                warnings=warnings,
            )
        except Exception as exc:
            _add_warning(warnings, f"inbox collector failed: {exc}")
            inboxes = InboxSnapshot(errors={"collector": str(exc)})

    vault_cadence = VaultCadenceSnapshot()
    if wants("vault_cadence"):
        try:
            vault_cadence = collect_vault_cadence(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"vault cadence collector failed: {exc}")
            vault_cadence = VaultCadenceSnapshot(error=str(exc))

    resources = ResourcesSnapshot()
    if wants("resources"):
        try:
            resources = collect_resources(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"resource collector failed: {exc}")
            resources = ResourcesSnapshot(error=str(exc))

    temporal = TemporalSnapshot()
    if wants("temporal"):
        try:
            temporal = collect_temporal(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"temporal collector failed: {exc}")
            temporal = TemporalSnapshot(now=_iso(reference), error=str(exc))

    overnight_faults = OvernightFaultsSnapshot()
    if wants("overnight_faults"):
        try:
            overnight_faults = collect_overnight_faults(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"overnight faults collector failed: {exc}")
            overnight_faults = OvernightFaultsSnapshot(error=str(exc))

    latest_newsletter = LatestNewsletterSnapshot()
    if wants("latest_newsletter"):
        try:
            latest_newsletter = collect_latest_newsletter(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"latest newsletter collector failed: {exc}")
            latest_newsletter = LatestNewsletterSnapshot(error=str(exc))

    briefing_queues = BriefingQueuesSnapshot()
    if wants("briefing_queues"):
        try:
            briefing_queues = collect_briefing_queues(config, now=reference, warnings=warnings)
        except Exception as exc:
            _add_warning(warnings, f"briefing queues collector failed: {exc}")
            briefing_queues = BriefingQueuesSnapshot(errors={"collector": str(exc)})

    homelab_vitals = HomelabVitalsSnapshot()
    if wants("homelab_vitals"):
        try:
            homelab_vitals = collect_homelab_vitals(
                config,
                now=reference,
                timeout=_remaining(deadline, 0.5),
                warnings=warnings,
            )
        except Exception as exc:
            _add_warning(warnings, f"homelab vitals collector failed: {exc}")
            homelab_vitals = HomelabVitalsSnapshot(source="unavailable", error=str(exc))

    snapshot = MiseSnapshot(
        generated_at=_iso(reference),
        duration_ms=round((time.monotonic() - started) * 1000, 1),
        backlog=backlog,
        inboxes=inboxes,
        vault_cadence=vault_cadence,
        resources=resources,
        temporal=temporal,
        overnight_faults=overnight_faults,
        latest_newsletter=latest_newsletter,
        briefing_queues=briefing_queues,
        homelab_vitals=homelab_vitals,
        warnings=warnings,
    )
    if write:
        write_mise_json(config, snapshot)
    return snapshot


def collect_section(
    config: Any,
    section: str,
    *,
    now: datetime | None = None,
    timeout: float | None = None,
    repo: str | None = None,
) -> dict[str, Any]:
    """Run one section collector and return its projected JSON document."""
    snapshot = collect_mise(config, now=now, timeout=timeout, repo=repo, sections=[section])
    return snapshot.to_dict([section])


def build_snapshot(config: Any, **kwargs: Any) -> MiseSnapshot:
    """Alias for :func:`collect_mise` used by callers that speak "snapshot"."""
    return collect_mise(config, **kwargs)


collect_snapshot = build_snapshot
collect_state = collect_mise


class MiseCollector:
    """Small object wrapper for callers that hold a config across calls."""

    def __init__(
        self,
        config: Any,
        *,
        timeout: float | None = None,
        repo: str | None = None,
        sections: Sequence[str] | None = None,
    ) -> None:
        self.config = config
        self.timeout = timeout
        self.repo = repo
        self.sections = sections

    def collect(self, *, now: datetime | None = None, write: bool = False) -> MiseSnapshot:
        return collect_mise(
            self.config,
            now=now,
            timeout=self.timeout,
            repo=self.repo,
            write=write,
            sections=self.sections,
        )


def mise_json_path(config: Any) -> Path:
    """Return the conventional ``mise.json`` artifact path in the workspace."""
    return Path(getattr(config, "workspace_path")) / MISE_FILENAME


def write_mise_json(
    config: Any,
    snapshot: MiseSnapshot,
    *,
    path: Path | None = None,
    sections: Sequence[str] | None = None,
) -> Path:
    """Atomically persist a snapshot, defaulting to ``workspace/mise.json``."""
    target = Path(path) if path is not None else mise_json_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(snapshot.to_json(sections=sections) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


write_snapshot = write_mise_json


# ---------------------------------------------------------------------------
# Terminal rendering
# ---------------------------------------------------------------------------


def format_summary(snapshot: MiseSnapshot) -> str:
    """Render the human-readable terminal view of a snapshot."""
    lines = [
        f"Mise en Place — {snapshot.generated_at} (collected in {snapshot.duration_ms:.0f} ms)",
        "",
        f"Backlog:    {snapshot.backlog.summary or 'unavailable'}",
        f"Inboxes:    {snapshot.inboxes.summary or 'unavailable'}",
        f"Vault:      {snapshot.vault_cadence.summary or 'unavailable'}",
        f"Resources:  {snapshot.resources.summary or 'unavailable'}",
        f"Temporal:   {snapshot.temporal.summary or 'unavailable'}",
        f"Faults:     {snapshot.overnight_faults.summary or 'unavailable'}",
        f"Newsletter: {snapshot.latest_newsletter.summary or 'unavailable'}",
        f"Queues:     {snapshot.briefing_queues.summary or 'unavailable'}",
        f"Homelab:    {snapshot.homelab_vitals.summary or 'unavailable'}",
    ]
    if snapshot.inboxes.errors:
        lines.append("")
        for name, error in snapshot.inboxes.errors.items():
            lines.append(f"  inbox {name}: {error}")
    if snapshot.briefing_queues.errors:
        for name, error in snapshot.briefing_queues.errors.items():
            lines.append(f"  queue {name}: {error}")
    if snapshot.backlog.error:
        lines.append(f"  backlog: {snapshot.backlog.error}")
    if snapshot.resources.scavenger.error:
        lines.append(f"  scavenger: {snapshot.resources.scavenger.error}")
    if snapshot.warnings:
        lines.append("")
        lines.append("Warnings:")
        lines.extend(f"  - {warning}" for warning in snapshot.warnings)
    return "\n".join(lines)


# Compatibility aliases for CLI callers and tests that describe output shape
# rather than the collector function.
format_text = format_summary
format_terminal = format_summary
render_summary = format_summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="decafclaw mise",
        description="Collect a deterministic Mise en Place state snapshot.",
    )
    parser.add_argument("--json", action="store_true", help="Emit the full snapshot as JSON.")
    parser.add_argument(
        "--section",
        dest="sections",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            f"Collect only this section (repeatable, comma-separated accepted). Choices: {', '.join(SECTION_NAMES)}."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=f"Total collection budget in seconds (default {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub owner/repo scope; defaults to GH_REPO or the origin remote.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Write the JSON snapshot to this path (default workspace/{MISE_FILENAME}).",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Print only; leave the mise.json artifact untouched.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    from .config import load_config

    try:
        sections = normalize_sections(args.sections)
    except ValueError as exc:
        parser.error(str(exc))
    config = load_config()
    snapshot = collect_mise(config, timeout=args.timeout, repo=args.repo, sections=sections)
    if args.output is not None:
        write_mise_json(config, snapshot, path=args.output, sections=sections)
    elif not args.no_write and sections is None:
        # A scoped run is an inspection slice; never overwrite the unified
        # full snapshot with it unless the caller named an explicit path.
        write_mise_json(config, snapshot)

    if args.json:
        print(snapshot.to_json(sections=sections))
    else:
        print(format_summary(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
