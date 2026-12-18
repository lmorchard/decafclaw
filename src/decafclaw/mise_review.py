"""Morning mise review — deterministic triage of attention items (#2652).

The ``mise.json`` attention count mixes three kinds of item: agent-doable
work, work needing one operator nod, and noise. A number cannot tell them
apart. This module adds ``decafclaw mise review``: a pure-Python pass, run
as the newsletter schedule's ``pre_script``, that

1. takes a fresh deterministic :class:`~decafclaw.mise.MiseSnapshot`,
2. bins every attention item into ACT / STAGE / ESCALATE / SUPPRESS,
3. acts only where unattended-safe (an explicit allowlist — never ``shell()``),
4. records suppressions in a ledger with evidence-hash expiry, and
5. writes a digest the newsletter reads instead of re-deriving faults from
   raw probes.

A clean morning produces nothing: the digest's bins are empty and the
newsletter omits its Tier-1 section.

Artifacts (all under ``<workspace>/mise-review/``):

- ``latest.json`` — the digest contract: ``generated_at``,
  ``snapshot_generated_at``, ``ledger_version``, and ``bins`` of
  ``{act, stage, escalate, suppress}``, each entry
  ``{section, item_key, summary, evidence, reason}``.
- ``YYYY-MM-DD.json`` — one dated copy per run.
- ``ledger.json`` — suppressions keyed by ``(section, item_key)``; each
  entry ``{evidence_hash, reason, suppressed_at, suppressed_until,
  suppressed_by}``. A suppression lifts when the recomputed
  ``evidence_hash`` for that item changes or the window expires, whichever
  comes first. Operators clear entries with
  ``decafclaw mise review --unsuppress <section>:<item_key>``, never by
  hand-editing the file.
- ``audit.jsonl`` — one appended line per decision.
- ``acted.json`` — ACT-filed issue dedupe state (the filed issue itself
  carries ``ACT_ISSUE_MARKER``).
- ``review-state.json`` — failure-alert dedupe (one ``action_needed``
  status per failure episode, not one per day).

Failure behaviour is fail-open and loud, never a count: a failed review
raises one high-priority notification and exits non-zero; the newsletter's
digest tool then prints ``mise review unavailable (<reason>); Tier 1 shown
untriaged`` and the edition falls back to the probe-driven Tier-1 path.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .mise import FAILED_JOB_ATTENTION_WINDOW_SEC, STATUS_FAULT, MiseSection, MiseSnapshot

if TYPE_CHECKING:
    from .context import Context

log = logging.getLogger(__name__)

#: Directory under the agent workspace holding every review artifact.
REVIEW_DIRNAME = "mise-review"

#: A digest older than this is stale; the newsletter falls back (#2652).
DIGEST_FRESHNESS_SEC = 2 * 3600  # 2 hours

#: Default suppression window after ``suppressed_at``.
DEFAULT_SUPPRESSION_DAYS = 30

#: Version written into ``ledger.json`` and echoed in the digest.
LEDGER_VERSION = 1

#: Text carried by issues filed by an ACT action, so a later run recognises
#: its own work and does not file duplicates.
ACT_ISSUE_MARKER = "[mise-review]"

#: The explicit allowlist of actions an ACT bin may reach. ``shell()`` is
#: deliberately absent — a test proves no ACT path calls it (#2652).
ACT_ACTIONS = ("read", "workspace_write", "file_issue", "notify")

#: Item evidence kinds whose resolution is unattended-safe: tracking and
#: alerting only, no state change. Everything else needing a state change
#: must carry an explicit ``check`` (STAGE) or go to a human (ESCALATE).
ACT_KINDS = frozenset({"probe_fault", "job_error"})

#: A failed review raises one ``action_needed``-priority status; identical
#: failures inside this window do not repeat it.
FAILURE_NOTIFY_WINDOW_SEC = 24 * 3600

#: Bounds for extraction, corroboration, and the human breadcrumb.
_MAX_ITEMS_PER_SECTION = 20
_SUMMARY_MAX_LEN = 160
_BREADCRUMB_MAX_ENTRIES = 10
_BREADCRUMB_ENTRY_MAX_LEN = 200

#: Sections whose attention is tracked work, cadence telemetry, or
#: information — never triage material for the review.
_SKIP_SECTIONS = frozenset({"backlog", "vault_cadence", "temporal"})

#: Sections with structured item lists in ``data``; they contribute their
#: lists and never a generic section-level fallback item.
_KNOWN_LIST_SECTIONS = frozenset({"newsletter", "schedules", "resources", "events"})

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_GRAM_STOPWORDS = frozenset(
    """
    a an and are as at be been being but by can could did does doing done
    during each for from had has have having how into its itself just may
    might more most must no nor not now off once only other our out over
    own same should so some such than that the their them then there these
    they this through to too under until very was we were what when where
    which while will with would you your about above after again all also
    because before below between both few here why any
    """.split()
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _write_json_atomic(path: Path, payload: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _read_json_object(path: Path) -> dict[str, Any]:
    """Lenient JSON-object read: missing or unreadable files yield ``{}``."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def review_dir(config: Any) -> Path:
    """``<workspace>/mise-review`` — every review artifact lives here."""
    return Path(config.workspace_path) / REVIEW_DIRNAME


def digest_path(config: Any) -> Path:
    return review_dir(config) / "latest.json"


def dated_digest_path(config: Any, when: datetime | None = None) -> Path:
    when = when or _now()
    return review_dir(config) / f"{when:%Y-%m-%d}.json"


def ledger_path(config: Any) -> Path:
    return review_dir(config) / "ledger.json"


def audit_path(config: Any) -> Path:
    return review_dir(config) / "audit.jsonl"


def acted_path(config: Any) -> Path:
    return review_dir(config) / "acted.json"


def state_path(config: Any) -> Path:
    return review_dir(config) / "review-state.json"


# ---------------------------------------------------------------------------
# Items, keys, and evidence hashes
# ---------------------------------------------------------------------------


@dataclass
class ReviewItem:
    """One attention item extracted from a snapshot section.

    ``evidence`` carries the item's own identifying fields — never the
    failing task's runtime state, and never timestamps that would churn the
    evidence hash between runs.
    """

    section: str
    item_key: str
    summary: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.section}:{self.item_key}"


@dataclass
class DigestEntry:
    """One digest bin entry — the newsletter's Tier-1 contract."""

    section: str
    item_key: str
    summary: str
    evidence: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class ReviewOutcome:
    """The result of one review run."""

    exit_code: int
    generated_at: str
    snapshot_generated_at: str | None
    bins: dict[str, list[DigestEntry]]
    suppressed_active: int = 0
    failure: str | None = None

    def counts(self) -> dict[str, int]:
        return {name: len(entries) for name, entries in self.bins.items()}

    def breadcrumb(self) -> str:
        counts = self.counts()
        lines = [
            f"mise review {self.generated_at} — act {counts['act']} · stage {counts['stage']} · "
            f"escalate {counts['escalate']} · suppress {counts['suppress']}"
            + (f" ({self.suppressed_active} already suppressed)" if self.suppressed_active else "")
        ]
        shown = 0
        for bin_name in ("escalate", "stage", "act", "suppress"):
            for entry in self.bins[bin_name]:
                if shown >= _BREADCRUMB_MAX_ENTRIES:
                    break
                lines.append(
                    f"  [{bin_name}] {entry.section}:{entry.item_key} — {entry.reason[:_BREADCRUMB_ENTRY_MAX_LEN]}"
                )
                shown += 1
            if shown >= _BREADCRUMB_MAX_ENTRIES:
                break
        return "\n".join(lines)


def item_evidence_hash(evidence: dict[str, Any]) -> str:
    """Stable SHA-256 over an item's evidence fields (canonical JSON)."""
    canonical = json.dumps(evidence, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def item_key_for_text(text: str) -> str:
    """Collision-resistant stable key for a free-text item (tier-1 bullets)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48]
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    return f"{slug}-{digest}" if slug else f"item-{digest}"


def is_staleness_candidate(item: ReviewItem) -> bool:
    """Only newsletter edition echoes can be stale: they quote a past
    edition, so their condition may no longer hold. Items extracted from a
    section's live data are current by construction."""
    return item.evidence.get("kind") == "tier1"


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _cap(items: list[ReviewItem], section_name: str) -> list[ReviewItem]:
    if len(items) <= _MAX_ITEMS_PER_SECTION:
        return items
    log.warning(
        "mise review: %r produced more than %d attention items; truncating", section_name, _MAX_ITEMS_PER_SECTION
    )
    return items[:_MAX_ITEMS_PER_SECTION]


def extract_attention_items(snapshot: MiseSnapshot) -> list[ReviewItem]:
    """Pull triage items out of a snapshot's attention-bearing sections.

    Known section shapes contribute their item lists; a faulted probe or an
    unknown attention-bearing section contributes one section-level item.
    Tracked-work sections (``backlog``), cadence telemetry
    (``vault_cadence``), and information (``temporal``) are skipped — their
    attention is not triage material.
    """
    items: list[ReviewItem] = []
    for section in snapshot.sections:
        produced = _extract_for_section(section)
        items.extend(produced)
        if produced:
            continue
        if section.name in _SKIP_SECTIONS or section.name in _KNOWN_LIST_SECTIONS:
            continue
        if section.status == STATUS_FAULT or section.attention_count > 0:
            kind = "probe_fault" if section.status == STATUS_FAULT else "section_attention"
            items.append(
                ReviewItem(
                    section=section.name,
                    item_key=f"section:{section.name}",
                    summary=(section.summary or f"{section.name} needs attention")[:_SUMMARY_MAX_LEN],
                    evidence={"kind": kind, "error": section.error or ""},
                )
            )
    return items


def _extract_for_section(section: MiseSection) -> list[ReviewItem]:
    if section.attention_count <= 0 and section.status != STATUS_FAULT:
        return []
    data = section.data or {}
    items: list[ReviewItem] = []

    if section.name == "newsletter":
        for entry in data.get("tier1_items") or []:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("item") or "").strip()
            if not text:
                continue
            items.append(
                ReviewItem(
                    section="newsletter",
                    item_key=item_key_for_text(text),
                    summary=text[:_SUMMARY_MAX_LEN],
                    evidence={"kind": "tier1", "text": text},
                )
            )
        for record in data.get("post_newsletter_faults") or []:
            if not isinstance(record, dict):
                continue
            skill = record.get("skill_name") or record.get("conv_id") or "unknown"
            conv_id = record.get("conv_id") or ""
            items.append(
                ReviewItem(
                    section="newsletter",
                    item_key=f"run-fault:{skill}:{conv_id}",
                    summary=f"post-newsletter run fault: {skill}",
                    evidence={
                        "kind": "run_fault",
                        "schedule": skill,
                        "conv_id": conv_id,
                        "has_error": bool(record.get("has_error")),
                        "degraded": bool(record.get("degraded")),
                    },
                )
            )
    elif section.name == "schedules":
        for record in data.get("recent_faults") or []:
            if not isinstance(record, dict):
                continue
            skill = record.get("skill_name") or record.get("conv_id") or "unknown"
            errors = record.get("errors") or []
            error = str(errors[0])[:160] if errors else ""
            summary = f"schedule fault: {skill}" + (f" — {error[:80]}" if error else "")
            items.append(
                ReviewItem(
                    section="schedules",
                    item_key=f"fault:{skill}",
                    summary=summary[:_SUMMARY_MAX_LEN],
                    evidence={"kind": "schedule_fault", "schedule": skill, "error": error},
                )
            )
    elif section.name == "resources":
        window_ms = FAILED_JOB_ATTENTION_WINDOW_SEC * 1000
        for job in data.get("finished_jobs") or []:
            if not isinstance(job, dict) or job.get("status") != "error":
                continue
            if (job.get("finished_ms_ago") or 0) > window_ms:
                continue
            job_id = str(job.get("job_id") or "unknown")
            items.append(
                ReviewItem(
                    section="resources",
                    item_key=f"job:{job_id}",
                    summary=f"background job error: {job_id}",
                    evidence={"kind": "job_error", "job_id": job_id, "command": str(job.get("command") or "")[:120]},
                )
            )
    elif section.name == "events":
        from .event_buffer import ATTENTION_EVENT_TYPES

        for event in data.get("recent_events") or []:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("event_type") or "")
            if event_type not in ATTENTION_EVENT_TYPES:
                continue
            event_id = str(event.get("event_id") or event_type)
            items.append(
                ReviewItem(
                    section="events",
                    item_key=f"event:{event_id}",
                    summary=f"event {event_type}",
                    evidence={"kind": "attention_event", "event_type": event_type, "event_id": event_id},
                )
            )
    elif section.name in _SKIP_SECTIONS:
        return []
    else:
        # Unknown skill-contributed sections keep their raw attention: a
        # fault or attention with no item list becomes one section-level item.
        if section.status == STATUS_FAULT or section.attention_count > 0:
            items.append(
                ReviewItem(
                    section=section.name,
                    item_key=f"section:{section.name}",
                    summary=(section.summary or f"{section.name} needs attention")[:_SUMMARY_MAX_LEN],
                    evidence={
                        "kind": "probe_fault" if section.status == STATUS_FAULT else "section_attention",
                        "error": section.error or "",
                    },
                )
            )
    return _cap(items, section.name)


# ---------------------------------------------------------------------------
# Re-validation (corroboration)
# ---------------------------------------------------------------------------


def _tokens(text: str) -> set[str]:
    return {word for word in _TOKEN_RE.findall(text.lower()) if len(word) >= 4 and word not in _GRAM_STOPWORDS}


def _data_strings(value: Any, out: list[str], budget: list[int]) -> None:
    """Collect string values from a section's data payload, bounded."""
    if budget[0] <= 0 or len(out) >= 300:
        return
    if isinstance(value, str):
        out.append(value[:300])
        budget[0] -= 1
    elif isinstance(value, dict):
        for item in value.values():
            _data_strings(item, out, budget)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _data_strings(item, out, budget)


def _section_reports(section: MiseSection, tokens: set[str]) -> bool:
    parts = [section.summary or "", section.error or "", " ".join(section.pointers or [])]
    strings: list[str] = []
    _data_strings(section.data, strings, [2000])
    parts.extend(strings)
    haystack_tokens = _tokens("\n".join(parts))
    # Two shared distinctive tokens: permissive on purpose. A false
    # corroboration only over-reports (today's behaviour); a false
    # suppression would silence a real item for the window.
    return len(tokens & haystack_tokens) >= 2


def snapshot_corroborates(item: ReviewItem, snapshot: MiseSnapshot) -> bool:
    """Does any section besides the item's own still report its condition?

    Edition echoes (``newsletter`` tier-1 bullets) cannot corroborate
    themselves — an edition is a historical document, not live evidence.
    Non-tier-1 items are corroborated by construction: they were extracted
    from the fresh snapshot's own live data.
    """
    if not is_staleness_candidate(item):
        return True
    tokens = _tokens(str(item.evidence.get("text") or ""))
    if not tokens:
        # Degenerate text: err toward reporting, never toward silence.
        return True
    for section in snapshot.sections:
        if section.name == "newsletter":
            continue
        if _section_reports(section, tokens):
            return True
    return False


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


def load_ledger(path: Path) -> dict[str, Any]:
    """Load ``ledger.json``; an unreadable or corrupt ledger starts empty
    with a logged warning (fail-open, never a crash)."""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": LEDGER_VERSION, "entries": {}}
    except (OSError, ValueError) as exc:
        log.warning("mise review: ledger %s unreadable (%s); starting empty", path, exc)
        return {"version": LEDGER_VERSION, "entries": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), dict):
        log.warning("mise review: ledger %s malformed; starting empty", path)
        return {"version": LEDGER_VERSION, "entries": {}}
    payload.setdefault("version", LEDGER_VERSION)
    return payload


def save_ledger(path: Path, ledger: dict[str, Any]) -> None:
    _write_json_atomic(path, ledger)


def _entry_expired(entry: dict[str, Any], now: datetime) -> bool:
    until = _parse_iso(entry.get("suppressed_until"))
    if until is None:
        return True
    return now >= until


def unsuppress(config: Any, spec: str) -> tuple[bool, str]:
    """Clear one ledger entry, ``<section>:<item_key>``. The operator never
    hand-edits ``ledger.json``; this is the only sanctioned clear path."""
    if ":" not in spec:
        return False, f"[error: --unsuppress expects SECTION:ITEM_KEY, got {spec!r}]"
    section, item_key = spec.rsplit(":", 1)
    section, item_key = section.strip(), item_key.strip()
    if not section or not item_key:
        return False, f"[error: --unsuppress expects SECTION:ITEM_KEY, got {spec!r}]"
    path = ledger_path(config)
    ledger = load_ledger(path)
    entries = ledger.setdefault("entries", {})
    key = f"{section}:{item_key}"
    if key not in entries:
        return False, f"[error: no ledger entry for {key}]"
    del entries[key]
    save_ledger(path, ledger)
    _append_audit(config, [_audit_row("unsuppress", section=section, item_key=item_key, reason="cleared by operator")])
    return True, f"cleared suppression {key}"


def _audit_row(
    decision: str,
    *,
    item: ReviewItem | None = None,
    section: str = "",
    item_key: str = "",
    evidence_hash: str = "",
    reason: str = "",
) -> dict[str, Any]:
    if item is not None:
        section, item_key = item.section, item.item_key
        evidence_hash = item_evidence_hash(item.evidence)
    return {
        "at": _now().isoformat(),
        "decision": decision,
        "section": section,
        "item_key": item_key,
        "evidence_hash": evidence_hash,
        "reason": reason,
    }


def _append_audit(config: Any, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path = audit_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, default=str) + "\n")


# ---------------------------------------------------------------------------
# ACT actions
# ---------------------------------------------------------------------------


class DefaultActActor:
    """The default ACT executor: only allowlisted actions — issue filing
    (via ``gh``, never ``shell()``) and notification emission.

    Raises on any action failure so the caller can re-bin the item STAGE
    with the failure attached instead of dropping it.
    """

    def __init__(self, config: Any) -> None:
        self.config = config

    def already_acted(self, item_key: str) -> bool:
        state = _read_json_object(acted_path(self.config))
        return item_key in (state.get("acted") or {})

    async def __call__(self, item: ReviewItem) -> None:
        from .notifications import notify

        repo = str(getattr(getattr(self.config, "mise", None), "issue_repo", "") or "").strip()
        issue_url: str | None = None
        if repo and not self.already_acted(item.item_key):
            issue_url = await asyncio.to_thread(_gh_issue_create, repo, item)

        await notify(
            self.config,
            category="agent",
            title=f"mise review ACT: {item.summary[:80]}",
            body=(
                f"Binned ACT by `decafclaw mise review`.\nItem: {item.key}\n"
                f"Evidence: {json.dumps(item.evidence, default=str)}\n"
                + (f"Issue: {issue_url}\n" if issue_url else "Issue filing skipped: no repo configured.\n")
            ),
            priority="high",
        )

        if repo:
            state = _read_json_object(acted_path(self.config))
            acted = state.setdefault("acted", {})
            acted[item.item_key] = {"filed_at": _now().isoformat(), "issue": issue_url}
            _write_json_atomic(acted_path(self.config), state)


def _gh_issue_create(repo: str, item: ReviewItem) -> str:
    """File a tracking issue through ``gh`` (subprocess list-args — no
    shell). Returns the issue URL line ``gh`` printed."""
    title = f"{ACT_ISSUE_MARKER} {item.summary[:100]}"
    body = (
        f"Filed automatically by `decafclaw mise review` (#2652).\n\n"
        f"Item: `{item.key}`\nEvidence: {json.dumps(item.evidence, default=str)}\n\n"
        f"Duplicate marker: {ACT_ISSUE_MARKER} — a later review run recognises "
        f"this issue and will not file the same item twice."
    )
    proc = subprocess.run(
        ["gh", "issue", "create", "--repo", repo, "--title", title, "--body", body],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:200] or f"exit {proc.returncode}"
        raise RuntimeError(f"gh issue create failed: {detail}")
    return (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------


async def handle_failure(config: Any, reason: str, *, now: datetime | None = None) -> None:
    """Raise one ``action_needed``-priority status for a failed review.

    Identical failures inside :data:`FAILURE_NOTIFY_WINDOW_SEC` do not
    repeat the alert — one status per failure episode, not one per day.
    """
    from .notifications import notify

    now = now or _now()
    path = state_path(config)
    state = _read_json_object(path)
    last_reason = state.get("last_failure_reason")
    last_at = _parse_iso(state.get("last_failure_at"))
    if last_reason == reason and last_at is not None and (now - last_at).total_seconds() < FAILURE_NOTIFY_WINDOW_SEC:
        log.info("mise review: failure %r reported recently; not re-notifying", reason)
        return
    try:
        await notify(
            config,
            category="agent",
            title="mise review failed",
            body=f"mise review failed: {reason}",
            priority="high",
        )
    except Exception as exc:  # noqa: BLE001 - the alert path must not mask the failure
        log.warning("mise review: failed to notify about review failure: %s", exc)
    _write_json_atomic(path, {"last_failure_at": now.isoformat(), "last_failure_reason": reason})


# ---------------------------------------------------------------------------
# The review pass
# ---------------------------------------------------------------------------


async def collect_snapshot(ctx: "Context", sections: Any = None) -> MiseSnapshot:
    """Fresh deterministic collection. A separate seam so tests can inject
    fixture snapshots without touching the registry."""
    from .mise import default_registry

    return await default_registry().collect(ctx, sections=sections)


ActFn = Callable[[ReviewItem], Awaitable[None]]


async def run_review(
    config: Any,
    *,
    snapshot: MiseSnapshot,
    actor: ActFn | None = None,
    now: datetime | None = None,
    act_enabled: bool = True,
) -> ReviewOutcome:
    """Bin every attention item, act where allowlisted, record suppressions,
    and write the digest. Pure Python: no LLM calls, no network beyond the
    ACT ``gh`` subprocess (which fails closed into STAGE)."""
    now = now or _now()
    rdir = review_dir(config)
    rdir.mkdir(parents=True, exist_ok=True)

    ledger = load_ledger(ledger_path(config))
    entries: dict[str, Any] = ledger.setdefault("entries", {})
    if actor is None and act_enabled:
        actor = DefaultActActor(config)

    items = extract_attention_items(snapshot)
    bins: dict[str, list[DigestEntry]] = {"act": [], "stage": [], "escalate": [], "suppress": []}
    audit_rows: list[dict[str, Any]] = []
    suppressed_active = 0

    for item in items:
        evidence_hash = item_evidence_hash(item.evidence)
        entry = entries.get(item.key)
        if entry and entry.get("evidence_hash") == evidence_hash and not _entry_expired(entry, now):
            suppressed_active += 1
            audit_rows.append(_audit_row("skip_suppressed", item=item, reason="suppression still active"))
            continue

        if is_staleness_candidate(item) and not snapshot_corroborates(item, snapshot):
            note = ""
            if entry:
                note = (
                    " (window expired — re-validated)"
                    if entry.get("evidence_hash") == evidence_hash
                    else " (evidence changed — re-validated)"
                )
            reason = (
                f"revalidation: condition no longer reported by the fresh snapshot{note} "
                f"(snapshot {snapshot.generated_at})"
            )
            entries[item.key] = {
                "evidence_hash": evidence_hash,
                "reason": reason,
                "suppressed_at": now.isoformat(),
                "suppressed_until": (now + timedelta(days=DEFAULT_SUPPRESSION_DAYS)).isoformat(),
                "suppressed_by": "mise-review",
            }
            bins["suppress"].append(
                DigestEntry(
                    section=item.section,
                    item_key=item.item_key,
                    summary=item.summary,
                    evidence=item.evidence,
                    reason=reason,
                )
            )
            audit_rows.append(_audit_row("suppress", item=item, evidence_hash=evidence_hash, reason=reason))
            continue

        if "check" in item.evidence:
            bins["stage"].append(
                DigestEntry(
                    section=item.section,
                    item_key=item.item_key,
                    summary=item.summary,
                    evidence=item.evidence,
                    reason="state-changing check staged for the operator dispatch surface (#2515)",
                )
            )
            audit_rows.append(_audit_row("stage", item=item, evidence_hash=evidence_hash, reason="check staged"))
            continue

        if item.evidence.get("kind") in ACT_KINDS:
            if not act_enabled:
                bins["act"].append(
                    DigestEntry(
                        section=item.section,
                        item_key=item.item_key,
                        summary=item.summary,
                        evidence=item.evidence,
                        reason="dry-run (--no-act): action not executed",
                    )
                )
                audit_rows.append(_audit_row("act", item=item, evidence_hash=evidence_hash, reason="dry-run"))
                continue
            already = getattr(actor, "already_acted", None)
            if callable(already) and already(item.item_key):
                bins["act"].append(
                    DigestEntry(
                        section=item.section,
                        item_key=item.item_key,
                        summary=item.summary,
                        evidence=item.evidence,
                        reason=f"already acted — {ACT_ISSUE_MARKER} duplicate marker present",
                    )
                )
                audit_rows.append(
                    _audit_row("act_skipped", item=item, evidence_hash=evidence_hash, reason="already filed")
                )
                continue
            try:
                await actor(item)
                bins["act"].append(
                    DigestEntry(
                        section=item.section,
                        item_key=item.item_key,
                        summary=item.summary,
                        evidence=item.evidence,
                        reason="acted via allowlist (notify + issue-file)",
                    )
                )
                audit_rows.append(_audit_row("act", item=item, evidence_hash=evidence_hash, reason="executed"))
            except Exception as exc:  # noqa: BLE001 - a failed ACT re-bins, never drops
                evidence = dict(item.evidence)
                evidence["act_failure"] = str(exc)[:300]
                bins["stage"].append(
                    DigestEntry(
                        section=item.section,
                        item_key=item.item_key,
                        summary=item.summary,
                        evidence=evidence,
                        reason=f"ACT failed, re-binned STAGE: {exc}",
                    )
                )
                audit_rows.append(_audit_row("rebin_stage", item=item, evidence_hash=evidence_hash, reason=str(exc)))
            continue

        bins["escalate"].append(
            DigestEntry(
                section=item.section,
                item_key=item.item_key,
                summary=item.summary,
                evidence=item.evidence,
                reason="needs human judgement",
            )
        )
        audit_rows.append(_audit_row("escalate", item=item, evidence_hash=evidence_hash, reason="human judgement"))

    save_ledger(ledger_path(config), ledger)
    digest_payload = {
        "generated_at": now.isoformat(),
        "snapshot_generated_at": snapshot.generated_at,
        "ledger_version": ledger.get("version", LEDGER_VERSION),
        "bins": {name: [entry.to_dict() for entry in entries_list] for name, entries_list in bins.items()},
    }
    _write_json_atomic(digest_path(config), digest_payload)
    _write_json_atomic(dated_digest_path(config, now), digest_payload)
    _append_audit(config, audit_rows)

    return ReviewOutcome(
        exit_code=0,
        generated_at=now.isoformat(),
        snapshot_generated_at=snapshot.generated_at,
        bins=bins,
        suppressed_active=suppressed_active,
    )


# ---------------------------------------------------------------------------
# Digest reading (the newsletter tool's side of the contract)
# ---------------------------------------------------------------------------


@dataclass
class DigestRead:
    """The result of reading ``latest.json`` for the newsletter."""

    available: bool
    reason: str = ""
    generated_at: str | None = None
    snapshot_generated_at: str | None = None
    ledger_version: int | None = None
    bins: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _humanize_seconds(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)}s"
    if seconds < 90 * 60:
        return f"{int(seconds // 60)}m"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def read_latest_digest(
    config: Any, *, now: datetime | None = None, max_age_sec: float = DIGEST_FRESHNESS_SEC
) -> DigestRead:
    """Read the digest for the newsletter, applying the freshness bound.

    Missing, stale (> ``max_age_sec``), or corrupt digests return
    ``available=False`` with a short reason — the newsletter prints
    ``mise review unavailable (<reason>); Tier 1 shown untriaged`` and uses
    the probe-driven Tier-1 path. Never a count.
    """
    now = now or _now()
    path = digest_path(config)
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return DigestRead(False, reason="no digest found")
    except (OSError, ValueError):
        return DigestRead(False, reason="digest unreadable")
    if not isinstance(payload, dict):
        return DigestRead(False, reason="digest unreadable")
    bins = payload.get("bins")
    if not isinstance(bins, dict):
        return DigestRead(False, reason="digest unreadable")
    generated_at = payload.get("generated_at")
    generated = _parse_iso(generated_at if isinstance(generated_at, str) else None)
    if generated is None:
        return DigestRead(False, reason="digest unreadable")
    age = (now - generated).total_seconds()
    if age > max_age_sec:
        return DigestRead(False, reason=f"digest stale ({_humanize_seconds(age)} old)")
    normalized = {
        name: bins.get(name) if isinstance(bins.get(name), list) else []
        for name in ("act", "stage", "escalate", "suppress")
    }
    return DigestRead(
        True,
        generated_at=generated_at if isinstance(generated_at, str) else None,
        snapshot_generated_at=payload.get("snapshot_generated_at"),
        ledger_version=payload.get("ledger_version"),
        bins=normalized,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def review_main(args: Any = None) -> int:
    """CLI entry for ``decafclaw mise review`` (and the pre_script wrapper).

    ``args`` is the parsed ``decafclaw mise`` namespace; ``None`` selects
    wrapper defaults (full collection, ACT enabled). Returns the process
    exit status: non-zero when the review failed.
    """
    from .config import load_config
    from .context import Context
    from .events import EventBus
    from .skills import discover_skills

    if args is None:
        args = SimpleNamespace(section=None, unsuppress=None, no_act=False)

    config = load_config()
    if not getattr(config, "discovered_skills", None):
        config.discovered_skills = discover_skills(config)

    unsuppress_spec = getattr(args, "unsuppress", None)
    if unsuppress_spec:
        ok, message = unsuppress(config, unsuppress_spec)
        print(message)
        return 0 if ok else 1

    ctx = Context(config=config, event_bus=EventBus())
    now = _now()

    async def _run() -> ReviewOutcome:
        snapshot = await collect_snapshot(ctx, sections=getattr(args, "section", None))
        # run_review stamps its own now (after collection) so the digest's
        # generated_at reflects when the review actually produced it.
        return await run_review(
            config,
            snapshot=snapshot,
            act_enabled=not getattr(args, "no_act", False),
        )

    try:
        outcome = asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001 - fail loud, never silent
        reason = f"{type(exc).__name__}: {exc}"
        log.warning("mise review failed: %s", reason)
        asyncio.run(handle_failure(config, reason, now=now))
        print(f"mise review failed: {reason}")
        return 1

    print(outcome.breadcrumb())
    return outcome.exit_code


def review_entrypoint() -> int:
    """The pre_script wrapper's entry point: fresh collection, review,
    breadcrumb on stdout, exit status for the runner."""
    return review_main(None)


if __name__ == "__main__":  # pragma: no cover - module CLI convenience
    raise SystemExit(review_entrypoint())
