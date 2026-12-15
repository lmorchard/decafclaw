"""HTTP-side tests for the ask machinery (#2406): the answer route's
resolution path and the ``/api/asks`` read API.

Uses the shared ``tests/web/`` fixtures (full ``create_app``, login cookie),
so authentication and routing are exercised as they run in production.
"""

import asyncio

import pytest

import decafclaw.asks as asks_mod
from decafclaw.asks import AskOption, AskRegistry, clear_ask_executors, register_ask_executor
from decafclaw.tools.ask_tools import tool_send_ask


@pytest.fixture
def registry(monkeypatch):
    """A fresh registry wired into the module singleton, executors cleared."""
    reg = AskRegistry(server_secret="test-secret")
    monkeypatch.setattr(asks_mod, "_registry", reg)
    clear_ask_executors()
    yield reg
    clear_ask_executors()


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


# -- the answer route completes a blocking wait --------------------------------


async def test_answer_route_completes_a_blocking_wait(ctx, registry, client, monkeypatch):
    """The phone's POST is the resolution path: the parked asker wakes with it."""
    parked = asyncio.Event()
    original = registry.await_answer

    async def spy(ask_id, timeout_sec=None):
        parked.set()
        return await original(ask_id, timeout_sec=timeout_sec)

    monkeypatch.setattr(registry, "await_answer", spy)
    task = asyncio.create_task(tool_send_ask(ctx, "Over HTTP?", ["yes", "no"], mode="blocking"))
    await asyncio.wait_for(parked.wait(), timeout=2)

    ask = _ask_of(registry, "Over HTTP?")
    resp = await client.post("/actions/answer", params={"token": _token_for(ask, "yes")})
    assert resp.status_code == 200

    result = await asyncio.wait_for(task, timeout=2)
    assert result.text == "User answered: yes"


async def test_late_answer_over_http_is_success_that_applies_nothing(ctx, registry, client):
    """A press after the deadline reads as success and runs no executor."""
    calls: list[str] = []
    register_ask_executor("nope", lambda ask, option: calls.append(option))
    ask = registry.create(question="Expired?", options=[AskOption(value="go")], executor="nope")
    registry.timeout_ask(ask.ask_id)

    resp = await client.post("/actions/answer", params={"token": _token_for(ask, "go")})
    assert resp.status_code == 200
    assert calls == [], "a timed-out ask must not apply a late answer"
    assert ask.answer is None


# -- execute mode over the real route -------------------------------------------


async def test_execute_runs_the_executor_exactly_once(ctx, registry, client):
    """A phone press runs the named executor once; a duplicate runs it never again."""
    calls: list[tuple] = []
    register_ask_executor("keystroke", lambda ask, option: calls.append((ask.ask_id, option)))

    result = await tool_send_ask(ctx, "Press the key?", ["go", "stop"], mode="execute", executor="keystroke")
    assert result.text.startswith("[ask sent:")
    assert calls == [], "creating the ask must not run the executor"

    ask = _ask_of(registry, "Press the key?")
    first = await client.post("/actions/answer", params={"token": _token_for(ask, "go")})
    second = await client.post("/actions/answer", params={"token": _token_for(ask, "stop")})

    assert first.status_code == 200
    # A duplicate deliberately reports success — it did succeed.
    assert second.status_code == 200
    # The executor ran exactly once, for the first answer only.
    assert calls == [(ask.ask_id, "go")]


# -- the read API ----------------------------------------------------------------


async def test_read_api_reports_state_without_resolving(ctx, registry, client):
    a = registry.create(question="First?", options=[AskOption(value="x")])
    b = registry.create(question="Second?", options=[AskOption(value="y")])
    registry.resolve(_token_for(a, "x"))

    resp = await client.get("/api/asks", params={"status": "pending"})
    assert resp.status_code == 200
    pending = resp.json()["asks"]
    assert [ask["ask_id"] for ask in pending] == [b.ask_id]

    resp = await client.get("/api/asks", params={"status": "all"})
    assert {ask["ask_id"] for ask in resp.json()["asks"]} == {a.ask_id, b.ask_id}

    resp = await client.get("/api/asks")  # pending is the default
    assert [ask["ask_id"] for ask in resp.json()["asks"]] == [b.ask_id]

    resp = await client.get("/api/asks", params={"status": "nonsense"})
    assert resp.status_code == 400

    resp = await client.get(f"/api/asks/{b.ask_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ask_id"] == b.ask_id
    assert body["question"] == "Second?"
    assert body["resolved"] is False
    assert body["timed_out"] is False
    assert [o["value"] for o in body["options"]] == ["y"]

    resp = await client.get("/api/asks/ask-nope")
    assert resp.status_code == 404

    # GET reports; it must not resolve anything.
    assert b.resolved is False


async def test_read_api_times_out_ask_leaves_pending_list(ctx, registry, client):
    ask = registry.create(question="Doomed?", options=[{"value": "a"}], conv_id="test-conv")
    registry.timeout_ask(ask.ask_id)

    resp = await client.get("/api/asks", params={"conv_id": "test-conv"})
    assert resp.json()["asks"] == [], "a terminal ask is not pending"

    resp = await client.get("/api/asks", params={"status": "all"})
    body = resp.json()["asks"][0]
    assert body["timed_out"] is True
    assert body["resolved"] is False


async def test_read_api_rejects_unauthenticated_callers(app):
    """No login cookie: 401, and no ask state leaks."""
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        resp = await anon.get("/api/asks")
        assert resp.status_code == 401
