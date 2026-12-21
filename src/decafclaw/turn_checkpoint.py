"""Per-conversation active-turn checkpoint (#2664).

While a non-child turn runs, a tiny JSON marker (``turn_checkpoint.json``)
sits in the conversation directory. If the process dies mid-turn (SIGKILL
during a deploy drain, a crash inside the tool loop), the marker survives,
and ``ConversationManager.startup_scan`` uses it to reconcile dangling
``tool_calls`` rows in ``archive.jsonl`` and enqueue a resume turn. The
marker is cleared when the turn settles, is cancelled, or errors — all of
which funnel through ``_TurnLifecycle.run``'s finally block — so a marker
on disk at startup always means "a turn was in flight when this process
died" (or the flag window hasn't run yet).

The marker is deliberately minimal: turn kind, start timestamp, and the
resume-attempt counter. Conversation content stays in the archive; the
archive remains the source of truth for what the model sees.
"""

import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path

from .archive import append_message, now_iso, parse_timestamp, read_archive
from .conversation_paths import sidecar_path

log = logging.getLogger(__name__)

TURN_CHECKPOINT_FILENAME = "turn_checkpoint.json"

# Canonical archive text appended for a tool call whose result was lost to a
# daemon restart. Preserves the provider's assistant(tool_calls) → tool
# pairing invariant without re-executing the interrupted (possibly
# side-effecting) tool. Wording mirrors the cancel/abort markers: a clear
# "turn closed" signal the LLM treats as instruction, not internal state.
INTERRUPTED_TOOL_NOTICE = (
    "[error: this tool call was interrupted by a daemon restart and was not "
    "re-run automatically. Re-issue the call if you still need its result.]"
)

# Prompt for the resume turn enqueued by startup_scan. Rides the WAKE kind,
# so the archive row is a ``wake_trigger`` (display metadata) while the
# model still sees the text as a live user message for the resumed turn.
RESUME_TURN_PROMPT = (
    "[System note: the previous turn in this conversation was interrupted by "
    "a daemon restart before it completed. Any tool calls without recorded "
    "results were not re-run automatically. Continue the user's request from "
    "the archived history; re-issue any tool call whose result you still "
    "need, and do not repeat work that is already complete.]"
)


def checkpoint_path(config, conv_id: str) -> Path:
    """Resolve the active-turn marker for a conversation."""
    return sidecar_path(config, conv_id, TURN_CHECKPOINT_FILENAME)


def write_turn_checkpoint(config, conv_id: str, record: dict) -> None:
    """Atomically write the active-turn marker.

    Staged to a temp file in the same directory and ``os.replace``d into
    place, so a crash mid-write can never leave a truncated marker for the
    startup scan to misread (same shape as the archive writer).

    Dropped for ephemeral chats (#2739): they have no disk state to
    checkpoint, and a restart clears them by construction.
    """
    from .ephemeral import is_ephemeral

    if is_ephemeral(conv_id):
        return
    path = checkpoint_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(record))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def read_turn_checkpoint(config, conv_id: str) -> dict | None:
    """Read the active-turn marker, or None when absent/corrupt.

    A corrupt marker is logged and treated as absent; the scan drops the
    file so it cannot warn on every startup.
    """
    path = checkpoint_path(config, conv_id)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Corrupt turn checkpoint %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        log.warning("Turn checkpoint %s is not a JSON object; ignoring", path)
        return None
    return data


def clear_turn_checkpoint(config, conv_id: str) -> None:
    """Remove the active-turn marker. Idempotent; logs (never raises) on
    unexpected OS errors so settle/cancel paths stay fail-open."""
    path = checkpoint_path(config, conv_id)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("Failed to clear turn checkpoint %s: %s", path, exc)


def new_checkpoint_record(kind: str) -> dict:
    """Fresh marker body for a turn start. The resume-attempt counter
    starts at 0; the manager carries it forward across resumed turns."""
    return {"kind": kind, "started_at": now_iso(), "resume_attempts": 0}


def checkpoint_age(record: dict):
    """Parsed aware-UTC start instant, or None when missing/unparseable."""
    return parse_timestamp(str(record.get("started_at") or ""))


def reconcile_dangling_tool_calls(config, conv_id: str) -> int:
    """Append synthetic interrupted-tool notices for lost tool results (#2664).

    Finds the trailing ``assistant(tool_calls)`` row in the archive. When
    every row after it is a ``tool`` result (the turn died in its tool
    phase), each ``tool_call`` id without a matching result gets a
    synthetic ``tool`` row carrying :data:`INTERRUPTED_TOOL_NOTICE`. The
    interrupted tool is NOT re-executed — the notice tells the model to
    re-issue the call itself if it still needs the result.

    Returns the number of synthetic rows appended. No-ops when the last
    assistant tool-call row is fully answered, absent, or followed by a
    non-tool row (a later user/cancel message means the tool phase is
    closed; appending there would break provider pairing differently).
    """
    messages = read_archive(config, conv_id)
    last_idx = None
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            last_idx = i
    if last_idx is None:
        return 0

    following = messages[last_idx + 1 :]
    if any(msg.get("role") != "tool" for msg in following):
        # The turn moved on after the tool-call row (user message, cancel
        # marker, confirmation request, ...): its tool phase is closed.
        return 0

    answered = {msg.get("tool_call_id") for msg in following if msg.get("tool_call_id")}
    appended = 0
    for tc in messages[last_idx].get("tool_calls") or []:
        call_id = tc.get("id") or ""
        if not call_id or call_id in answered:
            continue
        append_message(
            config,
            conv_id,
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": INTERRUPTED_TOOL_NOTICE,
            },
        )
        appended += 1
    if appended:
        log.info(
            "Reconciled %d interrupted tool call(s) for conv %s (daemon restart)",
            appended,
            conv_id[:8],
        )
    return appended
