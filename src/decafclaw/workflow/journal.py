"""Durable, ordered record of journaled-call results for one workflow run.

Entries are keyed by a tuple-path "seq": a tuple of ints denoting the
hierarchical position of the journaled call. Top-level calls are 1-tuples
like (0,), (1,), …; nested calls inside a sub-handle (e.g. one branch of a
parallel batch) use longer tuples like (3, 0), (3, 1), …. Same control flow
produces the same execution order, hence the same keys — which is what makes
loops replay correctly.

On disk we serialize the tuple as a dotted string ("3.1.0") for readability
and for forward compatibility with non-Python consumers. Legacy journals
that wrote a bare int seq (pre-#574) are transparently upgraded to 1-tuples
by `from_dict` so we don't need a migration step.
"""

import dataclasses
import hashlib
import json
import time
from typing import Any

from .paths import workflow_dir, workflow_path


def fingerprint(kind: str, args: dict) -> str:
    """Stable hash of a journaled call's kind + args (order-insensitive).

    args must be JSON-serializable; non-serializable values raise TypeError by
    design (a replay guard must fail loudly rather than risk a silent
    fingerprint collision).
    """
    payload = json.dumps({"kind": kind, "args": args}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@dataclasses.dataclass
class JournalEntry:
    seq: tuple[int, ...]
    kind: str
    args_fingerprint: str
    result: Any


@dataclasses.dataclass
class PendingIntent:
    """Execution intent recorded BEFORE a journaled call's side effects begin (#920).

    A crash between the side effect and the completion write leaves this
    record on disk, so recovery knows the call was attempted instead of
    blindly re-running it. `op_id` is a stable operation identity
    (workflow name + seq path + args fingerprint) for log correlation and
    external idempotency keys; `policy` is the replay-safety declaration in
    effect at record time ("safe" | "unsafe").
    """

    seq: tuple[int, ...]
    kind: str
    args_fingerprint: str
    tool: str
    op_id: str
    policy: str
    started_at: float


@dataclasses.dataclass
class Journal:
    workflow_name: str
    status: str = "running"  # running | suspended | done | error
    # Persistent replay-attempt counter. Bumped by the startup scan each time
    # it auto-resumes this workflow; if the workflow keeps crashing at the
    # same replay position, this bounds the storm — the scan flips status to
    # "error" when attempts reach max_resume_attempts (before the bump).
    attempts: int = 0
    entries: dict[tuple[int, ...], JournalEntry] = dataclasses.field(default_factory=dict)
    # Unresolved execution intents (#920): seq path -> intent recorded before
    # the call's side effects began. A completion append at the same seq
    # clears the pending record.
    pending: dict[tuple[int, ...], PendingIntent] = dataclasses.field(default_factory=dict)

    def get(self, seq: tuple[int, ...]) -> JournalEntry | None:
        return self.entries.get(seq)

    def get_pending(self, seq: tuple[int, ...]) -> PendingIntent | None:
        return self.pending.get(seq)

    def record_intent(
        self, seq: tuple[int, ...], kind: str, args_fingerprint: str, tool: str, policy: str
    ) -> PendingIntent:
        """Record execution intent before side effects begin (#920).

        Idempotent for an identical (kind, fingerprint) at the same seq —
        resuming a pending operation re-records without duplicating. A
        conflicting intent at the same seq is a desync and raises.
        """
        existing = self.pending.get(seq)
        if existing is not None:
            if existing.kind == kind and existing.args_fingerprint == args_fingerprint:
                return existing
            raise ValueError(
                f"conflicting pending intent at seq={seq}: "
                f"recorded {existing.kind}/{existing.args_fingerprint}, "
                f"now {kind}/{args_fingerprint}"
            )
        intent = PendingIntent(
            seq=seq,
            kind=kind,
            args_fingerprint=args_fingerprint,
            tool=tool,
            op_id=f"{self.workflow_name}:{path_to_str(seq)}:{args_fingerprint}",
            policy=policy,
            started_at=time.time(),
        )
        self.pending[seq] = intent
        return intent

    def append(self, seq: tuple[int, ...], kind: str, args_fingerprint: str, result: Any) -> None:
        if seq in self.entries:
            prev = self.entries[seq]
            raise ValueError(
                f"duplicate journal append at seq={seq}: "
                f"recorded {prev.kind}/{prev.args_fingerprint}, "
                f"now {kind}/{args_fingerprint}"
            )
        # The completed result supersedes any pending intent at this seq.
        self.pending.pop(seq, None)
        self.entries[seq] = JournalEntry(seq, kind, args_fingerprint, result)

    def to_dict(self) -> dict:
        # Hand-rolled rather than dataclasses.asdict: tuple dict-keys aren't
        # JSON-serializable, and entries needs custom path serialization.
        # Sort by seq so the on-disk order is stable — parallel branches can
        # land out-of-order in `entries`, which would otherwise produce noisy
        # diffs and confuse manual journal inspection.
        d = {
            "workflow_name": self.workflow_name,
            "status": self.status,
            "attempts": self.attempts,
            "entries": [
                {"seq": path_to_str(e.seq), "kind": e.kind, "args_fingerprint": e.args_fingerprint, "result": e.result}
                for e in sorted(self.entries.values(), key=lambda e: e.seq)
            ],
        }
        # Omitted when empty so clean runs keep the pre-#920 on-disk shape;
        # a non-empty `pending` block is the crash-window evidence (#920).
        if self.pending:
            d["pending"] = {
                path_to_str(k): {
                    "kind": v.kind,
                    "args_fingerprint": v.args_fingerprint,
                    "tool": v.tool,
                    "op_id": v.op_id,
                    "policy": v.policy,
                    "started_at": v.started_at,
                }
                for k, v in sorted(self.pending.items())
            }
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Journal":
        j = cls(workflow_name=d["workflow_name"], status=d.get("status", "running"), attempts=d.get("attempts", 0))
        for entry_d in d.get("entries", []):
            seq = path_from_any(entry_d["seq"])
            if seq in j.entries:
                raise ValueError(f"duplicate seq in journal file: {seq}")
            j.entries[seq] = JournalEntry(seq, entry_d["kind"], entry_d["args_fingerprint"], entry_d["result"])
        # Journals written before #920 have no "pending" key → empty dict.
        for path_str, rec in d.get("pending", {}).items():
            seq = path_from_any(path_str)
            if seq in j.pending:
                raise ValueError(f"duplicate pending seq in journal file: {seq}")
            j.pending[seq] = PendingIntent(
                seq=seq,
                kind=rec["kind"],
                args_fingerprint=rec["args_fingerprint"],
                tool=rec["tool"],
                op_id=rec["op_id"],
                policy=rec.get("policy", "unsafe"),
                started_at=rec.get("started_at", 0.0),
            )
        return j


def path_to_str(path: tuple[int, ...]) -> str:
    return ".".join(str(i) for i in path)


def path_from_any(v) -> tuple[int, ...]:
    """Accept tuple (in-memory), int (legacy flat seq), or dotted str (new
    on-disk)."""
    if isinstance(v, int):
        return (v,)
    if isinstance(v, str):
        return tuple(int(p) for p in v.split("."))
    if isinstance(v, (tuple, list)):
        return tuple(int(p) for p in v)
    raise TypeError(f"unrecognized journal seq: {v!r}")


def save_journal(config, conv_id: str, journal: Journal) -> None:
    """Persist the journal. Flushed on every call for crash-safety."""
    workflow_dir(config, conv_id, create=True)
    path = workflow_path(config, conv_id)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(journal.to_dict(), indent=2))
    tmp.replace(path)  # atomic on POSIX


def load_journal(config, conv_id: str) -> Journal | None:
    path = workflow_path(config, conv_id)
    if not path.exists():
        return None
    return Journal.from_dict(json.loads(path.read_text()))
