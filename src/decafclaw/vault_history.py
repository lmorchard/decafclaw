"""Git-backed snapshot versioning for the agent's vault folder (#2738).

Scheduled ``dream`` and ``garden`` runs rewrite curated pages under
``vault/agent/`` directly. This module maintains a lightweight git history of
that folder so any run can be inspected (log/diff) and rolled back (restore).

Design notes:

- The git directory lives OUTSIDE the synced vault, at
  ``data/{agent_id}/vault_history`` (passed as ``--git-dir``), with
  ``--work-tree`` pointing at ``vault/agent/``. Obsidian Sync / Syncthing
  therefore never see a ``.git/`` tree inside the vault, and no ``.git``
  entry is ever created inside it.
- Snapshots are plain ``git`` commits created through the ``git`` CLI — no
  new Python dependency. Every snapshot operation is fail-open: git problems
  are logged and reported, never raised into the agent loop.
- Commits carry run metadata: snapshot subjects are ``<skill> <phase>
  snapshot`` with a single-line ``Conv-Id:`` trailer; restore commits carry
  a ``Reverted-To:`` trailer. Both are single-line bodies so the line-based
  log parser in :func:`list_snapshots` stays exact.
- Restore refuses when ``vault/agent/`` has uncommitted tracked changes, or
  when untracked manual files would collide with paths in the target
  snapshot — manual work is never silently overwritten. Untracked files that
  do not collide are left in place.
- After a restore, the embedding index is refreshed for exactly the changed
  pages (delete + re-index per file) and the backlink index is rebuilt, so
  retrieval matches the reverted state.
"""

import asyncio
import logging
import re
import shutil
import subprocess
from pathlib import Path
from weakref import WeakKeyDictionary

from .backlinks import rebuild_index

log = logging.getLogger(__name__)

_GIT_TIMEOUT_SEC = 60.0
_HISTORY_DIR_NAME = "vault_history"
_GIT_USER_NAME = "DecafClaw Vault History"
_GIT_USER_EMAIL = "vault-history@decafclaw.local"

# Per-(event loop, git dir) locks so a dream run and a garden run firing at
# the same moment cannot race on the same index. Keyed by loop object through
# a WeakKeyDictionary so finished test loops release their entries.
_locks: "WeakKeyDictionary" = WeakKeyDictionary()


class VaultHistoryError(RuntimeError):
    """A git operation could not be completed; callers fail open or report."""


def history_git_dir(config) -> Path:
    """Directory holding the snapshot git database (outside the vault)."""
    return config.agent_path / _HISTORY_DIR_NAME


def _lock_for(git_dir: Path) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    by_dir = _locks.get(loop)
    if by_dir is None:
        by_dir = {}
        _locks[loop] = by_dir
    key = str(git_dir)
    lock = by_dir.get(key)
    if lock is None:
        lock = asyncio.Lock()
        by_dir[key] = lock
    return lock


def _git_available() -> bool:
    return shutil.which("git") is not None


async def _git(config, *args: str, timeout: float = _GIT_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run one git command against the snapshot repo; never raises on failure.

    Raises :class:`VaultHistoryError` only when git cannot be started or the
    command times out — both mean the snapshot store is unusable, which the
    callers handle (fail-open for snapshots, error result for restore).
    """
    git_dir = history_git_dir(config)
    cmd = [
        "git",
        f"--git-dir={git_dir}",
        f"--work-tree={config.vault_agent_dir}",
        "-c",
        "core.bare=false",
        "-c",
        f"user.name={_GIT_USER_NAME}",
        "-c",
        f"user.email={_GIT_USER_EMAIL}",
        *args,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (FileNotFoundError, OSError) as exc:
        raise VaultHistoryError(f"git could not be started: {exc}") from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.communicate()
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup of a hung git
            log.debug("vault_history: cleanup after git timeout failed: %s", exc)
        raise VaultHistoryError(f"git {' '.join(args[:3])} timed out after {timeout}s")
    returncode = proc.returncode if proc.returncode is not None else 1
    return subprocess.CompletedProcess(
        cmd, returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")
    )


async def ensure_repo(config) -> bool:
    """Initialize the snapshot repo if needed. True when git snapshots are usable."""
    if not _git_available():
        return False
    git_dir = history_git_dir(config)
    if (git_dir / "HEAD").exists():
        return True
    if not config.vault_agent_dir.is_dir():
        # Nothing to version yet — the run may create the folder later.
        return False
    git_dir.mkdir(parents=True, exist_ok=True)
    proc = await _git(config, "init", "-q")
    if proc.returncode != 0:
        log.warning("vault_history: git init failed: %s", proc.stderr.strip())
        return False
    return True


async def snapshot_if_dirty(config, *, skill: str, conv_id: str, phase: str) -> bool:
    """Commit pending changes under ``vault/agent/`` as a run snapshot.

    Called around scheduled ``dream``/``garden`` turns (``phase`` is
    ``pre-run`` or ``post-run``). Returns True when a new commit was
    created. Fail-open: any git problem is logged and reported as False.
    """
    async with _lock_for(history_git_dir(config)):
        try:
            if not await ensure_repo(config):
                return False
            proc = await _git(config, "status", "--porcelain", "--untracked-files=all")
            if proc.returncode != 0:
                log.warning("vault_history: status failed: %s", proc.stderr.strip())
                return False
            if not proc.stdout.strip():
                return False  # clean — nothing to snapshot
            add = await _git(config, "add", "-A")
            if add.returncode != 0:
                log.warning("vault_history: add failed: %s", add.stderr.strip())
                return False
            subject = f"{skill} {phase} snapshot"
            commit = await _git(config, "commit", "-q", "-m", subject, "-m", f"Conv-Id: {conv_id}")
            if commit.returncode != 0:
                out = f"{commit.stdout}\n{commit.stderr}".strip()
                if "nothing to commit" in out:
                    return False
                log.warning("vault_history: commit failed: %s", out)
                return False
            log.info("vault_history: committed %r for conv %s", subject, conv_id)
            return True
        except VaultHistoryError as exc:
            log.warning("vault_history: snapshot skipped (fail-open): %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001 — snapshotting must never break a run
            log.warning("vault_history: snapshot failed (fail-open): %s", exc)
            return False


_TRAILER_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):\s*(.+?)\s*$", re.MULTILINE)


def _parse_log_output(text: str) -> list[dict]:
    """Parse ``git log --name-status`` output with the ``@``-prefixed format.

    Commit header lines start with ``@`` and carry ``%x1f``-separated fields
    (sha, short sha, subject, date, single-line body); following non-empty
    lines are ``name-status`` entries.
    """
    snaps: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        if line.startswith("@"):
            if current is not None:
                snaps.append(current)
            parts = line[1:].split("\x1f")
            while len(parts) < 5:
                parts.append("")
            trailers = {m.group(1): m.group(2) for m in _TRAILER_RE.finditer(parts[4])}
            current = {
                "sha": parts[0],
                "short_sha": parts[1],
                "subject": parts[2],
                "date": parts[3],
                "conv_id": trailers.get("Conv-Id", ""),
                "reverted_to": trailers.get("Reverted-To", ""),
                "files": [],
            }
        elif current is not None and line.strip():
            fields = line.split("\t")
            status = fields[0][0] if fields[0] else "?"
            if status in ("R", "C") and len(fields) >= 3:
                path = fields[-1]
            elif len(fields) >= 2:
                path = fields[1]
            else:
                continue
            current["files"].append({"status": status, "path": path})
    if current is not None:
        snaps.append(current)
    return snaps


async def list_snapshots(config, limit: int = 20) -> list[dict]:
    """Recent snapshot commits, newest first. Empty list when there are none."""
    limit = max(1, min(int(limit), 100))
    async with _lock_for(history_git_dir(config)):
        if not _git_available() or not (history_git_dir(config) / "HEAD").exists():
            return []
        proc = await _git(
            config,
            "log",
            f"-n{limit}",
            "--name-status",
            "--find-renames",
            "--format=@%H%x1f%h%x1f%s%x1f%aI%x1f%b",
        )
        if proc.returncode != 0:
            # Unborn branch / empty repo: no snapshots yet.
            return []
        return _parse_log_output(proc.stdout)


async def _resolve_ref(config, ref: str) -> str | None:
    """Resolve a user-supplied ref (sha prefix, HEAD, HEAD~n) to a commit sha."""
    ref = (ref or "").strip()
    if not ref or ref.startswith("-") or any(c.isspace() for c in ref):
        return None
    proc = await _git(config, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


async def show_snapshot(config, ref: str) -> str | None:
    """Unified diff of one snapshot (commit header + patch), or None if unknown."""
    async with _lock_for(history_git_dir(config)):
        sha = await _resolve_ref(config, ref)
        if sha is None:
            return None
        proc = await _git(
            config,
            "show",
            "--format=commit %H%nAuthor-date: %aI%nSubject: %s%n%b",
            "--patch",
            "--no-color",
            "--find-renames",
            sha,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout


async def _reindex_changed(config, rel_paths: list[str]) -> None:
    """Refresh embedding rows for the pages a restore changed (fail-open).

    Changed-and-existing pages are deleted and re-indexed from their restored
    content; pages deleted by the restore have their rows dropped. Journal
    files keep the per-``##`` entry granularity of the journal indexer.
    """
    from .embeddings import _source_type_for_vault_path, delete_entries, index_entry
    from .frontmatter import build_composite_text, parse_frontmatter

    vault = config.vault_root
    for rel in rel_paths:
        path = config.vault_agent_dir / rel
        try:
            rel_vault = str(path.resolve().relative_to(vault.resolve()))
        except (ValueError, OSError):
            log.warning("vault_history: cannot map %s under vault root; skipping reindex", rel)
            continue
        try:
            source_type = _source_type_for_vault_path(config, path)
            await asyncio.to_thread(delete_entries, config, rel_vault, source_type)
            if not path.is_file():
                continue  # deleted by the restore — rows dropped above
            text = await asyncio.to_thread(path.read_text, encoding="utf-8")
            if source_type == "journal":
                for part in text.split("\n## "):
                    part = part.strip()
                    if not part:
                        continue
                    entry = "## " + part if not part.startswith("## ") else part
                    await index_entry(config, rel_vault, entry, source_type, title=path.stem)
            else:
                if not text.strip():
                    continue
                metadata, body = parse_frontmatter(text)
                await index_entry(config, rel_vault, build_composite_text(metadata, body), source_type)
        except Exception as exc:  # noqa: BLE001 — index refresh is best-effort
            log.warning("vault_history: failed to reindex %s: %s", rel, exc)


async def _status_split(config) -> tuple[list[str], list[str]]:
    """Porcelain status as (dirty tracked paths, untracked paths)."""
    proc = await _git(config, "status", "--porcelain", "--untracked-files=all")
    if proc.returncode != 0:
        raise VaultHistoryError(f"git status failed: {proc.stderr.strip()}")
    dirty: list[str] = []
    untracked: list[str] = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        code, path = line[:2], line[3:]
        if code == "??":
            untracked.append(path)
        elif code != "!!":
            dirty.append(path)
    return dirty, untracked


def _listed(paths: list[str]) -> str:
    """Join up to ten paths for an error message."""
    return ", ".join(paths[:10]) + (" ..." if len(paths) > 10 else "")


async def _restore_safety_error(config, sha: str, dirty: list[str], untracked: list[str]) -> str | None:
    """Error text when a restore would overwrite manual work, else None.

    Tracked changes are refused outright; untracked manual files are refused
    only when the target snapshot would write over the same paths.
    """
    if dirty:
        return (
            f"refusing to restore: vault/agent has uncommitted changes ({_listed(dirty)}). "
            "A restore never overwrites manual edits — commit or revert them first."
        )
    if untracked:
        tree = await _git(config, "ls-tree", "-r", "--name-only", sha)
        tree_paths = set(tree.stdout.splitlines()) if tree.returncode == 0 else set()
        collisions = [p for p in untracked if p in tree_paths]
        if collisions:
            return (
                f"refusing to restore: untracked manual files would be overwritten by this "
                f"snapshot ({_listed(collisions)}). Move, commit, or delete them first."
            )
    return None


async def _changed_paths(config, head: str, sha: str) -> list[str]:
    """Vault-relative paths whose content differs between HEAD and the target."""
    if not head:
        return []
    diff = await _git(config, "diff", "--name-only", head, sha)
    if diff.returncode != 0:
        return []
    return [p for p in diff.stdout.splitlines() if p.strip()]


async def _commit_restore(config, sha: str, reason: str) -> str:
    """Record the revert as a new commit; returns the new head sha ('' if none)."""
    status = await _git(config, "status", "--porcelain")
    if not status.stdout.strip():
        return ""  # vault already matches the target state — nothing to record
    reason_clean = reason.strip()
    subject = f"restore: {reason_clean}" if reason_clean else f"restore: revert to {sha[:7]}"
    commit = await _git(config, "commit", "-q", "-m", subject, "-m", f"Reverted-To: {sha}")
    if commit.returncode != 0:
        out = f"{commit.stdout}\n{commit.stderr}".strip()
        if "nothing to commit" not in out:
            raise VaultHistoryError(f"restore applied but recording the restore commit failed: {out}")
    head_after = await _git(config, "rev-parse", "HEAD")
    return head_after.stdout.strip() if head_after.returncode == 0 else ""


async def restore_snapshot(config, ref: str, *, reason: str = "") -> dict:
    """Revert ``vault/agent/`` to the tree of snapshot ``ref``.

    Safety: refuses when the worktree has uncommitted tracked changes, or
    when untracked manual files would be overwritten by the target tree.
    The revert is recorded as a new ``restore:`` commit (unless the vault is
    already at that state), then the embedding and backlink indexes are
    refreshed to match. Returns ``{"ok": True, ...}`` or ``{"ok": False,
    "error": ...}``.
    """
    async with _lock_for(history_git_dir(config)):
        try:
            if not _git_available():
                return {"ok": False, "error": "git is not available; vault snapshots are disabled"}
            if not (history_git_dir(config) / "HEAD").exists():
                return {
                    "ok": False,
                    "error": "no vault snapshot history yet — snapshots are recorded automatically around scheduled dream/garden runs",
                }
            sha = await _resolve_ref(config, ref)
            if sha is None:
                return {
                    "ok": False,
                    "error": f"no vault snapshot matches '{ref}' — use vault_snapshot_log to list snapshots",
                }
            dirty, untracked = await _status_split(config)
            error = await _restore_safety_error(config, sha, dirty, untracked)
            if error is not None:
                return {"ok": False, "error": error}

            head_proc = await _git(config, "rev-parse", "HEAD")
            head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
            changed = await _changed_paths(config, head, sha)

            rt = await _git(config, "read-tree", "--reset", "-u", sha)
            if rt.returncode != 0:
                return {"ok": False, "error": f"restore failed: {rt.stderr.strip()}"}
            new_commit = await _commit_restore(config, sha, reason)

            await _reindex_changed(config, changed)
            await asyncio.to_thread(rebuild_index, config)
            return {
                "ok": True,
                "sha": sha,
                "short_sha": sha[:7],
                "files": changed,
                "commit": new_commit,
                "reason": reason.strip(),
            }
        except VaultHistoryError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 — restore reports, never raises
            log.warning("vault_history: restore failed: %s", exc)
            return {"ok": False, "error": f"restore failed: {exc}"}
