"""Tests for the asides REST endpoints (#2150)."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import asides
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token


@pytest.fixture
def http_config(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18881
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def app(http_config, bus):
    return create_app(http_config, bus)


@pytest.fixture
async def authed_client(app, http_config):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)
        yield c


@pytest.fixture
async def anon_client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _seed_aside(config, **kwargs):
    params = {"origin_conv_id": "origin-conv", "topic": "stochastic foraging", "prompt": "File a page?"}
    params.update(kwargs)
    aside = asides.new_aside(**params)
    asides.append_aside(config, aside)
    return aside


# -- Auth guards ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_requires_auth(anon_client):
    resp = await anon_client.get("/api/asides")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_actions_require_auth(anon_client):
    resp = await anon_client.post("/api/asides/x/dismiss")
    assert resp.status_code == 401


# -- List ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_pending_asides_newest_first(authed_client, http_config):
    a1 = _seed_aside(http_config, topic="first")
    a2 = _seed_aside(http_config, topic="second")
    a3 = _seed_aside(http_config, topic="third")
    # Mark a2 dismissed; only pending asides should be returned by default.
    asides.resolve_aside(http_config, a2["id"], "dismissed")

    resp = await authed_client.get("/api/asides")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["asides"]) == 2
    # Newest first: a3 was created after a1.
    assert data["asides"][0]["id"] == a3["id"]
    assert data["asides"][1]["id"] == a1["id"]
    # Resolved aside a2 is excluded from pending listing.
    assert not any(a["id"] == a2["id"] for a in data["asides"])

    aside = data["asides"][0]
    # The structured contract: id, topic, prompt, origin_conv_id, created_at.
    for field in ("id", "topic", "prompt", "origin_conv_id", "created_at", "status"):
        assert field in aside
    assert aside["status"] == "pending"
    assert data["snoozed"] is False

    # ?status=all includes all asides in reverse chronological order
    all_resp = await authed_client.get("/api/asides?status=all")
    assert all_resp.status_code == 200
    all_ids = [a["id"] for a in all_resp.json()["asides"]]
    assert all_ids == [a3["id"], a2["id"], a1["id"]]


@pytest.mark.asyncio
async def test_list_reports_snooze_state(authed_client, http_config):
    asides.write_snooze(http_config, 3600)
    resp = await authed_client.get("/api/asides")
    assert resp.json()["snoozed"] is True


@pytest.mark.asyncio
async def test_list_status_filter_returns_only_matching_records(authed_client, http_config):
    """The history view (#2670) filters server-side: ``?status=<state>``."""
    _pending = _seed_aside(http_config, topic="pending one")
    dismissed = _seed_aside(http_config, topic="dismissed one")
    tucked = _seed_aside(http_config, topic="tucked one")
    asides.resolve_aside(http_config, dismissed["id"], "dismissed")
    asides.resolve_aside(http_config, tucked["id"], "tucked")

    dismissed_resp = await authed_client.get("/api/asides?status=dismissed")
    assert dismissed_resp.status_code == 200
    assert [a["id"] for a in dismissed_resp.json()["asides"]] == [dismissed["id"]]

    tucked_resp = await authed_client.get("/api/asides?status=tucked")
    assert [a["id"] for a in tucked_resp.json()["asides"]] == [tucked["id"]]

    answered_resp = await authed_client.get("/api/asides?status=answered")
    assert answered_resp.json()["asides"] == []


@pytest.mark.asyncio
async def test_list_limit_returns_newest_records_only(authed_client, http_config):
    a1 = _seed_aside(http_config, topic="first")
    a2 = _seed_aside(http_config, topic="second")
    a3 = _seed_aside(http_config, topic="third")

    resp = await authed_client.get("/api/asides?status=all&limit=2")
    assert resp.status_code == 200
    ids = [a["id"] for a in resp.json()["asides"]]
    assert ids == [a3["id"], a2["id"]]
    assert a1["id"] not in ids

    bad = await authed_client.get("/api/asides?status=all&limit=0")
    assert bad.status_code == 400
    big = await authed_client.get("/api/asides?status=all&limit=9999")
    assert big.status_code == 400


# -- Dismiss -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dismiss_closes_aside(authed_client, http_config, bus):
    aside = _seed_aside(http_config)
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)

    resp = await authed_client.post(f"/api/asides/{aside['id']}/dismiss")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["aside"]["status"] == "dismissed"
    assert data["aside"]["resolved_at"]
    assert any(e.get("type") == "aside_resolved" and e.get("status") == "dismissed" for e in published)

    records = asides.read_asides(http_config)
    assert records[0]["status"] == "dismissed"


@pytest.mark.asyncio
async def test_dismiss_unknown_aside_is_404(authed_client):
    resp = await authed_client.post("/api/asides/nope/dismiss")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_dismiss_already_dismissed_is_idempotent(authed_client, http_config):
    aside = _seed_aside(http_config)
    resp1 = await authed_client.post(f"/api/asides/{aside['id']}/dismiss")
    assert resp1.status_code == 200

    resp2 = await authed_client.post(f"/api/asides/{aside['id']}/dismiss")
    assert resp2.status_code == 200
    assert resp2.json()["ok"] is True
    assert resp2.json()["aside"]["status"] == "dismissed"


# -- Answer (micro-commit) -------------------------------------------------------


@pytest.mark.asyncio
async def test_answer_records_and_journals(authed_client, http_config, bus):
    aside = _seed_aside(http_config)
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "Yes, file a stub."})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["aside"]["status"] == "answered"
    assert data["aside"]["answer"] == "Yes, file a stub."
    assert any(e.get("type") == "aside_resolved" and e.get("status") == "answered" for e in published)

    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, file a stub." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_answer_rejects_empty(authed_client, http_config):
    aside = _seed_aside(http_config)
    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "   "})
    assert resp.status_code == 400
    assert asides.read_asides(http_config)[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_answer_unknown_aside_is_404(authed_client):
    resp = await authed_client.post("/api/asides/nope/answer", json={"answer": "x"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_answer_dismissed_aside_is_retroactive(authed_client, http_config):
    """History-view revisit (#2670): a dismissed aside can still be answered."""
    aside = _seed_aside(http_config)
    resp = await authed_client.post(f"/api/asides/{aside['id']}/dismiss")
    assert resp.status_code == 200

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "On reflection, yes."})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["aside"]["status"] == "answered"
    assert data["aside"]["answer"] == "On reflection, yes."
    # The retroactive answer journals exactly like a live one.
    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "On reflection, yes." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_answer_tucked_aside_is_retroactive(authed_client, http_config):
    """Auto-tucked (#2669) asides stay actionable from the history view."""
    aside = _seed_aside(http_config)
    asides.resolve_aside(http_config, aside["id"], "tucked")

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "Worth a page."})
    assert resp.status_code == 200
    assert resp.json()["aside"]["status"] == "answered"


@pytest.mark.asyncio
async def test_answer_already_answered_aside_is_conflict(authed_client, http_config):
    aside = _seed_aside(http_config)
    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "first"})
    assert resp.status_code == 200

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "second"})
    assert resp.status_code == 409
    assert "already" in resp.json()["error"].lower()
    # The refused second answer writes nothing: the journal holds only the
    # first answer from the successful call.
    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "second" not in journal_files[0].read_text(encoding="utf-8")


# -- Answer: micro-commit execution (#2667) -------------------------------------


@pytest.mark.asyncio
async def test_answer_executes_vault_page_micro_commit(authed_client, http_config, bus, stub_llm):
    http_config.default_model = "test-model"
    stub_llm.response = {
        "content": json.dumps(
            {
                "action": "vault_page",
                "page": "Workbench Gravity",
                "content": "A stub about workbench gravity.",
                "frontmatter": {"tags": ["metaphor"]},
            }
        ),
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }
    aside = _seed_aside(http_config, topic="workbench gravity", prompt="File a stub tagged #metaphor?")

    resp = await authed_client.post(
        f"/api/asides/{aside['id']}/answer",
        json={"answer": "Yes, file a stub tagged #metaphor"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["aside"]["status"] == "answered"
    assert data["aside"]["answer"] == "Yes, file a stub tagged #metaphor"

    # The instruction was carried out: a vault stub page exists...
    page = http_config.vault_root / "agent" / "Workbench Gravity.md"
    assert page.is_file()
    assert "workbench gravity" in page.read_text(encoding="utf-8").lower()
    # ...instead of the literal instruction being journaled verbatim.
    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert not journal_files


@pytest.mark.asyncio
async def test_answer_without_model_journals_without_llm_call(authed_client, http_config, bus, stub_llm):
    http_config.default_model = ""
    aside = _seed_aside(http_config)

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "Yes, file a stub."})
    assert resp.status_code == 200
    assert stub_llm == []
    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, file a stub." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_answer_executor_failure_still_closes_and_journals(
    authed_client, http_config, bus, stub_llm, monkeypatch
):
    http_config.default_model = "test-model"
    stub_llm.response = {
        "content": json.dumps({"action": "vault_page", "page": "P", "content": "body"}),
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }

    async def _boom(ctx, *args, **kwargs):
        raise RuntimeError("vault exploded")

    monkeypatch.setattr("decafclaw.aside_actions.tool_vault_write", _boom)
    aside = _seed_aside(http_config)

    resp = await authed_client.post(f"/api/asides/{aside['id']}/answer", json={"answer": "Yes, keep the CRT motif."})
    assert resp.status_code == 200
    assert resp.json()["aside"]["status"] == "answered"
    # The answer survives in the aside record and in the journal fallback.
    records = asides.read_asides(http_config)
    assert records[0]["answer"] == "Yes, keep the CRT motif."
    journal_files = list(http_config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, keep the CRT motif." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_fork_dismissed_aside_is_retroactive(http_config, bus):
    """History-view revisit (#2670): a dismissed aside can still be forked."""
    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        dismiss = await c.post(f"/api/asides/{aside['id']}/dismiss")
        assert dismiss.status_code == 200

        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["aside"]["status"] == "forked"
        assert data["target_conv_id"]
    assert len(manager.turns) == 1


@pytest.mark.asyncio
async def test_fork_tucked_aside_is_retroactive(authed_client, http_config):
    """Auto-tucked (#2669) asides stay forkable from the history view."""
    aside = _seed_aside(http_config)
    asides.resolve_aside(http_config, aside["id"], "tucked")

    resp = await authed_client.post(f"/api/asides/{aside['id']}/fork", json={})
    assert resp.status_code == 200
    assert resp.json()["aside"]["status"] == "forked"
    assert resp.json()["target_conv_id"]


@pytest.mark.asyncio
async def test_fork_already_forked_aside_is_conflict(authed_client, http_config):
    aside = _seed_aside(http_config)
    resp = await authed_client.post(f"/api/asides/{aside['id']}/fork", json={})
    assert resp.status_code == 200

    resp = await authed_client.post(f"/api/asides/{aside['id']}/fork", json={})
    assert resp.status_code == 409
    assert "already" in resp.json()["error"].lower()


# -- Fork ----------------------------------------------------------------------


class _FakeManager:
    def __init__(self):
        self.turns = []

    async def enqueue_turn(self, conv_id, **kwargs):
        self.turns.append((conv_id, kwargs))

        class _Future:
            queued = False

        return _Future()


@pytest.mark.asyncio
async def test_fork_creates_session_and_queues_framed_kickoff(http_config, bus):
    from decafclaw import archive

    # Seed the origin archive so the framed kickoff can carry a real excerpt (#2668).
    archive.append_message(http_config, "origin-conv", {"role": "user", "content": "Why do foragers revisit patches?"})
    archive.append_message(
        http_config,
        "origin-conv",
        {"role": "assistant", "content": "Because marginal value resets — a good metaphor for your vault links."},
    )

    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["error"] is None
        target = data["target_conv_id"]
        assert target
        assert data["aside"]["status"] == "forked"
        assert data["aside"]["fork_conv_id"] == target
        # The origin conversation id survives on the record (#2668).
        assert data["aside"]["origin_conv_id"] == "origin-conv"

    assert len(manager.turns) == 1
    conv_id, kwargs = manager.turns[0]
    assert conv_id == target
    prompt = kwargs["prompt"]
    # The kickoff is framed (#2668): the agent's line is attributed as an
    # aside observation, not queued verbatim as if the user typed it.
    assert "stochastic foraging" in prompt
    assert "File a page?" in prompt
    assert "aside observation" in prompt
    # The bounded origin excerpt grounds the new session (#2668).
    assert "Why do foragers revisit patches?" in prompt
    assert "Because marginal value resets" in prompt
    assert kwargs["metadata"]["aside_fork"] is True
    # The origin id is recorded under a non-colliding key: ``source_conv_id``
    # would trip the agent's session-wake attribution path and mislabel the
    # forked session's replies as a delivered peer message (#2668 review).
    assert kwargs["metadata"]["aside_origin_conv_id"] == "origin-conv"
    assert "source_conv_id" not in kwargs["metadata"]


@pytest.mark.asyncio
async def test_fork_kickoff_includes_bounded_origin_context(http_config, bus):
    from decafclaw import archive

    archive.append_message(http_config, "origin-conv", {"role": "user", "content": "Why do foragers revisit patches?"})
    archive.append_message(
        http_config,
        "origin-conv",
        {"role": "assistant", "content": "Because marginal value resets — a good metaphor for your vault links."},
    )
    # Non-dialogue rows never enter the excerpt.
    archive.append_message(http_config, "origin-conv", {"role": "tool", "content": "secret tool noise"})

    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={})
        assert resp.status_code == 200

    assert len(manager.turns) == 1
    prompt = manager.turns[0][1]["prompt"]
    assert "originating conversation" in prompt
    assert "Why do foragers revisit patches?" in prompt
    assert "Because marginal value resets" in prompt
    assert "secret tool noise" not in prompt


@pytest.mark.asyncio
async def test_fork_kickoff_excerpt_is_bounded(http_config, bus):
    from decafclaw import archive

    archive.append_message(http_config, "origin-conv", {"role": "assistant", "content": "x" * 9000})

    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={})
        assert resp.status_code == 200

    prompt = manager.turns[0][1]["prompt"]
    assert "trimmed" in prompt
    assert len(prompt) < 5000


@pytest.mark.asyncio
async def test_fork_honors_body_prompt_override_in_framed_kickoff(http_config, bus):
    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={"prompt": "Tell me more about vault links."})
        assert resp.status_code == 200

    prompt = manager.turns[0][1]["prompt"]
    assert "Tell me more about vault links." in prompt
    assert "stochastic foraging" in prompt
    # The override replaces the aside observation; the raw line is not used.
    assert "File a page?" not in prompt


@pytest.mark.asyncio
async def test_fork_leaves_origin_conversation_untouched(http_config, bus):
    from decafclaw import archive

    archive.append_message(http_config, "origin-conv", {"role": "user", "content": "original text"})
    before = archive.read_archive(http_config, "origin-conv")

    manager = _FakeManager()
    app = create_app(http_config, bus, manager=manager)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        login = await c.post("/api/auth/login", json={"token": token})
        c.cookies.update(login.cookies)

        aside = _seed_aside(http_config)
        resp = await c.post(f"/api/asides/{aside['id']}/fork", json={})
        assert resp.status_code == 200

    after = archive.read_archive(http_config, "origin-conv")
    assert after == before
    records = asides.read_asides(http_config)
    assert records[0]["origin_conv_id"] == "origin-conv"


@pytest.mark.asyncio
async def test_fork_without_manager_reports_error_but_creates_session(authed_client, http_config):
    aside = _seed_aside(http_config)
    resp = await authed_client.post(f"/api/asides/{aside['id']}/fork", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["target_conv_id"]
    assert data["error"]
    assert data["aside"]["status"] == "forked"


@pytest.mark.asyncio
async def test_fork_unknown_aside_is_404(authed_client):
    resp = await authed_client.post("/api/asides/nope/fork", json={})
    assert resp.status_code == 404


# -- Snooze ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_snooze_persists_and_publishes(authed_client, http_config, bus):
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)

    resp = await authed_client.post("/api/asides/snooze", json={"seconds": 900})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["snooze_until"] > 0
    assert any(e.get("type") == "aside_snoozed" for e in published)
    assert asides.read_snooze(http_config) == pytest.approx(data["snooze_until"])


@pytest.mark.asyncio
async def test_snooze_zero_ends_the_quiet_period(authed_client, http_config, bus):
    """Unsnooze is the same endpoint with ``seconds: 0`` (#2669): the stored
    state must read back as inactive, so every tab and reload converges."""
    asides.write_snooze(http_config, 3600)
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)

    resp = await authed_client.post("/api/asides/snooze", json={"seconds": 0})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["snooze_until"] <= time.time() + 5, "seconds: 0 must land in the past"
    assert any(e.get("type") == "aside_snoozed" for e in published)

    listing = await authed_client.get("/api/asides")
    assert listing.json()["snoozed"] is False


# -- Auto-tuck sweep on GET (#2669) -----------------------------------------------


@pytest.mark.asyncio
async def test_get_tucks_aged_aside_and_publishes(authed_client, http_config, bus):
    """The age-only fallback sweep works when no further turns occur: the
    GET tucks aged asides, pushes each transition, and keeps the record
    reachable via ``?status=all``/``?status=tucked``."""
    aged = _seed_aside(http_config, now=datetime.now(timezone.utc) - timedelta(hours=25))
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)

    resp = await authed_client.get("/api/asides")
    assert resp.status_code == 200
    assert not any(a["id"] == aged["id"] for a in resp.json()["asides"])

    aged_record = next(r for r in asides.read_asides(http_config) if r["id"] == aged["id"])
    assert aged_record["status"] == "tucked"
    assert aged_record["tuck_reason"] == "age"
    assert any(
        e.get("type") == "aside_resolved" and e.get("id") == aged["id"] and e.get("status") == "tucked"
        for e in published
    )

    all_resp = await authed_client.get("/api/asides?status=all")
    assert any(a["id"] == aged["id"] for a in all_resp.json()["asides"])
    tucked_resp = await authed_client.get("/api/asides?status=tucked")
    assert any(a["id"] == aged["id"] for a in tucked_resp.json()["asides"])

    # A second GET publishes nothing new: the aside is no longer pending.
    published.clear()
    await authed_client.get("/api/asides")
    assert published == []


@pytest.mark.asyncio
async def test_get_sweep_leaves_fresh_asides_pending(authed_client, http_config):
    fresh = _seed_aside(http_config)
    resp = await authed_client.get("/api/asides")
    assert any(a["id"] == fresh["id"] for a in resp.json()["asides"])


@pytest.mark.asyncio
async def test_get_sweep_respects_snooze(authed_client, http_config):
    """Snooze pauses retention: an aged aside survives the GET while snoozed."""
    asides.write_snooze(http_config, 3600)
    aged = _seed_aside(http_config, now=datetime.now(timezone.utc) - timedelta(hours=25))
    resp = await authed_client.get("/api/asides")
    assert resp.json()["snoozed"] is True
    assert any(a["id"] == aged["id"] for a in resp.json()["asides"])
    assert asides.get_aside(http_config, aged["id"])["status"] == "pending"
