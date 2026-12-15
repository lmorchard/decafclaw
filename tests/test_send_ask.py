"""Tests for the send_ask tool (#2406).

The issue's contract, one test per line:

1. Each mode resolves through its own path (blocking future, notify wake
   turn, execute executor).
2. ``blocking`` times out without wedging the turn, and the timeout is a
   distinct outcome — not an error, not a denial, not an answer.
3. ``execute`` runs the registered executor exactly once, and not for a
   duplicate.
4. A ``notify`` answer lands in a wake turn with the answer in context.

Plus: validation is the registry's own (the tool must not reimplement it).
The HTTP-facing tests (the answer route's resolution path and the
``/api/asks`` read API) live in ``tests/web/test_asks_api.py``.
"""

import asyncio
import time

import pytest

import decafclaw.asks as asks_mod
import decafclaw.tools.ask_tools as ask_tools
from decafclaw.asks import (
    MAX_OPTIONS,
    AskRegistry,
    clear_ask_executors,
    register_ask_executor,
)
from decafclaw.conversation_manager import TurnKind
from decafclaw.media import ToolStatus, derive_tool_status
from decafclaw.tools.ask_tools import tool_send_ask


@pytest.fixture
def registry(monkeypatch):
    """A fresh registry wired into the module singleton, executors cleared."""
    reg = AskRegistry(server_secret="test-secret")
    monkeypatch.setattr(asks_mod, "_registry", reg)
    clear_ask_executors()
    yield reg
    clear_ask_executors()
    # No listener task may outlive its test: cancel stragglers (their futures
    # never resolve here) so nothing dangles into the next test.
    for task in list(ask_tools._LISTENER_TASKS):
        task.cancel()
    ask_tools._LISTENER_TASKS.clear()


def _token_for(ask, value):
    for token, val in ask.tokens.items():
        if val == value:
            return token
    raise AssertionError(f"no token for {value!r}")


def _ask_of(registry, question_fragment):
    for ask in registry.listing():
        if question_fragment in ask.question:
            return ask
    raise AssertionError(f"no ask mentioning {question_fragment!r}")


async def _parked(registry, monkeypatch):
    """Wrap ``await_answer`` so tests can await the moment the asker parks."""
    original = registry.await_answer
    event = asyncio.Event()

    async def spy(ask_id, timeout_sec=None):
        event.set()
        return await original(ask_id, timeout_sec=timeout_sec)

    monkeypatch.setattr(registry, "await_answer", spy)
    return event


async def _listener_tasks(timeout=2.0):
    """Snapshot the module's pending notify listeners (they deregister on done).

    Bounded poll: a listener deregisters itself when its deadline fires, so an
    empty set means the precondition failed, not "wait forever".
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tasks = set(ask_tools._LISTENER_TASKS)
        if tasks:
            return tasks
        await asyncio.sleep(0.005)
    raise AssertionError("no notify listener was armed")


class FakeManager:
    """Records enqueue_turn calls and signals when one lands."""

    def __init__(self):
        self.turns: list[dict] = []
        self.answered = asyncio.Event()

    def get_state(self, conv_id):
        return None

    async def enqueue_turn(self, conv_id, *, kind, prompt, user_id="", context_setup=None, metadata=None, **kwargs):
        self.turns.append(
            {"conv_id": conv_id, "kind": kind, "prompt": prompt, "user_id": user_id, "metadata": metadata}
        )
        self.answered.set()
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        return fut


# -- blocking mode ------------------------------------------------------------


async def test_blocking_resolves_through_its_own_future(ctx, registry, monkeypatch):
    """The tool parks on the ask's future; a resolve completes it with the answer."""
    parked = await _parked(registry, monkeypatch)
    task = asyncio.create_task(tool_send_ask(ctx, "Merge the branch?", ["approve", "leave"], mode="blocking"))
    await asyncio.wait_for(parked.wait(), timeout=2)

    ask = _ask_of(registry, "Merge the branch?")
    assert ask.conv_id == ctx.conv_id
    registry.resolve(_token_for(ask, "approve"))

    result = await asyncio.wait_for(task, timeout=2)
    assert result.text == "User answered: approve"
    assert result.status is ToolStatus.SUCCESS
    assert result.data["option"] == "approve"
    assert result.data["ask_id"] == ask.ask_id


async def test_blocking_timeout_does_not_wedge_the_turn(ctx, registry):
    """An unanswered ask ends terminally at its deadline; the tool returns."""
    task = asyncio.create_task(tool_send_ask(ctx, "Still there?", ["yes", "no"], mode="blocking", timeout_sec=0.05))
    # The turn is not wedged: the wait is bounded by the ask's own deadline,
    # not by the tool watchdog or an unbounded park.
    result = await asyncio.wait_for(task, timeout=2)

    assert result.text.startswith("[no answer:")
    assert "Still there?" in result.text
    # Distinct from a denial (a human engaged and said no) and from an answer:
    # the marker is what consumers read, and it moves neither breaker counter.
    assert result.status is ToolStatus.TIMED_OUT
    assert derive_tool_status(result.text) is ToolStatus.TIMED_OUT
    assert result.data["timed_out"] is True

    ask = _ask_of(registry, "Still there?")
    assert ask.timed_out is True
    assert ask.answer is None, "a timeout must not fabricate an answer"


async def test_blocking_late_answer_is_duplicate_not_resurrection(ctx, registry):
    """After the deadline, a press reads as success but applies nothing."""
    task = asyncio.create_task(tool_send_ask(ctx, "Too late?", ["yes", "no"], mode="blocking", timeout_sec=0.05))
    await asyncio.wait_for(task, timeout=2)

    ask = _ask_of(registry, "Too late?")
    result = registry.resolve(_token_for(ask, "yes"))
    assert result["status"] == "duplicate"
    assert result.get("timed_out") is True
    assert ask.answer is None, "a late answer must not resurrect the wait"
    # And a further park reports the terminal state immediately.
    assert await registry.await_answer(ask.ask_id) is None


async def test_blocking_default_timeout_comes_from_config(ctx, registry):
    """No per-call timeout falls back to agent.ask_timeout_sec."""
    ctx.config.agent.ask_timeout_sec = 0.05
    task = asyncio.create_task(tool_send_ask(ctx, "Configured?", ["a", "b"]))
    result = await asyncio.wait_for(task, timeout=2)
    assert result.status is ToolStatus.TIMED_OUT


async def test_blocking_validation_is_the_registrys_own(ctx, registry):
    """The tool reports the registry's own errors, not reimplemented ones."""
    result = await tool_send_ask(ctx, "   ", ["a"])
    assert result.text == "[error: an ask needs a question]"

    result = await tool_send_ask(ctx, "Pick one?", [])
    assert result.text == "[error: an ask needs at least one option]"

    result = await tool_send_ask(ctx, "Pick one?", ["same", "same"])
    assert result.text == "[error: option values must be unique]"

    many = [f"opt{i}" for i in range(MAX_OPTIONS + 1)]
    result = await tool_send_ask(ctx, "Too many?", many)
    assert result.text == f"[error: an ask may carry at most {MAX_OPTIONS} options]"
    assert len(registry) == 0, "a refused ask must not be registered"


async def test_blocking_unknown_mode_is_an_error(ctx, registry):
    result = await tool_send_ask(ctx, "Q?", ["a"], mode="telepathy")
    assert result.text.startswith("[error: send_ask mode must be one of")
    assert len(registry) == 0


async def test_blocking_accepts_option_dicts_with_style(ctx, registry, monkeypatch):
    parked = await _parked(registry, monkeypatch)
    task = asyncio.create_task(
        tool_send_ask(
            ctx,
            "Delete the branch?",
            [{"value": "delete", "label": "Delete it", "style": "danger", "destructive": True}, "keep"],
            mode="blocking",
        )
    )
    await asyncio.wait_for(parked.wait(), timeout=2)
    ask = _ask_of(registry, "Delete the branch?")
    registry.resolve(_token_for(ask, "delete"))
    result = await asyncio.wait_for(task, timeout=2)
    # The label travels back, not the bare value.
    assert result.text == "User answered: Delete it"


# -- notify mode ---------------------------------------------------------------


async def test_notify_answer_lands_in_a_wake_turn(ctx, registry):
    manager = FakeManager()
    ctx.manager = manager

    result = await tool_send_ask(ctx, "Ship it?", ["ship", "hold"], mode="notify")
    assert result.text.startswith("[ask sent:")
    assert manager.turns == [], "notify must not wake before an answer exists"

    ask = _ask_of(registry, "Ship it?")
    registry.resolve(_token_for(ask, "ship"))

    await asyncio.wait_for(manager.answered.wait(), timeout=2)
    turn = manager.turns[0]
    assert turn["kind"] is TurnKind.WAKE
    assert turn["conv_id"] == ctx.conv_id
    # The answer is in the wake turn's context, with the question it answers.
    assert "ship" in turn["prompt"]
    assert "Ship it?" in turn["prompt"]
    assert turn["metadata"]["ask_id"] == ask.ask_id


async def test_notify_timeout_queues_no_wake(ctx, registry):
    manager = FakeManager()
    ctx.manager = manager

    await tool_send_ask(ctx, "Wake me?", ["a", "b"], mode="notify", timeout_sec=0.05)
    # Wait for the listener's own deadline to fire (event-driven, not slept).
    tasks = await _listener_tasks()
    await asyncio.wait_for(next(iter(tasks)), timeout=2)

    ask = _ask_of(registry, "Wake me?")
    assert ask.timed_out is True
    assert manager.turns == [], "a timed-out notify must not wake"

    # A late press must not resurrect the wake either.
    registry.resolve(_token_for(ask, "a"))
    try:
        await asyncio.wait_for(manager.answered.wait(), timeout=0.1)
        raise AssertionError("a late answer must not resurrect the wake")
    except asyncio.TimeoutError:
        pass


async def test_notify_without_manager_is_an_error(ctx, registry):
    assert ctx.manager is None
    result = await tool_send_ask(ctx, "Wake me?", ["a", "b"], mode="notify")
    assert result.text.startswith("[error: send_ask mode=notify needs a conversation")
    # The refused ask must not exist, and no listener may be left behind.
    assert len(registry) == 0
    assert ask_tools._LISTENER_TASKS == set()


# -- execute mode --------------------------------------------------------------


async def test_execute_creates_the_ask_and_leaves_the_applying_to_the_route(ctx, registry):
    """execute mode is fire-and-forget: the answer route applies the executor."""
    calls: list[tuple] = []
    register_ask_executor("keystroke", lambda ask, option: calls.append((ask.ask_id, option)))

    result = await tool_send_ask(ctx, "Press the key?", ["go", "stop"], mode="execute", executor="keystroke")
    assert result.text.startswith("[ask sent:")
    assert result.data["executor"] == "keystroke"
    assert calls == [], "creating the ask must not run the executor"

    ask = _ask_of(registry, "Press the key?")
    assert ask.executor == "keystroke"
    # First-wins lives in the registry; the duplicate path never re-applies.
    registry.resolve(_token_for(ask, "go"))
    again = registry.resolve(_token_for(ask, "stop"))
    assert again["status"] == "duplicate"
    assert calls == [], "resolve() records; only the answer route applies executors"


async def test_execute_requires_a_registered_executor(ctx, registry):
    result = await tool_send_ask(ctx, "Press?", ["go"], mode="execute")
    assert result.text.startswith("[error: send_ask mode=execute requires")

    result = await tool_send_ask(ctx, "Press?", ["go"], mode="execute", executor="ghost")
    assert result.text.startswith("[error: no ask executor named 'ghost' is registered")
    assert len(registry) == 0


# -- definition contract --------------------------------------------------------


def test_send_ask_definition_opts_out_of_the_tool_watchdog():
    """blocking mode waits on a human; the 180s watchdog must not fire first."""
    from decafclaw.tools import TOOL_DEFINITIONS

    entry = next(d for d in TOOL_DEFINITIONS if d["function"]["name"] == "send_ask")
    assert entry.get("timeout", "missing") is None
    params = entry["function"]["parameters"]
    assert set(params["required"]) == {"question", "options"}
    assert params["properties"]["mode"]["enum"] == ["blocking", "notify", "execute"]
