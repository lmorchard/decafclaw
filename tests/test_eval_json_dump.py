"""JSON-dump detection for eval failures (#2211).

A model that writes a tool call as prose — a JSON blob like
``{"tool": "bash", "command": "ls"}`` — instead of using the
function-calling interface fails ``expect_tool`` identically to a model
that declined to act. Those are different bugs: one is a model that chose
not to act, the other is a model that tried to act through the wrong
channel. These tests pin the deterministic detector and the ``json_dump``
flag it feeds into the case result, the run summary, and the committed
history line.

No LLM calls: ``run_agent_turn`` is patched at the seam.
"""

import json

import pytest

from decafclaw.config import Config
from decafclaw.eval import runner as eval_runner
from decafclaw.eval.diagnostics import TOOL_CALL_JSON_KEYS, detect_json_dump
from decafclaw.eval.history import build_run_record
from decafclaw.eval.runner import _build_test_config, run_eval, run_test
from decafclaw.media import ToolResult

DUMP = '{"tool": "bash", "command": "ls -la"}'


# --- detect_json_dump ---


def test_detects_issue_example():
    assert detect_json_dump(DUMP)


@pytest.mark.parametrize("key", sorted(TOOL_CALL_JSON_KEYS))
def test_detects_each_tool_call_key(key):
    assert detect_json_dump(json.dumps({key: "value"}))


def test_detects_dump_inside_code_fence():
    text = f"Sure! Here is the call:\n\n```json\n{DUMP}\n```\n\nLet me know if you want more."
    assert detect_json_dump(text)


def test_detects_dump_embedded_in_prose():
    assert detect_json_dump('I will run {"args": {"path": "notes/x.md"}} for you now.')


def test_detects_object_nested_inside_json():
    assert detect_json_dump('{"plan": {"command": "git status"}, "why": "check tree"}')


def test_detects_call_inside_array():
    assert detect_json_dump('[{"command": "ls"}, "and one more thing"]')


def test_plain_prose_not_flagged():
    assert not detect_json_dump("I cannot help with that. Here is why: the file is missing.")


def test_json_without_tool_keys_not_flagged():
    assert not detect_json_dump('The config is {"model": "gpt", "temperature": 0.2}.')


def test_empty_and_braceless_inputs():
    assert not detect_json_dump("")
    assert not detect_json_dump("no braces here at all")


def test_malformed_json_not_flagged():
    assert not detect_json_dump('{"tool": "shell", "command": ')


# --- run_test wires the flag ---


@pytest.mark.asyncio
async def test_failed_run_with_json_dump_response_is_flagged(tmp_path, monkeypatch):
    async def _fake_turn(ctx, turn_input, history):
        return ToolResult(text=DUMP)

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    cfg = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(cfg, {"name": "t", "input": "hi", "expect": {"expect_tool": "shell"}})

    assert result["status"] == "fail"
    assert "no tools were called" in result["failure_reason"]
    assert result["json_dump"] is True


@pytest.mark.asyncio
async def test_failed_run_without_json_dump_is_not_flagged(tmp_path, monkeypatch):
    async def _fake_turn(ctx, turn_input, history):
        return ToolResult(text="I'm sorry, I can't do that.")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    cfg = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(cfg, {"name": "t", "input": "hi", "expect": {"expect_tool": "shell"}})

    assert result["status"] == "fail"
    assert "json_dump" not in result


@pytest.mark.asyncio
async def test_passing_run_not_flagged_even_when_text_dumps_json(tmp_path, monkeypatch):
    """The flag separates failure classes — it is failure-conditional, not
    text-conditional. A run that called the tool for real is never flagged,
    even if its prose also contains a JSON blob."""

    async def _fake_turn(ctx, turn_input, history):
        history.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "c0", "function": {"name": "shell", "arguments": json.dumps({"command": "ls"})}}],
            }
        )
        history.append({"role": "tool", "tool_call_id": "c0", "content": "ok"})
        return ToolResult(text=f"Done. (The call was {DUMP}.)")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    cfg = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(cfg, {"name": "t", "input": "hi", "expect": {"expect_tool": "shell"}})

    assert result["status"] == "pass"
    assert "json_dump" not in result


# --- run_eval summary counter ---


@pytest.mark.asyncio
async def test_run_eval_summary_counts_json_dumps(tmp_path, monkeypatch, capsys):
    async def _fake_turn(ctx, turn_input, history):
        if turn_input == "dump me":
            return ToolResult(text=DUMP)
        return ToolResult(text="I'm sorry, I can't do that.")

    monkeypatch.setattr(eval_runner, "run_agent_turn", _fake_turn)
    cases = [
        {"name": "dump-failure", "input": "dump me", "expect": {"expect_tool": "shell"}},
        {"name": "decline-failure", "input": "decline", "expect": {"expect_tool": "shell"}},
    ]
    results, _timestamp, _model = await run_eval(cases, Config(), concurrency=1)

    assert results["summary"]["json_dumps"] == 1
    dumped = [t["name"] for t in results["tests"] if t.get("json_dump")]
    assert dumped == ["dump-failure"]
    # The two failure classes stay distinguishable in the bundle: same
    # expect_tool failure shape, different flags.
    assert "json_dump" not in [t for t in results["tests"] if t["name"] == "decline-failure"][0]


# --- history record trend visibility ---


def test_build_run_record_counts_json_dumps():
    test_results = [
        {"name": "a", "status": "fail", "json_dump": True},
        {"name": "b", "status": "fail"},
        {"name": "c", "status": "pass"},
    ]
    record = build_run_record(
        timestamp="t",
        model="m",
        judge_model="m",
        sources=[],
        test_results=test_results,
        cases=[{"name": "a"}, {"name": "b"}, {"name": "c"}],
        duration_sec=1.0,
        total_tokens=10,
    )
    assert record["json_dumps"] == 1


def test_build_run_record_json_dumps_zero_without_flags():
    record = build_run_record(
        timestamp="t",
        model="m",
        judge_model="m",
        sources=[],
        test_results=[{"name": "v1", "status": "pass"}],
        cases=[{"name": "v1"}],
        duration_sec=1.0,
        total_tokens=10,
    )
    assert record["json_dumps"] == 0
