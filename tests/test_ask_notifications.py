"""Ask delivery through notification channels (#2407).

The issue's Test section, one test per line:

1. payload shape per channel (page link, not inline options)
2. an armed escalation is cancelled when the ask is answered from any path
3. escalation survives a restart and does not double-fire
4. a channel without ``http.enabled`` degrades rather than emitting a
   dead-end button

Plus the wiring that makes those true: ``send_ask`` publishes
``ask_created`` on the bus, the channel adapters arm/cancel by ``ask_id``,
and the deferred deliverers re-read the live registry at fire time.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

import decafclaw.asks as asks_mod
import decafclaw.notification_channels.ntfy as ntfy_mod
import decafclaw.notification_escalation as escalation_mod
from decafclaw.ask_notifications import build_ask_payload
from decafclaw.asks import AskRegistry, register_ask_executor
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.notification_channels.email import (
    format_ask_body,
    format_ask_subject,
    make_email_adapter,
)
from decafclaw.notification_channels.mattermost_dm import (
    format_ask_dm,
    make_mattermost_dm_adapter,
)
from decafclaw.notification_channels.ntfy import make_ntfy_adapter
from decafclaw.notification_channels.vault_page import make_vault_page_adapter
from decafclaw.notification_escalation import EscalationScheduler, pending_path, register_scheduler
from decafclaw.tools.ask_tools import tool_send_ask

QUESTION = "Merge PR #42?"


# -- Helpers ------------------------------------------------------------------


def _enable_http(config, base_url="https://agent.example"):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18880
    config.http.base_url = base_url
    return config


def _enable_ntfy(config, *, escalate=60.0, delivery="deferred"):
    cfg = config.notifications.channels.ntfy
    cfg.enabled = True
    cfg.server_url = "https://ntfy.example"
    cfg.topic = "agent-alerts"
    cfg.min_priority = "low"
    cfg.delivery = delivery
    cfg.escalate_after_sec = escalate
    return config


def _ask(registry, question=QUESTION, options=("yes", "no"), context=None):
    return registry.create(
        question=question,
        # The registry takes dicts or AskOption objects; the bare-string
        # wire coercion is the send_ask tool's job, not the registry's.
        options=[{"value": o} for o in options],
        context=context,
        conv_id="conv-1",
    )


def _token_of(ask, value):
    for token, val in ask.tokens.items():
        if val == value:
            return token
    raise AssertionError(f"no token for option {value!r}")


async def _flush_create_tasks():
    """Let fire-and-forget ``asyncio.create_task`` writes land (vault page)."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.fixture
def registry(monkeypatch):
    """A fresh registry wired into the module singleton."""
    reg = AskRegistry(server_secret="test-secret")
    monkeypatch.setattr(asks_mod, "_registry", reg)
    yield reg


@pytest.fixture(autouse=True)
def _reset_schedulers():
    escalation_mod.reset_schedulers()
    yield
    escalation_mod.reset_schedulers()


# -- 1 + 4. Payload shape per channel -----------------------------------------


class TestNtfyPayloadShape:
    def test_title_is_the_question_message_the_context_line(self, config, registry):
        _enable_ntfy(config)
        ask = _ask(registry, context={"detail": "CI is green"})
        payload = build_ask_payload(config, ask)
        assert payload["topic"] == "agent-alerts"
        assert payload["title"] == QUESTION
        assert payload["message"] == "CI is green"

    def test_context_line_defaults_when_empty(self, config, registry):
        ask = _ask(registry)
        payload = build_ask_payload(config, ask)
        assert payload["message"] == "The agent is waiting for your answer."

    def test_one_view_action_opens_the_page_not_inline_options(self, config, registry):
        _enable_http(config)
        ask = _ask(registry, options=("yes", "no", "skip"))
        payload = build_ask_payload(config, ask)
        token = _token_of(ask, "yes")
        page = f"https://agent.example/actions/answer?token={token}"
        # Exactly one affordance, and it opens the page — the page renders
        # every option as a POST button (#1795: inline action=http buttons
        # break on the desktop web client).
        assert payload["actions"] == [{"action": "view", "label": "Answer", "url": page}]
        assert payload["click"] == page
        assert len(ask.options) == 3

    def test_degrades_to_text_without_http_enabled(self, config, registry):
        _enable_ntfy(config)
        config.http.enabled = False
        ask = _ask(registry)
        payload = build_ask_payload(config, ask)
        # No dead-end button: a page link without the callback server would
        # 404, so the push degrades to text and the ask stays answerable
        # from the web UI.
        assert "actions" not in payload
        assert "click" not in payload
        assert payload["title"] == QUESTION


class TestMattermostDmShape:
    def test_dm_carries_question_and_page_link(self, config, registry):
        _enable_http(config)
        ask = _ask(registry, context={"detail": "CI is green"})
        text = format_ask_dm(config, ask)
        assert QUESTION in text
        assert "CI is green" in text
        assert "https://agent.example/actions/answer?token=" in text

    def test_dm_without_http_has_no_dead_link(self, config, registry):
        ask = _ask(registry)
        text = format_ask_dm(config, ask)
        assert QUESTION in text
        assert "actions/answer" not in text
        assert "<" not in text


class TestEmailShape:
    def test_body_carries_question_and_page_link(self, config, registry):
        _enable_http(config)
        ask = _ask(registry, context={"detail": "CI is green"})
        body = format_ask_body(config, ask)
        assert QUESTION in body
        assert "CI is green" in body
        assert "https://agent.example/actions/answer?token=" in body

    def test_subject_is_scannable(self, config, registry):
        ask = _ask(registry)
        subject = format_ask_subject(config, ask)
        assert subject.startswith("[test-agent]")
        assert QUESTION in subject

    def test_body_without_http_is_plain_text(self, config, registry):
        ask = _ask(registry)
        body = format_ask_body(config, ask)
        assert QUESTION in body
        assert "actions/answer" not in body


class TestVaultPage:
    @pytest.mark.asyncio
    async def test_ask_appended_to_daily_page_with_link(self, config, registry):
        _enable_http(config)
        config.notifications.channels.vault_page.enabled = True
        handler = make_vault_page_adapter(config)
        ask = _ask(registry)
        await handler({"type": "ask_created", "ask_id": ask.ask_id})
        await _flush_create_tasks()
        pages = list((config.vault_root / config.notifications.channels.vault_page.folder).glob("*.md"))
        assert len(pages) == 1
        text = pages[0].read_text()
        assert QUESTION in text
        assert "actions/answer?token=" in text
        assert ask.ask_id in text


# -- send_ask publishes the event ---------------------------------------------


class TestSendAskPublishes:
    @pytest.mark.asyncio
    async def test_send_ask_publishes_ask_created(self, ctx, registry):
        register_ask_executor("noop", lambda ask, option: None)
        events: list[dict] = []
        ctx.event_bus.subscribe(lambda event: events.append(event))
        result = await tool_send_ask(
            ctx,
            question=QUESTION,
            options=["yes", "no"],
            mode="execute",
            executor="noop",
        )
        assert "ask sent" in result.text
        matching = [e for e in events if e.get("type") == "ask_created"]
        assert len(matching) == 1
        assert registry.get(matching[0]["ask_id"]) is not None


# -- 2. Answering anywhere cancels the armed escalation -------------------------


class TestCancellationOnAnswer:
    @pytest.mark.asyncio
    async def test_registry_resolve_cancels_armed_push(self, config, registry, monkeypatch):
        _enable_ntfy(config)
        deliver = AsyncMock()
        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        scheduler = EscalationScheduler(config, None)
        handler = make_ntfy_adapter(config, scheduler=scheduler)
        scheduler.start()
        register_scheduler(scheduler)
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            assert [e.key for e in scheduler.pending()] == [ask.ask_id]
            result = registry.resolve(_token_of(ask, "yes"))
            assert result["status"] == "resolved"
            # The answer cancelled the timer and the durable record.
            assert scheduler.pending() == []
            await asyncio.sleep(0)
            deliver.assert_not_awaited()
        finally:
            await scheduler.stop()

    @pytest.mark.asyncio
    async def test_http_answer_route_cancels_armed_push(self, config, registry, monkeypatch):
        _enable_ntfy(config)
        deliver = AsyncMock()
        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        scheduler = EscalationScheduler(config, None)
        handler = make_ntfy_adapter(config, scheduler=scheduler)
        scheduler.start()
        register_scheduler(scheduler)
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            app = create_app(config, EventBus())
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post("/actions/answer", params={"token": _token_of(ask, "yes")})
            assert resp.status_code == 200
            assert scheduler.pending() == []
            await asyncio.sleep(0)
            deliver.assert_not_awaited()
        finally:
            await scheduler.stop()

    @pytest.mark.asyncio
    async def test_timeout_cancels_armed_push(self, config, registry, monkeypatch):
        _enable_ntfy(config)
        deliver = AsyncMock()
        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        scheduler = EscalationScheduler(config, None)
        handler = make_ntfy_adapter(config, scheduler=scheduler)
        scheduler.start()
        register_scheduler(scheduler)
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            assert registry.timeout_ask(ask.ask_id) is True
            # A timed-out ask must not buzz later: the armed push is gone.
            assert scheduler.pending() == []
            await asyncio.sleep(0)
            deliver.assert_not_awaited()
        finally:
            await scheduler.stop()


# -- 3. Restart durability, no double-fire -------------------------------------


class TestRestartDurability:
    @pytest.mark.asyncio
    async def test_survives_restart_and_fires_once(self, config, registry, monkeypatch):
        _enable_ntfy(config)
        fired = asyncio.Event()
        pushed: list[dict] = []

        async def deliver(_cfg, payload):
            pushed.append(payload)
            fired.set()

        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        ask = _ask(registry)

        # First process arms, then "crashes": its timer never runs.
        first = EscalationScheduler(config, None)
        first.arm("ntfy_ask", ask.ask_id, 0.01, {"ask_id": ask.ask_id})
        for task in first._tasks.values():
            task.cancel()
        await asyncio.gather(*first._tasks.values(), return_exceptions=True)
        assert pending_path(config).exists()

        # Restart: a fresh scheduler reloads the file, re-arms, fires once.
        second = EscalationScheduler(config, None)
        make_ntfy_adapter(config, scheduler=second)  # registers the deliverer
        second.start()
        try:
            await asyncio.wait_for(fired.wait(), timeout=2)
            assert len(pushed) == 1
            assert pushed[0]["title"] == QUESTION
            # Removed from the durable record before delivery: a second
            # restart cannot replay the push.
            assert second.pending() == []
        finally:
            await second.stop()

    @pytest.mark.asyncio
    async def test_deferred_push_drops_when_ask_gone_after_restart(self, config, registry, monkeypatch):
        # The registry is in-process: after a restart the ask is gone, and
        # the deferred deliverer must drop rather than buzz with a dead token.
        _enable_ntfy(config)
        deliver = AsyncMock()
        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        ask = _ask(registry)
        scheduler = EscalationScheduler(config, None)
        make_ntfy_adapter(config, scheduler=scheduler)
        # Simulate the restart: a fresh, empty registry replaces the singleton.
        monkeypatch.setattr(asks_mod, "_registry", AskRegistry(server_secret="test-secret"))
        await scheduler._deliverers["ntfy_ask"]({"ask_id": ask.ask_id})
        deliver.assert_not_awaited()


# -- End-to-end escalation shapes ------------------------------------------------


class TestEscalationEndToEnd:
    @pytest.mark.asyncio
    async def test_unanswered_ask_escalates_after_delay(self, config, registry, monkeypatch):
        _enable_ntfy(config, escalate=0.01)
        _enable_http(config)
        fired = asyncio.Event()
        pushed: list[dict] = []

        async def deliver(_cfg, payload):
            pushed.append(payload)
            fired.set()

        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        scheduler = EscalationScheduler(config, None)
        handler = make_ntfy_adapter(config, scheduler=scheduler)
        scheduler.start()
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            # Deferred: nothing at publish time — the web UI has its window.
            assert pushed == []
            await asyncio.wait_for(fired.wait(), timeout=2)
            assert len(pushed) == 1
            payload = pushed[0]
            assert payload["title"] == QUESTION
            assert payload["actions"][0]["url"].startswith("https://agent.example/actions/answer?token=")
        finally:
            await scheduler.stop()

    @pytest.mark.asyncio
    async def test_immediate_channel_pushes_at_creation(self, config, registry, monkeypatch):
        _enable_ntfy(config, delivery="immediate")
        fired = asyncio.Event()
        pushed: list[dict] = []

        async def deliver(_cfg, payload):
            pushed.append(payload)
            fired.set()

        monkeypatch.setattr(ntfy_mod, "_deliver", deliver)
        scheduler = EscalationScheduler(config, None)
        handler = make_ntfy_adapter(config, scheduler=scheduler)
        scheduler.start()
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            await asyncio.wait_for(fired.wait(), timeout=2)
            assert len(pushed) == 1
            assert pushed[0]["title"] == QUESTION
        finally:
            await scheduler.stop()

    @pytest.mark.asyncio
    async def test_mattermost_dm_arms_and_cancels_on_answer(self, config, registry):
        _enable_http(config)
        cfg = config.notifications.channels.mattermost_dm
        cfg.enabled = True
        cfg.recipient_username = "les"
        cfg.min_priority = "low"
        cfg.delivery = "deferred"
        cfg.escalate_after_sec = 60.0
        sent: list[tuple[str, str]] = []

        class FakeMM:
            async def post_direct_message(self, recipient, body):
                sent.append((recipient, body))
                return {"id": "1"}

        scheduler = EscalationScheduler(config, None)
        handler = make_mattermost_dm_adapter(config, FakeMM(), scheduler=scheduler)
        scheduler.start()
        register_scheduler(scheduler)
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            assert [e.key for e in scheduler.pending()] == [ask.ask_id]
            assert sent == []
            registry.resolve(_token_of(ask, "yes"))
            assert scheduler.pending() == []
            await asyncio.sleep(0)
            assert sent == []
        finally:
            await scheduler.stop()

    @pytest.mark.asyncio
    async def test_email_channel_arms_and_cancels_on_answer(self, config, registry, monkeypatch):
        from decafclaw.mail import send_mail

        _enable_http(config)
        config.email.enabled = True
        config.email.smtp_host = "smtp.example.com"
        config.email.sender_address = "bot@example.com"
        cfg = config.notifications.channels.email
        cfg.enabled = True
        cfg.recipient_addresses = ["ops@example.com"]
        cfg.min_priority = "low"
        cfg.delivery = "deferred"
        cfg.escalate_after_sec = 60.0
        sent: list[dict] = []

        async def fake_send(config, to=None, subject=None, body=None, **kwargs):
            sent.append({"to": to, "subject": subject, "body": body})

        monkeypatch.setattr("decafclaw.mail.send_mail", fake_send)
        scheduler = EscalationScheduler(config, None)
        handler = make_email_adapter(config, scheduler=scheduler)
        scheduler.start()
        register_scheduler(scheduler)
        try:
            ask = _ask(registry)
            await handler({"type": "ask_created", "ask_id": ask.ask_id})
            assert [e.key for e in scheduler.pending()] == [ask.ask_id]
            assert sent == []
            registry.resolve(_token_of(ask, "yes"))
            assert scheduler.pending() == []
            await asyncio.sleep(0)
            assert sent == []
        finally:
            await scheduler.stop()
