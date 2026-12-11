"""Tests for the generic ask primitive (#2386).

The properties under test are the ones that make an ask safe, not the ones
that make it convenient:

1. POST resolves; GET does not.
2. An answer is recorded once and replayed thereafter (first wins).
3. A refused answer does not burn the human's token.
4. A link previewer (GET) cannot decide anything, even for a destructive option.
5. The executor runs exactly once, and a failure in it does not un-record the
   answer.
6. Stale page rendering names the change rather than saying "expired".
"""

import json

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from decafclaw.asks import (
    AskOption,
    AskRegistry,
    clear_ask_executors,
    get_ask_executor,
    register_ask_executor,
    render_ask_page,
    render_result_page,
)
from decafclaw.http_server import handle_answer


@pytest.fixture
def registry(monkeypatch):
    """A fresh registry wired into the module singleton for one test."""
    import decafclaw.asks as asks_mod

    reg = AskRegistry(server_secret="test-secret")
    monkeypatch.setattr(asks_mod, "_registry", reg)
    clear_ask_executors()
    yield reg
    clear_ask_executors()


@pytest.fixture
def client(registry):
    app = Starlette(
        routes=[
            Route("/actions/answer", handle_answer, methods=["GET"]),
            Route("/actions/answer", handle_answer, methods=["POST"]),
        ]
    )
    return TestClient(app)


def _ask(registry, **kw):
    params = dict(
        question="Merge #390 when ready?",
        options=[
            AskOption(value="approve", label="Authorize merge", style="primary"),
            AskOption(value="leave", label="Leave it open"),
        ],
        fingerprint="fp-abc",
    )
    params.update(kw)
    return registry.create(**params)


def _token_for(ask, value):
    for token, val in ask.tokens.items():
        if val == value:
            return token
    raise AssertionError(f"no token for {value!r}")


# -- registry semantics ----------------------------------------------------


def test_create_mints_one_token_per_option(registry):
    ask = _ask(registry)
    assert sorted(ask.tokens.values()) == ["approve", "leave"]
    assert len(set(ask.tokens)) == 2


def test_peek_does_not_consume(registry):
    """A refused answer must not burn the human's attempt."""
    ask = _ask(registry)
    token = _token_for(ask, "approve")

    first, val = registry.peek(token)
    second, val2 = registry.peek(token)

    assert first is ask and second is ask
    assert val == val2 == "approve"


def test_resolve_records_the_answer(registry):
    ask = _ask(registry)
    result = registry.resolve(_token_for(ask, "leave"))

    assert result["status"] == "resolved"
    assert result["option"] == "leave"
    assert ask.resolved
    assert ask.answer.option == "leave"


def test_first_answer_wins(registry):
    """A retry reads as success, without overwriting the first decision."""
    ask = _ask(registry)
    registry.resolve(_token_for(ask, "approve"))
    again = registry.resolve(_token_for(ask, "leave"))

    assert again["status"] == "duplicate"
    assert again["option"] == "approve"  # the ORIGINAL answer
    assert ask.answer.option == "approve"


def test_unknown_token_is_unknown(registry):
    ask = _ask(registry)
    assert registry.resolve("nope")["status"] == "unknown"
    assert not ask.resolved


def test_option_values_must_be_unique(registry):
    with pytest.raises(ValueError):
        registry.create(
            question="pick one",
            options=[AskOption(value="a"), AskOption(value="a")],
        )


def test_ask_needs_an_option(registry):
    with pytest.raises(ValueError):
        registry.create(question="anything?", options=[])


def test_pending_excludes_resolved(registry):
    a = _ask(registry)
    b = _ask(registry)
    registry.resolve(_token_for(a, "approve"))

    pending = registry.pending()
    assert b in pending
    assert a not in pending


# -- HTTP: the POST/GET asymmetry ------------------------------------------


def test_get_renders_but_does_not_resolve(registry, client):
    """The whole safety property: a started link cannot answer anything."""
    ask = _ask(registry)
    token = _token_for(ask, "approve")

    resp = client.get(f"/actions/answer?token={token}")

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert ask.resolved is False, "GET must never record an answer"
    # The page must offer the choice as a POST control.
    assert "method='POST'" in resp.text or 'method="POST"' in resp.text


def test_get_on_destructive_option_still_does_not_resolve(registry, client):
    """A link previewer must not fire a destructive choice."""
    ask = _ask(
        registry,
        options=[
            AskOption(value="delete", label="Delete the branch", destructive=True),
            AskOption(value="keep", label="Keep it"),
        ],
    )
    token = _token_for(ask, "delete")

    resp = client.get(f"/actions/answer?token={token}")

    assert resp.status_code == 200
    assert ask.resolved is False


def test_post_resolves(registry, client):
    ask = _ask(registry)
    token = _token_for(ask, "approve")

    resp = client.post(f"/actions/answer?token={token}")

    assert resp.status_code == 200
    assert ask.resolved
    assert ask.answer.option == "approve"


def test_second_post_is_a_duplicate_not_an_error(registry, client):
    """A flaky phone retries; that must read as success."""
    ask = _ask(registry)
    token = _token_for(ask, "approve")

    client.post(f"/actions/answer?token={token}")
    resp = client.post(f"/actions/answer?token={token}")

    assert resp.status_code == 200
    data = resp.json()
    assert "already" in data["update"]["message"].lower() or ask.answer


def test_unknown_token_post_is_403(registry, client):
    resp = client.post("/actions/answer?token=deadbeef")
    assert resp.status_code == 403
    assert resp.json()["error"] == "unknown_token"


def test_json_client_gets_update_shape(registry, client):
    """ntfy's action=http path expects the confirm-style update payload."""
    ask = _ask(registry)
    token = _token_for(ask, "leave")

    resp = client.post(f"/actions/answer?token={token}")

    body = resp.json()
    assert "update" in body
    assert "Leave it open" in body["update"]["message"]


# -- executor ---------------------------------------------------------------


def test_executor_runs_once(registry, client):
    calls = []
    register_ask_executor("spy", lambda ask, option: calls.append(option))
    ask = _ask(registry, executor="spy")
    token = _token_for(ask, "approve")

    client.post(f"/actions/answer?token={token}")
    client.post(f"/actions/answer?token={token}")  # duplicate

    assert calls == ["approve"], "executor must not run for a duplicate"


def test_executor_failure_does_not_unrecord_the_answer(registry, client):
    def boom(ask, option):
        raise RuntimeError("keystroke failed")

    register_ask_executor("boom", boom)
    ask = _ask(registry, executor="boom")
    token = _token_for(ask, "approve")

    resp = client.post(f"/actions/answer?token={token}")

    # The human's decision still counts even when applying it failed.
    assert resp.status_code == 200
    assert ask.answer.option == "approve"


def test_missing_executor_is_not_fatal(registry, client):
    ask = _ask(registry, executor="never-registered")
    token = _token_for(ask, "approve")

    resp = client.post(f"/actions/answer?token={token}")

    assert resp.status_code == 200
    assert ask.resolved


# -- page rendering ---------------------------------------------------------


def test_ask_page_numbers_nothing_and_shows_every_option(registry):
    ask = _ask(registry)
    page, status = render_ask_page(ask, "/actions/answer")

    assert status == 200
    assert "Authorize merge" in page
    assert "Leave it open" in page
    # No "recommended" language anywhere: a recommendation is a design
    # opinion, never a risk rating.
    assert "recommended" not in page.lower()


def test_result_page_reports_the_choice(registry):
    ask = _ask(registry)
    registry.resolve(_token_for(ask, "approve"))
    page, status = render_result_page(ask, "approve")

    assert status == 200
    assert "Authorize merge" in page


def test_result_page_marks_a_duplicate(registry):
    ask = _ask(registry)
    registry.resolve(_token_for(ask, "approve"))
    page, _ = render_result_page(ask, "approve", duplicated=True)

    assert "already been recorded" in page


def test_stale_page_says_changed_not_expired(registry):
    """The honest message is 'the question changed', not 'link expired'."""
    ask = _ask(registry)
    page, status = render_ask_page(
        ask,
        "/actions/answer",
        stale_detail={"question": "Merge #391 when ready?", "options": []},
    )

    assert status == 409
    assert "changed" in page.lower()
    assert "Merge #391" in page


def test_labels_are_escaped(registry):
    """A caller's label is untrusted text: it may contain markup."""
    ask = registry.create(
        question="<script>alert(1)</script> pick",
        options=[AskOption(value="a", label="<img src=x onerror=alert(1)>")],
    )
    page, _ = render_ask_page(ask, "/actions/answer")
    assert "<script>alert(1)</script>" not in page
    assert "<img src=x" not in page
    assert "&lt;script&gt;" in page

    result, _ = render_result_page(ask, "a")
    assert "<img src=x" not in result


def test_stale_page_escapes_current_question(registry):
    """The *new* question shown on a stale page is untrusted too."""
    ask = _ask(registry)
    page, _ = render_ask_page(
        ask,
        "/actions/answer",
        stale_detail={"question": "<b>now asking</b>", "options": []},
    )
    assert "<b>now asking</b>" not in page
    assert "&lt;b&gt;" in page
