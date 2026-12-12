#!/usr/bin/env python3
"""External DecafClaw deploy runner (#1647).

Stops the service, takes a quiesced backup, fast-forwards to the target
commit, syncs dependencies, starts the service, verifies ``/health``, and
rolls back on failure. This program runs **outside** the agent process and
MUST NOT import the ``decafclaw`` runtime package: a broken deploy must not
take the rollback logic down with it.

Deploy steps::

    1  lock (flock)                 refuse if another run holds it
    2  read state                   last_good / quarantined / last_attempt
    3  fetch + resolve candidate    git rev-parse <ref>
    4  guard                        ahead of HEAD, not quarantined, and no
                                    unacknowledged Deploy-Action: manual trailers
    5  pre-deploy health            no answer => refuse to deploy
    6  wait for idle                poll /health busy state, bounded
    7  backup                       abort if it fails, before stopping
    8  record attempt
    9  stop                         systemctl --user stop
    10 pull                         git merge --ff-only <sha>
    11 sync                         uv sync
       pre-start hooks              declared hooks run here, in order; the
                                    first non-zero exit aborts to rollback
    12 start                        systemctl --user start --no-block
    13 verify                       commit, status, MCP set and tool count
       post-start hooks             declared hooks run here, in order; the
                                    first non-zero exit is recorded, not rolled back
    14 success                      last_good = sha
       failure                      rollback, quarantine after N attempts

The timeout asymmetry is deliberate and expressed as separate code paths:
no answer *before* a deploy refuses to deploy; no answer *after* a deploy
rolls back. Inverting them produces either a rollback loop or a silently
dead service.

Hooks (``--hooks-manifest``, #1984) are per-repo declared commands in two
slots. Each entry declares ``when`` (``pre-start`` or ``post-start``) and must
sit in the slot matching that declaration; a mismatch is rejected before any
deploy step runs. Pre-start hooks (migrations, schema changes) run between
``uv sync`` and start, so a failure takes the existing rollback path to
``last_good``. Post-start hooks (reindex, cache warm, smoke tests) run after
``/health`` verification succeeds and before ``last_good`` updates; a failure
there must not roll back -- the service is already healthy and serving, so
rolling back would convert a partial success into an outage. It is recorded and
reported instead. Idempotency is the hook author's contract: a rolled-back
deploy re-runs pre-start hooks on the next attempt, so the runner documents
it rather than tries to prove it.

Exit codes::

    0  success, already at the candidate, or nothing to do
    1  usage or configuration error
    2  refused before stopping the service (guard, health, backup)
    3  deploy failed and the rollback succeeded
    4  deploy failed and the rollback also failed (service left for a human)
    5  blocked (another run holds the lock, or the SHA is quarantined)

A child command that outlives its watchdog is abandoned with exit code 124
(``COMMAND_TIMEOUT_EXIT``). The runner treats that as a failure and keeps going
rather than blocking on a process wedged in a hard NFS mount; see
``_run_command`` for why ``subprocess.run(timeout=...)`` cannot do this.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("decafclaw-deploy")

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_REFUSED = 2
EXIT_ROLLED_BACK = 3
EXIT_ROLLBACK_FAILED = 4
EXIT_BLOCKED = 5
# A child command outlived its watchdog and was abandoned. Distinct from a normal
# nonzero exit so an operator can tell "the command failed" from "we gave up on a
# command that may still be wedged in a hard NFS mount".
COMMAND_TIMEOUT_EXIT = 124

DEFAULT_MAX_ATTEMPTS = 2


# -- Results -----------------------------------------------------------------


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class GuardResult:
    action: str  # "deploy" | "already" | "refuse" | "blocked"
    reason: str = ""
    candidate: str = ""
    head: str = ""
    manual_required: bool = False


@dataclass
class VerifyResult:
    ok: bool
    reason: str = ""
    health: dict | None = None


# -- Hooks -------------------------------------------------------------------


@dataclass
class DeployHook:
    """A single command declared in a deploy hook manifest.

    ``when`` is the hook's explicit identity. ``pre-start`` hooks must run
    after ``uv sync`` and before ``systemctl start`` (migrations, schema
    changes); ``post-start`` hooks run after ``/health`` verification succeeds
    (reindex, cache warm, smoke tests). The manifest slot an entry sits in
    must match ``when``; a mismatch is rejected at load time, not silently
    relocated. Idempotency is the hook author's contract: a rolled-back deploy
    re-runs pre-start hooks on the next attempt.
    """

    name: str
    when: str
    command: str


HOOK_SLOTS = {"pre-start": "pre_start", "post-start": "post_start"}

# Hook commands may reference deploy facts through ``{{name}}`` placeholders.
# The runner substitutes them at execution time so a static manifest can carry
# per-deploy facts (e.g. the commit range for a post-deploy health-watch
# trigger, #2334) without the runner knowing what the hooks do. Unknown
# placeholder names are a manifest error, rejected at load time.
HOOK_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")
HOOK_KNOWN_PLACEHOLDERS = ("prev_sha", "new_sha", "deployed_at")


def _validate_hook_placeholders(command: str, where: str) -> None:
    for name in HOOK_PLACEHOLDER_RE.findall(command):
        if name not in HOOK_KNOWN_PLACEHOLDERS:
            known = ", ".join(f"{{{{{p}}}}}" for p in HOOK_KNOWN_PLACEHOLDERS)
            raise HookManifestError(
                f"hook manifest {where} uses unknown placeholder {{{{{name}}}}}; known placeholders: {known}"
            )


def _substitute_hook_placeholders(command: str, facts: dict[str, str]) -> str:
    def repl(match: re.Match) -> str:
        name = match.group(1) or ""
        # Unknown names were rejected at load time; anything missing from
        # ``facts`` stays literal so a manual hook invocation degrades visibly.
        return facts[name] if name in facts else match.group(0)

    return HOOK_PLACEHOLDER_RE.sub(repl, command)


class HookManifestError(Exception):
    """The deploy hook manifest exists but cannot be trusted."""


def load_hooks(path: Path) -> tuple[list[DeployHook], list[DeployHook]]:
    """Load and validate a hook manifest, returning ``(pre_start, post_start)``.

    Each slot lists hooks in execution order. Every entry declares ``when``
    and must sit in the slot matching that declaration: a ``post-start`` hook
    listed under ``pre_start`` is rejected here, before any deploy step runs,
    rather than silently executing in the wrong slot. An unreadable or
    mis-slotted manifest is a configuration error, so the run refuses instead
    of deploying with hooks quietly skipped.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise HookManifestError(f"hook manifest not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise HookManifestError(f"cannot read hook manifest {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise HookManifestError(f"hook manifest {path} is not a JSON object")
    unknown = sorted(set(raw) - set(HOOK_SLOTS.values()))
    if unknown:
        raise HookManifestError(
            f"hook manifest {path} has unknown top-level key(s): {', '.join(unknown)}; "
            f"expected only {', '.join(sorted(HOOK_SLOTS.values()))}"
        )

    def parse(slot: str, when: str) -> list[DeployHook]:
        entries = raw.get(slot) or []
        if not isinstance(entries, list):
            raise HookManifestError(f"hook manifest {path} {slot!r} is not a list")
        hooks: list[DeployHook] = []
        for index, entry in enumerate(entries):
            where = f"{path} {slot}[{index}]"
            if not isinstance(entry, dict):
                raise HookManifestError(f"hook manifest {where} is not an object")
            command = str(entry.get("command") or "").strip()
            if not command:
                raise HookManifestError(f"hook manifest {where} declares no command")
            _validate_hook_placeholders(command, where)
            declared = entry.get("when")
            if not isinstance(declared, str) or not declared.strip():
                raise HookManifestError(f"hook manifest {where} ({command!r}) declares no 'when' slot")
            if declared != when:
                raise HookManifestError(
                    f"hook manifest {where} ({command!r}) declares when={declared!r}, not {when!r}; "
                    "a hook must sit in the slot matching its declared kind"
                )
            name = str(entry.get("name") or "").strip() or command
            hooks.append(DeployHook(name=name, when=when, command=command))
        return hooks

    return parse(HOOK_SLOTS["pre-start"], "pre-start"), parse(HOOK_SLOTS["post-start"], "post-start")


# -- State -------------------------------------------------------------------


class StateError(Exception):
    """The deploy state file exists but cannot be trusted."""


@dataclass
class DeployState:
    """Durable deploy state.

    ``last_good`` is the last commit that passed the health gate and is the
    rollback target. ``quarantined`` maps a SHA to why it is refused, so a
    broken commit is not retried forever. ``last_attempt`` records the
    current candidate and its consecutive failure count. ``first_seen`` and
    ``deferral_notified`` implement the poll policy's starvation bound: a
    candidate that is busy for too long is surfaced once, not silently
    skipped forever.
    """

    last_good: str = ""
    quarantined: dict[str, dict] = field(default_factory=dict)
    last_attempt: dict | None = None
    first_seen: dict[str, str] = field(default_factory=dict)
    deferral_notified: dict[str, str] = field(default_factory=dict)
    manual_notified: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "DeployState":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as exc:
            raise StateError(f"cannot read deploy state {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise StateError(f"deploy state {path} is not a JSON object")
        quarantined = raw.get("quarantined")
        if not isinstance(quarantined, dict):
            quarantined = {}
        last_attempt = raw.get("last_attempt")
        if not isinstance(last_attempt, dict):
            last_attempt = None
        first_seen = raw.get("first_seen")
        if not isinstance(first_seen, dict):
            first_seen = {}
        deferral_notified = raw.get("deferral_notified")
        if not isinstance(deferral_notified, dict):
            deferral_notified = {}
        manual_notified = raw.get("manual_notified")
        if not isinstance(manual_notified, dict):
            manual_notified = {}
        return cls(
            last_good=str(raw.get("last_good") or ""),
            quarantined=dict(quarantined),
            last_attempt=last_attempt,
            first_seen={str(k): str(v) for k, v in first_seen.items()},
            deferral_notified={str(k): str(v) for k, v in deferral_notified.items()},
            manual_notified={str(k): str(v) for k, v in manual_notified.items()},
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)


# -- Configuration -----------------------------------------------------------


@dataclass
class RunnerConfig:
    repo_dir: Path
    service: str = "decafclaw"
    candidate_ref: str = "origin/production"
    state_file: Path = Path.home() / ".local/state/decafclaw-deploy/state.json"
    lock_file: Path = Path.home() / ".local/state/decafclaw-deploy/deploy.lock"
    health_url: str = "http://127.0.0.1:18880/health"
    backup_cmd: list[str] | None = None
    notify_file: Path | None = None
    hooks_manifest: Path | None = None
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    idle_timeout: float = 300.0
    verify_timeout: float = 90.0
    poll_interval: float = 3.0
    allow_no_backup: bool = False
    defer_busy: bool = False
    deferral_cap_hours: float = 6.0
    ack_manual: bool = False


# -- Default adapters --------------------------------------------------------


# Every command the runner shells out to can block on a `hard` NFS mount. Such a
# process sits in uninterruptible sleep: SIGTERM, SIGINT and even SIGKILL are
# deferred until the syscall returns, so `kill` cannot end it. That is what froze
# the host on 2026-11-26 -- no CPU, no memory, and no way to stop it.
#
# `subprocess.run(timeout=...)` does NOT help here, which is a trap worth naming:
# on expiry it calls `kill()` and then `wait()`, and that `wait()` blocks forever
# on a D-state child. It presents a bound that does not exist.
#
# What works is never blocking on the child at all. The command runs in its own
# process group; on expiry we signal the group, then stop waiting and report a
# distinguishable result. A wedged child may outlive us, but the runner records a
# failure and moves on instead of holding the deploy lock forever.
#
# 1800s is set from measurement, not taste: this host's data home is ~16 GB and
# gzip on it runs ~25 MB/s single-threaded (200 MB in 8s), so a full pre-deploy
# backup legitimately takes ~11 minutes. A tighter bound would start killing real
# backups and turning healthy deploys into refusals.
DEFAULT_COMMAND_TIMEOUT_SEC = 1800.0


def _command_timeout() -> float | None:
    """Resolve the per-command watchdog from the environment.

    ``0`` (or a negative value) disables it, for an operator debugging by hand.
    """
    raw = os.environ.get("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "")
    if not raw.strip():
        return DEFAULT_COMMAND_TIMEOUT_SEC
    try:
        value = float(raw)
    except ValueError:
        log.warning(
            "ignoring DECAFCLAW_DEPLOY_COMMAND_TIMEOUT=%r (not a number); using %ss",
            raw,
            DEFAULT_COMMAND_TIMEOUT_SEC,
        )
        return DEFAULT_COMMAND_TIMEOUT_SEC
    return value if value > 0 else None


def _run_command(cmd: list[str], cwd: Path | None = None) -> CommandResult:
    env = os.environ.copy()
    env["PATH"] = f"{Path.home()}/.local/bin:{env.get('PATH', '')}"
    timeout = _command_timeout()

    if timeout is None:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)

    # start_new_session puts the child in its own process group so the whole
    # tree can be signalled at once.
    child = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Signal the group, then do NOT wait. Waiting is the trap described above.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        message = f"command exceeded the {timeout:.0f}s watchdog and was abandoned: {' '.join(cmd)}"
        log.error(message)
        # Do NOT read the child's pipes here. A wedged child still holds them
        # open, so read() would block exactly like the wait() we just avoided.
        return CommandResult(COMMAND_TIMEOUT_EXIT, "", message)
    finally:
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    return CommandResult(child.returncode, stdout, stderr)


def _fetch_health(url: str, timeout: float = 10.0) -> dict | None:
    """GET a health payload. A 503 body is still an answer, not a failure."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except OSError:
            return None
    except (OSError, ValueError):
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _write_notification(path: Path | None, *, title: str, body: str, priority: str = "normal") -> None:
    """Append a deploy record to the notification inbox, fail-open.

    Mirrors the record shape in docs/behavior/notifications.md without importing the
    runtime package.
    """
    if path is None:
        return
    record = {
        "id": uuid.uuid4().hex[:12],
        "timestamp": _now_iso(),
        "category": "deploy",
        "title": title,
        "priority": priority,
        "body": body,
        "link": None,
        "conv_id": None,
        "attended": False,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("Could not write deploy notification to %s: %s", path, exc)


# -- Runner ------------------------------------------------------------------


class DeployRunner:
    def __init__(
        self,
        config: RunnerConfig,
        *,
        run: Callable[[list[str], Path | None], CommandResult] | None = None,
        health: Callable[[], dict | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        notify: Callable[..., None] | None = None,
    ) -> None:
        self.config = config
        self._run = run or _run_command
        self._health = health or (lambda: _fetch_health(config.health_url))
        self._sleep = sleep
        self._clock = clock
        self._notify = notify or (lambda **kwargs: _write_notification(config.notify_file, **kwargs))

    # -- command helpers ----------------------------------------------------

    def _git(self, *args: str) -> CommandResult:
        return self._run(["git", *args], self.config.repo_dir)

    def _systemctl(self, *args: str) -> CommandResult:
        return self._run(["systemctl", "--user", *args, self.config.service], None)

    def _uv_sync(self) -> CommandResult:
        return self._run(["uv", "sync"], self.config.repo_dir)

    def _say(self, message: str) -> None:
        log.info("%s", message)

    def _notify_outcome(self, *, title: str, body: str, priority: str = "normal") -> None:
        try:
            self._notify(title=title, body=body, priority=priority)
        except Exception:  # notification is fail-open
            log.warning("Deploy notification failed", exc_info=True)

    # -- lock ---------------------------------------------------------------

    def acquire_lock(self):
        self.config.lock_file.parent.mkdir(parents=True, exist_ok=True)
        handle = self.config.lock_file.open("a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return None
        return handle

    # -- guard --------------------------------------------------------------

    def guard(self, state: DeployState, candidate: str, head: str) -> GuardResult:
        if not candidate or not head:
            return GuardResult("refuse", "could not resolve candidate or HEAD", candidate, head)
        if candidate == head:
            return GuardResult("already", "HEAD is already the candidate", candidate, head)
        quarantine = state.quarantined.get(candidate)
        if isinstance(quarantine, dict):
            reason = quarantine.get("reason") or "quarantined"
            return GuardResult("blocked", f"{candidate[:12]} is quarantined: {reason}", candidate, head)
        if quarantine:
            return GuardResult("blocked", f"{candidate[:12]} is quarantined", candidate, head)
        attempt = state.last_attempt or {}
        attempts = int(attempt.get("attempts") or 0)
        if attempt.get("sha") == candidate and attempts >= self.config.max_attempts:
            return GuardResult(
                "blocked",
                f"{candidate[:12]} failed {attempts} time(s); not retrying",
                candidate,
                head,
            )
        ancestor = self._git("merge-base", "--is-ancestor", head, candidate)
        if ancestor.returncode != 0:
            return GuardResult(
                "refuse",
                f"{candidate[:12]} is not ahead of HEAD {head[:12]}",
                candidate,
                head,
            )
        if not self.config.ack_manual:
            manual_reason = self._check_manual_action(candidate, head)
            if manual_reason:
                return GuardResult(
                    "blocked",
                    f"{candidate[:12]} requires manual intervention: {manual_reason}",
                    candidate,
                    head,
                    manual_required=True,
                )
        return GuardResult("deploy", "", candidate, head)

    def _check_manual_action(self, candidate: str, head: str) -> str:
        """Check if any commit in head..candidate requires manual deployment."""
        trailers = self._git(
            "log",
            f"{head}..{candidate}",
            "--format=%(trailers:key=Deploy-Action,valueonly=true)",
        )
        if "manual" in trailers.stdout.lower():
            notes = self._git(
                "log",
                f"{head}..{candidate}",
                "--format=%(trailers:key=Deploy-Note,valueonly=true)",
            ).stdout.strip()
            # Clean up empty lines
            non_empty_notes = [line.strip() for line in notes.splitlines() if line.strip()]
            if non_empty_notes:
                return "; ".join(non_empty_notes)
            return "Deploy-Action: manual trailer set (check CHANGELOG.md)"
        return ""

    # -- health -------------------------------------------------------------

    def wait_for_idle(self) -> tuple[dict | None, str, bool]:
        """Check pre-deploy health and wait or defer on a busy turn.

        Returns ``(payload, reason, deferred)``. ``deferred`` means a busy
        turn skipped this tick under ``--defer-busy`` (the timer retries).
        A ``None`` payload with ``deferred=False`` is the *pre-deploy*
        no-answer path: refuse rather than change code on an unknown state.
        """
        if self.config.defer_busy:
            payload = self._health()
            if payload is None:
                return None, "no answer before deploy; refusing to change code on an unknown state", False
            busy = payload.get("busy") or {}
            if busy.get("active"):
                names = ", ".join(busy.get("conversations") or []) or "unknown"
                return None, f"conversation busy: {names}", True
            return payload, "", False

        deadline = self._clock() + self.config.idle_timeout
        while True:
            payload = self._health()
            if payload is None:
                return None, "no answer before deploy; refusing to change code on an unknown state", False
            busy = payload.get("busy") or {}
            if not busy.get("active"):
                return payload, "", False
            if self._clock() >= deadline:
                names = ", ".join(busy.get("conversations") or []) or "unknown"
                return None, f"conversations still busy after {self.config.idle_timeout:.0f}s: {names}", False
            self._sleep(self.config.poll_interval)

    def verify(self, expected_commit: str, baseline: dict | None, *, require_commit: bool) -> VerifyResult:
        """Poll post-deploy health until the new code is serving.

        A ``None`` answer here is the *post-deploy* no-answer path: the caller
        rolls back. ``require_commit`` is true for the forward deploy; a
        rollback target that predates the commit field may answer without it.

        ``baseline`` is the pre-stop health payload used for the MCP regression
        comparison. Pass ``None`` to skip that comparison entirely — a rollback
        does, because a restart drops every external MCP connection by
        definition and the baseline it captured can never be matched again
        (#2385).
        """
        deadline = self._clock() + self.config.verify_timeout
        last_reason = "no answer after deploy"
        last_payload: dict | None = None
        while True:
            payload = self._health()
            if payload is None:
                last_reason = "no answer after deploy"
            else:
                last_payload = payload
                commit = payload.get("commit")
                if require_commit and commit != expected_commit:
                    last_reason = f"serving {commit or 'unknown'} instead of {expected_commit[:12]}"
                elif not require_commit and commit is not None and commit != expected_commit:
                    last_reason = f"serving {commit} instead of rollback target {expected_commit[:12]}"
                elif payload.get("status") != "ok":
                    last_reason = f"health status is {payload.get('status')!r}"
                else:
                    regression = self._mcp_regression(baseline, payload)
                    if regression:
                        last_reason = regression
                    else:
                        return VerifyResult(True, "", payload)
            if self._clock() >= deadline:
                return VerifyResult(False, last_reason, last_payload)
            self._sleep(self.config.poll_interval)

    @staticmethod
    def _mcp_regression(baseline: dict | None, payload: dict) -> str:
        """Report an MCP regression *only* for servers that claimed reliability.

        An MCP server is an external resource (#2385): mordecai's lid may be
        shut, an SSH tunnel may have dropped, an app may have been quit. None of
        that says the released code is bad, so a configured server has no
        standing to fail a deploy unless it declares ``required: true``.

        The candidate set is therefore the intersection of two things observed in
        the *baseline*: the server is required, and it was actually connected
        then. A required server that was already down before the deploy has no
        new regression to report and must not block the deploy that might fix
        it. Servers outside that set are ignored, connected or not.
        """
        before = (baseline or {}).get("mcp_servers") or {}
        after = payload.get("mcp_servers") or {}
        # No baseline (a rollback), or a payload too old to name required
        # servers: nothing has standing to gate, so there is no regression.
        if "required_servers" not in before or "connected_servers" not in after:
            return ""
        gated = set(before.get("required_servers") or []) & set(before.get("connected_servers") or [])
        if not gated:
            return ""
        lost = sorted(gated - set(after.get("connected_servers") or []))
        if lost:
            return f"required MCP servers no longer connected: {', '.join(lost)}"

        # Tool-count parity, compared only across the gated servers. The
        # aggregate ``tool_count`` is useless here: an unrelated flaky server
        # dropping would drag it down and read as our regression.
        before_tools = before.get("servers") or {}
        after_tools = after.get("servers") or {}
        lost_tools: list[str] = []
        for name in sorted(gated):
            was = (before_tools.get(name) or {}).get("tools")
            now = (after_tools.get(name) or {}).get("tools")
            if isinstance(was, int) and isinstance(now, int) and now < was:
                lost_tools.append(f"{name} ({was} -> {now})")
        if lost_tools:
            return f"MCP tool count regressed: {', '.join(lost_tools)}"
        return ""

    # -- steps --------------------------------------------------------------

    def backup(self) -> tuple[bool, str]:
        if self.config.backup_cmd is None:
            if self.config.allow_no_backup:
                return True, "no backup command; continuing because --allow-no-backup was given"
            return False, "no backup command configured; refusing to stop the service"
        result = self._run(self.config.backup_cmd, self.config.repo_dir)
        if result.returncode == COMMAND_TIMEOUT_EXIT:
            # Does not move on to stopping the service: the backup may be wedged on
            # an NFS mount, and the next step is a stop plus a code change.
            return False, (
                "backup abandoned by the command watchdog; the backup directory is "
                f"probably unreachable: {(result.stderr or result.stdout).strip()}"
            )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            return False, f"backup failed (exit {result.returncode}): {detail}"
        return True, ""

    def _run_hooks(
        self, hooks: list[DeployHook], *, slot: str, facts: dict[str, str] | None = None
    ) -> tuple[bool, str]:
        """Run declared hooks in order; the first non-zero exit stops the rest.

        Hooks go through ``self._run``, so they inherit the command watchdog:
        a hook wedged past the timeout is abandoned with
        ``COMMAND_TIMEOUT_EXIT`` like any other child command instead of
        holding the deploy lock. ``{{name}}`` placeholders in hook commands
        are substituted from ``facts`` (deploy facts, #2334) before parsing.
        """
        for hook in hooks:
            command = _substitute_hook_placeholders(hook.command, facts) if facts else hook.command
            cmd = shlex.split(command)
            if not cmd:
                return False, f"{slot} hook {hook.name!r} has an empty command"
            self._say(f"Running {slot} hook {hook.name!r}: {hook.command}")
            result = self._run(cmd, self.config.repo_dir)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip()
                return False, f"{slot} hook {hook.name!r} failed (exit {result.returncode}): {detail or 'no output'}"
        return True, ""

    def deploy_code(
        self, candidate: str, pre_start: list[DeployHook] | None = None, facts: dict[str, str] | None = None
    ) -> tuple[bool, str]:
        stop = self._systemctl("stop")
        if stop.returncode != 0:
            return False, f"systemctl stop failed: {stop.stderr.strip()}"
        pull = self._git("merge", "--ff-only", candidate)
        if pull.returncode != 0:
            return False, f"git merge --ff-only failed: {pull.stderr.strip()}"
        sync = self._uv_sync()
        if sync.returncode != 0:
            return False, f"uv sync failed: {(sync.stderr or sync.stdout).strip()}"
        hooks_ok, hook_reason = self._run_hooks(pre_start or [], slot="pre-start", facts=facts)
        if not hooks_ok:
            # The service is stopped and the new code is pulled but not started.
            # The caller's rollback path restores last_good, so a failed hook is
            # the existing failure mode triggered one step earlier, not a new one.
            return False, hook_reason
        start = self._systemctl("start", "--no-block")
        if start.returncode != 0:
            return False, f"systemctl start failed: {start.stderr.strip()}"
        return True, ""

    def rollback(self, target: str, baseline: dict | None) -> tuple[bool, str]:
        stop = self._systemctl("stop")
        if stop.returncode != 0:
            return False, f"systemctl stop failed during rollback: {stop.stderr.strip()}"
        reset = self._git("reset", "--hard", target)
        if reset.returncode != 0:
            return False, f"git reset --hard {target[:12]} failed: {reset.stderr.strip()}"
        sync = self._uv_sync()
        if sync.returncode != 0:
            return False, f"uv sync failed during rollback: {(sync.stderr or sync.stdout).strip()}"
        start = self._systemctl("start", "--no-block")
        if start.returncode != 0:
            return False, f"systemctl start failed during rollback: {start.stderr.strip()}"
        # A rollback restores known-good code, so it is judged on its own bar:
        # the right commit is serving and health says ok. It is deliberately NOT
        # compared against ``baseline`` (#2385). The restart that precedes it
        # drops every external MCP connection, so parity with a pre-restart
        # baseline is unreachable -- and worse, the very condition that
        # triggered the rollback would fail the rollback for the same cause,
        # reporting "deploy and rollback both failed" for a service that is
        # healthy. The forward deploy keeps the regression gate; the rollback
        # only has to prove it put the good code back.
        verified = self.verify(target, None, require_commit=False)
        if not verified.ok:
            return False, f"rollback target did not become healthy: {verified.reason}"
        return True, ""

    # -- orchestration ------------------------------------------------------

    def run(self) -> int:
        # Validate the hook manifest before touching anything: a mis-slotted or
        # unreadable manifest must refuse the run, not deploy with hooks quietly
        # skipped or run in the wrong slot.
        try:
            pre_start, post_start = (
                load_hooks(self.config.hooks_manifest) if self.config.hooks_manifest is not None else ([], [])
            )
        except HookManifestError as exc:
            self._say(str(exc))
            return EXIT_USAGE
        lock = self.acquire_lock()
        if lock is None:
            self._say("Another deploy runner holds the lock; refusing.")
            return EXIT_BLOCKED
        try:
            return self._run_unlocked(pre_start, post_start)
        finally:
            lock.close()

    def _run_unlocked(self, pre_start: list[DeployHook], post_start: list[DeployHook]) -> int:
        config = self.config
        try:
            state = DeployState.load(config.state_file)
        except StateError as exc:
            self._say(f"{exc}; refusing to deploy")
            self._notify_outcome(
                title="Deploy state unreadable; refusing to deploy",
                body=str(exc),
                priority="high",
            )
            return EXIT_REFUSED

        fetch = self._git("fetch", "--prune", "origin")
        if fetch.returncode != 0:
            self._say(f"git fetch failed: {fetch.stderr.strip()}")
            return EXIT_REFUSED
        candidate = self._git("rev-parse", config.candidate_ref).stdout.strip()
        head = self._git("rev-parse", "HEAD").stdout.strip()

        guard = self.guard(state, candidate, head)
        if guard.action == "already":
            self._say(f"Already at {candidate[:12]}.")
            return EXIT_OK
        if guard.action == "blocked":
            self._say(guard.reason)
            if guard.manual_required:
                self._record_manual_notification(state, candidate, guard.reason)
                state.save(config.state_file)
            return EXIT_BLOCKED
        if guard.action == "refuse":
            self._say(guard.reason)
            return EXIT_REFUSED

        baseline, reason, deferred = self.wait_for_idle()
        if deferred:
            self._record_deferral(state, candidate, reason)
            state.save(config.state_file)
            self._say(reason)
            return EXIT_OK
        if baseline is None:
            self._say(reason)
            return EXIT_REFUSED

        # This candidate is being attempted; its starvation timer restarts.
        state.first_seen.pop(candidate, None)
        state.deferral_notified.pop(candidate, None)

        backed_up, reason = self.backup()
        if not backed_up:
            self._say(reason)
            self._notify_outcome(
                title="Deploy refused before stopping the service",
                body=reason,
                priority="high",
            )
            return EXIT_REFUSED

        attempts = self._record_attempt(state, candidate)
        state.save(config.state_file)
        self._say(f"Deploying {candidate[:12]} (attempt {attempts})")

        # Deploy facts for hook commands' {{placeholders}} (#2334): the
        # pre-deploy SHA (last_good, or HEAD when nothing was ever good),
        # the candidate being deployed, and the deploy timestamp.
        deploy_facts = {
            "prev_sha": state.last_good or head,
            "new_sha": candidate,
            "deployed_at": _now_iso(),
        }

        deployed, reason = self.deploy_code(candidate, pre_start, facts=deploy_facts)
        if deployed:
            verified = self.verify(candidate, baseline, require_commit=True)
            if verified.ok:
                hooks_ok, hook_reason = self._run_hooks(post_start, slot="post-start", facts=deploy_facts)
                if hooks_ok:
                    state.last_good = candidate
                    state.last_attempt = None
                    state.save(config.state_file)
                    self._say(f"Deploy succeeded: {candidate[:12]} is serving.")
                    self._notify_outcome(
                        title="Deploy succeeded",
                        body=f"{candidate[:12]} is serving after {attempts} attempt(s).",
                    )
                    return EXIT_OK
                # A post-start hook failed after the service became healthy.
                # Rolling back would convert a partial success into an outage,
                # so record the failure instead: last_good stays unset for this
                # attempt and the next run sees an attempt that did not fully
                # complete.
                self._say(f"Deploy serving {candidate[:12]}, but post-start hook failed: {hook_reason}")
                self._notify_outcome(
                    title=f"Deploy succeeded with post-start hook failure ({candidate[:12]})",
                    body=(
                        f"{hook_reason}\n"
                        f"The service is serving {candidate[:12]}; last_good was not updated for this attempt."
                    ),
                    priority="high",
                )
                return EXIT_OK
            reason = verified.reason

        self._say(f"Deploy failed: {reason}. Rolling back to {state.last_good or head}.")
        rolled_back, rollback_reason = self.rollback(state.last_good or head, baseline)
        if not rolled_back:
            state.save(config.state_file)
            self._say(f"Rollback failed: {rollback_reason}")
            self._notify_outcome(
                title="Deploy and rollback both failed",
                body=f"{reason}\nRollback: {rollback_reason}\nThe service needs a human.",
                priority="high",
            )
            return EXIT_ROLLBACK_FAILED

        if attempts >= config.max_attempts:
            state.quarantined[candidate] = {"at": _now_iso(), "reason": reason}
        state.save(config.state_file)
        self._say(f"Rolled back. {candidate[:12]} failed {attempts} time(s).")
        self._notify_outcome(
            title="Deploy failed and rolled back",
            body=f"{candidate[:12]}: {reason}\nAttempts: {attempts}",
            priority="high",
        )
        return EXIT_ROLLED_BACK

    def _record_manual_notification(self, state: DeployState, candidate: str, reason: str) -> None:
        """Notify once when candidate requires manual action and auto-update is blocked."""
        now = _now_iso()
        if candidate in state.manual_notified:
            return
        changelog_snippet = self._extract_changelog_deployment_notes(candidate)
        body = f"{candidate[:12]}: {reason}"
        if changelog_snippet:
            body += f"\n\nDeployment Notes:\n{changelog_snippet}"
        self._notify_outcome(
            title=f"Deploy blocked: manual action required ({candidate[:8]})",
            body=body,
            priority="high",
        )
        state.manual_notified[candidate] = now

    def _extract_changelog_deployment_notes(self, candidate: str) -> str:
        """Extract '### ⚠️ Deployment Notes' or '### Deployment Notes' section from candidate's CHANGELOG.md."""
        res = self._git("show", f"{candidate}:CHANGELOG.md")
        if res.returncode != 0 or not res.stdout:
            return ""
        lines = res.stdout.splitlines()
        capturing = False
        captured: list[str] = []
        for line in lines:
            if re.match(r"^###\s+(?:⚠️\s*)?Deployment Notes", line.strip()):
                capturing = True
                continue
            if capturing:
                if re.match(r"^##\s+", line) or re.match(r"^###\s+", line):
                    break
                captured.append(line)
        text = "\n".join(captured).strip()
        # Filter out HTML comments if whole snippet is commented or has comments
        text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL).strip()
        return text

    def _record_deferral(self, state: DeployState, candidate: str, reason: str) -> None:
        """Track a busy-tick skip and notify once when it exceeds the cap."""
        now = _now_iso()
        first = state.first_seen.setdefault(candidate, now)
        if candidate in state.deferral_notified:
            return
        first_at = _parse_iso(first)
        if first_at is None:
            return
        age_hours = (datetime.now(timezone.utc) - first_at).total_seconds() / 3600
        if age_hours < self.config.deferral_cap_hours:
            return
        self._notify_outcome(
            title="Deploy candidate is waiting",
            body=(f"{candidate[:12]} has been waiting since {first} ({age_hours:.1f}h): {reason}"),
            priority="high",
        )
        state.deferral_notified[candidate] = now

    def _record_attempt(self, state: DeployState, candidate: str) -> int:
        previous = state.last_attempt or {}
        attempts = int(previous.get("attempts") or 0) + 1 if previous.get("sha") == candidate else 1
        state.last_attempt = {"sha": candidate, "at": _now_iso(), "attempts": attempts}
        return attempts


# -- CLI ---------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-dir", default=str(Path.home() / "decafclaw"))
    parser.add_argument("--service", default="decafclaw")
    parser.add_argument("--ref", default="origin/production", help="candidate ref (default: origin/production)")
    parser.add_argument("--state-file", default=str(Path.home() / ".local/state/decafclaw-deploy/state.json"))
    parser.add_argument("--lock-file", default=str(Path.home() / ".local/state/decafclaw-deploy/deploy.lock"))
    parser.add_argument("--health-url", default="http://127.0.0.1:18880/health")
    parser.add_argument("--backup-cmd", default=None, help="command run before stopping; abort if it fails")
    parser.add_argument("--notify-file", default=None, help="notification inbox JSONL to append deploy records")
    parser.add_argument(
        "--hooks-manifest",
        default=None,
        help="JSON manifest declaring pre_start/post_start deploy hooks (default: none)",
    )
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument("--idle-timeout", type=float, default=300.0)
    parser.add_argument("--verify-timeout", type=float, default=90.0)
    parser.add_argument("--poll-interval", type=float, default=3.0)
    parser.add_argument(
        "--allow-no-backup",
        action="store_true",
        help="proceed without a backup command (data restore is then impossible)",
    )
    parser.add_argument(
        "--defer-busy",
        action="store_true",
        help="skip this tick when a turn is active instead of waiting (timer policy)",
    )
    parser.add_argument(
        "--deferral-cap-hours",
        type=float,
        default=6.0,
        help="notify once when a busy candidate has waited this long (default 6)",
    )
    parser.add_argument(
        "--ack-manual",
        action="store_true",
        help="proceed even if candidate commits require manual deployment actions",
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    repo_dir = Path(args.repo_dir).expanduser()
    if not repo_dir.is_dir():
        log.error("Repository directory does not exist: %s", repo_dir)
        return EXIT_USAGE
    config = RunnerConfig(
        repo_dir=repo_dir,
        service=args.service,
        candidate_ref=args.ref,
        state_file=Path(args.state_file).expanduser(),
        lock_file=Path(args.lock_file).expanduser(),
        health_url=args.health_url,
        backup_cmd=shlex.split(args.backup_cmd) if args.backup_cmd else None,
        notify_file=Path(args.notify_file).expanduser() if args.notify_file else None,
        hooks_manifest=Path(args.hooks_manifest).expanduser() if args.hooks_manifest else None,
        max_attempts=args.max_attempts,
        idle_timeout=args.idle_timeout,
        verify_timeout=args.verify_timeout,
        poll_interval=args.poll_interval,
        allow_no_backup=args.allow_no_backup,
        defer_busy=args.defer_busy,
        deferral_cap_hours=args.deferral_cap_hours,
        ack_manual=args.ack_manual,
    )
    return DeployRunner(config).run()


if __name__ == "__main__":
    sys.exit(main())
