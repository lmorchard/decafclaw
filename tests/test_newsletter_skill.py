"""Tests for the newsletter bundled skill."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw.context import TaskMode
from decafclaw.media import ToolResult
from decafclaw.skills.newsletter.tools import (
    SkillConfig,
    _collect_scheduled_activity,
    _collect_vault_changes,
    _parse_conv_id,
    newsletter_list_scheduled_activity,
    newsletter_list_vault_changes,
    newsletter_publish,
    newsletter_scheduled_faults,
)

# ---------------------------------------------------------------------------
# Blocker 3: integration test — skill-loader pipeline registers all tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_newsletter_tools_register_via_skill_loader(ctx):
    """Self-reference guard: newsletter's SKILL.md + tools.py must expose
    the three tools via the skill-registration pipeline.

    This is the regression test for the missing TOOLS/TOOL_DEFINITIONS bug:
    without those dicts the tools are invisible at runtime even though the
    skill activates without errors.
    """
    from decafclaw.skills import discover_skills
    from decafclaw.tools.skill_tools import activate_skill_internal

    skills = discover_skills(ctx.config)
    newsletter_info = next((s for s in skills if s.name == "newsletter"), None)
    assert newsletter_info is not None, "newsletter skill not found in bundled skills"
    assert newsletter_info.has_native_tools, "newsletter skill should have native tools"

    await activate_skill_internal(ctx, newsletter_info)

    assert "newsletter_list_scheduled_activity" in ctx.tools.extra
    assert "newsletter_list_vault_changes" in ctx.tools.extra
    assert "newsletter_list_recent_memories" in ctx.tools.extra
    assert "newsletter_publish" in ctx.tools.extra

    # All four should also have definitions
    def_names = {d["function"]["name"] for d in ctx.tools.extra_definitions}
    assert "newsletter_list_scheduled_activity" in def_names
    assert "newsletter_list_vault_changes" in def_names
    assert "newsletter_list_recent_memories" in def_names
    assert "newsletter_publish" in def_names


def test_skill_config_defaults():
    cfg = SkillConfig()
    assert cfg.window_hours == 24
    assert cfg.email_enabled is False
    assert cfg.email_recipients == []
    assert cfg.email_subject_prefix == "[decafclaw newsletter]"
    assert cfg.vault_page_enabled is True
    assert cfg.vault_folder == "agent/journal/newsletters"


def _write_sched_conv(ws: Path, skill: str, ts: datetime, records: list[dict]) -> str:
    """Helper: write a synthetic scheduled-task conversation archive."""
    conv_id = f"schedule-{skill}-{ts.strftime('%Y%m%d-%H%M%S')}"
    conv_dir = ws / "conversations" / conv_id
    conv_dir.mkdir(parents=True, exist_ok=True)
    path = conv_dir / "archive.jsonl"
    with path.open("w") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    return conv_id


def _local_naive_to_utc(naive: datetime) -> datetime:
    """Convert a naive local datetime to UTC — mirrors the _parse_conv_id logic."""
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    return naive.replace(tzinfo=local_tz).astimezone(timezone.utc)


def test_parse_conv_id_basic():
    name, ts = _parse_conv_id("schedule-dream-20260424-073015")
    assert name == "dream"
    # Timestamp is naive local time in the conv_id; compare against expected UTC.
    expected_utc = _local_naive_to_utc(datetime(2026, 4, 24, 7, 30, 15))
    assert ts == expected_utc


def test_parse_conv_id_hyphenated_name():
    name, ts = _parse_conv_id("schedule-linkding-ingest-20260424-073015")
    assert name == "linkding-ingest"
    expected_utc = _local_naive_to_utc(datetime(2026, 4, 24, 7, 30, 15))
    assert ts == expected_utc


def test_parse_conv_id_timezone_correctness():
    """Timestamp in conv_id is naive local time; parsed result must be UTC.

    Write a synthetic conv_id using ``datetime.now()`` (naive local, exactly
    as ``schedules.py`` does), then assert the parsed UTC datetime is within
    a few seconds of the expected UTC equivalent.  Works regardless of the
    host timezone — no hard-coded offset.
    """
    one_hour_ago_local = datetime.now() - timedelta(hours=1)
    ts_str = one_hour_ago_local.strftime("%Y%m%d-%H%M%S")
    conv_id = f"schedule-test-{ts_str}"

    parsed = _parse_conv_id(conv_id)
    assert parsed is not None
    _name, ts_utc = parsed

    expected_utc = datetime.now(timezone.utc) - timedelta(hours=1)
    # Allow a 5-second tolerance for execution time between datetime.now() calls.
    assert abs((ts_utc - expected_utc).total_seconds()) < 5


def test_parse_conv_id_invalid():
    assert _parse_conv_id("chat-abc-def") is None
    assert _parse_conv_id("schedule-only") is None


def test_list_scheduled_activity_window_filter(ctx):
    ws = ctx.config.workspace_path
    now = datetime.now(timezone.utc)
    in_window = now - timedelta(hours=2)
    out_of_window = now - timedelta(hours=48)

    _write_sched_conv(
        ws,
        "dream",
        in_window,
        [
            {"role": "assistant", "content": "Dream complete. Noted 3 patterns."},
        ],
    )
    _write_sched_conv(
        ws,
        "garden",
        out_of_window,
        [
            {"role": "assistant", "content": "Gardened vault."},
        ],
    )

    result = _collect_scheduled_activity(ctx, hours=24)

    assert len(result) == 1
    assert result[0]["skill_name"] == "dream"
    assert result[0]["final_message"] == "Dream complete. Noted 3 patterns."


def test_list_scheduled_activity_dir_layout(ctx):
    """A schedule conv stored in the new {id}/archive.jsonl layout is found."""
    ws = ctx.config.workspace_path
    now = datetime.now(timezone.utc)
    in_window = now - timedelta(hours=2)
    conv_id = f"schedule-dream-{in_window.astimezone().strftime('%Y%m%d-%H%M%S')}"
    conv_dir = ws / "conversations" / conv_id
    conv_dir.mkdir(parents=True, exist_ok=True)
    with (conv_dir / "archive.jsonl").open("w") as fh:
        fh.write(json.dumps({"role": "assistant", "content": "Dir-layout dream done."}) + "\n")

    result = _collect_scheduled_activity(ctx, hours=24)

    assert len(result) == 1
    assert result[0]["skill_name"] == "dream"
    assert result[0]["conv_id"] == conv_id
    assert result[0]["final_message"] == "Dir-layout dream done."


def test_list_scheduled_activity_extracts_vault_pages(ctx):
    ws = ctx.config.workspace_path
    now = datetime.now(timezone.utc)

    _write_sched_conv(
        ws,
        "dream",
        now - timedelta(hours=1),
        [
            {
                "role": "assistant",
                "content": "Writing pages.",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "vault_write",
                            "arguments": json.dumps({"page": "Insight A", "content": "..."}),
                        },
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "vault_journal_append", "arguments": json.dumps({"content": "note"})},
                    },
                ],
            },
            {"role": "assistant", "content": "Done."},
        ],
    )

    result = _collect_scheduled_activity(ctx, hours=24)
    assert result[0]["vault_pages_touched"] == ["Insight A"]
    assert result[0]["final_message"] == "Done."


def test_list_scheduled_activity_excludes_self(ctx):
    ws = ctx.config.workspace_path
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ws, "newsletter", now - timedelta(hours=3), [{"role": "assistant", "content": "prior newsletter"}]
    )
    _write_sched_conv(ws, "dream", now - timedelta(hours=2), [{"role": "assistant", "content": "dreamed"}])

    result = _collect_scheduled_activity(ctx, hours=24)
    skills = {r["skill_name"] for r in result}
    assert "newsletter" not in skills
    assert "dream" in skills


@pytest.mark.asyncio
async def test_list_scheduled_activity_returns_tool_result(ctx):
    ws = ctx.config.workspace_path
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ws,
        "dream",
        now - timedelta(hours=1),
        [
            {"role": "assistant", "content": "Dream done."},
        ],
    )
    _write_sched_conv(
        ws,
        "garden",
        now - timedelta(hours=2),
        [
            {"role": "assistant", "content": "Garden done."},
        ],
    )

    result = await newsletter_list_scheduled_activity(ctx, hours=24)

    assert isinstance(result, ToolResult)
    assert "2" in result.text
    assert isinstance(result.data["activity"], list)
    assert len(result.data["activity"]) == 2


def test_list_scheduled_activity_final_with_tool_calls(ctx):
    """An assistant record with BOTH content and tool_calls still contributes
    to final_message — this is the shape real archives take most of the time."""
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ctx.config.workspace_path,
        "garden",
        now - timedelta(hours=1),
        [
            {"role": "assistant", "content": "Starting garden sweep."},
            {
                "role": "assistant",
                "content": "Pruning old pages.",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "vault_write", "arguments": json.dumps({"page": "P"})},
                    }
                ],
            },
        ],
    )
    activity = _collect_scheduled_activity(ctx, hours=24)
    assert activity[0]["final_message"] == "Pruning old pages."


# ---------------------------------------------------------------------------
# newsletter_list_vault_changes tests
# ---------------------------------------------------------------------------


def test_list_vault_changes_window(ctx, tmp_path):
    vault = tmp_path / "vault"
    (vault / "agent").mkdir(parents=True)
    ctx.config.vault.vault_path = str(vault)

    recent = vault / "agent" / "recent.md"
    recent.write_text("hello")

    old = vault / "agent" / "old.md"
    old.write_text("world")
    old_ts = time.time() - (48 * 3600)
    os.utime(old, (old_ts, old_ts))

    result = _collect_vault_changes(ctx, hours=24)
    paths = {r["path"] for r in result}
    assert "agent/recent.md" in paths
    assert "agent/old.md" not in paths


def test_list_vault_changes_empty_vault(ctx, tmp_path):
    ctx.config.vault.vault_path = str(tmp_path / "nonexistent")
    result = _collect_vault_changes(ctx, hours=24)
    assert result == []


def test_list_vault_changes_excludes_newsletter_folder(ctx, tmp_path):
    """The tool's own output folder should not show up as 'vault changes'
    to avoid self-reference in subsequent newsletters."""
    from decafclaw.skills.newsletter import tools as m

    vault = tmp_path / "vault"
    (vault / "agent" / "journal" / "newsletters").mkdir(parents=True)
    ctx.config.vault.vault_path = str(vault)

    # Default SkillConfig has vault_folder = "agent/journal/newsletters"
    m._skill_config = SkillConfig()

    newsletter_file = vault / "agent" / "journal" / "newsletters" / "2026-04-24.md"
    newsletter_file.write_text("prior newsletter")

    other = vault / "agent" / "Note.md"
    other.write_text("real note")

    result = _collect_vault_changes(ctx, hours=24)
    paths = {r["path"] for r in result}
    assert "agent/Note.md" in paths
    assert not any("newsletters" in p for p in paths)


@pytest.mark.asyncio
async def test_list_vault_changes_returns_tool_result(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    (vault / "p.md").write_text("x")

    result = await newsletter_list_vault_changes(ctx, hours=24)
    assert isinstance(result, ToolResult)
    assert "1" in result.text
    assert result.data["changes"][0]["path"] == "p.md"


# ---------------------------------------------------------------------------
# newsletter_publish tests — Task 4: interactive branch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_interactive_returns_markdown(ctx, tmp_path):
    # TaskMode.INTERACTIVE = interactive / !newsletter
    ctx.task_mode = TaskMode.INTERACTIVE

    result = await newsletter_publish(ctx, markdown="# hello\n\nbody")
    assert isinstance(result, ToolResult)
    assert result.text == "# hello\n\nbody"

    # No side effects
    assert not (Path(ctx.config.workspace_path) / "newsletter" / "archive").exists()
    assert not (Path(ctx.config.workspace_path) / "newsletter" / "last_run.json").exists()


@pytest.mark.asyncio
async def test_publish_interactive_force_delivery_runs_full_path(ctx, tmp_path):
    """`!newsletter send` smoke-test: interactive ctx + force_delivery=True
    bypasses the short-circuit and runs the same archive + delivery path
    as a scheduled run."""
    ctx.task_mode = TaskMode.INTERACTIVE  # interactive

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(email_enabled=False, vault_page_enabled=False)

    result = await newsletter_publish(
        ctx,
        markdown="# smoke\n\nbody",
        subject_hint="test",
        force_delivery=True,
    )
    assert isinstance(result, ToolResult)
    # Scheduled-branch tool result, NOT bare markdown.
    assert "Newsletter archived" in result.text

    workspace = Path(ctx.config.workspace_path)
    archive_files = list((workspace / "newsletter" / "archive").glob("*.md"))
    assert len(archive_files) == 1
    assert archive_files[0].read_text() == "# smoke\n\nbody"
    assert (workspace / "newsletter" / "last_run.json").exists()


# ---------------------------------------------------------------------------
# newsletter_publish tests — Task 5: scheduled branch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_scheduled_writes_archive_and_advances_state(ctx, tmp_path):
    ctx.task_mode = TaskMode.SCHEDULED

    # No email, no vault target — just verify archive + last_run
    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(email_enabled=False, vault_page_enabled=False)

    result = await newsletter_publish(ctx, markdown="# hi\n\nnews", subject_hint="today")
    assert isinstance(result, ToolResult)

    workspace = Path(ctx.config.workspace_path)
    archive_dir = workspace / "newsletter" / "archive"
    archive_files = list(archive_dir.glob("*.md"))
    assert len(archive_files) == 1
    assert archive_files[0].read_text() == "# hi\n\nnews"

    last_run = workspace / "newsletter" / "last_run.json"
    assert last_run.exists()
    data = json.loads(last_run.read_text())
    assert "last_run_utc" in data
    assert "window_end_utc" in data


@pytest.mark.asyncio
async def test_publish_scheduled_empty_stub(ctx, tmp_path):
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(email_enabled=False, vault_page_enabled=False)

    result = await newsletter_publish(ctx, markdown="", has_content=False)
    assert isinstance(result, ToolResult)

    workspace = Path(ctx.config.workspace_path)
    archive_dir = workspace / "newsletter" / "archive"
    archive_files = list(archive_dir.glob("*.md"))
    assert len(archive_files) == 1
    assert "nothing to report" in archive_files[0].read_text().lower()

    last_run = workspace / "newsletter" / "last_run.json"
    assert last_run.exists()


@pytest.mark.asyncio
async def test_publish_scheduled_archive_suffix_on_conflict(ctx, tmp_path):
    ctx.task_mode = TaskMode.SCHEDULED
    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(email_enabled=False, vault_page_enabled=False)

    await newsletter_publish(ctx, markdown="a")
    await newsletter_publish(ctx, markdown="b")

    workspace = Path(ctx.config.workspace_path)
    archive_dir = workspace / "newsletter" / "archive"
    names = sorted(p.name for p in archive_dir.glob("*.md"))
    assert len(names) == 2
    # Second write should be suffixed -1
    assert any("-1.md" in n for n in names)


# ---------------------------------------------------------------------------
# newsletter_publish tests — Task 6: email delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_scheduled_email_delivery(ctx, tmp_path, monkeypatch):
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=True,
        email_recipients=["les@example.com", "alt@example.com"],
        email_subject_prefix="[nlx]",
        vault_page_enabled=False,
    )

    calls = []

    async def fake_send_mail(config, *, to, subject, body, **kwargs):
        calls.append({"to": to, "subject": subject, "body": body})

    monkeypatch.setattr(m, "send_mail", fake_send_mail)

    result = await newsletter_publish(ctx, markdown="# hi\n\nstuff", subject_hint="two things")

    assert len(calls) == 1
    assert calls[0]["to"] == ["les@example.com", "alt@example.com"]
    assert "[nlx]" in calls[0]["subject"]
    assert "two things" in calls[0]["subject"]
    assert calls[0]["body"] == "# hi\n\nstuff"

    assert "email" in result.data["delivered_targets"]


@pytest.mark.asyncio
async def test_publish_scheduled_email_skipped_when_empty(ctx, tmp_path, monkeypatch):
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=True,
        email_recipients=["x@y.z"],
        vault_page_enabled=False,
    )
    calls = []

    async def fake_send_mail(config, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(m, "send_mail", fake_send_mail)

    await newsletter_publish(ctx, markdown="", has_content=False)
    assert calls == []


# ---------------------------------------------------------------------------
# newsletter_publish tests — Task 7: vault-page delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_scheduled_vault_page_delivery(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=False,
        vault_page_enabled=True,
        vault_folder="agent/journal/newsletters",
    )

    result = await newsletter_publish(ctx, markdown="# today\n\nstuff")

    vault_root = Path(ctx.config.vault_root)
    vault_files = list((vault_root / "agent" / "journal" / "newsletters").glob("*.md"))
    assert len(vault_files) == 1
    assert vault_files[0].read_text() == "# today\n\nstuff"
    assert "vault_page" in result.data["delivered_targets"]


@pytest.mark.asyncio
async def test_publish_scheduled_vault_page_conflict_suffix(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    ctx.task_mode = TaskMode.SCHEDULED
    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=False,
        vault_page_enabled=True,
        vault_folder="agent/journal/newsletters",
    )
    await newsletter_publish(ctx, markdown="a")
    await newsletter_publish(ctx, markdown="b")

    vault_root = Path(ctx.config.vault_root)
    vault_files = sorted(p.name for p in (vault_root / "agent" / "journal" / "newsletters").glob("*.md"))
    assert len(vault_files) == 2
    assert any("-1.md" in n for n in vault_files)


# ---------------------------------------------------------------------------
# newsletter_publish tests — Task 8: per-target failure isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_target_failure_isolation(ctx, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=True,
        email_recipients=["x@y.z"],
        vault_page_enabled=True,
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(m, "send_mail", boom)

    result = await newsletter_publish(ctx, markdown="# alive\n\nstill going")

    workspace = Path(ctx.config.workspace_path)
    vault_root = Path(ctx.config.vault_root)

    # Archive still happened
    archive_files = list((workspace / "newsletter" / "archive").glob("*.md"))
    assert len(archive_files) == 1
    # Vault page still delivered
    vault_files = list((vault_root / "agent" / "journal" / "newsletters").glob("*.md"))
    assert len(vault_files) == 1
    # Email NOT in delivered_targets
    assert "email" not in result.data["delivered_targets"]
    assert "vault_page" in result.data["delivered_targets"]
    # last_run still advanced
    assert (workspace / "newsletter" / "last_run.json").exists()


# ---------------------------------------------------------------------------
# Task 10: end-to-end scheduled publish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_end_to_end_scheduled_publish(ctx, tmp_path, monkeypatch):
    vault = tmp_path / "e2e_vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    ctx.task_mode = TaskMode.SCHEDULED

    # Seed: one scheduled-task conversation and one recent vault page
    now = datetime.now(timezone.utc)
    workspace = Path(ctx.config.workspace_path)
    _write_sched_conv(
        workspace,
        "dream",
        now - timedelta(hours=2),
        [
            {
                "role": "assistant",
                "content": "Writing pages.",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "vault_write", "arguments": json.dumps({"page": "Pattern A"})},
                    }
                ],
            },
            {"role": "assistant", "content": "Dreamed. 2 patterns surfaced."},
        ],
    )
    (vault / "agent").mkdir(parents=True, exist_ok=True)
    (vault / "agent" / "Pattern A.md").write_text("body")

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=True,
        email_recipients=["u@x.y"],
        vault_page_enabled=True,
    )
    sent = []

    async def fake_send_mail(config, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(m, "send_mail", fake_send_mail)

    # Simulate the agent's tool-call sequence
    activity_result = await newsletter_list_scheduled_activity(ctx, hours=24)
    changes_result = await newsletter_list_vault_changes(ctx, hours=24)
    activity = activity_result.data["activity"]
    changes = changes_result.data["changes"]
    assert len(activity) == 1
    assert len(changes) >= 1

    composed = (
        f"# Newsletter\n\nDream surfaced 2 patterns including [[Pattern A]].\n"
        f"\nPages modified: {len(changes)}. Tasks run: {len(activity)}.\n"
    )
    result = await newsletter_publish(ctx, markdown=composed, subject_hint="dreams")

    # Archive written
    assert len(list((workspace / "newsletter" / "archive").glob("*.md"))) == 1
    # Vault page delivered
    assert len(list((vault / "agent" / "journal" / "newsletters").glob("*.md"))) == 1
    # Email sent
    assert len(sent) == 1
    assert "dreams" in sent[0]["subject"]
    # State advanced
    assert (workspace / "newsletter" / "last_run.json").exists()
    # Result data accurate
    assert set(result.data["delivered_targets"]) == {"email", "vault_page"}


# ---------------------------------------------------------------------------
# Fix 3: vault_pages_touched deduplication
# ---------------------------------------------------------------------------


def test_extract_activity_deduplicates_vault_pages(ctx):
    """If the same page is written twice in one run, vault_pages_touched
    should contain it only once (insertion order preserved)."""
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ctx.config.workspace_path,
        "dream",
        now - timedelta(hours=1),
        [
            {
                "role": "assistant",
                "content": "Writing.",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "vault_write",
                            "arguments": json.dumps({"page": "Page X", "content": "v1"}),
                        },
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "vault_write",
                            "arguments": json.dumps({"page": "Page X", "content": "v2"}),
                        },
                    },
                    {
                        "id": "c3",
                        "type": "function",
                        "function": {
                            "name": "vault_write",
                            "arguments": json.dumps({"page": "Page Y", "content": "y"}),
                        },
                    },
                ],
            },
        ],
    )
    result = _collect_scheduled_activity(ctx, hours=24)
    touched = result[0]["vault_pages_touched"]
    assert touched == ["Page X", "Page Y"], f"Expected deduped list preserving order, got {touched!r}"
    assert len(touched) == 2


def test_is_status_token_classification():
    """Status-token heuristic: short ALL_CAPS_UNDERSCORE strings are tokens;
    narrative text (lowercase, mixed case, multi-line, long) is not."""
    from decafclaw.skills.newsletter.tools import _is_status_token

    # Tokens
    assert _is_status_token("HEARTBEAT_OK")
    assert _is_status_token("OK")
    assert _is_status_token("DONE")
    assert _is_status_token("STATUS_OK")
    assert _is_status_token("")
    assert _is_status_token("   ")

    # Not tokens — real narrative
    assert not _is_status_token("I have completed the scheduled task.")
    assert not _is_status_token("dream cycle complete")
    assert not _is_status_token("HEARTBEAT_OK\n\nExtra detail")
    assert not _is_status_token("Status: OK, processed 5 items")
    # Too long to be a token
    assert not _is_status_token("A" * 60)


def test_extract_activity_skips_status_tokens(ctx):
    """If the last assistant content is a status token like HEARTBEAT_OK,
    final_message should fall back to the previous narrative content."""
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ctx.config.workspace_path,
        "mastodon-ingest",
        now - timedelta(hours=1),
        [
            {"role": "assistant", "content": "I fetched 5 posts and ingested them into the vault."},
            {"role": "tool", "content": "tool result"},
            {"role": "assistant", "content": "HEARTBEAT_OK"},
        ],
    )
    result = _collect_scheduled_activity(ctx, hours=24)
    assert len(result) == 1
    assert result[0]["final_message"] == ("I fetched 5 posts and ingested them into the vault.")


def test_extract_activity_only_status_token_yields_empty_final(ctx):
    """If the ONLY assistant text in a run is a status token, final_message
    should be empty — not the status token."""
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ctx.config.workspace_path,
        "dream",
        now - timedelta(hours=1),
        [
            {"role": "assistant", "content": "HEARTBEAT_OK"},
        ],
    )
    result = _collect_scheduled_activity(ctx, hours=24)
    assert len(result) == 1
    assert result[0]["final_message"] == ""


# ---------------------------------------------------------------------------
# Window argument: `!newsletter 7d` etc. — compact time-range spec
# ---------------------------------------------------------------------------


def test_parse_window_basic_units():
    from decafclaw.skills.newsletter.tools import _parse_window

    assert _parse_window("24h") == 24
    assert _parse_window("1h") == 1
    assert _parse_window("7d") == 7 * 24
    assert _parse_window("1d") == 24
    assert _parse_window("2w") == 2 * 7 * 24
    assert _parse_window("1w") == 7 * 24


def test_parse_window_tolerates_case_and_whitespace():
    from decafclaw.skills.newsletter.tools import _parse_window

    assert _parse_window(" 7D ") == 7 * 24
    assert _parse_window("48H") == 48


def test_parse_window_rejects_malformed():
    import pytest

    from decafclaw.skills.newsletter.tools import _parse_window

    for bad in ["", "7", "7days", "abc", "-5d", "0d", "7m"]:
        with pytest.raises(ValueError):
            _parse_window(bad)


@pytest.mark.asyncio
async def test_list_scheduled_activity_window_arg(ctx):
    """When `window` is passed to the tool, it overrides `hours` and the
    tool summary reflects the window string."""
    now = datetime.now(timezone.utc)
    # Activity 3 days ago — outside 24h window, inside 7d
    _write_sched_conv(
        ctx.config.workspace_path,
        "dream",
        now - timedelta(days=3),
        [
            {"role": "assistant", "content": "Dream three days back."},
        ],
    )
    # Default 24h: should miss
    default_result = await newsletter_list_scheduled_activity(ctx)
    assert len(default_result.data["activity"]) == 0
    # window=7d: should hit
    wide_result = await newsletter_list_scheduled_activity(ctx, window="7d")
    assert len(wide_result.data["activity"]) == 1
    assert wide_result.data["hours"] == 7 * 24
    assert wide_result.data["window"] == "7d"
    assert "7d" in wide_result.text


@pytest.mark.asyncio
async def test_list_scheduled_activity_window_precedence_over_hours(ctx):
    """`window` takes precedence when both are supplied."""
    now = datetime.now(timezone.utc)
    _write_sched_conv(
        ctx.config.workspace_path,
        "dream",
        now - timedelta(days=3),
        [
            {"role": "assistant", "content": "old."},
        ],
    )
    result = await newsletter_list_scheduled_activity(ctx, hours=1, window="7d")
    # window=7d wins over hours=1 → should include the 3-day-old record
    assert len(result.data["activity"]) == 1
    assert result.data["hours"] == 7 * 24


@pytest.mark.asyncio
async def test_list_scheduled_activity_invalid_window_returns_error(ctx):
    result = await newsletter_list_scheduled_activity(ctx, window="7years")
    assert "[error:" in result.text
    assert result.data is None or "activity" not in (result.data or {})


@pytest.mark.asyncio
async def test_list_vault_changes_window_arg(ctx, tmp_path):
    """Same window semantics apply to the vault-changes tool."""
    import os

    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    # A file touched 3 days ago
    old = vault / "old.md"
    old.write_text("x")
    old_ts = time.time() - (3 * 24 * 3600)
    os.utime(old, (old_ts, old_ts))
    # Default 24h: miss
    default = await newsletter_list_vault_changes(ctx)
    assert len(default.data["changes"]) == 0
    # window=7d: hit
    wide = await newsletter_list_vault_changes(ctx, window="7d")
    assert len(wide.data["changes"]) == 1
    assert wide.data["hours"] == 7 * 24
    assert "7d" in wide.text


# ---------------------------------------------------------------------------
# Fix 2: vault_folder path-traversal sandboxing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_vault_folder_traversal_blocked(ctx, tmp_path):
    """A malicious vault_folder must not write outside the vault root."""
    vault = tmp_path / "vault"
    vault.mkdir()
    escape_target = tmp_path / "escape"
    ctx.config.vault.vault_path = str(vault)
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    for bad_folder in ["../escape", "../../tmp/evil"]:
        m._skill_config = SkillConfig(
            email_enabled=False,
            vault_page_enabled=True,
            vault_folder=bad_folder,
        )
        result = await newsletter_publish(ctx, markdown="# bad\n\nevil content")
        # vault_page must NOT be in delivered_targets
        assert "vault_page" not in result.data["delivered_targets"], (
            f"vault_folder={bad_folder!r} should have been blocked"
        )
        # No files should be written outside the vault root
        assert not escape_target.exists(), f"vault_folder={bad_folder!r} escaped the vault root"


@pytest.mark.asyncio
async def test_publish_vault_folder_absolute_blocked(ctx, tmp_path):
    """An absolute vault_folder must be rejected."""
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)
    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=False,
        vault_page_enabled=True,
        vault_folder=str(tmp_path / "evil"),
    )
    result = await newsletter_publish(ctx, markdown="# bad\n\nevil content")
    assert "vault_page" not in result.data["delivered_targets"]
    assert not (tmp_path / "evil").exists()


# ---------------------------------------------------------------------------
# HTML email rendering and wiki-link resolution tests
# ---------------------------------------------------------------------------


def test_newsletter_template_is_loaded_from_a_separate_file():
    """The email shell lives in template.html and is read once at import.

    A template literal cannot use real CSS braces without escaping every one,
    so the shell moved to a plain HTML file (#1379). This asserts the module
    reads that file and that the content placeholder appears exactly once.
    """
    from decafclaw.skills.newsletter.tools import (
        _CONTENT_PLACEHOLDER,
        _NEWSLETTER_TEMPLATE,
        _TEMPLATE_PATH,
    )

    assert _TEMPLATE_PATH.name == "template.html"
    assert _TEMPLATE_PATH.is_file()
    assert _NEWSLETTER_TEMPLATE == _TEMPLATE_PATH.read_text(encoding="utf-8")
    assert _NEWSLETTER_TEMPLATE.count(_CONTENT_PLACEHOLDER) == 1
    # Real CSS braces, not the doubled braces an f-string literal required.
    assert "{{" not in _NEWSLETTER_TEMPLATE
    assert "}}" not in _NEWSLETTER_TEMPLATE


def test_render_newsletter_email_golden_output():
    """Pin the full rendered email for a fixed input.

    This is the golden the template file must reproduce byte for byte; it
    catches brace handling, placeholder insertion, and CSS drift.
    """
    from decafclaw.skills.newsletter.tools import render_newsletter_email

    _plain, html = render_newsletter_email("# Digest\n\nHello **world**.", None)

    expected = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    body {
      margin: 0;
      padding: 0;
      background-color: #f8fafc;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      color: #1e293b;
      line-height: 1.6;
    }
    .container {
      max-width: 640px;
      margin: 20px auto;
      background: #ffffff;
      border: 1px solid #e2e8f0;
      border-radius: 8px;
      overflow: hidden;
      box-shadow: 0 1px 3px rgba(0,0,0,0.05);
    }
    .header {
      background: #0f172a;
      color: #ffffff;
      padding: 24px 32px;
    }
    .header h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 600;
      letter-spacing: -0.01em;
    }
    .content {
      padding: 32px;
      font-size: 15px;
    }
    .content h1, .content h2, .content h3, .content h4 {
      color: #0f172a;
      margin-top: 24px;
      margin-bottom: 12px;
      font-weight: 600;
      line-height: 1.3;
    }
    .content h1 { font-size: 22px; border-bottom: 1px solid #e2e8f0; padding-bottom: 8px; }
    .content h2 { font-size: 18px; border-bottom: 1px solid #f1f5f9; padding-bottom: 6px; }
    .content h3 { font-size: 16px; }
    .content p { margin: 0 0 16px 0; }
    .content ul, .content ol { margin: 0 0 16px 0; padding-left: 24px; }
    .content li { margin-bottom: 6px; }
    .content a { color: #2563eb; text-decoration: none; }
    .content a:hover { text-decoration: underline; }
    .content blockquote {
      margin: 16px 0;
      padding: 12px 16px;
      border-left: 4px solid #cbd5e1;
      background: #f8fafc;
      color: #475569;
      font-style: italic;
    }
    .content code {
      background: #f1f5f9;
      padding: 2px 5px;
      border-radius: 4px;
      font-size: 0.9em;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    .content pre {
      background: #0f172a;
      color: #f8fafc;
      padding: 16px;
      border-radius: 6px;
      overflow-x: auto;
      font-size: 13px;
    }
    .content pre code {
      background: transparent;
      padding: 0;
      color: inherit;
    }
    .content hr {
      border: 0;
      border-top: 1px solid #e2e8f0;
      margin: 24px 0;
    }
    .footer {
      border-top: 1px solid #e2e8f0;
      padding: 20px 32px;
      font-size: 12px;
      color: #64748b;
      background: #f8fafc;
      text-align: center;
    }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>☕ DecafClaw Newsletter</h1>
    </div>
    <div class="content">
      <h1>Digest</h1>
<p>Hello <strong>world</strong>.</p>

    </div>
    <div class="footer">
      Sent autonomously by DecafClaw
    </div>
  </div>
</body>
</html>
"""
    assert html == expected


def test_render_newsletter_email_internal_vault_link_ignores_frontmatter_external_url(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    # Vault page with external source URL in frontmatter (e.g. a bookmarked page)
    page_file = vault / "agent" / "pages" / "bookmarks" / "My Bookmark.md"
    page_file.parent.mkdir(parents=True)
    page_file.write_text(
        "---\nurl: https://example.com/article\ntitle: My Bookmark\n---\nArticle content here.",
        encoding="utf-8",
    )

    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = "Check out [[agent/pages/bookmarks/My Bookmark]] for details."
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    expected_url = "http://decafclaw:18880/?vault=agent%2Fpages%2Fbookmarks%2FMy%20Bookmark"
    assert f"agent/pages/bookmarks/My Bookmark ({expected_url})" in plain
    assert f'<a href="{expected_url}">agent/pages/bookmarks/My Bookmark</a>' in html
    assert "https://example.com/article" not in html


def test_render_newsletter_email_internal_deep_link(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    # Vault page with no external URL
    page_file = vault / "agent" / "pages" / "Internal Project.md"
    page_file.parent.mkdir(parents=True)
    page_file.write_text("# Internal Project\n\nNotes here.", encoding="utf-8")

    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = "See [[Internal Project]] or [[Internal Project|Project Alias]]."
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    expected_url = "http://decafclaw:18880/?vault=agent%2Fpages%2FInternal%20Project"
    assert f"Internal Project ({expected_url})" in plain
    assert f"Project Alias ({expected_url})" in plain
    assert f'<a href="{expected_url}">Internal Project</a>' in html
    assert f'<a href="{expected_url}">Project Alias</a>' in html


def test_render_newsletter_email_missing_page_fallback(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = "Refer to [[Nonexistent Page]] here."
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    assert plain == "Refer to Nonexistent Page here."
    assert '<span style="display:inline-block' in html
    assert "#Nonexistent Page" in html
    assert "<a href=" not in html


@pytest.mark.asyncio
async def test_publish_scheduled_sends_html_body(ctx, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    page_file = vault / "agent" / "pages" / "Note.md"
    page_file.parent.mkdir(parents=True)
    page_file.write_text("---\nurl: https://example.com/note\n---\nNote content", encoding="utf-8")

    ctx.task_mode = TaskMode.SCHEDULED

    from decafclaw.skills.newsletter import tools as m

    m._skill_config = SkillConfig(
        email_enabled=True,
        email_recipients=["reader@example.com"],
        vault_page_enabled=False,
        web_base_url="http://decafclaw:18880",
    )

    calls = []

    async def fake_send_mail(config, *, to, subject, body, html_body=None, **kwargs):
        calls.append({"to": to, "subject": subject, "body": body, "html_body": html_body})

    monkeypatch.setattr(m, "send_mail", fake_send_mail)

    result = await newsletter_publish(ctx, markdown="# Hello\n\nCheck [[Note]].", subject_hint="issue 1")

    assert len(calls) == 1
    assert calls[0]["to"] == ["reader@example.com"]
    expected_url = "http://decafclaw:18880/?vault=agent%2Fpages%2FNote"
    assert f"Note ({expected_url})" in calls[0]["body"]
    assert calls[0]["html_body"] is not None
    assert f'<a href="{expected_url}">Note</a>' in calls[0]["html_body"]
    assert "email" in result.data["delivered_targets"]


def test_render_newsletter_email_escapes_fallback_and_disables_raw_html(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = 'Check [[<script>alert("xss")</script>]] and raw <img src="x" onerror="alert(1)">.'
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    # Raw script in fallback should be escaped
    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert '<span style="display:inline-block' in html
    # Raw HTML image tag should NOT be rendered as an HTML element
    assert '<img src="x"' not in html


def test_render_newsletter_email_backticked_wiki_links(ctx, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    ctx.config.vault.vault_path = str(vault)

    page_file = vault / "agent" / "pages" / "Signal Decay.md"
    page_file.parent.mkdir(parents=True)
    page_file.write_text("# Signal Decay\n\nRadio recovery notes.", encoding="utf-8")

    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = (
        "Check `[[Signal Decay]]` and `[[Signal Decay|Alias]]` alongside `[[Missing]]`.\n"
        "- `[[agent/pages/Signal Decay]]`"
    )
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    expected_url = "http://decafclaw:18880/?vault=agent%2Fpages%2FSignal%20Decay"
    assert f'<a href="{expected_url}">Signal Decay</a>' in html
    assert f'<a href="{expected_url}">Alias</a>' in html
    assert '<span style="display:inline-block' in html
    assert "#Missing" in html
    # Ensure backticks were not left around markdown link syntax
    assert f"`[{expected_url}]`" not in html
    assert "`<a href=" not in html
    # Plain text should not have backticks around substituted links
    assert f"Signal Decay ({expected_url})" in plain
    assert f"`Signal Decay ({expected_url})`" not in plain


def test_render_newsletter_email_backticked_markdown_link(ctx, tmp_path):
    from decafclaw.skills.newsletter.tools import render_newsletter_email

    md = "Refer to `[Documentation](https://example.com/docs)` for details."
    plain, html = render_newsletter_email(md, ctx.config, base_url="http://decafclaw:18880")

    assert '<a href="https://example.com/docs">Documentation</a>' in html
    assert "`<a href=" not in html
    assert "[Documentation](https://example.com/docs)" in plain


# ---------------------------------------------------------------------------
# newsletter_list_recent_memories tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_recent_memories_when_mem0_disabled(ctx):
    """When mem0 extension is absent or disabled, fails safe with 0 memories."""
    from decafclaw.skills.newsletter.tools import newsletter_list_recent_memories

    ctx.config.extensions = {}
    res = await newsletter_list_recent_memories(ctx, hours=24)
    assert res.data is not None
    assert res.data["enabled"] is False
    assert res.data["memories"] == []
    assert res.data["total"] == 0
    assert "Mem0 memory extension is not active" in res.text


@pytest.mark.asyncio
async def test_list_recent_memories_when_qdrant_unreachable(ctx, monkeypatch):
    """When Qdrant raises an exception, fails safe without crashing."""
    import sys
    from unittest.mock import MagicMock

    from decafclaw.config import ExtensionConfig
    from decafclaw.skills.newsletter.tools import newsletter_list_recent_memories

    ctx.config.extensions = {
        "mem0": ExtensionConfig(
            type="mem0",
            enabled=True,
            options={"qdrant_url": "http://invalid-host:6333"},
        )
    }

    # Mock QdrantClient to raise
    class FakeQdrantClient:
        def __init__(self, *args, **kwargs):
            raise ConnectionError("Host not found")

    fake_client_module = MagicMock()
    fake_models_module = MagicMock()
    fake_client_module.QdrantClient = FakeQdrantClient

    monkeypatch.setitem(sys.modules, "qdrant_client", fake_client_module)
    monkeypatch.setitem(sys.modules, "qdrant_client.models", fake_models_module)

    res = await newsletter_list_recent_memories(ctx, hours=24)
    assert res.data is not None
    assert res.data["enabled"] is False
    assert res.data["memories"] == []
    assert "Host not found" in res.text


@pytest.mark.asyncio
async def test_list_recent_memories_success(ctx, monkeypatch):
    """When mem0 is enabled and Qdrant returns points, lists them chronologically."""
    import sys
    from unittest.mock import MagicMock

    from decafclaw.config import ExtensionConfig
    from decafclaw.skills.newsletter.tools import newsletter_list_recent_memories

    ctx.config.extensions = {
        "mem0": ExtensionConfig(
            type="mem0",
            enabled=True,
            options={"qdrant_url": "http://myriad-docker:6333"},
        )
    }

    class FakePoint:
        def __init__(self, point_id, data, created_at):
            self.id = point_id
            self.payload = {"data": data, "created_at": created_at, "user_id": "default"}

    class FakeQdrantClient:
        def __init__(self, *args, **kwargs):
            pass

        def scroll(self, collection_name, scroll_filter, limit, with_payload):
            return [
                FakePoint("p1", "Learned fact A", "2026-11-18T01:00:00Z"),
                FakePoint("p2", "Learned fact B", "2026-11-18T02:00:00Z"),
            ], None

    fake_client_module = MagicMock()
    fake_models_module = MagicMock()
    fake_client_module.QdrantClient = FakeQdrantClient

    monkeypatch.setitem(sys.modules, "qdrant_client", fake_client_module)
    monkeypatch.setitem(sys.modules, "qdrant_client.models", fake_models_module)

    res = await newsletter_list_recent_memories(ctx, hours=24)
    assert res.data is not None
    assert res.data["enabled"] is True
    assert res.data["total"] == 2
    assert len(res.data["memories"]) == 2
    assert res.data["memories"][0]["memory"] == "Learned fact A"
    assert res.data["memories"][1]["memory"] == "Learned fact B"
    assert "Found 2 memory fact(s)" in res.text


def _degraded_run(ws, when):
    _write_sched_conv(
        ws,
        "ambient-vibes",
        when,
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


def test_scheduled_activity_marks_silent_degradation(ctx):
    ws = ctx.config.workspace_path
    _degraded_run(ws, datetime.now(timezone.utc) - timedelta(hours=1))

    result = _collect_scheduled_activity(ctx, hours=24)

    assert len(result) == 1
    assert result[0]["degraded"] is True
    assert result[0]["degradations"][0]["tool"] == "activate_skill"
    assert result[0]["degradations"][0]["later_tools"] == ["workspace_read"]


@pytest.mark.asyncio
async def test_scheduled_faults_returns_checklist(ctx):
    ws = ctx.config.workspace_path
    _degraded_run(ws, datetime.now(timezone.utc) - timedelta(hours=1))

    result = await newsletter_scheduled_faults(ctx, hours=24)

    assert isinstance(result, ToolResult)
    assert "- [ ]" in result.text
    assert "ambient-vibes" in result.text
    assert "workspace_read" in result.text
    assert result.data["degraded_count"] == 1
    assert result.data["faults"][0]["degraded"] is True


@pytest.mark.asyncio
async def test_scheduled_faults_empty(ctx):
    result = await newsletter_scheduled_faults(ctx, hours=24)

    assert isinstance(result, ToolResult)
    assert "No degraded" in result.text
    assert result.data["degraded_count"] == 0
    assert result.data["faults"] == []


# ---------------------------------------------------------------------------
# Mise en Place probe (#2322)
# ---------------------------------------------------------------------------


def _naive_local(hours_ago: float) -> datetime:
    """Naive local datetime `hours_ago` before now — the format conv_ids use."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).astimezone().replace(tzinfo=None)


def _write_newsletter(config, name: str, body: str, *, in_vault: bool = False, age_hours: float = 0.0) -> Path:
    """Helper: write a synthetic newsletter edition into the vault folder or workspace archive."""
    if in_vault:
        directory = config.vault_root / "agent/journal/newsletters"
    else:
        directory = config.workspace_path / "newsletter" / "archive"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(body, encoding="utf-8")
    if age_hours:
        ts = time.time() - age_hours * 3600
        os.utime(path, (ts, ts))
    return path


def test_mise_probe_missing_archive_is_idle(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    section = newsletter_mise_probe(ctx)

    assert section.status == "idle"
    assert section.attention_count == 0
    assert section.data["tier1_items"] == []
    assert section.data["post_newsletter_faults"] == []


@pytest.mark.asyncio
async def test_mise_probe_discovered_via_registry(ctx):
    """Acceptance criterion: MiseRegistry.collect discovers the bundled
    newsletter probe automatically — no manual registration."""
    from decafclaw.mise import MiseRegistry

    snapshot = await MiseRegistry(include_core=False).collect(ctx, sections=["newsletter"])

    section = snapshot.section("newsletter")
    assert section is not None, "newsletter probe must be discovered from the bundled skill"
    assert section.status == "idle"


def test_mise_probe_clean_newsletter_is_ok(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nA calm night; nothing needed review.\n")

    section = newsletter_mise_probe(ctx)

    assert section.status == "ok"
    assert section.attention_count == 0
    assert "2026-12-08" in section.summary
    assert section.data["date"] == "2026-12-08"


def test_mise_probe_extracts_title_from_multiline_edition(ctx):
    """#2400: without re.MULTILINE, _H1_RE.search() never matched the H1 on
    line 1 of a multi-line edition, so data["title"] degraded to None."""

    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    body = (
        "# DecafClaw Morning Dispatch: 2026-12-10\n"
        "\n"
        "A calm night; most systems behaved themselves.\n"
        "\n"
        "## Vault Changes\n"
        "- No notable changes tonight.\n"
    )
    _write_newsletter(ctx.config, "2026-12-10.md", body)

    section = newsletter_mise_probe(ctx)

    assert section.status == "ok"
    assert section.data["title"] == "DecafClaw Morning Dispatch: 2026-12-10"


def test_mise_probe_extracts_title_with_yaml_frontmatter(ctx):
    """#2400: the H1 can sit below a YAML frontmatter block — still a
    multi-line document, still needs re.MULTILINE to match."""

    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    body = (
        "---\n"
        "title: Stale frontmatter title\n"
        "tags: [newsletter, dispatch]\n"
        "---\n"
        "\n"
        "# DecafClaw Morning Dispatch: 2026-12-11\n"
        "\n"
        "Prose after the frontmatter block.\n"
    )
    _write_newsletter(ctx.config, "2026-12-11.md", body)

    section = newsletter_mise_probe(ctx)

    assert section.data["title"] == "DecafClaw Morning Dispatch: 2026-12-11"


def test_mise_probe_tier1_extraction(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    body = (
        "# 2026-12-08\n\nNarrative.\n\n"
        "## On the Bench\n"
        "- [ ] **Draft ready for review:** *Foo* (`2026-12-08-foo`)\n"
        "- Kindle sync failed: session expired\n"
        "  - nested detail that must not count as an item\n"
        "\n## Needs review: Degraded Scheduled Runs\n"
        "- [ ] **dream** — `schedule-dream-20261208-073000`\n"
        "  - Refusal: denied by user\n"
        "\n## Vault Changes\n"
        "- not a Tier-1 section\n"
    )
    _write_newsletter(ctx.config, "2026-12-08.md", body)

    section = newsletter_mise_probe(ctx)

    assert section.status == "ripe"
    assert section.attention_count == 3
    items = section.data["tier1_items"]
    assert [item["item"] for item in items] == [
        "**Draft ready for review:** *Foo* (`2026-12-08-foo`)",
        "Kindle sync failed: session expired",
        "**dream** — `schedule-dream-20261208-073000`",
    ]
    assert items[0]["section"] == "On the Bench"
    assert items[2]["section"].startswith("Needs review")
    assert "3 Tier-1 items" in section.summary


def test_mise_probe_tier1_items_are_bounded(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    bullets = "\n".join(f"- item {i}" for i in range(25))
    _write_newsletter(ctx.config, "2026-12-08.md", f"# 2026-12-08\n\n## On the Bench\n{bullets}\n")

    section = newsletter_mise_probe(ctx)

    # Bounds-capped: the snapshot must never carry unbounded newsletter prose.
    assert len(section.data["tier1_items"]) == 10
    assert section.attention_count == 10


def test_mise_probe_tier1_item_text_is_truncated(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\n## On the Bench\n- " + "x" * 500 + "\n")

    section = newsletter_mise_probe(ctx)

    assert len(section.data["tier1_items"][0]["item"]) == 160


def test_mise_probe_post_newsletter_error_counts_as_fault(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", age_hours=2)
    ws = ctx.config.workspace_path
    # Fault AFTER the newsletter was written — must surface.
    _write_sched_conv(
        ws,
        "kindle",
        _naive_local(1),
        [{"role": "tool", "content": "[error: Kindle session expired]"}],
    )
    # Run BEFORE the newsletter — must not count.
    _write_sched_conv(
        ws,
        "dream",
        _naive_local(5),
        [{"role": "tool", "content": "[error: something broke]"}],
    )

    section = newsletter_mise_probe(ctx)

    assert section.status == "fault"
    assert section.attention_count == 1
    faults = section.data["post_newsletter_faults"]
    assert [f["skill_name"] for f in faults] == ["kindle"]
    assert "1 post-newsletter fault" in section.summary


def test_mise_probe_post_newsletter_degraded_run_counts_as_fault(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", age_hours=2)
    _degraded_run(ctx.config.workspace_path, _naive_local(1))

    section = newsletter_mise_probe(ctx)

    assert section.status == "fault"
    assert section.attention_count == 1
    assert section.data["post_newsletter_faults"][0]["degraded"] is True


def test_mise_probe_post_newsletter_recovered_retry_is_not_a_fault(ctx):
    """#2451: a run that hit a transient tool error and recovered (a later
    successful tool result) must not fault the newsletter section."""
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", age_hours=2)
    _write_sched_conv(
        ctx.config.workspace_path,
        "ambient-vibes",
        _naive_local(1),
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

    section = newsletter_mise_probe(ctx)

    assert section.status == "ok"
    assert section.data["post_newsletter_faults"] == []


def test_mise_probe_excludes_newsletter_own_runs(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", age_hours=2)
    _write_sched_conv(
        ctx.config.workspace_path,
        "newsletter",
        _naive_local(1),
        [{"role": "tool", "content": "[error: boom]"}],
    )

    section = newsletter_mise_probe(ctx)

    assert section.attention_count == 0
    assert section.status == "ok"


def test_mise_probe_fault_pointers_are_conv_links(ctx, monkeypatch):
    """#2424: the probe must reuse archive_path from collect_scheduled_activity
    instead of walking iter_conversation_archives. #2448: fault pointers are
    ``conv://<conv_id>`` links that navigate to the run's transcript, not raw
    host archive paths."""
    import decafclaw.conversation_paths as conversation_paths
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", age_hours=2)
    conv_id = _write_sched_conv(
        ctx.config.workspace_path,
        "kindle",
        _naive_local(1),
        [{"role": "tool", "content": "[error: Kindle session expired]"}],
    )

    def _forbid_full_walk(_config):
        raise AssertionError("newsletter_mise_probe must not call iter_conversation_archives")

    monkeypatch.setattr(conversation_paths, "iter_conversation_archives", _forbid_full_walk)

    section = newsletter_mise_probe(ctx)

    assert len(section.pointers) >= 2
    assert f"conv://{conv_id}" in section.pointers
    assert not any("archive.jsonl" in pointer for pointer in section.pointers)


def test_mise_probe_vault_pointer(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n", in_vault=True)

    section = newsletter_mise_probe(ctx)

    assert "[[agent/journal/newsletters/2026-12-08]]" in section.pointers


def test_mise_probe_archive_pointer(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    path = _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n")

    section = newsletter_mise_probe(ctx)

    assert str(path) in section.pointers


def test_mise_probe_honors_configured_vault_folder(ctx):
    from decafclaw.skills.newsletter.tools import newsletter_mise_probe

    ctx.config.skills["newsletter"] = {"vault_folder": "custom/letters"}
    directory = ctx.config.vault_root / "custom/letters"
    directory.mkdir(parents=True)
    (directory / "2026-12-08.md").write_text("# 2026-12-08\n\nclean\n", encoding="utf-8")

    section = newsletter_mise_probe(ctx)

    assert section.status == "ok"
    assert "[[custom/letters/2026-12-08]]" in section.pointers


def test_mise_probe_needs_no_init(ctx, monkeypatch):
    """The probe reads settings from ``config`` directly; ``init()`` state
    must not be consulted (PR #2356 discovery contract)."""
    from decafclaw.skills.newsletter import tools as newsletter_tools

    class _ExplodingHolder:
        def __getattr__(self, name):
            raise AssertionError(f"newsletter mise probe touched init state ({name})")

    monkeypatch.setattr(newsletter_tools, "_skill_config", _ExplodingHolder())
    _write_newsletter(ctx.config, "2026-12-08.md", "# 2026-12-08\n\nclean\n")

    section = newsletter_tools.newsletter_mise_probe(ctx)

    assert section.status == "ok"


def test_core_mise_has_no_newsletter_coupling():
    """Acceptance criterion: core mise.py stays free of newsletter imports
    or hardcoded newsletter paths."""
    import inspect

    from decafclaw import mise

    source = inspect.getsource(mise)
    assert "newsletter" not in source.lower()
