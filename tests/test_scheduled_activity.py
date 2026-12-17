"""Unit tests for decafclaw.scheduled_activity."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw.archive import append_message
from decafclaw.scheduled_activity import (
    collect_scheduled_activity,
    extract_activity,
    extract_degradations,
    is_status_token,
    parse_scheduled_conv_id,
    run_record,
)


def test_parse_scheduled_conv_id():
    parsed = parse_scheduled_conv_id("schedule-dream-20261010-030000")
    assert parsed is not None
    name, dt = parsed
    assert name == "dream"
    assert dt.tzinfo is not None

    # Non-scheduled
    assert parse_scheduled_conv_id("conv-12345") is None
    assert parse_scheduled_conv_id("schedule-invalid") is None
    assert parse_scheduled_conv_id("schedule-task-badtimestamp") is None


def test_is_status_token():
    assert is_status_token("HEARTBEAT_OK") is True
    assert is_status_token("OK") is True
    assert is_status_token("DONE") is True
    assert is_status_token("") is True
    assert is_status_token("   ") is True

    assert is_status_token("HEARTBEAT_OK\nConsolidated 2 pages today.") is False
    assert is_status_token("Consolidated 2 pages today.") is False


def test_extract_activity(tmp_path):
    archive_file = tmp_path / "archive.jsonl"
    messages = [
        {"role": "user", "content": "Run task"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/pages/Topic A", "content": "..."}),
                    }
                },
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/pages/Topic B", "content": "..."}),
                    }
                },
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/pages/Topic A", "content": "updated"}),
                    }
                },
            ],
        },
        {"role": "assistant", "content": "Consolidated findings into Topic A and Topic B."},
        {"role": "assistant", "content": "HEARTBEAT_OK"},
    ]
    with archive_file.open("w", encoding="utf-8") as f:
        for m in messages:
            f.write(json.dumps(m) + "\n")

    final, touched = extract_activity(archive_file)
    # Status token HEARTBEAT_OK should be skipped in favor of the narrative message
    assert final == "Consolidated findings into Topic A and Topic B."
    # Pages should be unique and preserve order of first appearance
    assert touched == ["agent/pages/Topic A", "agent/pages/Topic B"]


def test_extract_activity_workspace_files(tmp_path):
    archive_file = tmp_path / "archive_ws.jsonl"
    messages = [
        {"role": "user", "content": "Compose weeknotes"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "workspace_write",
                        "arguments": json.dumps(
                            {"path": "blog.lmorchard.com/content/posts/2026/2026-11-19-w47/index.md", "content": "..."}
                        ),
                    }
                },
                {
                    "function": {
                        "name": "workspace_edit",
                        "arguments": json.dumps(
                            {
                                "path": "blog.lmorchard.com/content/posts/2026/2026-11-19-w47/index.md",
                                "old_text": "a",
                                "new_text": "b",
                            }
                        ),
                    }
                },
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/journal/2026-11-19", "content": "entry"}),
                    }
                },
            ],
        },
        {"role": "assistant", "content": "Drafted weeknotes for week 47."},
    ]
    with archive_file.open("w", encoding="utf-8") as f:
        for m in messages:
            f.write(json.dumps(m) + "\n")

    final, touched_vault, touched_ws = extract_activity(archive_file, include_workspace_files=True)
    assert final == "Drafted weeknotes for week 47."
    assert touched_vault == ["agent/journal/2026-11-19"]
    # Workspace files should be deduplicated
    assert touched_ws == ["blog.lmorchard.com/content/posts/2026/2026-11-19-w47/index.md"]


def test_collect_scheduled_activity(config, monkeypatch):
    # Set up fixed reference time
    ref_time = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)

    # 1. Recent dream run (2 hours ago)
    t_dream_recent = ref_time - timedelta(hours=2)
    conv_dream_recent = f"schedule-dream-{t_dream_recent.strftime('%Y%m%d-%H%M%S')}"
    append_message(config, conv_dream_recent, {"role": "user", "content": "Dream pass"})
    append_message(
        config,
        conv_dream_recent,
        {
            "role": "assistant",
            "content": "Dreamed of electric sheep",
            "tool_calls": [
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/pages/Sheep", "content": "..."}),
                    }
                }
            ],
        },
    )

    # 2. Older dream run (10 days ago = 240 hours ago)
    t_dream_old = ref_time - timedelta(days=10)
    conv_dream_old = f"schedule-dream-{t_dream_old.strftime('%Y%m%d-%H%M%S')}"
    append_message(config, conv_dream_old, {"role": "user", "content": "Old dream"})
    append_message(
        config,
        conv_dream_old,
        {
            "role": "assistant",
            "content": "Old dream summary",
            "tool_calls": [
                {
                    "function": {
                        "name": "vault_write",
                        "arguments": json.dumps({"page": "agent/pages/OldPage", "content": "..."}),
                    }
                }
            ],
        },
    )

    # 3. Recent garden run (3 hours ago)
    t_garden = ref_time - timedelta(hours=3)
    conv_garden = f"schedule-garden-{t_garden.strftime('%Y%m%d-%H%M%S')}"
    append_message(config, conv_garden, {"role": "user", "content": "Garden pass"})
    append_message(config, conv_garden, {"role": "assistant", "content": "Tended garden"})

    # 4. Non-scheduled conversation
    append_message(config, "regular-chat", {"role": "user", "content": "Hello"})
    append_message(config, "regular-chat", {"role": "assistant", "content": "Hi"})

    # Test filtering by skill_name="dream" with hours=168 (7 days)
    # Monkeypatch datetime.now in scheduled_activity
    class MockDatetime:
        @classmethod
        def now(cls, tz=None):
            return ref_time

        @classmethod
        def strptime(cls, date_string, format):
            return datetime.strptime(date_string, format)

        @classmethod
        def fromtimestamp(cls, ts, tz=None):
            return datetime.fromtimestamp(ts, tz)

    monkeypatch.setattr("decafclaw.scheduled_activity.datetime", MockDatetime)

    dream_runs = collect_scheduled_activity(config, hours=7 * 24, skill_name="dream")
    assert len(dream_runs) == 1
    run = dream_runs[0]
    assert run["skill_name"] == "dream"
    assert run["conv_id"] == conv_dream_recent
    assert run["final_message"] == "Dreamed of electric sheep"
    assert run["vault_pages_touched"] == ["agent/pages/Sheep"]
    assert run["workspace_files_touched"] == []

    # Test dream with wide window (20 days)
    all_dream_runs = collect_scheduled_activity(config, hours=20 * 24, skill_name="dream")
    assert len(all_dream_runs) == 2
    conv_ids = [r["conv_id"] for r in all_dream_runs]
    assert conv_dream_recent in conv_ids
    assert conv_dream_old in conv_ids

    # Test exclude_skill_name="garden"
    no_garden = collect_scheduled_activity(config, hours=24, exclude_skill_name="garden")
    assert len(no_garden) == 1
    assert no_garden[0]["skill_name"] == "dream"

    # Test all scheduled skills within 24 hours
    all_recent = collect_scheduled_activity(config, hours=24)
    assert len(all_recent) == 2
    skill_names = {r["skill_name"] for r in all_recent}
    assert skill_names == {"dream", "garden"}


def test_extract_activity_errors(tmp_path):
    archive_file = tmp_path / "conv.jsonl"
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "kindle_list_books",
                        "arguments": "{}",
                    }
                }
            ],
        },
        {
            "role": "tool",
            "content": "[error: failed to fetch books list: Kindle session expired: redirected to Amazon sign-in]",
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "send_notification",
                        "arguments": json.dumps(
                            {
                                "title": "Scheduled task alert: kindle",
                                "message": "Kindle auth failed",
                                "priority": "high",
                            }
                        ),
                    }
                }
            ],
        },
        {"role": "assistant", "content": "Sync failed due to expired session."},
    ]
    with archive_file.open("w", encoding="utf-8") as f:
        for m in messages:
            f.write(json.dumps(m) + "\n")

    final, touched_vault, touched_ws, has_error, errors, recovered_errors = extract_activity(
        archive_file, include_workspace_files=True, include_errors=True
    )
    assert final == "Sync failed due to expired session."
    assert has_error is True
    assert len(errors) == 2
    assert any("Kindle session expired" in e for e in errors)
    assert any("Kindle auth failed" in e for e in errors)
    # The Kindle tool error had no successful recovery — it is a fault, not
    # recovered telemetry (#2451).
    assert recovered_errors == []


def test_run_record_recovered_tool_error_is_not_a_fault(tmp_path):
    """#2451: a transient tool error the run recovers from (a later successful
    tool result follows) is self-corrected telemetry, not a run failure.

    Reconstructed from `ambient-vibes`: a `vault_edit` hit a stale version,
    the agent re-read the page, and the edit succeeded. The run completed
    normally and must not hold the schedules board red.
    """
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "vault_edit",
                            "arguments": json.dumps({"page": "agent/pages/Vibes"}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: stale version for agent/pages/Vibes: expected 3, found 4]",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "vault_read", "arguments": json.dumps({"page": "agent/pages/Vibes"})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "page body"},
            {"role": "assistant", "content": "Updated the vibes page with the latest version."},
        ],
    )

    record = run_record(path)

    assert record["has_error"] is False
    assert record["errors"] == []
    assert len(record["recovered_errors"]) == 1
    assert "stale version" in record["recovered_errors"][0]
    assert record["final_message"] == "Updated the vibes page with the latest version."


def test_run_record_recovered_lookup_miss_is_not_a_fault(tmp_path):
    """#2451: a `vault_read` lookup that misses ("page not found") and is
    followed by further successful tool calls is a recovered retry, not a
    fault — reconstructed from `people-scout`."""
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "vault_read", "arguments": json.dumps({"page": "people/Michael Crone"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: vault page 'people/Michael Crone' not found. Did you mean: 'people/Michael Cronin'?]",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "vault_write",
                            "arguments": json.dumps({"page": "people/Jane Doe"}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "Wrote vault page 'people/Jane Doe'"},
            {"role": "assistant", "content": "Scouted two people."},
        ],
    )

    record = run_record(path)

    assert record["has_error"] is False
    assert record["errors"] == []
    assert len(record["recovered_errors"]) == 1
    assert "not found" in record["recovered_errors"][0]


def test_run_record_unrecovered_tool_error_is_a_fault(tmp_path):
    """#2451: a tool error with no successful recovery (no later successful
    tool result) is still a run-level failure."""
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "kindle_list_books", "arguments": "{}"}},
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: failed to fetch books list: Kindle session expired]",
            },
        ],
    )

    record = run_record(path)

    assert record["has_error"] is True
    assert len(record["errors"]) == 1
    assert "Kindle session expired" in record["errors"][0]
    assert record["recovered_errors"] == []


def test_run_record_high_priority_notification_is_a_fault(tmp_path):
    """#2451: a high/urgent `send_notification` alert stays a fault even when
    the run otherwise completes cleanly."""
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "send_notification",
                            "arguments": json.dumps(
                                {
                                    "title": "Scheduled task alert: kindle",
                                    "message": "Kindle auth failed",
                                    "priority": "high",
                                }
                            ),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "Notification queued"},
            {"role": "assistant", "content": "Sync failed due to expired session."},
        ],
    )

    record = run_record(path)

    assert record["has_error"] is True
    assert any("Kindle auth failed" in e for e in record["errors"])
    assert record["recovered_errors"] == []


def _write_jsonl(path, records):
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def test_extract_degradations_refusal_then_workaround(tmp_path):
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "activate_skill", "arguments": json.dumps({"name": "ambient-vibes"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: activation of skill 'ambient-vibes' was denied on an unattended turn]",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "workspace_read", "arguments": json.dumps({"path": "SKILL.md"})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "skill body"},
            {"role": "assistant", "content": "Completed the task successfully."},
        ],
    )

    degradations = extract_degradations(path)

    assert len(degradations) == 1
    assert degradations[0]["tool"] == "activate_skill"
    assert degradations[0]["later_tools"] == ["workspace_read"]
    assert "denied" in degradations[0]["refusal"]
    assert isinstance(degradations[0]["message_index"], int)
    # #2623: hard denials name their kind so telemetry can distinguish them
    # from policy/confirmation denials the run routes around.
    assert degradations[0]["kind"] == "hard"


def test_extract_degradations_policy_denial_rerouted_is_not_degraded(tmp_path):
    """#2623: a `requires explicit confirmation` policy denial on one segment
    of a piped shell chain, which the run routes around, is not degradation.

    Reconstructed from `freeze-sweep` (`conv://schedule-freeze-sweep-
    20261215-200010`): the first probe (`journalctl ... | grep ...`) was denied
    by the compound-command policy; the agent took a different route
    (`git rev-parse` / `git log`) to the same answer, journaled, and notified.
    The run was healthy — flagging it degraded drowned the mise signal.
    """
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "shell",
                            "arguments": json.dumps(
                                {"command": 'journalctl --since "2 hours ago" | grep -iE "starting decafclaw|failed"'}
                            ),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": (
                    "[error: command denied: Security monitor requires explicit confirmation: "
                    "Autonomous execution of chained shell command requires explicit confirmation: "
                    'segment 2 of 3 (`grep -iE "starting decafclaw|failed"`) follows `|`]'
                ),
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "shell",
                            "arguments": json.dumps({"command": "git -C decafclaw rev-parse HEAD"}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "a3a3f3bc8291d6a4805c4509800a70711c2e3f44"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c3",
                        "type": "function",
                        "function": {
                            "name": "shell",
                            "arguments": json.dumps(
                                {"command": "git -C decafclaw log a3a3f3bc..origin/main --oneline"}
                            ),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c3", "content": "3f2a1b0 docs: refresh mise docs"},
            {"role": "assistant", "content": "Freeze sweep complete; HEAD matches origin/main."},
        ],
    )

    # The rerouted policy denial is not silent degradation.
    assert extract_degradations(path) == []

    record = run_record(path)
    assert record["degraded"] is False
    assert record["has_error"] is False
    # The evidence is retained as typed telemetry naming the denial kind, so
    # consumers (mise-inspector) can render "shell chain denied, resumed"
    # instead of a bare "degraded run".
    assert len(record["policy_denials"]) == 1
    denial = record["policy_denials"][0]
    assert denial["kind"] == "policy"
    assert denial["tool"] == "shell"
    assert "requires explicit confirmation" in denial["refusal"]
    assert denial["later_tools"] == ["shell"]
    assert isinstance(denial["message_index"], int)
    # It also remains recovered-error telemetry, not lost.
    assert any("requires explicit confirmation" in e for e in record["recovered_errors"])


def test_extract_degradations_policy_denial_matches_title_cased_marker(tmp_path):
    """#2623: the shell tools emit `Blocked by security monitor` with a capital
    B, so a case-sensitive marker scan misses the denial the marker exists for.

    The tool output text is taken from `tests/test_shell_purpose.py`, which
    asserts the title-cased form.
    """
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": json.dumps({"command": "ls | head"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": (
                    "[error: command denied: Blocked by security monitor: "
                    "autonomous execution of chained shell command]"
                ),
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "shell", "arguments": json.dumps({"command": "ls"})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "README.md"},
        ],
    )

    assert extract_degradations(path) == []

    record = run_record(path)
    assert len(record["policy_denials"]) == 1
    denial = record["policy_denials"][0]
    assert denial["kind"] == "policy"
    assert "Blocked by security monitor" in denial["refusal"]
    assert denial["later_tools"] == ["shell"]


def test_extract_degradations_hard_marker_wins_over_policy_marker(tmp_path):
    """#2623: when a denial result carries both kinds of marker text, the hard
    marker wins — the genuine #2451 signal is never dismissed as policy chatter."""
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": json.dumps({"command": "rm -rf build/"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: command denied by user: the destructive command requires explicit confirmation]",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "workspace_read", "arguments": json.dumps({"path": "README.md"})},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "readme body"},
            {"role": "assistant", "content": "Proceeded without the denied command."},
        ],
    )

    degradations = extract_degradations(path)

    assert len(degradations) == 1
    assert degradations[0]["kind"] == "hard"
    assert run_record(path)["degraded"] is True


def test_extract_degradations_ignores_marker_in_successful_result(tmp_path):
    """A successful result that merely quotes a refusal phrase is not a refusal.

    Reconstructed from `schedule-dream-20261127-190004`: a run with 41 tool
    calls and zero denials reported four degradations, because each successful
    result happened to contain one of the marker phrases (#2050). The `vault_edit`
    case is the worst of them — it was reported as a refusal *because* it
    documented this very bug.
    """
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "vault_read",
                            "arguments": json.dumps({"page": "agent/journal/2026/2026-11-26"}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "500| Nothing reaps, so `os.kill(pid, 0)` still succeeds; the token was denied by user policy.",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "vault_edit", "arguments": json.dumps({"page": "agent/pages/Some Page"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c2",
                "content": (
                    "Edited vault page 'agent/pages/Some Page': replaced 1 occurrence(s)\n"
                    "+ error string `activation of skill 'X' was denied by user` is emitted "
                    "for unattended-turn denials where no user exists"
                ),
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c3",
                        "type": "function",
                        "function": {"name": "conversation_search", "arguments": json.dumps({"query": "kindle"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c3",
                "content": "Found 10 matching conversation entries: ... was denied ...",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c4",
                        "type": "function",
                        "function": {
                            "name": "vault_read",
                            "arguments": json.dumps({"page": "agent/journal/2026/2026-12-01"}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c4",
                "content": (
                    "## 2026-12-01 11:24\n"
                    "- Encountered [error: activation of skill 'email-ingest' was denied on an unattended turn: "
                    "workspace-tier skill with no standing grant].\n"
                ),
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c5",
                        "type": "function",
                        "function": {
                            "name": "vault_edit",
                            "arguments": json.dumps({"page": "agent/pages/ambient-vibes/2026-W49"}),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c5",
                "content": "Edited vault page 'agent/pages/ambient-vibes/2026-W49'",
            },
            {"role": "assistant", "content": "Consolidated 3 pages."},
        ],
    )

    assert extract_degradations(path) == []


def test_extract_degradations_ignores_assistant_marker_without_error(tmp_path):
    """Marker in a non-error *tool* result is not a refusal, error or not."""
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "dream_recent_runs", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "Found 8 dream run(s) in the last 7 day(s): ... activation denied by user ...",
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "vault_list", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": "1211 page(s)"},
            {"role": "assistant", "content": "Done."},
        ],
    )

    assert extract_degradations(path) == []


def test_extract_degradations_visible_failure_is_not_degraded(tmp_path):
    path = tmp_path / "archive.jsonl"
    _write_jsonl(
        path,
        [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "activate_skill", "arguments": json.dumps({"name": "ambient-vibes"})},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": "[error: activation of skill 'ambient-vibes' was denied on an unattended turn]",
            },
            {"role": "assistant", "content": "Could not proceed: activation was denied."},
        ],
    )

    assert extract_degradations(path) == []


def test_extract_degradations_clean_run(tmp_path):
    path = tmp_path / "archive.jsonl"
    _write_jsonl(path, [{"role": "assistant", "content": "All good."}])
    assert extract_degradations(path) == []


def test_collection_cache_serves_one_parse_per_archive(tmp_path, monkeypatch):
    """#2401: readers inside one collection pass share parsed records."""
    import decafclaw.scheduled_activity as scheduled_activity

    path = tmp_path / "archive.jsonl"
    _write_jsonl(path, [{"role": "assistant", "content": "All good."}])

    real_read = scheduled_activity.read_archive_records
    calls: list[str] = []

    def counting_read(p):
        calls.append(str(p))
        return real_read(p)

    monkeypatch.setattr(scheduled_activity, "read_archive_records", counting_read)

    with scheduled_activity.collection_cache() as cache:
        first = cache.get_or_parse(path, lambda: scheduled_activity.run_record(path))
        second = cache.get_or_parse(path, lambda: scheduled_activity.run_record(path))

    assert first == second
    assert first["final_message"] == "All good."
    assert calls == [str(path)], f"archive parsed more than once: {calls}"
    assert cache.parses == 1
    assert cache.hits == 1


def test_collection_cache_rereparses_changed_archive(tmp_path):
    """A fingerprint change (append) invalidates the cached record."""
    from decafclaw.scheduled_activity import ScheduledActivityCache

    cache = ScheduledActivityCache()
    path = tmp_path / "archive.jsonl"
    _write_jsonl(path, [{"role": "assistant", "content": "one"}])

    parses: list[int] = []

    def parse():
        parses.append(1)
        return {"size": path.stat().st_size}

    before = path.stat().st_size
    assert cache.get_or_parse(path, parse) == {"size": before}
    assert cache.get_or_parse(path, parse) == {"size": before}
    assert len(parses) == 1

    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "assistant", "content": "two"}) + "\n")

    after = path.stat().st_size
    assert after != before
    assert cache.get_or_parse(path, parse) == {"size": after}
    assert len(parses) == 2


def test_collect_scheduled_activity_uses_active_collection_cache(config, monkeypatch):
    """#2401: collect_scheduled_activity reads through the installed cache."""
    import decafclaw.scheduled_activity as scheduled_activity

    conv_id = f"schedule-dream-{(datetime.now() - timedelta(hours=1)).strftime('%Y%m%d-%H%M%S')}"
    append_message(config, conv_id, {"role": "assistant", "content": "Dreamed of electric sheep."})

    real_read = scheduled_activity.read_archive_records
    calls: list[str] = []

    def counting_read(p):
        calls.append(str(p))
        return real_read(p)

    monkeypatch.setattr(scheduled_activity, "read_archive_records", counting_read)

    with scheduled_activity.collection_cache():
        first = collect_scheduled_activity(config, hours=24)
        second = collect_scheduled_activity(config, hours=24)

    assert len(first) == 1
    assert first == second
    assert len(calls) == 1, f"archive parsed more than once inside one cache: {calls}"


def test_collect_scheduled_activity_without_cache_parses_directly(config):
    """Outside a collection pass, behavior is unchanged (no cache needed)."""
    conv_id = f"schedule-dream-{(datetime.now() - timedelta(hours=1)).strftime('%Y%m%d-%H%M%S')}"
    append_message(config, conv_id, {"role": "assistant", "content": "Dreamed of electric sheep."})

    records = collect_scheduled_activity(config, hours=24)
    assert len(records) == 1
    assert records[0]["final_message"] == "Dreamed of electric sheep."
    assert records[0]["archive_path"].endswith(f"{conv_id}/archive.jsonl")


def test_collect_scheduled_activity_skips_non_schedule_and_old_dirs(config, monkeypatch):
    """#2424: non-schedule dirs and out-of-window runs never trigger archive reads or child scans."""
    import decafclaw.conversation_paths as conversation_paths

    recent_id = f"schedule-dream-{(datetime.now() - timedelta(hours=1)).strftime('%Y%m%d-%H%M%S')}"
    old_id = f"schedule-dream-{(datetime.now() - timedelta(days=10)).strftime('%Y%m%d-%H%M%S')}"
    append_message(config, recent_id, {"role": "assistant", "content": "Recent"})
    append_message(config, old_id, {"role": "assistant", "content": "Old"})
    append_message(config, "web-user-chat", {"role": "assistant", "content": "Chat"})

    def _forbid_full_walk(_config):
        raise AssertionError("collect_scheduled_activity must not call iter_conversation_archives")

    monkeypatch.setattr(conversation_paths, "iter_conversation_archives", _forbid_full_walk)

    records = collect_scheduled_activity(config, hours=24)
    assert [r["conv_id"] for r in records] == [recent_id]
