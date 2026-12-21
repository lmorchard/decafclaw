"""Tests for git-versioned vault/agent snapshots and rollback (#2738).

Covers the issue's success conditions:
- initial repo creation (git-dir kept OUTSIDE the synced vault folder),
- a commit on dream/garden changes carrying conv_id/skill metadata,
- diff listing for a chosen snapshot,
- clean restore with embedding + backlink index refresh,
- dirty-tree refusal (manual edits are never silently overwritten).
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from decafclaw import vault_history
from decafclaw.media import ToolResult


def _write_agent_page(config, name: str, content: str) -> Path:
    d = config.vault_agent_pages_dir
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{name}.md"
    path.write_text(content, encoding="utf-8")
    return path


def _entry_texts(config, file_path: str) -> list[str]:
    from decafclaw.embeddings import _open_db

    with _open_db(config) as conn:
        rows = conn.execute("SELECT entry_text FROM memory_embeddings WHERE file_path = ?", (file_path,)).fetchall()
    return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Snapshot commits
# ---------------------------------------------------------------------------


class TestSnapshotCommits:
    @pytest.mark.asyncio
    async def test_first_snapshot_creates_repo_outside_vault(self, config):
        _write_agent_page(config, "Page", "v1")
        created = await vault_history.snapshot_if_dirty(
            config, skill="dream", conv_id="schedule-dream-x", phase="post-run"
        )
        assert created is True
        git_dir = vault_history.history_git_dir(config)
        assert git_dir.is_dir()
        assert (git_dir / "HEAD").exists()
        # The git directory must never live inside the synced vault.
        assert not git_dir.is_relative_to(config.vault_root.resolve())
        assert not (config.vault_agent_dir / ".git").exists()
        assert not (config.vault_root / ".git").exists()

    @pytest.mark.asyncio
    async def test_commit_records_skill_and_conv_id_metadata(self, config):
        _write_agent_page(config, "Page", "v1")
        created = await vault_history.snapshot_if_dirty(
            config, skill="dream", conv_id="schedule-dream-20261220-030000", phase="post-run"
        )
        assert created is True
        snaps = await vault_history.list_snapshots(config)
        assert len(snaps) == 1
        snap = snaps[0]
        assert snap["subject"] == "dream post-run snapshot"
        assert snap["conv_id"] == "schedule-dream-20261220-030000"
        paths = [f["path"] for f in snap["files"]]
        assert any(p.endswith("Page.md") for p in paths)
        assert any(f["status"] == "A" for f in snap["files"])

    @pytest.mark.asyncio
    async def test_clean_tree_makes_no_commit(self, config):
        _write_agent_page(config, "Page", "v1")
        assert await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="c1", phase="pre-run") is True
        # Nothing changed since the first commit — no second commit.
        assert await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="c2", phase="post-run") is False
        assert len(await vault_history.list_snapshots(config)) == 1

    @pytest.mark.asyncio
    async def test_each_run_change_records_its_own_commit(self, config):
        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        _write_agent_page(config, "Page", "v2")
        await vault_history.snapshot_if_dirty(config, skill="garden", conv_id="run-2", phase="post-run")
        snaps = await vault_history.list_snapshots(config)
        assert [s["conv_id"] for s in snaps] == ["run-2", "run-1"]  # newest first
        assert snaps[0]["subject"] == "garden post-run snapshot"

    @pytest.mark.asyncio
    async def test_fail_open_when_git_unavailable(self, config, monkeypatch):
        monkeypatch.setattr(vault_history.shutil, "which", lambda name: None)
        _write_agent_page(config, "Page", "v1")
        created = await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="c", phase="post-run")
        assert created is False
        assert await vault_history.list_snapshots(config) == []

    @pytest.mark.asyncio
    async def test_missing_agent_dir_is_noop(self, config):
        # No vault/agent directory at all: snapshot must not fail or create a repo.
        created = await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="c", phase="post-run")
        assert created is False


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


class TestRestore:
    @pytest.mark.asyncio
    async def test_restore_reverts_files_and_records_commit(self, config):
        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        _write_agent_page(config, "Page", "v2-bad-consolidation")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")

        result = await vault_history.restore_snapshot(config, first[:7], reason="bad merge")
        assert result["ok"] is True
        assert (config.vault_agent_pages_dir / "Page.md").read_text(encoding="utf-8") == "v1"

        snaps = await vault_history.list_snapshots(config)
        assert len(snaps) == 3  # run-1, run-2, restore
        assert snaps[0]["subject"].startswith("restore")
        assert snaps[0]["reverted_to"] == first

    @pytest.mark.asyncio
    async def test_restore_refuses_dirty_tree(self, config):
        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        # Manual edit that no run has committed yet.
        _write_agent_page(config, "Page", "manual-uncommitted-edit")

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is False
        assert "uncommitted" in result["error"].lower()
        # The manual edit must survive untouched.
        assert (config.vault_agent_pages_dir / "Page.md").read_text(encoding="utf-8") == "manual-uncommitted-edit"

    @pytest.mark.asyncio
    async def test_restore_preserves_untracked_manual_files(self, config):
        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        _write_agent_page(config, "Page", "v2")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")
        # User hand-writes a brand-new page in Obsidian — untracked, never snapshotted.
        manual = config.vault_agent_pages_dir / "Handwritten.md"
        manual.write_text("my own notes", encoding="utf-8")

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is True
        assert (config.vault_agent_pages_dir / "Page.md").read_text(encoding="utf-8") == "v1"
        assert manual.read_text(encoding="utf-8") == "my own notes"

    @pytest.mark.asyncio
    async def test_restore_refuses_untracked_collision(self, config):
        # run-1 has Page.md; run-2 deletes it; the user then hand-recreates the
        # same path (untracked). Restoring run-1 would overwrite manual content.
        page = _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        page.unlink()
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")
        page.write_text("manual-recreation", encoding="utf-8")

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is False
        assert "untracked" in result["error"].lower()
        assert page.read_text(encoding="utf-8") == "manual-recreation"

    @pytest.mark.asyncio
    async def test_restore_unknown_ref_errors(self, config):
        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        result = await vault_history.restore_snapshot(config, "no-such-ref")
        assert result["ok"] is False
        assert "no-such-ref" in result["error"]

    @pytest.mark.asyncio
    async def test_restore_without_history_errors(self, config):
        result = await vault_history.restore_snapshot(config, "HEAD")
        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_restore_refreshes_embedding_index(self, config):
        _write_agent_page(config, "Page", "v1-content-marker")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        _write_agent_page(config, "Page", "v2-content-marker")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")
        # Simulate an index built from the bad state.
        from decafclaw.embeddings import index_entry

        await index_entry(config, "agent/pages/Page.md", "v2-content-marker", source_type="page")
        assert any("v2-content-marker" in t for t in _entry_texts(config, "agent/pages/Page.md"))

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is True
        texts = _entry_texts(config, "agent/pages/Page.md")
        assert any("v1-content-marker" in t for t in texts), texts
        assert not any("v2-content-marker" in t for t in texts), texts

    @pytest.mark.asyncio
    async def test_restore_removes_embeddings_for_pages_deleted_at_target(self, config):
        # run-1 adds A.md + B.md; run-2 adds C.md. Restoring run-1 must delete
        # C.md from the worktree AND drop its embedding rows.
        _write_agent_page(config, "A", "a-content")
        _write_agent_page(config, "B", "b-content")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        _write_agent_page(config, "C", "c-content")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")
        from decafclaw.embeddings import index_entry

        await index_entry(config, "agent/pages/C.md", "c-content", source_type="page")
        assert _entry_texts(config, "agent/pages/C.md")

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is True
        assert not (config.vault_agent_pages_dir / "C.md").exists()
        assert _entry_texts(config, "agent/pages/C.md") == []
        assert (config.vault_agent_pages_dir / "A.md").read_text(encoding="utf-8") == "a-content"

    @pytest.mark.asyncio
    async def test_restore_refreshes_backlink_index(self, config):
        from decafclaw.backlinks import load_index

        _write_agent_page(config, "A", "links to [[B]]")
        _write_agent_page(config, "B", "the target")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]

        _write_agent_page(config, "A", "no links here")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")

        result = await vault_history.restore_snapshot(config, first, reason="rollback")
        assert result["ok"] is True
        index = load_index(config)
        assert "agent/pages/B.md" in index
        assert any(src.endswith("A.md") for src in index["agent/pages/B.md"])


# ---------------------------------------------------------------------------
# Scheduled dream/garden hooks
# ---------------------------------------------------------------------------


def _make_bus_and_manager(config):
    from decafclaw.conversation_manager import ConversationManager
    from decafclaw.events import EventBus

    bus = EventBus()
    return bus, ConversationManager(config, bus)


class TestScheduleHooks:
    @pytest.mark.asyncio
    async def test_dream_task_snapshots_before_and_after(self, config):
        from decafclaw.schedules import ScheduleTask, run_schedule_task

        # A manual edit pending before the run must be captured pre-run.
        _write_agent_page(config, "Manual", "user edit before run")

        task = ScheduleTask(
            name="dream-task",
            schedule="0 3 * * *",
            body="dream pass",
            source="bundled",
            path=Path("/fake"),
            required_skills=["dream", "vault"],
        )

        async def fake_run(ctx, user_message, history, **kwargs):
            # The dream turn writes a consolidated page mid-run.
            _write_agent_page(config, "Consolidated", "new insight")
            return ToolResult(text="HEARTBEAT_OK")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run):
            bus, manager = _make_bus_and_manager(config)
            result = await run_schedule_task(config, bus, manager, task, conv_id=None)

        assert result["is_ok"] is True
        snaps = await vault_history.list_snapshots(config)
        subjects = [s["subject"] for s in snaps]
        assert "dream pre-run snapshot" in subjects
        assert "dream post-run snapshot" in subjects
        post = next(s for s in snaps if s["subject"] == "dream post-run snapshot")
        assert post["conv_id"].startswith("schedule-dream-task-")
        paths = [f["path"] for f in post["files"]]
        assert any(p.endswith("Consolidated.md") for p in paths)

    @pytest.mark.asyncio
    async def test_garden_task_snapshots(self, config):
        from decafclaw.schedules import ScheduleTask, run_schedule_task

        task = ScheduleTask(
            name="garden-task",
            schedule="0 3 * * 0",
            body="garden pass",
            source="bundled",
            path=Path("/fake"),
            required_skills=["garden", "vault"],
        )

        async def fake_run(ctx, user_message, history, **kwargs):
            _write_agent_page(config, "Tidied", "merged page")
            return ToolResult(text="HEARTBEAT_OK")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run):
            bus, manager = _make_bus_and_manager(config)
            await run_schedule_task(config, bus, manager, task, conv_id=None)

        snaps = await vault_history.list_snapshots(config)
        subjects = [s["subject"] for s in snaps]
        assert "garden post-run snapshot" in subjects

    @pytest.mark.asyncio
    async def test_non_dream_task_does_not_snapshot(self, config):
        from decafclaw.schedules import ScheduleTask, run_schedule_task

        task = ScheduleTask(
            name="newsletter-task",
            schedule="0 5 * * *",
            body="compose",
            source="bundled",
            path=Path("/fake"),
            required_skills=["newsletter"],
        )

        async def fake_run(ctx, user_message, history, **kwargs):
            _write_agent_page(config, "Should-Not-Exist", "x")
            return ToolResult(text="HEARTBEAT_OK")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run):
            bus, manager = _make_bus_and_manager(config)
            await run_schedule_task(config, bus, manager, task, conv_id=None)

        assert await vault_history.list_snapshots(config) == []

    @pytest.mark.asyncio
    async def test_task_named_dream_without_required_skills_snapshots(self, config):
        from decafclaw.schedules import ScheduleTask, run_schedule_task

        task = ScheduleTask(
            name="dream",
            schedule="0 3 * * *",
            body="dream pass",
            source="bundled",
            path=Path("/fake"),
        )

        async def fake_run(ctx, user_message, history, **kwargs):
            _write_agent_page(config, "Page", "v1")
            return ToolResult(text="HEARTBEAT_OK")

        with patch("decafclaw.agent.run_agent_turn", side_effect=fake_run):
            bus, manager = _make_bus_and_manager(config)
            await run_schedule_task(config, bus, manager, task, conv_id=None)

        snaps = await vault_history.list_snapshots(config)
        assert any(s["subject"] == "dream post-run snapshot" for s in snaps)


# ---------------------------------------------------------------------------
# Vault tools (log / diff / restore)
# ---------------------------------------------------------------------------


class TestVaultSnapshotTools:
    @pytest.mark.asyncio
    async def test_tools_registered_via_skill_loader(self, ctx):
        from decafclaw.skills import discover_skills
        from decafclaw.tools.skill_tools import activate_skill_internal

        skills = discover_skills(ctx.config)
        vault_info = next(s for s in skills if s.name == "vault")
        await activate_skill_internal(ctx, vault_info)

        assert "vault_snapshot_log" in ctx.tools.extra
        assert "vault_snapshot_restore" in ctx.tools.extra
        def_names = {d["function"]["name"] for d in ctx.tools.extra_definitions}
        assert "vault_snapshot_log" in def_names
        assert "vault_snapshot_restore" in def_names

    @pytest.mark.asyncio
    async def test_log_tool_lists_snapshots(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_log

        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")

        result = await tool_vault_snapshot_log(ctx)
        assert isinstance(result, ToolResult)
        assert "dream post-run snapshot" in result.text
        assert "run-1" in result.text

    @pytest.mark.asyncio
    async def test_log_tool_empty_history(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_log

        result = await tool_vault_snapshot_log(ctx)
        assert isinstance(result, ToolResult)
        assert "no vault snapshots" in result.text.lower()

    @pytest.mark.asyncio
    async def test_log_tool_shows_diff_for_ref(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_log

        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        _write_agent_page(config, "Page", "v2")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")

        snaps = await vault_history.list_snapshots(config)
        result = await tool_vault_snapshot_log(ctx, ref=snaps[0]["short_sha"])
        assert isinstance(result, ToolResult)
        assert "-v1" in result.text
        assert "+v2" in result.text

    @pytest.mark.asyncio
    async def test_log_tool_unknown_ref_errors(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_log

        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        result = await tool_vault_snapshot_log(ctx, ref="bogus-ref")
        assert isinstance(result, ToolResult)
        assert result.text.startswith("[error:")

    @pytest.mark.asyncio
    async def test_restore_tool_clean_restore(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_restore

        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]
        _write_agent_page(config, "Page", "v2-bad")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-2", phase="post-run")

        result = await tool_vault_snapshot_restore(ctx, first[:7], reason="bad merge")
        assert isinstance(result, ToolResult)
        assert not result.text.startswith("[error:")
        assert (config.vault_agent_pages_dir / "Page.md").read_text(encoding="utf-8") == "v1"

    @pytest.mark.asyncio
    async def test_restore_tool_dirty_tree_refusal(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_restore

        _write_agent_page(config, "Page", "v1")
        await vault_history.snapshot_if_dirty(config, skill="dream", conv_id="run-1", phase="post-run")
        first = (await vault_history.list_snapshots(config))[0]["sha"]
        _write_agent_page(config, "Page", "manual edit")

        result = await tool_vault_snapshot_restore(ctx, first)
        assert result.text.startswith("[error:")
        assert "uncommitted" in result.text.lower()
        assert (config.vault_agent_pages_dir / "Page.md").read_text(encoding="utf-8") == "manual edit"

    @pytest.mark.asyncio
    async def test_restore_tool_without_history_errors(self, ctx, config):
        from decafclaw.skills.vault._snapshots import tool_vault_snapshot_restore

        result = await tool_vault_snapshot_restore(ctx, "HEAD")
        assert result.text.startswith("[error:")
