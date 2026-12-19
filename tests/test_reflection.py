"""Tests for the reflection module — judge prompt, tool summary, verdict parsing."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from decafclaw.config import Config
from decafclaw.config_types import (
    AgentConfig,
    LlmConfig,
    ModelConfig,
    ProviderConfig,
    ReflectionConfig,
)
from decafclaw.reflection import (
    _BUNDLED_GROUNDING_PROMPT,
    _BUNDLED_PROMPT,
    ReflectionResult,
    _parse_verdict,
    _summarize_tool_result,
    build_prior_turn_summary,
    build_tool_summary,
    evaluate_grounding,
    evaluate_response,
    judge_for_turn,
    load_grounding_prompt,
    load_reflection_prompt,
    turn_used_retrieval_tools,
)

# ---------------------------------------------------------------------------
# build_tool_summary
# ---------------------------------------------------------------------------


class TestBuildToolSummary:
    def test_no_tools(self):
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        assert build_tool_summary(history, 0) == ""

    def test_with_tools(self):
        history = [
            {"role": "user", "content": "search for cats"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "memory_search",
                            "arguments": json.dumps({"query": "cats"}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": "Found: cat facts document"},
            {"role": "assistant", "content": "Here are some cat facts."},
        ]
        result = build_tool_summary(history, 0)
        assert "memory_search" in result
        assert "cats" in result
        assert "cat facts document" in result

    def test_includes_widget_response_user_messages(self):
        """A synthetic user message from a widget submission should
        surface in the tool summary so the judge knows the user
        actually answered the question the agent asked."""
        history = [
            {"role": "user", "content": "ask me a question"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "ask_user_multiple_choice",
                            "arguments": json.dumps({"prompt": "Pick one", "options": ["a", "b"]}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": "[awaiting user response: Pick one]"},
            {"role": "user", "source": "widget_response", "content": "User selected: a"},
            {"role": "assistant", "content": "You picked A."},
        ]
        result = build_tool_summary(history, 0)
        assert "ask_user_multiple_choice" in result
        assert "User responded to widget" in result
        assert "User selected: a" in result

    def test_widget_response_not_treated_as_turn_boundary(self):
        """build_prior_turn_summary must skip synthetic widget
        responses when finding turn starts — they're mid-turn, not
        new turns."""
        from decafclaw.reflection import build_prior_turn_summary

        history = [
            {"role": "user", "content": "first turn"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "ask_user_multiple_choice",
                            "arguments": json.dumps({"prompt": "x", "options": []}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": "[awaiting]"},
            {"role": "user", "source": "widget_response", "content": "User selected: a"},
            {"role": "assistant", "content": "ok"},
            # Current turn starts here:
            {"role": "user", "content": "second turn"},
        ]
        # turn_start_index is the second-turn user (idx 5); prior is
        # first turn + synthetic. Synthetic must NOT be a turn boundary.
        result = build_prior_turn_summary(history, 5, max_turns=3)
        # Should have exactly one prior turn ("first turn"), with
        # the ask_user_multiple_choice call in its tool lines.
        assert "ask_user_multiple_choice" in result
        # The synthetic response is included as a tool-line entry;
        # there's no second "User selected" turn-boundary spawning a
        # second prior turn.
        assert result.count("Tools used in prior turns") == 1

    def test_truncates_long_results(self):
        long_result = "x" * 3000
        history = [
            {"role": "user", "content": "test"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "workspace_read",
                            "arguments": json.dumps({"path": "big.txt"}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": long_result},
        ]
        result = build_tool_summary(history, 0)
        assert len(result) < 3000
        assert "..." in result

    def test_custom_max_result_len(self):
        long_result = "x" * 500
        history = [
            {"role": "user", "content": "test"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "workspace_read",
                            "arguments": json.dumps({"path": "big.txt"}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": long_result},
        ]
        result = build_tool_summary(history, 0, max_result_len=100)
        # The result line should be truncated to ~100 chars + "..."
        assert "..." in result
        # With default (2000), it should NOT be truncated
        result_default = build_tool_summary(history, 0)
        assert "..." not in result_default

    def test_respects_turn_start_index(self):
        """Only includes tools from the current turn."""
        history = [
            # Previous turn
            {"role": "user", "content": "old question"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc0",
                        "function": {
                            "name": "old_tool",
                            "arguments": "{}",
                        },
                    },
                ],
            },
            {"role": "tool", "content": "old result"},
            {"role": "assistant", "content": "old answer"},
            # Current turn starts at index 4
            {"role": "user", "content": "new question"},
            {"role": "assistant", "content": "new answer"},
        ]
        result = build_tool_summary(history, 4)
        assert result == ""  # no tools in current turn
        result_old = build_tool_summary(history, 0)
        assert "old_tool" in result_old


class TestSummarizeToolResult:
    def test_short_content_unchanged(self):
        content = "Short result"
        assert _summarize_tool_result(content, 2000) == content

    def test_preserves_headings(self):
        content = "# Title\n" + "x" * 5000
        result = _summarize_tool_result(content, 500)
        assert "# Title" in result

    def test_preserves_tldrs(self):
        content = "x" * 3000 + "\n> tl;dr: Important summary.\n" + "y" * 3000
        result = _summarize_tool_result(content, 500)
        assert "Important summary" in result

    def test_preserves_result_separators(self):
        content = "--- Result 1 ---\n# Page A\nfoo\n" + "x" * 5000 + "\n--- Result 2 ---\n# Page B\nbar\n" + "y" * 5000
        result = _summarize_tool_result(content, 500)
        assert "Result 1" in result
        assert "Result 2" in result
        assert "Page A" in result
        assert "Page B" in result

    def test_single_long_line_preserves_snippet(self):
        """A single long line (e.g. minified JSON) should still produce a snippet."""
        content = "x" * 10000
        result = _summarize_tool_result(content, 500)
        # Should have some content, not just the omission note
        assert result.startswith("x")
        assert "chars of detail omitted" in result

    def test_result_within_max_len(self):
        """Summary + omission note should fit within max_len."""
        content = "# Title\n" + "x" * 10000
        result = _summarize_tool_result(content, 500)
        assert len(result) <= 600  # max_len + reasonable omission note

    def test_includes_omission_note(self):
        content = "x" * 10000
        result = _summarize_tool_result(content, 500)
        assert "chars of detail omitted" in result

    def test_structural_lines_prioritized_over_body(self):
        """Even with lots of body text, all structural lines should appear."""
        content = ""
        for i in range(10):
            content += f"# Page {i}\n> tl;dr: Summary {i}\n" + "x" * 2000 + "\n"
        result = _summarize_tool_result(content, 2000)
        for i in range(10):
            assert f"Page {i}" in result
            assert f"Summary {i}" in result


class TestBuildToolSummaryVaultSearch:
    """Tests specifically for vault_search tool result summarization."""

    def test_vault_search_preserves_page_titles(self):
        """Regression: vault_search with large results should preserve page
        titles/summaries so the judge can verify the agent's response references
        real content, not hallucinations. Issue #200."""
        # Simulate vault_search returning multiple pages — each page has a title
        # and tl;dr that the agent references in its response. With raw truncation
        # at 2000 chars, only the first result's partial text would be visible.
        result_content = "Found 5 result(s):\n\n"
        for i, title in enumerate(
            [
                "Comparison of Short Stories",
                "There was no minimum safe size",
                "Rays of a Distant Sun",
                "When the Halloween invite",
                "Les Orchard",
            ]
        ):
            result_content += f"--- Result {i + 1} ---\n# {title}\n\n> tl;dr: Summary of {title}.\n\n"
            result_content += f"{'x' * 3000}\n\n"  # bulk content that makes it large

        history = [
            {"role": "user", "content": "What do you know about my stories?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "vault_search",
                            "arguments": json.dumps({"query": "stories"}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": result_content},
            {"role": "assistant", "content": "You have written three stories..."},
        ]
        summary = build_tool_summary(history, 0, max_result_len=2000)
        # All page titles should be visible to the judge, not just the first one
        assert "Comparison of Short Stories" in summary
        assert "There was no minimum safe size" in summary
        assert "Rays of a Distant Sun" in summary
        assert "When the Halloween invite" in summary
        assert "Les Orchard" in summary

    def test_vault_search_preserves_tldrs(self):
        """tl;dr lines from vault_search results should survive summarization."""
        result_content = (
            "Found 2 result(s):\n\n"
            "--- Result 1 ---\n# Page One\n\n> tl;dr: A story about robots.\n\n" + "x" * 5000 + "\n\n"
            "--- Result 2 ---\n# Page Two\n\n> tl;dr: A poem about cats.\n\n" + "y" * 5000
        )
        history = [
            {"role": "user", "content": "search"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc1",
                        "function": {
                            "name": "vault_search",
                            "arguments": json.dumps({"query": "writing"}),
                        },
                    },
                ],
            },
            {"role": "tool", "content": result_content},
        ]
        summary = build_tool_summary(history, 0, max_result_len=2000)
        assert "A story about robots" in summary
        assert "A poem about cats" in summary


# ---------------------------------------------------------------------------
# build_prior_turn_summary
# ---------------------------------------------------------------------------


def _make_tool_turn(user_msg: str, tool_name: str, tool_args: str, tool_result: str) -> list:
    """Helper: build a complete turn with user msg, tool call, result, and reply."""
    return [
        {"role": "user", "content": user_msg},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "tc",
                    "function": {
                        "name": tool_name,
                        "arguments": json.dumps({"query": tool_args}),
                    },
                },
            ],
        },
        {"role": "tool", "content": tool_result},
        {"role": "assistant", "content": f"Answer about {tool_name}"},
    ]


class TestBuildPriorTurnSummary:
    def test_first_turn_empty(self):
        assert build_prior_turn_summary([], 0) == ""

    def test_no_tools_in_prior_turns(self):
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "current question"},
        ]
        result = build_prior_turn_summary(history, 2)
        assert result == ""

    def test_extracts_prior_tools(self):
        turn1 = _make_tool_turn("q1", "wiki_read", "therapy", "Jan 19 notes")
        turn2 = _make_tool_turn("q2", "memory_search", "visits", "Found 3 entries")
        current = [{"role": "user", "content": "summarize"}]
        history = turn1 + turn2 + current
        turn_start = len(turn1) + len(turn2)  # index of current user msg

        result = build_prior_turn_summary(history, turn_start)
        assert "wiki_read" in result
        assert "memory_search" in result
        assert "Jan 19 notes" in result
        assert "Found 3 entries" in result
        assert result.startswith("Tools used in prior turns:")

    def test_respects_max_turns(self):
        turns = []
        for i in range(5):
            turns.extend(_make_tool_turn(f"q{i}", f"tool_{i}", f"arg{i}", f"result_{i}"))
        current = [{"role": "user", "content": "final"}]
        history = turns + current
        turn_start = len(turns)

        result = build_prior_turn_summary(history, turn_start, max_turns=2)
        # Only the last 2 turns (tool_3, tool_4) should appear
        assert "tool_3" in result
        assert "tool_4" in result
        assert "tool_0" not in result
        assert "tool_1" not in result
        assert "tool_2" not in result

    def test_skips_reflection_critiques(self):
        """Reflection retry messages (role=user, content starts with [reflection])
        should not count as turn boundaries."""
        turn1 = _make_tool_turn("q1", "real_tool", "arg1", "result_1")
        # Reflection critique injected as a user message
        reflection = [
            {"role": "user", "content": "[reflection] Your previous response..."},
            {"role": "assistant", "content": "Sorry, let me try again."},
        ]
        current = [{"role": "user", "content": "next"}]
        history = turn1 + reflection + current
        turn_start = len(turn1) + len(reflection)

        result = build_prior_turn_summary(history, turn_start, max_turns=3)
        # real_tool should appear (from the real user turn)
        assert "real_tool" in result
        # The reflection message should NOT create its own turn boundary
        # that pushes real turns out of the window

    def test_truncates_results(self):
        turn = _make_tool_turn("q", "big_tool", "arg", "x" * 500)
        current = [{"role": "user", "content": "next"}]
        history = turn + current
        turn_start = len(turn)

        result = build_prior_turn_summary(history, turn_start, max_result_len=100)
        assert "..." in result


# ---------------------------------------------------------------------------
# _parse_verdict
# ---------------------------------------------------------------------------


class TestParseVerdict:
    def test_clean_json(self):
        passed, critique = _parse_verdict('{"pass": true, "critique": ""}')
        assert passed is True
        assert critique == ""

    def test_fail_with_critique(self):
        passed, critique = _parse_verdict('{"pass": false, "critique": "You missed the point"}')
        assert passed is False
        assert critique == "You missed the point"

    def test_json_embedded_in_text(self):
        text = (
            "Let me evaluate this response.\n\n"
            "The user asked about weather but the agent talked about sports.\n\n"
            '{"pass": false, "critique": "Off topic"}'
        )
        passed, critique = _parse_verdict(text)
        assert passed is False
        assert critique == "Off topic"

    def test_unparseable(self):
        passed, critique = _parse_verdict("This is just plain text with no JSON")
        assert passed is None

    def test_empty_string(self):
        passed, critique = _parse_verdict("")
        assert passed is None

    def test_string_false(self):
        """Judge returns "pass": "false" as string — should be treated as False."""
        passed, critique = _parse_verdict('{"pass": "false", "critique": "bad"}')
        assert passed is False
        assert critique == "bad"

    def test_string_true(self):
        passed, _ = _parse_verdict('{"pass": "true", "critique": ""}')
        assert passed is True

    def test_integer_0(self):
        passed, _ = _parse_verdict('{"pass": 0, "critique": "nope"}')
        assert passed is False

    def test_integer_1(self):
        passed, _ = _parse_verdict('{"pass": 1, "critique": ""}')
        assert passed is True


# ---------------------------------------------------------------------------
# load_reflection_prompt
# ---------------------------------------------------------------------------


class TestLoadReflectionPrompt:
    def test_default(self, tmp_path):
        config = Config(agent=AgentConfig(data_home=str(tmp_path), id="test"))
        result = load_reflection_prompt(config)
        assert "{user_message}" in result
        assert "{agent_response}" in result

    def test_override_file(self, tmp_path):
        agent_dir = tmp_path / "test"
        agent_dir.mkdir()
        override = agent_dir / "REFLECTION.md"
        override.write_text("Custom prompt: {user_message}")
        config = Config(agent=AgentConfig(data_home=str(tmp_path), id="test"))
        result = load_reflection_prompt(config)
        assert result == "Custom prompt: {user_message}"


# ---------------------------------------------------------------------------
# evaluate_response
# ---------------------------------------------------------------------------


class TestEvaluateResponse:
    @pytest.fixture
    def config(self, tmp_path):
        return Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="test-model", api_key="test-key"),
            reflection=ReflectionConfig(enabled=True),
        )

    @pytest.mark.asyncio
    async def test_pass(self, config):
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_response(config, "hello", "Hi there!", "")
        assert result.passed is True
        assert result.critique == ""
        assert result.error == ""

    @pytest.mark.asyncio
    async def test_fail_with_critique(self, config):
        mock_response = {"content": '{"pass": false, "critique": "Did not greet the user"}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_response(config, "hello", "The weather is nice", "")
        assert result.passed is False
        assert result.critique == "Did not greet the user"

    @pytest.mark.asyncio
    async def test_unparseable_treated_as_pass(self, config):
        mock_response = {"content": "I can't decide, this is fine I guess"}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_response(config, "hello", "Hi!", "")
        assert result.passed is True
        assert "unparseable" in result.error

    @pytest.mark.asyncio
    async def test_network_error_treated_as_pass(self, config):
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, side_effect=ConnectionError("timeout")):
            result = await evaluate_response(config, "hello", "Hi!", "")
        assert result.passed is True
        assert "timeout" in result.error

    @pytest.mark.asyncio
    async def test_uses_reflection_model(self, config):
        config.reflection.model = "cheap-judge-model"
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        # Check that the judge model was used
        _, kwargs = mock_call.call_args
        assert kwargs["llm_model"] == "cheap-judge-model"

    @pytest.mark.asyncio
    async def test_reflection_judge_prefers_catalog_pointer(self, config):
        """#1212: a sidecar reflection pointer outranks the config-level model."""
        from decafclaw.config_types import ModelConfig as _MC

        config.providers = {"local": ProviderConfig(type="openai-compat", url="http://x/v1")}
        config.model_configs["local/on"] = _MC(provider="local", model="on")
        from decafclaw.model_catalog import set_reflection_model

        await set_reflection_model(config, "local/on")
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        _, kwargs = mock_call.call_args
        assert kwargs["model_name"] == "local/on"

    @pytest.mark.asyncio
    async def test_verifier_prefers_catalog_pointer(self, config):
        """#1212: a sidecar verifier pointer routes the judge call through it."""
        from decafclaw.config_types import ModelConfig as _MC

        config.providers = {"local": ProviderConfig(type="openai-compat", url="http://x/v1")}
        config.model_configs["local/on"] = _MC(provider="local", model="on")
        from decafclaw.model_catalog import set_verifier_model

        await set_verifier_model(config, "local/on")
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        _, kwargs = mock_call.call_args
        assert kwargs["model_name"] == "local/on"

    @pytest.mark.asyncio
    async def test_prior_turn_summary_in_prompt(self, config):
        prior = 'Tools used in prior turns:\nTool: wiki_read(page="Therapy")'
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(
                config,
                "summarize therapy",
                "Here is the summary.",
                "",
                prior_turn_summary=prior,
            )
        prompt = mock_call.call_args[0][1][0]["content"]
        assert "Tools used in prior turns:" in prompt
        assert "wiki_read" in prompt

    @pytest.mark.asyncio
    async def test_empty_prior_turn_summary(self, config):
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        prompt = mock_call.call_args[0][1][0]["content"]
        assert "Tools used in prior turns:" not in prompt

    # -- verifier_model routing (#591) ------------------------------------

    @pytest.mark.asyncio
    async def test_verifier_model_routes_judge_call(self, tmp_path):
        """WHERE reflection.verifier_model names a key in model_configs, the
        judge call SHALL route to it — not default_model, not the legacy
        url/model/api_key override."""
        config = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
                "judge": ModelConfig(provider="p", model="judge-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="", verifier_model="judge"),
        )
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        # Equality (not membership) so a stray llm_url/llm_model/llm_api_key
        # override alongside model_name still fails.
        assert mock_call.call_args.kwargs == {"model_name": "judge"}

    @pytest.mark.asyncio
    async def test_verifier_model_unset_preserves_fallback_chain(self, tmp_path):
        """WHEN reflection.verifier_model is empty, resolution SHALL be
        unchanged: reflection.model (if in model_configs) -> default_model ->
        legacy reflection.resolved(config)."""
        providers = {"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")}
        model_configs = {
            "author": ModelConfig(provider="p", model="author-model"),
            "judge": ModelConfig(provider="p", model="judge-model"),
        }
        mock_response = {"content": '{"pass": true, "critique": ""}'}

        # (a) reflection.model names a key in model_configs -> wins
        config_a = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers=providers,
            model_configs=model_configs,
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="judge", verifier_model=""),
        )
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config_a, "hello", "Hi!", "")
        assert mock_call.call_args.kwargs == {"model_name": "judge"}

        # (b) reflection.model empty -> default_model
        config_b = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers=providers,
            model_configs=model_configs,
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="", verifier_model=""),
        )
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config_b, "hello", "Hi!", "")
        assert mock_call.call_args.kwargs == {"model_name": "author"}

        # (c) no model_configs, no default_model -> legacy resolved() override
        config_c = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            model_configs={},
            default_model="",
            reflection=ReflectionConfig(enabled=True, model="cheap-judge-model", verifier_model=""),
        )
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config_c, "hello", "Hi!", "")
        kwargs_c = mock_call.call_args.kwargs
        assert kwargs_c["llm_model"] == "cheap-judge-model"
        assert "model_name" not in kwargs_c

    @pytest.mark.asyncio
    async def test_unknown_verifier_model_falls_back(self, tmp_path):
        """IF reflection.verifier_model is not a key in model_configs, THEN
        the judge SHALL fall back to today's chain and SHALL NOT pass the
        unknown name as model_name."""
        config = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="", verifier_model="no-such-model"),
        )
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        # Concrete fallback destination: default_model, via the normal chain.
        assert mock_call.call_args.kwargs == {"model_name": "author"}

    # -- reflection.model precedence over default_model (#752) ------------

    @pytest.mark.asyncio
    async def test_nonconfig_reflection_model_beats_default_model(self, tmp_path):
        """GIVEN reflection.model names a model absent from model_configs AND
        default_model is set, the judge call SHALL route to reflection.model
        via the legacy resolved() url/model/api_key rung — NOT default_model."""
        config = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="cheap-judge-model", verifier_model=""),
        )
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        # call_args is the LAST call, so pin the count too: judging once on
        # default_model and again on the reflection model would still bill the
        # author's model, which is the harm #752 describes.
        assert mock_call.call_count == 1
        # Equality (not membership) so a stray model_name alongside the legacy
        # override — or a route to default_model — still fails.
        assert mock_call.call_args.kwargs == {
            "llm_url": "http://test/v1/chat/completions",
            "llm_model": "cheap-judge-model",
            "llm_api_key": "test-key",
        }

        # Same criterion, but with reflection.url / reflection.api_key set to
        # values distinct from config.llm. Above, resolved() backfills both
        # from config.llm, so an implementation that skips resolved() and
        # reads config.llm directly emits byte-identical kwargs. Here it does
        # not: routing must carry the judge's own endpoint and key.
        config_distinct = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(
                enabled=True,
                url="http://judge/v1/chat/completions",
                model="cheap-judge-model",
                api_key="judge-key",
                verifier_model="",
            ),
        )
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config_distinct, "hello", "Hi!", "")
        assert mock_call.call_count == 1
        assert mock_call.call_args.kwargs == {
            "llm_url": "http://judge/v1/chat/completions",
            "llm_model": "cheap-judge-model",
            "llm_api_key": "judge-key",
        }

    @pytest.mark.asyncio
    async def test_verifier_model_outranks_nonconfig_reflection_model(self, tmp_path):
        """Regression guard for #591's precedence: WHERE verifier_model names a
        key in model_configs AND reflection.model is set but absent from
        model_configs, verifier_model SHALL still win. Fixing #752 must not
        hoist the reflection.model branch above the verifier_model branch."""
        config = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
                "judge": ModelConfig(provider="p", model="judge-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(enabled=True, model="cheap-judge-model", verifier_model="judge"),
        )
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        assert mock_call.call_count == 1
        assert mock_call.call_args.kwargs == {"model_name": "judge"}


class TestJudgeResolverParity:
    """#1360: the centralized judge resolver describes the same route today's
    reflection ladder takes, so 8.4a can swap the caller without a behavior
    change. Each case pins the expected ``call_llm`` kwargs and asserts both
    sides produce exactly them."""

    @staticmethod
    def _config(tmp_path, *, model_configs, default_model, reflection):
        return Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs=model_configs,
            default_model=default_model,
            reflection=reflection,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "case",
        [
            # 1. verifier key wins over everything, even a non-key reflection model.
            {
                "keys": ["author", "judge"],
                "default": "author",
                "reflection": {"model": "cheap-judge-model", "verifier_model": "judge"},
                "expected": {"model_name": "judge"},
            },
            # 2. reflection model naming a key.
            {
                "keys": ["author", "judge"],
                "default": "author",
                "reflection": {"model": "judge", "verifier_model": ""},
                "expected": {"model_name": "judge"},
            },
            # 3. no reflection model -> the default model.
            {
                "keys": ["author", "judge"],
                "default": "author",
                "reflection": {"model": "", "verifier_model": ""},
                "expected": {"model_name": "author"},
            },
            # 4. non-key reflection model beats the default (#752).
            {
                "keys": ["author", "judge"],
                "default": "author",
                "reflection": {"model": "cheap-judge-model", "verifier_model": ""},
                "expected": {
                    "llm_url": "http://test/v1/chat/completions",
                    "llm_model": "cheap-judge-model",
                    "llm_api_key": "test-key",
                },
            },
            # 5. unroutable verifier is skipped (#591).
            {
                "keys": ["author"],
                "default": "author",
                "reflection": {"model": "", "verifier_model": "no-such-model"},
                "expected": {"model_name": "author"},
            },
            # 6. nothing set -> the legacy llm group via resolved().
            {
                "keys": [],
                "default": "",
                "reflection": {"model": "", "verifier_model": ""},
                "expected": {
                    "llm_url": "http://test/v1/chat/completions",
                    "llm_model": "legacy-model",
                    "llm_api_key": "test-key",
                },
            },
        ],
    )
    async def test_resolver_matches_reflection_route(self, tmp_path, case):
        from decafclaw.model_catalog import effective_judge_model

        config = self._config(
            tmp_path,
            model_configs={key: ModelConfig(provider="p", model=key) for key in case["keys"]},
            default_model=case["default"],
            reflection=ReflectionConfig(enabled=True, **case["reflection"]),
        )

        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        assert mock_call.call_count == 1
        assert mock_call.call_args.kwargs == case["expected"]

        target = effective_judge_model(config)
        routed = (
            {"model_name": target.model_name}
            if target.model_name
            else {
                "llm_url": target.llm_url,
                "llm_model": target.llm_model,
                "llm_api_key": target.llm_api_key,
            }
        )
        assert routed == case["expected"]

    @pytest.mark.asyncio
    async def test_resolver_keeps_reflection_endpoint_and_key(self, tmp_path):
        """Legacy routing carries reflection.url/api_key, not config.llm's."""
        from decafclaw.model_catalog import effective_judge_model

        config = self._config(
            tmp_path,
            model_configs={"author": ModelConfig(provider="p", model="author-model")},
            default_model="author",
            reflection=ReflectionConfig(
                enabled=True,
                url="http://judge/v1/chat/completions",
                model="cheap-judge-model",
                api_key="judge-key",
                verifier_model="",
            ),
        )
        target = effective_judge_model(config)
        assert target.model_name == ""
        assert (target.llm_url, target.llm_model, target.llm_api_key) == (
            "http://judge/v1/chat/completions",
            "cheap-judge-model",
            "judge-key",
        )

        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_response(config, "hello", "Hi!", "")
        assert mock_call.call_args.kwargs == {
            "llm_url": "http://judge/v1/chat/completions",
            "llm_model": "cheap-judge-model",
            "llm_api_key": "judge-key",
        }

    @pytest.mark.asyncio
    async def test_reflection_routes_through_the_resolver(self, tmp_path):
        """#1361: evaluate_response SHALL dispatch on effective_judge_model,
        not a local copy of the ladder. Patching the resolver to return a
        sentinel target must drive the call_llm kwargs; a reverted local
        ladder would ignore the patch and route from config instead."""
        from decafclaw.model_catalog import JudgeModel

        config = self._config(
            tmp_path,
            model_configs={"author": ModelConfig(provider="p", model="author-model")},
            default_model="author",
            reflection=ReflectionConfig(enabled=True),
        )

        mock_response = {"content": '{"pass": true, "critique": ""}'}
        sentinel_named = JudgeModel(model_name="sentinel-judge")
        with (
            patch("decafclaw.reflection.effective_judge_model", return_value=sentinel_named),
            patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call,
        ):
            await evaluate_response(config, "hello", "Hi!", "")
        assert mock_call.call_count == 1
        assert mock_call.call_args.kwargs == {"model_name": "sentinel-judge"}

        sentinel_legacy = JudgeModel(
            llm_url="http://sentinel/v1/chat/completions",
            llm_model="sentinel-model",
            llm_api_key="sentinel-key",
        )
        with (
            patch("decafclaw.reflection.effective_judge_model", return_value=sentinel_legacy),
            patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call,
        ):
            await evaluate_response(config, "hello", "Hi!", "")
        assert mock_call.call_count == 1
        assert mock_call.call_args.kwargs == {
            "llm_url": "http://sentinel/v1/chat/completions",
            "llm_model": "sentinel-model",
            "llm_api_key": "sentinel-key",
        }


class TestReflectionPromptStructure:
    """Assert the bundled REFLECTION.md wraps each dynamic input in its tag."""

    def _filled(self) -> str:
        return _BUNDLED_PROMPT.read_text().format(
            user_message="what is 2+2?",
            agent_response="4",
            tool_results_summary="(no tools used)",
            prior_turn_tools="(none)",
            retrieved_context="page X is relevant",
        )

    def test_all_expected_tags_present(self):
        out = self._filled()
        for tag in (
            "<user_request>",
            "</user_request>",
            "<assistant_response>",
            "</assistant_response>",
            "<tool_results>",
            "</tool_results>",
            "<prior_turn_tools>",
            "</prior_turn_tools>",
            "<retrieved_context>",
            "</retrieved_context>",
        ):
            assert tag in out, f"missing {tag}"

    def test_placeholder_values_inside_tags(self):
        out = self._filled()
        assert out.index("<user_request>") < out.index("what is 2+2?") < out.index("</user_request>")
        assert out.index("<assistant_response>") < out.index("4") < out.index("</assistant_response>")
        assert out.index("<retrieved_context>") < out.index("page X is relevant") < out.index("</retrieved_context>")

    def test_legacy_prefix_removed(self):
        text = _BUNDLED_PROMPT.read_text()
        assert "Retrieved context (automatically injected" not in text
        assert "User: {user_message}" not in text
        assert "Assistant response: {agent_response}" not in text


# ---------------------------------------------------------------------------
# Source-grounding judge (#529)
# ---------------------------------------------------------------------------


def _retrieval_history(
    tool_name: str = "vault_read", result: str = "P1 incidents: first response within 37 minutes."
) -> list:
    """A one-turn history whose assistant called a single tool."""
    args = json.dumps({"path": "pages/sla.md"}) if tool_name != "vault_search" else json.dumps({"query": "SLA"})
    return [
        {"role": "user", "content": "What is our P1 first-response SLA?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "tc1", "function": {"name": tool_name, "arguments": args}},
            ],
        },
        {"role": "tool", "content": result},
        {"role": "assistant", "content": "P1 first response is within 37 minutes."},
    ]


class TestTurnUsedRetrievalTools:
    def test_detects_each_retrieval_tool(self):
        for name in ("vault_read", "vault_search", "workspace_read", "workspace_search"):
            assert turn_used_retrieval_tools(_retrieval_history(name), 0) is True

    def test_ignores_non_retrieval_tools(self):
        assert turn_used_retrieval_tools(_retrieval_history("memory_search"), 0) is False
        assert turn_used_retrieval_tools(_retrieval_history("shell"), 0) is False

    def test_no_tools(self):
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        assert turn_used_retrieval_tools(history, 0) is False

    def test_respects_turn_start_index(self):
        prior = _retrieval_history("vault_read")
        current = [
            {"role": "user", "content": "thanks"},
            {"role": "assistant", "content": "you're welcome"},
        ]
        history = prior + current
        # Retrieval happened in the prior turn, not the one starting here.
        assert turn_used_retrieval_tools(history, len(prior)) is False
        assert turn_used_retrieval_tools(history, 0) is True


class TestGroundingPrompt:
    def test_bundled_prompt_has_judge_placeholders(self):
        text = _BUNDLED_GROUNDING_PROMPT.read_text()
        for placeholder in (
            "{user_message}",
            "{tool_results_summary}",
            "{agent_response}",
            "{retrieved_context}",
            "{prior_turn_tools}",
        ):
            assert placeholder in text, f"missing placeholder {placeholder}"
        # Verdict contract: JSON with pass + critique fields.
        assert '"pass"' in text
        assert '"critique"' in text

    def test_default(self, tmp_path):
        config = Config(agent=AgentConfig(data_home=str(tmp_path), id="test"))
        assert load_grounding_prompt(config) == _BUNDLED_GROUNDING_PROMPT.read_text()

    def test_override_file(self, tmp_path):
        agent_dir = tmp_path / "test"
        agent_dir.mkdir()
        override = agent_dir / "REFLECTION_GROUNDING.md"
        override.write_text("Custom grounding: {user_message}")
        config = Config(agent=AgentConfig(data_home=str(tmp_path), id="test"))
        assert load_grounding_prompt(config) == "Custom grounding: {user_message}"


class TestEvaluateGrounding:
    @pytest.fixture
    def config(self, tmp_path):
        return Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="test-model", api_key="test-key"),
            reflection=ReflectionConfig(enabled=True, grounding_check=True),
        )

    @pytest.mark.asyncio
    async def test_grounded_claim_passes(self, config):
        """A response whose claims match the retrieved page passes."""
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_grounding(
                config,
                "What is our P1 first-response SLA?",
                "P1 first response is within 37 minutes.",
                'Tools used this turn:\nTool: vault_read(path="pages/sla.md")\nResult: P1 incidents: first response within 37 minutes.',
            )
        assert result.passed is True
        assert result.error == ""

    @pytest.mark.asyncio
    async def test_unsupported_claim_fails_with_critique(self, config):
        """A response stating a figure the retrieved page does not support fails."""
        mock_response = {
            "content": '{"pass": false, "critique": "The response says 30 minutes, but the page says 37 minutes."}'
        }
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_grounding(
                config, "What is the P1 SLA?", "Within 30 minutes.", 'Tool: vault_read(path="x")'
            )
        assert result.passed is False
        assert "37 minutes" in result.critique

    @pytest.mark.asyncio
    async def test_judge_error_fails_open(self, config):
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, side_effect=ConnectionError("timeout")):
            result = await evaluate_grounding(config, "hello", "Hi!", "")
        assert result.passed is True
        assert "timeout" in result.error

    @pytest.mark.asyncio
    async def test_unparseable_output_fails_open(self, config):
        mock_response = {"content": "I can't decide, this looks fine I guess"}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response):
            result = await evaluate_grounding(config, "hello", "Hi!", "")
        assert result.passed is True
        assert "unparseable" in result.error

    @pytest.mark.asyncio
    async def test_prompt_carries_tool_results_and_retrieved_context(self, config):
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_grounding(
                config,
                "What is the SLA?",
                "37 minutes.",
                'Tool: vault_search(query="SLA")\nResult: # Support SLA',
                retrieved_context="page sla.md is relevant",
            )
        prompt = mock_call.call_args[0][1][0]["content"]
        assert "vault_search" in prompt
        assert "# Support SLA" in prompt
        assert "page sla.md is relevant" in prompt

    @pytest.mark.asyncio
    async def test_reuses_verifier_model_routing(self, tmp_path):
        """The grounding judge routes through the shared judge ladder (#591)."""
        config = Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="legacy-model", api_key="test-key"),
            providers={"p": ProviderConfig(type="openai-compat", url="http://test/v1", api_key="test-key")},
            model_configs={
                "author": ModelConfig(provider="p", model="author-model"),
                "judge": ModelConfig(provider="p", model="judge-model"),
            },
            default_model="author",
            reflection=ReflectionConfig(enabled=True, grounding_check=True, verifier_model="judge"),
        )
        mock_response = {"content": '{"pass": true, "critique": ""}'}
        with patch("decafclaw.reflection.call_llm", new_callable=AsyncMock, return_value=mock_response) as mock_call:
            await evaluate_grounding(config, "hello", "Hi!", "")
        assert mock_call.call_args.kwargs == {"model_name": "judge"}


class TestJudgeForTurn:
    """Routing: grounding_check + retrieval tools in the turn select the
    grounding judge; everything else keeps the general response judge."""

    @staticmethod
    def _config(tmp_path, **reflection_kwargs):
        return Config(
            agent=AgentConfig(data_home=str(tmp_path), id="test"),
            llm=LlmConfig(url="http://test/v1/chat/completions", model="test-model", api_key="test-key"),
            reflection=ReflectionConfig(enabled=True, **reflection_kwargs),
        )

    def test_grounding_check_routes_retrieval_turn(self, tmp_path):
        config = self._config(tmp_path, grounding_check=True)
        history = _retrieval_history("vault_read")
        assert judge_for_turn(config, history, 0) is evaluate_grounding

    def test_grounding_check_off_uses_general_judge(self, tmp_path):
        config = self._config(tmp_path, grounding_check=False)
        history = _retrieval_history("vault_read")
        assert judge_for_turn(config, history, 0) is evaluate_response

    def test_no_retrieval_tools_uses_general_judge(self, tmp_path):
        config = self._config(tmp_path, grounding_check=True)
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        assert judge_for_turn(config, history, 0) is evaluate_response

    def test_retrieval_in_prior_turn_uses_general_judge(self, tmp_path):
        config = self._config(tmp_path, grounding_check=True)
        prior = _retrieval_history("vault_read")
        current = [{"role": "user", "content": "thanks"}]
        assert judge_for_turn(config, prior + current, len(prior)) is evaluate_response
