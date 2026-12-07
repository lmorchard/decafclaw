"""Last-call LLM performance plumbing (#2253).

The turn's last ``llm_end`` payload (TTFT + tok/s + model) must ride the
web client's ``message_complete`` frame and survive a conversation reload:
the agent records it on ctx, archives it on the assistant rows, replayed
rows drop it before a provider request, and the WebSocket forwarder
attaches it to the final frame.
"""

import pytest

from decafclaw.agent import _archive, _call_llm_with_events
from decafclaw.archive import read_archive
from decafclaw.config import Config
from decafclaw.config_types import AgentConfig
from decafclaw.context import Context
from decafclaw.context_pipeline import _strip_archive_metadata
from decafclaw.events import EventBus


@pytest.fixture
def config(tmp_path):
    return Config(agent=AgentConfig(data_home=str(tmp_path), id="t"))


@pytest.mark.asyncio
async def test_call_llm_records_last_call_on_ctx(stub_llm, config):
    """Every instrumented call stores its performance payload on ctx so the
    turn's final archived assistant row can persist it (#2253)."""
    stub_llm.response = {
        "content": "hi",
        "tool_calls": None,
        "role": "assistant",
        "usage": {"prompt_tokens": 10, "completion_tokens": 100},
    }
    ctx = Context(config=config, event_bus=EventBus())
    await _call_llm_with_events(ctx, config, [], [])

    assert ctx.last_llm_call is not None
    # The stubbed call never shows a content chunk, so there is no TTFT.
    assert ctx.last_llm_call["ttft_ms"] is None
    # Usage reported completion tokens, so a rate exists.
    assert ctx.last_llm_call["completion_tps"] is not None
    assert isinstance(ctx.last_llm_call["model"], str)


def test_archive_attaches_last_call_to_assistant_rows(config):
    """The archived assistant row carries last_call so the web footer
    survives a reload; other roles and the in-memory history row stay
    clean (the key is archive-only metadata)."""
    ctx = Context(config=config, event_bus=EventBus())
    ctx.conv_id = "conv-1"
    ctx.last_llm_call = {"ttft_ms": 320.0, "completion_tps": 45.0, "model": "m"}

    assistant_row = {"role": "assistant", "content": "hi"}
    _archive(ctx, assistant_row)
    _archive(ctx, {"role": "user", "content": "hello"})

    assert "last_call" not in assistant_row, "the copy must keep the key out of provider history"

    rows = read_archive(config, "conv-1")
    assistant = [r for r in rows if r["role"] == "assistant"]
    user = [r for r in rows if r["role"] == "user"]
    assert assistant[0]["last_call"] == {"ttft_ms": 320.0, "completion_tps": 45.0, "model": "m"}
    assert "last_call" not in user[0]


def test_archive_without_last_call_stays_minimal(config):
    """A turn that never completed an LLM call archives plain rows."""
    ctx = Context(config=config, event_bus=EventBus())
    ctx.conv_id = "conv-1"
    assert ctx.last_llm_call is None

    _archive(ctx, {"role": "assistant", "content": "hi"})

    rows = read_archive(config, "conv-1")
    assert "last_call" not in rows[0]


def test_strip_archive_metadata_drops_last_call():
    """Replayed archive rows must not leak the performance payload to a
    provider request — stricter endpoints reject unknown keys."""
    msg = {"role": "assistant", "content": "hi", "last_call": {"ttft_ms": 1.0, "completion_tps": 2.0, "model": "m"}}
    assert _strip_archive_metadata(msg) == {"role": "assistant", "content": "hi"}
