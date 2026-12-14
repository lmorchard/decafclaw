"""Tests for conversation compaction."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.archive import append_message, write_compacted_history
from decafclaw.compaction import (
    DECISIONS_PROMPT_ADDENDUM,
    SUMMARY_PREFIX,
    SweepEvidence,
    _await_memory_sweep,
    _build_compaction_user_input,
    _build_sweep_user_input,
    _extract_file_operations,
    _extract_previous_summary,
    _load_sweep_prompt,
    _make_sweep_tool,
    _run_memory_sweep,
    _split_into_turns,
    compact_history,
    estimate_history_tokens,
    estimate_tokens,
    flatten_messages,
)
from decafclaw.context_types import InjectionCursors
from decafclaw.media import ToolResult


class TestSplitIntoTurns:
    def test_basic_turns(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "how are you"},
            {"role": "assistant", "content": "fine"},
        ]
        turns = _split_into_turns(messages)
        assert len(turns) == 2
        assert turns[0][0]["content"] == "hello"
        assert turns[1][0]["content"] == "how are you"

    def test_turn_with_tool_calls(self):
        messages = [
            {"role": "user", "content": "search for X"},
            {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "shell"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "result"},
            {"role": "assistant", "content": "found it"},
            {"role": "user", "content": "thanks"},
            {"role": "assistant", "content": "welcome"},
        ]
        turns = _split_into_turns(messages)
        assert len(turns) == 2
        assert len(turns[0]) == 4  # user + assistant(tool) + tool + assistant
        assert len(turns[1]) == 2  # user + assistant

    def test_single_turn(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        turns = _split_into_turns(messages)
        assert len(turns) == 1

    def test_empty_messages(self):
        assert _split_into_turns([]) == []

    def test_starts_with_non_user(self):
        # e.g., a conversation summary at the start
        messages = [
            {"role": "user", "content": "[Conversation summary]: stuff"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        turns = _split_into_turns(messages)
        assert len(turns) == 2


class TestFlattenMessages:
    def test_basic_conversation(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        result = flatten_messages(messages)
        assert "User: hello" in result
        assert "Assistant: hi there" in result

    def test_skips_tail_notes(self):
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "skill_hint", "content": "<preempt_skill_hint>x</preempt_skill_hint>"},
            {"role": "context_status", "content": "[Context: ~10 / 100 tokens (10%), 1 messages]"},
            {"role": "assistant", "content": "hi there"},
        ]
        result = flatten_messages(messages)
        assert "preempt_skill_hint" not in result
        assert "[Context:" not in result
        assert "User: hello" in result

    def test_tool_calls_and_results(self):
        messages = [
            {"role": "user", "content": "run ls"},
            {"role": "assistant", "content": "Let me check.", "tool_calls": [{"function": {"name": "shell"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "file1.txt\nfile2.txt"},
            {"role": "assistant", "content": "Found 2 files."},
        ]
        result = flatten_messages(messages)
        assert "User: run ls" in result
        assert "Assistant: Let me check." in result
        assert "[called tools: shell]" in result
        assert "Tool result (tc1):" in result
        assert "Assistant: Found 2 files." in result

    def test_truncates_long_tool_results(self):
        messages = [
            {"role": "tool", "tool_call_id": "tc1", "content": "x" * 1000},
        ]
        result = flatten_messages(messages)
        assert "..." in result
        assert len(result) < 1000

    def test_wake_sentinel_never_reaches_the_summary(self):
        messages = [
            {"role": "wake_trigger", "content": "reply with BACKGROUND_WAKE_OK to remain silent"},
            {"role": "assistant", "content": "BACKGROUND_WAKE_OK — log rotation completed."},
            {"role": "assistant", "content": "", "suppress_user_message": True},
        ]
        result = flatten_messages(messages)
        assert "BACKGROUND_WAKE_OK" not in result
        assert "wake_trigger" not in result
        assert "log rotation completed." in result
        assert "Assistant: [silent wake]" in result

    def test_truncates_long_vault_retrieval_and_references(self):
        messages = [
            {"role": "vault_retrieval", "content": "v" * 1000},
            {"role": "vault_references", "content": "r" * 1000},
        ]
        result = flatten_messages(messages)
        assert "vault_retrieval: " + "v" * 500 + "..." in result
        assert "vault_references: " + "r" * 500 + "..." in result

    def test_skips_turn_error_rows(self):
        """The human-facing turn_error row carries the raw provider error and
        must never be summarized into the compaction input (#2188 review)."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "turn_error", "content": "provider exploded: 429 rate limit exceeded"},
            {"role": "assistant", "content": "hi there"},
        ]
        result = flatten_messages(messages)
        assert "provider exploded" not in result
        assert "turn_error" not in result
        assert "User: hello" in result
        assert "Assistant: hi there" in result


class TestEstimateTokens:
    def test_basic(self):
        assert estimate_tokens("1234") == 1
        assert estimate_tokens("12345678") == 2
        assert estimate_tokens("") == 0


class TestEstimateHistoryTokens:
    def test_does_not_truncate_tool_results(self):
        """The meter must see preserved tool output, not the summarizer's
        500-char preview (#1823)."""
        messages = [{"role": "tool", "tool_call_id": "tc1", "content": "x" * 40_000}]
        assert estimate_history_tokens(messages) >= 10_000
        assert estimate_history_tokens(messages) > estimate_tokens(flatten_messages(messages)) * 10

    def test_counts_tool_call_arguments(self):
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc1", "function": {"name": "shell", "arguments": '{"command": "' + "y" * 4000 + '"}'}}
                ],
            }
        ]
        assert estimate_history_tokens(messages) >= 1000

    def test_skips_metadata_roles(self):
        assert estimate_history_tokens([{"role": "model", "content": "gemini-4-argon"}]) == 0

    def test_skips_turn_error_rows(self):
        """The turn_error row is display-only; counting its text inflates the
        context meter (#2188 review)."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "turn_error", "content": "provider exploded: " + "x" * 5000},
        ]
        assert estimate_history_tokens(messages) == estimate_tokens("hello")


class TestCompactHistory:
    @pytest.fixture
    def populated_archive(self, config):
        """Create an archive with 8 turns."""
        conv_id = "test-conv"
        for i in range(8):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})
        return conv_id

    @pytest.mark.asyncio
    async def test_compacts_when_enough_turns(self, ctx, populated_archive):
        """With 8 turns and preserve=5, should compact 3 old turns."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

        mock_response = {
            "content": "Summary of earlier conversation.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        # History should be: 1 summary + 5 recent turns (10 messages)
        assert history[0]["role"] == "user"
        assert "[Conversation summary]" in history[0]["content"]
        assert "Summary of earlier conversation." in history[0]["content"]

    @pytest.mark.asyncio
    async def test_skips_when_too_few_turns(self, ctx, config):
        """With fewer turns than preserve, should skip and preserve cursors."""
        conv_id = "test-conv"
        append_message(config, conv_id, {"role": "user", "content": "hello"})
        append_message(config, conv_id, {"role": "assistant", "content": "hi"})

        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "hello"}]
        cursors = InjectionCursors(notes_ts="2026-01-01T00:00:00Z", journal_ts=datetime(2026, 7, 23, 14, 30))
        ctx.composer.injection_cursors = cursors

        result = await compact_history(ctx, history)
        assert result is False
        assert ctx.composer.injection_cursors == cursors

    @pytest.mark.asyncio
    async def test_skips_on_empty_archive(self, ctx):
        """With no archive, should skip."""
        history = []
        result = await compact_history(ctx, history)
        assert result is False

    @pytest.mark.asyncio
    async def test_handles_llm_failure(self, ctx, populated_archive):
        """If LLM call fails, should return False, preserve history and cursors."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "test"}]
        original_len = len(history)
        cursors = InjectionCursors(notes_ts="2026-01-01T00:00:00Z", journal_ts=datetime(2026, 7, 23, 14, 30))
        ctx.composer.injection_cursors = cursors

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, side_effect=Exception("LLM error")):
            result = await compact_history(ctx, history)

        assert result is False
        assert len(history) == original_len
        assert ctx.composer.injection_cursors == cursors

    @pytest.mark.asyncio
    async def test_handles_empty_summary(self, ctx, populated_archive):
        """If LLM returns empty summary, should skip."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "test"}]

        mock_response = {"content": "", "tool_calls": None, "role": "assistant", "usage": None}

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is False

    @pytest.mark.asyncio
    async def test_compaction_end_reports_post_estimate_on_success(self, ctx, populated_archive):
        """#1005 — compaction_end must carry a post-compaction estimate so the
        context meter can update, and the estimate must be recorded on
        ctx.tokens.last_compaction_estimate for the turn's message_complete.

        The estimate is computed over the *rebuilt* history (summary +
        protected + recent), NOT the pre-compaction ``last_prompt`` that the
        turn's last LLM call reported (which by definition was >threshold)."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

        events: list[dict] = []
        ctx.event_bus.subscribe(events.append)
        mock_response = {
            "content": "Summary of earlier conversation.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        end = [e for e in events if e["type"] == "compaction_end"]
        assert len(end) == 1
        assert end[0]["success"] is True
        # The estimate is computed over the rebuilt history (the actual
        # prompt size the next turn would send), not the old last_prompt and
        # not the summarizer's truncated view (#1823).
        expected = estimate_history_tokens(history)
        assert end[0]["estimated_tokens_after"] == expected
        # Authoritative meter figure threaded through to message_complete.
        assert ctx.tokens.last_compaction_estimate == expected

    @pytest.mark.asyncio
    async def test_compaction_end_reports_failure_on_llm_error(self, ctx, populated_archive):
        """#1005 — when compaction fails, the event must say so and not carry
        a post-compaction estimate (history is unchanged, meter stays put)."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "test"}]

        events: list[dict] = []
        ctx.event_bus.subscribe(events.append)

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, side_effect=Exception("LLM error")):
            result = await compact_history(ctx, history)

        assert result is False
        end = [e for e in events if e["type"] == "compaction_end"]
        assert len(end) == 1
        assert end[0]["success"] is False
        assert end[0].get("estimated_tokens_after") is None
        assert ctx.tokens.last_compaction_estimate is None

    @pytest.mark.asyncio
    async def test_compaction_persists_to_archive_on_success(self, ctx, populated_archive):
        """#1094 — on successful compaction, a role: 'compaction' record is persisted
        to archive.jsonl with shared notice text and detailed metrics."""
        from decafclaw.archive import read_archive

        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

        mock_response = {
            "content": "Summary of earlier conversation.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        conv_id = ctx.conv_id or "test-conv"
        archived = read_archive(ctx.config, conv_id)
        compaction_msgs = [m for m in archived if m.get("role") == "compaction"]
        assert len(compaction_msgs) == 1
        msg = compaction_msgs[0]
        assert "Conversation compacted" in msg["content"]
        assert msg["data"]["success"] is True
        assert msg["data"]["before_messages"] == 8
        assert msg["data"]["after_messages"] > 0
        assert msg["data"]["history_tokens_before"] is not None
        assert msg["data"]["history_tokens_after"] is not None
        assert msg["data"]["estimated_tokens_after"] is not None
        assert "elapsed_sec" in msg["data"]

    @pytest.mark.asyncio
    async def test_repeated_compaction_with_accumulated_compaction_notices(self, ctx, config):
        """#1094 / Copilot review — repeated compaction must correctly identify newly-old turns
        even when earlier compaction notices have accumulated in the archive."""
        conv_id = "test-conv"
        ctx.config.compaction.preserve_turns = 1

        # Turn 0
        append_message(config, conv_id, {"role": "user", "content": "msg 0"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 0"})
        # Turn 1
        append_message(config, conv_id, {"role": "user", "content": "msg 1"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 1"})

        history = [
            {"role": "user", "content": "msg 0"},
            {"role": "assistant", "content": "resp 0"},
            {"role": "user", "content": "msg 1"},
            {"role": "assistant", "content": "resp 1"},
        ]

        mock_resp1 = {
            "content": "Summary of turn 0.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }
        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_resp1):
            assert await compact_history(ctx, history)

        # First compaction appended a role: "compaction" record to archive.
        # Now add turn 2 and turn 3.
        append_message(config, conv_id, {"role": "user", "content": "msg 2"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 2"})
        append_message(config, conv_id, {"role": "user", "content": "msg 3"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 3"})

        from decafclaw.archive import restore_history

        history = restore_history(config, conv_id) or []
        mock_resp2 = {
            "content": "Summary of turns 0-2.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }
        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_resp2) as mock_llm:
            assert await compact_history(ctx, history)

        # Verify incremental summarization got turn 1 and turn 2 in <new_messages>
        call_args = mock_llm.call_args
        messages = call_args[0][1]
        user_content = messages[1]["content"]
        assert "msg 1" in user_content
        assert "msg 2" in user_content
        assert "msg 3" not in user_content  # turn 3 is preserved recent turn

    @pytest.mark.asyncio
    async def test_compaction_persists_to_archive_on_failure(self, ctx, populated_archive):
        """#1094 — on failed compaction, a role: 'compaction' record is persisted
        to archive.jsonl indicating failure."""
        from decafclaw.archive import read_archive

        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "test"}]

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, side_effect=Exception("LLM error")):
            result = await compact_history(ctx, history)

        assert result is False
        conv_id = ctx.conv_id or "test-conv"
        archived = read_archive(ctx.config, conv_id)
        compaction_msgs = [m for m in archived if m.get("role") == "compaction"]
        assert len(compaction_msgs) == 1
        msg = compaction_msgs[0]
        assert "Compaction failed" in msg["content"]
        assert msg["data"]["success"] is False
        assert msg["data"]["estimated_tokens_after"] is None

    def test_split_into_turns_and_flatten_ignore_metadata_roles(self):
        """#1094 — compaction, model, and mode metadata roles must be ignored by
        turn splitting and message flattening so they never leak into LLM prompts."""
        messages = [
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "reply 1"},
            {"role": "compaction", "content": "Conversation compacted (10s)"},
            {"role": "model", "content": "gemini-2.5-pro"},
            {"role": "mode", "content": "code"},
            {"role": "user", "content": "turn 2"},
            {"role": "assistant", "content": "reply 2"},
        ]
        turns = _split_into_turns(messages)
        assert len(turns) == 2
        flat_turn_roles = [m.get("role") for turn in turns for m in turn]
        assert "compaction" not in flat_turn_roles
        assert "model" not in flat_turn_roles
        assert "mode" not in flat_turn_roles

        flattened = flatten_messages(messages)
        assert "Conversation compacted" not in flattened
        assert "gemini-2.5-pro" not in flattened

    @pytest.mark.asyncio
    async def test_persist_failure_leaves_history_untouched(self, ctx, populated_archive):
        """#1005 — a failed sidecar write must leave the live history intact
        and report the compaction as not successful. The rebuilt list is
        persisted before the in-memory swap, so a write failure is caught
        with the original history in place: the compaction_end success flag
        and the context meter both reflect "no change" rather than a
        shortened view the disk never actually got."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": f"message {m}"} for m in range(8)]
        original = list(history)

        events: list[dict] = []
        ctx.event_bus.subscribe(events.append)
        mock_response = {
            "content": "Summary of earlier conversation.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with (
            patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response),
            patch("decafclaw.compaction.write_compacted_history", side_effect=OSError("disk full")),
        ):
            result = await compact_history(ctx, history)

        assert result is False
        assert history == original
        end = [e for e in events if e["type"] == "compaction_end"]
        assert len(end) == 1
        assert end[0]["success"] is False
        assert end[0].get("estimated_tokens_after") is None
        assert ctx.tokens.last_compaction_estimate is None

    @pytest.mark.asyncio
    async def test_incremental_compaction(self, ctx, config):
        """Second compaction should only summarize newly-old turns."""
        conv_id = "test-conv"
        # Create 10 turns
        for i in range(10):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})

        ctx.config.compaction.preserve_turns = 5

        # Simulate a previous compaction that summarized turns 0-4,
        # preserving turns 5-9 (10 messages) as recent.
        prev_summary = f"{SUMMARY_PREFIX}Summary of turns 0-4."
        prev_recent = []
        for i in range(5, 10):
            prev_recent.append({"role": "user", "content": f"message {i}"})
            prev_recent.append({"role": "assistant", "content": f"response {i}"})
        write_compacted_history(
            config,
            conv_id,
            [
                {"role": "user", "content": prev_summary},
                *prev_recent,
            ],
        )

        # Now add 3 more turns (turns 10-12) to the archive
        for i in range(10, 13):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})

        # 13 turns total, preserve 5 → 8 old turns.
        # Previous compaction covered 5 old turns. So 3 newly-old turns.
        history = [{"role": "user", "content": "placeholder"}]

        mock_response = {
            "content": "Updated summary including turns 0-7.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_llm:
            result = await compact_history(ctx, history)

        assert result is True
        # Verify the LLM was called with incremental prompt (existing summary + new turns)
        call_args = mock_llm.call_args
        messages = call_args[0][1]  # second positional arg
        user_content = messages[1]["content"]
        assert "<previous_summary>" in user_content
        assert "</previous_summary>" in user_content
        assert "Summary of turns 0-4." in user_content
        assert "<new_messages>" in user_content
        assert "</new_messages>" in user_content

    @pytest.mark.asyncio
    async def test_incremental_skips_when_no_new_turns(self, ctx, config):
        """If no turns have aged out since last compaction, skip."""
        conv_id = "test-conv"
        # Create 8 turns
        for i in range(8):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})

        ctx.config.compaction.preserve_turns = 5

        # Previous compaction summarized turns 0-2, preserved turns 3-7 (10 msgs).
        prev_recent = []
        for i in range(3, 8):
            prev_recent.append({"role": "user", "content": f"message {i}"})
            prev_recent.append({"role": "assistant", "content": f"response {i}"})
        write_compacted_history(
            config,
            conv_id,
            [
                {"role": "user", "content": f"{SUMMARY_PREFIX}Summary of turns 0-2."},
                *prev_recent,
            ],
        )

        # No new messages added — same 8 turns, same boundary.
        history = [{"role": "user", "content": "placeholder"}]
        result = await compact_history(ctx, history)
        assert result is False

    @pytest.mark.asyncio
    async def test_incremental_skips_with_legacy_metadata_in_sidecar(self, ctx, config):
        """#1094 / Copilot review — legacy compacted sidecars containing metadata records
        (e.g. 'model' or 'mode') must not misalign prev_recent_count and trigger false compaction."""
        conv_id = "test-conv"
        # 2 turns in archive
        append_message(config, conv_id, {"role": "user", "content": "msg 0"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 0"})
        append_message(config, conv_id, {"role": "user", "content": "msg 1"})
        append_message(config, conv_id, {"role": "assistant", "content": "resp 1"})

        ctx.config.compaction.preserve_turns = 1

        # Legacy sidecar with metadata record included at the end
        write_compacted_history(
            config,
            conv_id,
            [
                {"role": "user", "content": f"{SUMMARY_PREFIX}Summary of turn 0."},
                {"role": "user", "content": "msg 1"},
                {"role": "assistant", "content": "resp 1"},
                {"role": "model", "content": "gemini-2.5-pro"},
            ],
        )

        history = [{"role": "user", "content": "placeholder"}]
        result = await compact_history(ctx, history)
        assert result is False


class TestSkillActivationTurnsCompact:
    @pytest.fixture
    def archive_with_mixed_turn(self, config):
        """Turn 1 activates a skill and then produces heavy unrelated output."""
        conv_id = "test-conv"
        # Turn 0: regular
        append_message(config, conv_id, {"role": "user", "content": "hello"})
        append_message(config, conv_id, {"role": "assistant", "content": "hi"})
        # Turn 1: activate_skill followed by a large shell result
        append_message(config, conv_id, {"role": "user", "content": "activate tabstack and run the suite"})
        append_message(
            config,
            conv_id,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc1", "function": {"name": "activate_skill", "arguments": '{"name": "tabstack"}'}}
                ],
            },
        )
        append_message(
            config,
            conv_id,
            {
                "role": "tool",
                "tool_call_id": "tc1",
                "content": "Activated skill 'tabstack'.",
            },
        )
        append_message(
            config,
            conv_id,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "tc2", "function": {"name": "shell", "arguments": '{"command": "make test"}'}}],
            },
        )
        append_message(
            config,
            conv_id,
            {
                "role": "tool",
                "tool_call_id": "tc2",
                "content": "UNRELATED TOOL OUTPUT " * 2000,
            },
        )
        append_message(config, conv_id, {"role": "assistant", "content": "Tests passed."})
        # Turns 2-7: regular
        for i in range(2, 8):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})
        return conv_id

    @pytest.mark.asyncio
    async def test_activate_skill_turn_is_summarized(self, ctx, archive_with_mixed_turn):
        """A turn that called activate_skill no longer protects its unrelated
        tool output from compaction (#1823-A)."""
        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "placeholder"}]

        mock_response = {
            "content": "Summary of non-skill turns.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        assert history[0]["content"].startswith(SUMMARY_PREFIX)
        # Only the summary plus the five recent turns (10 messages) survive.
        assert len(history) == 11
        # Neither the activation ack nor the unrelated shell output survives.
        assert not any("UNRELATED TOOL OUTPUT" in (m.get("content") or "") for m in history)
        assert not any("Activated skill" in (m.get("content") or "") for m in history)

    @pytest.mark.asyncio
    async def test_mixed_turn_shrinks_the_transcript(self, ctx, archive_with_mixed_turn):
        """The old protected-turn path left the heavy output in place, so the
        next turn breached the threshold again (#1823)."""
        from decafclaw.archive import read_archive

        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "placeholder"}]
        before = estimate_history_tokens(read_archive(ctx.config, "test-conv"))

        mock_response = {
            "content": "Summary of earlier conversation.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        assert estimate_history_tokens(history) < before // 2

    @pytest.mark.asyncio
    async def test_skill_only_old_turns_still_compact(self, ctx, config):
        """The removed "all old turns are protected" early return made this a
        no-op. A skill-activation turn is now ordinary summarizable history."""
        conv_id = "test-conv"
        # Turn 0: skill activation
        append_message(config, conv_id, {"role": "user", "content": "activate tabstack"})
        append_message(
            config,
            conv_id,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "tc1", "function": {"name": "activate_skill", "arguments": '{"name": "tabstack"}'}}
                ],
            },
        )
        append_message(
            config,
            conv_id,
            {
                "role": "tool",
                "tool_call_id": "tc1",
                "content": "Activated skill 'tabstack'.",
            },
        )
        append_message(config, conv_id, {"role": "assistant", "content": "activated"})
        # Turns 1-5: regular (these will be the "recent" window)
        for i in range(1, 6):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})

        ctx.config.compaction.preserve_turns = 5
        history = [{"role": "user", "content": "placeholder"}]

        mock_response = {
            "content": "Summary of the activation turn.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }
        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        assert history[0]["content"].startswith(SUMMARY_PREFIX)


class TestMemorySweep:
    @pytest.fixture
    def populated_archive(self, config):
        """Create an archive with 8 turns."""
        conv_id = "test-conv"
        for i in range(8):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})
        return conv_id

    @pytest.mark.asyncio
    async def test_sweep_completes_before_summarization(self, ctx, populated_archive):
        """The sweep is awaited inside compact_history before summarization
        drops the raw turns (#2446): no fire-and-forget task may outlive it."""
        order: list[str] = []
        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.memory_sweep_enabled = True
        history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

        mock_response = {
            "content": "Summary.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        async def fake_summarize(*args, **kwargs):
            order.append("summarize")
            return mock_response

        async def fake_turn(child_ctx, prompt, hist, *args, **kwargs):
            order.append("sweep")
            return ToolResult(text="sweep done")

        with (
            patch("decafclaw.context.call_llm", new_callable=AsyncMock, side_effect=fake_summarize),
            patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=fake_turn),
        ):
            result = await compact_history(ctx, history)

        assert result is True
        assert order == ["sweep", "summarize"]

    @pytest.mark.asyncio
    async def test_sweep_skipped_when_disabled(self, ctx, populated_archive):
        """Memory sweep should not run when disabled."""
        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.memory_sweep_enabled = False
        history = [{"role": "user", "content": f"message {i}"} for i in range(8)]

        mock_response = {
            "content": "Summary.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with (
            patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response),
            patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock) as mock_turn,
        ):
            result = await compact_history(ctx, history)

        assert result is True
        mock_turn.assert_not_called()

    @pytest.mark.asyncio
    async def test_sweep_tool_surface_is_read_and_append_only(self, ctx):
        """The sweep child may only read vault pages and append journal
        entries (#2446): no curated-page writer, no destructive tools."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]

        captured: dict = {}

        async def fake_turn(child_ctx, prompt, hist, *args, **kwargs):
            captured["child"] = child_ctx
            return ToolResult(text="Nothing noteworthy.")

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=fake_turn):
            await _run_memory_sweep(ctx, messages)

        child = captured["child"]
        expected = {"vault_read", "vault_search", "vault_journal_append"}
        assert child.tools.allowed == expected
        assert set(child.tools.extra) == expected
        assert {td["function"]["name"] for td in child.tools.extra_definitions} == expected
        # Vault tools are preapproved so no confirmation prompts can stall the flush
        assert child.tools.preapproved == expected
        # The mutating/destructive writers are absent from the surface
        assert "vault_write" not in child.tools.allowed
        assert "vault_write" not in child.tools.extra
        assert "vault_delete" not in child.tools.allowed
        # Sweep must not archive into the parent conversation
        assert child.skip_archive is True

    @pytest.mark.asyncio
    async def test_persistence_success_counts_as_evidence(self):
        """Only a successful journal append counts as persistence evidence (#2446)."""

        async def fake_write(ctx_arg, tags, content):
            return ToolResult(text=f"Saved journal entry tagged [{', '.join(tags)}]")

        evidence = SweepEvidence()
        wrapped = _make_sweep_tool("vault_journal_append", fake_write, evidence)
        result = await wrapped(None, tags=["decision"], content="use sqlite for storage")

        assert evidence.persisted == 1
        assert evidence.failed == []
        assert result.text.startswith("Saved journal entry")

    @pytest.mark.asyncio
    async def test_policy_blocked_writer_warns_without_evidence(self, caplog):
        """A writer blocked by policy (denied/error result) is not evidence:
        the sweep warns instead of reporting a silent success (#2446)."""
        import logging

        async def denied_write(ctx_arg, tags, content):
            return ToolResult(text="[error: vault_journal_append to 'agent/journal' was denied by user]")

        evidence = SweepEvidence()
        wrapped = _make_sweep_tool("vault_journal_append", denied_write, evidence)

        with caplog.at_level(logging.WARNING):
            result = await wrapped(None, tags=["x"], content="y")

        assert evidence.persisted == 0
        assert evidence.failed == ["vault_journal_append"]
        assert result.text.startswith("[error:")
        assert any("Memory sweep persistence failed" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_raising_writer_warns_and_propagates(self, caplog):
        """A persistence tool that raises is recorded as a failure and the
        error propagates so execute_tool can render it (#2446)."""
        import logging

        async def broken_write(ctx_arg, tags, content):
            raise RuntimeError("journal disk on fire")

        evidence = SweepEvidence()
        wrapped = _make_sweep_tool("vault_journal_append", broken_write, evidence)

        with caplog.at_level(logging.WARNING):
            with pytest.raises(RuntimeError):
                await wrapped(None, tags=["x"], content="y")

        assert evidence.persisted == 0
        assert evidence.failed == ["vault_journal_append"]
        assert any("journal disk on fire" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_sweep_timeout_fails_open(self, ctx, caplog):
        """A hung sweep is bounded by memory_sweep_timeout_sec: compaction
        proceeds with a warning instead of blocking (#2446)."""
        import asyncio
        import logging

        ctx.config.compaction.memory_sweep_timeout_sec = 0.05
        messages = [{"role": "user", "content": "hello"}]

        async def hang(child_ctx, prompt, hist, *args, **kwargs):
            await asyncio.Event().wait()  # never completes

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=hang):
            with caplog.at_level(logging.WARNING):
                await _await_memory_sweep(ctx, messages)  # must not raise

        assert any("timed out" in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_sweep_preserves_parent_prompt_prefix(self, ctx):
        """The sweep child must not touch the parent's prompt-prefix boundary
        (#2446): fresh tools/composer state and a copied config, so the
        parent's warm prefix survives until compaction rewrites it."""
        captured: dict = {}

        async def fake_turn(child_ctx, prompt, hist, *args, **kwargs):
            captured["child"] = child_ctx
            return ToolResult(text="done")

        parent_history = [{"role": "user", "content": "hello"}]
        ctx.history = parent_history
        parent_prompt = ctx.config.system_prompt

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=fake_turn):
            await _run_memory_sweep(ctx, [{"role": "user", "content": "hello"}])

        child = captured["child"]
        # Isolated child: fresh state objects, config copied — not mutated
        assert child is not ctx
        assert child.tools is not ctx.tools
        assert child.composer is not ctx.composer
        assert child.config is not ctx.config
        # Parent side untouched: warm prefix (system prompt, history) intact
        assert ctx.config.system_prompt == parent_prompt
        assert ctx.history is parent_history
        assert ctx.tools.allowed is None
        # The child carries the stable sweep prompt — identical across
        # sweeps, so repeated flushes share one warm prefix
        assert child.config.system_prompt == _load_sweep_prompt(ctx.config)

    @pytest.mark.asyncio
    async def test_sweep_error_is_logged_not_raised(self, ctx):
        """Sweep errors are caught and logged, not propagated."""
        messages = [{"role": "user", "content": "hello"}]

        with patch("decafclaw.agent.run_agent_turn", new_callable=AsyncMock, side_effect=Exception("LLM exploded")):
            # Should not raise
            await _run_memory_sweep(ctx, messages)


# -- Deterministic file-operation extraction (#924) ----------------------------


class TestExtractFileOperations:
    def test_no_file_tools_returns_empty(self):
        assert _extract_file_operations([{"role": "user", "content": "hello"}]) == []

    def test_write_ok_extracted(self):
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {"name": "workspace_write", "arguments": '{"path": "notes.md", "content": "hi"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "tc1", "content": "Wrote notes.md"},
        ]
        ops = _extract_file_operations(messages)
        assert ops == ["write notes.md :: call tc1 :: ok"]

    def test_write_error_marked_failed(self):
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "tc2", "function": {"name": "workspace_edit", "arguments": '{"path": "a.md"}'}}],
            },
            {"role": "tool", "tool_call_id": "tc2", "content": "[error: file not found: a.md]"},
        ]
        ops = _extract_file_operations(messages)
        assert ops == ["edit a.md :: call tc2 :: failed"]


# -- Decision-slice integration (#302) ----------------------------------------


class TestDecisionSliceIntegration:
    """End-to-end exercise of the structured slice through compact_history."""

    @pytest.fixture
    def populated_archive(self, config):
        # Use the same conv_id the ctx fixture exposes so compact_history
        # finds this archive when called with the standard ctx.
        conv_id = "test-conv"
        for i in range(8):
            append_message(config, conv_id, {"role": "user", "content": f"u{i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"a{i}"})
        return conv_id

    @pytest.mark.asyncio
    async def test_first_compaction_persists_slice_and_renders_prefix(
        self,
        ctx,
        populated_archive,
    ):
        """A successful parse persists the slice to the sidecar and
        prepends the rendered slice to the prose summary."""
        from decafclaw.compaction.decisions import load_slice

        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.decisions_enabled = True
        history = [{"role": "user", "content": "u0"}]

        prose = "Earlier turns covered some setup work."
        json_block = (
            "```json\n"
            "{\n"
            '  "decisions": ["use vertex by default"],\n'
            '  "open_questions": ["when to add openai?"],\n'
            '  "artifacts": ["vault://decisions/llm"]\n'
            "}\n"
            "```"
        )
        mock_response = {
            "content": f"{prose}\n\n{json_block}",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        # Slice persisted to sidecar — verify via load_slice (the
        # _slice_path helper is internal; load_slice is the public API).
        loaded = load_slice(ctx.config, ctx.conv_id or "test-conv")
        assert [e.text for e in loaded.decisions] == ["use vertex by default"]
        assert [e.text for e in loaded.open_questions] == ["when to add openai?"]
        assert [e.text for e in loaded.artifacts] == ["vault://decisions/llm"]
        # Summary message has the slice prefix above the prose.
        summary = history[0]["content"]
        assert "<decision_slice>" in summary
        assert "</decision_slice>" in summary
        assert "### Decisions" in summary
        assert "use vertex by default" in summary
        assert prose in summary
        # JSON block stripped from prose half (we still see the slice
        # heading, but no fenced ```json).
        assert "```json" not in summary

    @pytest.mark.asyncio
    async def test_second_compaction_carries_existing_entries_verbatim(
        self,
        ctx,
        populated_archive,
    ):
        """If the LLM emits a partially-overlapping slice, the merge
        keeps existing entries' created_at and adds new ones with the
        current time."""
        from decafclaw.compaction.decisions import (
            DecisionEntry,
            DecisionSlice,
            load_slice,
            save_slice,
        )

        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.decisions_enabled = True

        # Seed an existing slice on disk first.
        existing = DecisionSlice(
            decisions=[DecisionEntry(text="use vertex", created_at="2026-01-01T00:00:00Z")],
            open_questions=[DecisionEntry(text="prune skills?", created_at="2026-01-02T00:00:00Z")],
        )
        save_slice(ctx.config, ctx.conv_id or "test-conv", existing)

        history = [{"role": "user", "content": "u0"}]

        # LLM emits the existing decision verbatim + a new artifact;
        # drops the open_question (signaling it's resolved).
        mock_response = {
            "content": (
                "More work happened.\n\n"
                "```json\n"
                "{\n"
                '  "decisions": ["use vertex"],\n'
                '  "open_questions": [],\n'
                '  "artifacts": ["docs/llm.md"]\n'
                "}\n"
                "```"
            ),
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            await compact_history(ctx, history)

        merged = load_slice(ctx.config, ctx.conv_id or "test-conv")
        # Existing entry kept verbatim with its original timestamp.
        assert len(merged.decisions) == 1
        assert merged.decisions[0].text == "use vertex"
        assert merged.decisions[0].created_at == "2026-01-01T00:00:00Z"
        # Open question dropped.
        assert merged.open_questions == []
        # New artifact added.
        assert [e.text for e in merged.artifacts] == ["docs/llm.md"]

    @pytest.mark.asyncio
    async def test_missing_json_block_falls_through(
        self,
        ctx,
        populated_archive,
    ):
        """When the LLM forgets the JSON block, prose-only fallback
        still works — slice file is not touched."""
        from decafclaw.compaction.decisions import _slice_path

        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.decisions_enabled = True
        history = [{"role": "user", "content": "u0"}]

        mock_response = {
            "content": "Just a prose summary, no json.",
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await compact_history(ctx, history)

        assert result is True
        # No sidecar created (would have been empty anyway).
        path = _slice_path(ctx.config, ctx.conv_id or "test-conv")
        assert not path.exists()
        # Summary message is just the prose, no slice block.
        summary = history[0]["content"]
        assert "Just a prose summary" in summary
        assert "<decision_slice>" not in summary

    @pytest.mark.asyncio
    async def test_disabled_skips_feature_entirely(
        self,
        ctx,
        populated_archive,
    ):
        """With decisions_enabled=False, no slice operations even if
        the LLM happens to emit a JSON block."""
        from decafclaw.compaction.decisions import _slice_path

        ctx.config.compaction.preserve_turns = 5
        ctx.config.compaction.decisions_enabled = False
        history = [{"role": "user", "content": "u0"}]

        mock_response = {
            "content": ('Prose.\n\n```json\n{"decisions": ["x"], "open_questions": [], "artifacts": []}\n```'),
            "tool_calls": None,
            "role": "assistant",
            "usage": None,
        }

        with patch("decafclaw.context.call_llm", new_callable=AsyncMock, return_value=mock_response):
            await compact_history(ctx, history)

        # Sidecar untouched.
        path = _slice_path(ctx.config, ctx.conv_id or "test-conv")
        assert not path.exists()
        # Summary message keeps the JSON block (no stripping when
        # feature is off — we don't post-process the response at all).
        summary = history[0]["content"]
        assert "```json" in summary
        assert "<decision_slice>" not in summary


class TestBuildCompactionUserInput:
    """Pure-function checks for the user-message assembly helper."""

    def _mock_mode(self, incremental: bool, **kwargs):
        return SimpleNamespace(incremental=incremental, **kwargs)

    def test_full_mode_wraps_in_messages_to_compact(self):
        mode = self._mock_mode(
            incremental=False,
            old_messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"},
            ],
        )
        out = _build_compaction_user_input(mode, old_slice_block="")
        assert "<messages_to_compact>" in out
        assert "</messages_to_compact>" in out
        assert "User: hi" in out
        assert "Assistant: hello" in out

    def test_incremental_mode_wraps_previous_summary_and_new_messages(self):
        mode = self._mock_mode(
            incremental=True,
            prev_summary="prior summary text",
            newly_old_turns=[
                [{"role": "user", "content": "next message"}],
            ],
        )
        out = _build_compaction_user_input(mode, old_slice_block="")
        assert "<previous_summary>\nprior summary text\n</previous_summary>" in out
        assert "<new_messages>" in out
        assert "User: next message" in out

    def test_decision_slice_block_prepended_when_provided(self):
        mode = self._mock_mode(
            incremental=False,
            old_messages=[{"role": "user", "content": "hi"}],
        )
        slice_block = "<decision_slice>\nDecisions:\n- foo\n</decision_slice>"
        out = _build_compaction_user_input(mode, old_slice_block=slice_block)
        assert out.startswith("<decision_slice>")
        assert "<messages_to_compact>" in out
        assert "</decision_slice>\n\n<messages_to_compact>" in out

    def test_empty_slice_block_omits_section(self):
        mode = self._mock_mode(
            incremental=False,
            old_messages=[{"role": "user", "content": "hi"}],
        )
        out = _build_compaction_user_input(mode, old_slice_block="")
        assert "<decision_slice>" not in out
        assert out.startswith("<messages_to_compact>")


def test_decisions_addendum_references_decision_slice_tag():
    """The addendum must instruct the LLM about the actual tag name it sees."""
    assert "<decision_slice>" in DECISIONS_PROMPT_ADDENDUM
    assert "Current state slice" not in DECISIONS_PROMPT_ADDENDUM


class TestBuildSweepUserInput:
    def test_wraps_flattened_in_messages_to_compact(self):
        out = _build_sweep_user_input("User: hi\nAssistant: hello")
        assert out == "<messages_to_compact>\nUser: hi\nAssistant: hello\n</messages_to_compact>"

    def test_no_legacy_prefix_present(self):
        out = _build_sweep_user_input("any text")
        assert "Conversation history to review:" not in out


@pytest.mark.asyncio
async def test_compaction_uses_auxiliary_model():
    """Verify compaction calls use the auxiliary model when configured."""
    import pytest

    from decafclaw.compaction import _single_summarize
    from decafclaw.config import Config
    from decafclaw.config_types import ModelConfig
    from decafclaw.context import Context

    config = Config()
    config.model_configs = {
        "primary": ModelConfig(provider="p", model="m"),
        "aux": ModelConfig(provider="p", model="m"),
    }
    config.default_model = "primary"
    config.auxiliary_model = "aux"

    ctx = Context(config=config, event_bus=None)

    # We'll mock ctx.aux_llm to verify it's called
    class MockAuxClient:
        def __init__(self):
            self.called = False
            self.messages = []

        async def __call__(self, messages, **kwargs):
            self.called = True
            self.messages = messages
            return {"content": "mocked summary"}

    mock_client = MockAuxClient()

    # Patch ctx.aux_llm
    original_aux_llm = ctx.aux_llm
    ctx.aux_llm = lambda: mock_client  # type: ignore

    try:
        res = await _single_summarize(ctx, config, "some text", "prompt")
        assert res == "mocked summary"
        assert mock_client.called
        assert len(mock_client.messages) == 2
    finally:
        ctx.aux_llm = original_aux_llm


class TestPreCompactionClear:
    """#2440: compaction runs ``clear_old_tool_results`` first, so old giant
    tool outputs shrink before summarization even when
    ``cleanup.preserve_prompt_cache`` keeps interactive history untouched."""

    @pytest.fixture
    def archive_with_giant_tool_output(self, config):
        """Archive with one old turn carrying a 5000-char tool result."""
        conv_id = "test-conv"
        append_message(config, conv_id, {"role": "user", "content": "fetch the log"})
        append_message(
            config,
            conv_id,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}],
            },
        )
        append_message(config, conv_id, {"role": "tool", "tool_call_id": "c1", "content": "x" * 5000})
        append_message(config, conv_id, {"role": "assistant", "content": "here is what the log says"})
        for i in range(4):
            append_message(config, conv_id, {"role": "user", "content": f"message {i}"})
            append_message(config, conv_id, {"role": "assistant", "content": f"response {i}"})
        return conv_id

    @pytest.mark.asyncio
    async def test_summarization_input_cleared_even_with_preserve_prompt_cache(
        self, ctx, config, archive_with_giant_tool_output
    ):
        config.cleanup.preserve_prompt_cache = True
        config.compaction.preserve_turns = 2
        config.compaction.memory_sweep_enabled = False
        history: list = []

        class MockAuxClient:
            def __init__(self):
                self.messages = []

            async def __call__(self, messages, **kwargs):
                self.messages = messages
                return {
                    "content": "Summary of earlier conversation.",
                    "tool_calls": None,
                    "role": "assistant",
                    "usage": None,
                }

        mock_client = MockAuxClient()
        ctx.aux_llm = lambda: mock_client  # type: ignore

        result = await compact_history(ctx, history)

        assert result is True
        joined = "\n".join(m.get("content", "") for m in mock_client.messages)
        # The summarization input saw the cleared stub, not the raw body.
        assert "Tool result (c1): [tool output cleared: 5000 bytes]" in joined

    @pytest.mark.asyncio
    async def test_sweep_and_security_notice_see_uncleared_bodies(self, ctx, config, archive_with_giant_tool_output):
        """The pre-pass clears a *copy* for summarization: the memory sweep
        snapshot and the security-flag scan still read the original bodies."""
        config.compaction.preserve_turns = 2
        config.compaction.memory_sweep_enabled = False

        # Exercise the internals directly: the cleared copy feeds the
        # summarizer while ``mode.old_messages`` keeps the original.
        from decafclaw.archive import read_archive
        from decafclaw.compaction import _determine_compaction_mode, _pre_compaction_clear

        archive = read_archive(config, "test-conv")
        archive = [m for m in archive if m.get("role") not in ("compaction", "model", "mode")]
        turns = _split_into_turns(archive)
        old_turns = turns[:-2]
        mode = _determine_compaction_mode(archive, old_turns, config, "test-conv")
        assert mode is not None
        cleared = _pre_compaction_clear(config, mode)
        assert cleared is not None
        cleared_text = flatten_messages(cleared)
        assert "[tool output cleared:" in cleared_text
        assert "x" * 5000 not in cleared_text
        # Originals untouched for the sweep / security notice: the tool
        # message still carries the full body in ``mode.old_messages``.
        tool_msgs = [m for m in mode.old_messages if m.get("role") == "tool"]
        assert any(m.get("content") == "x" * 5000 for m in tool_msgs)
        # The cleared copy is a distinct list of distinct dicts.
        assert cleared is not mode.old_messages
        assert all(c is not o for c, o in zip(cleared, mode.old_messages))

    @pytest.mark.asyncio
    async def test_no_clear_when_cleanup_disabled(self, ctx, config, archive_with_giant_tool_output):
        config.cleanup.enabled = False
        config.compaction.preserve_turns = 2
        config.compaction.memory_sweep_enabled = False
        history: list = []

        class MockAuxClient:
            def __init__(self):
                self.messages = []

            async def __call__(self, messages, **kwargs):
                self.messages = messages
                return {
                    "content": "Summary of earlier conversation.",
                    "tool_calls": None,
                    "role": "assistant",
                    "usage": None,
                }

        mock_client = MockAuxClient()
        ctx.aux_llm = lambda: mock_client  # type: ignore

        result = await compact_history(ctx, history)

        assert result is True
        joined = "\n".join(m.get("content", "") for m in mock_client.messages)
        assert "[tool output cleared:" not in joined
