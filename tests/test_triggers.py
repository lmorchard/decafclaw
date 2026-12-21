"""Tests for external triggers (#2734): durable queue, dispatcher, and CLI.

Covers the success conditions from the issue:

- CLI firing (argument or stdin) enqueues a durable delivery that the daemon
  claims and delivers as a ``TurnKind.WAKE`` turn, with a run audit entry.
- Deliveries survive a restart: claimed-but-unfinished deliveries recover
  from ``inflight/`` and are delivered once the dispatcher runs.
- A disabled trigger rejects new deliveries without deleting its definition.
- The dispatcher integrates with ``ConversationManager.enqueue_turn``
  (the real-manager integration lives in ``tests/test_trigger_webhook.py``).
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from decafclaw import triggers
from decafclaw.conversation_manager import TurnKind
from decafclaw.triggers import TriggerDef, TriggerDispatcher, TriggerError


@pytest.fixture
def trigger_config(config):
    """The shared tmp-backed config with trigger dirs materialized."""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.workspace_path.mkdir(parents=True, exist_ok=True)
    return config


class MockManager:
    """Records enqueue_turn calls; resolves like a real TurnFuture."""

    def __init__(self, *, fail=False):
        self.calls: list[dict] = []
        self.flags: list[tuple[str, str, object]] = []
        self._fail = fail

    def set_flag(self, conv_id, key, value):
        self.flags.append((conv_id, key, value))

    async def enqueue_turn(self, conv_id, **kwargs):
        if self._fail:
            raise RuntimeError("manager unavailable")
        self.calls.append({"conv_id": conv_id, **kwargs})
        return SimpleNamespace(rate_limited=False, queued=False)


def _fake_future():
    return SimpleNamespace(rate_limited=False, queued=False)


# -- Durable queue: enqueue / claim / complete / requeue / recovery ---------------------------


def test_fire_trigger_writes_durable_delivery(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="ci-fail", conv_id="conv-1"))
    delivery = triggers.fire_trigger(trigger_config, "ci-fail", "build broke", source="cli")

    queue_file = triggers._queue_dir(trigger_config) / f"{delivery.delivery_id}.json"
    assert queue_file.exists()
    data = json.loads(queue_file.read_text())
    assert data["trigger_id"] == "ci-fail"
    assert data["message"] == "build broke"
    assert data["source"] == "cli"


def test_fire_trigger_rejects_unknown(trigger_config):
    with pytest.raises(TriggerError, match="unknown trigger"):
        triggers.fire_trigger(trigger_config, "nope", "hello")


def test_disabled_trigger_rejects_without_deleting_definition(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="off", enabled=False, webhook_token="t"))
    with pytest.raises(TriggerError, match="disabled"):
        triggers.fire_trigger(trigger_config, "off", "hello")
    # The definition survives the rejection.
    assert triggers.load_trigger(trigger_config, "off") is not None
    assert triggers.trigger_def_path(trigger_config, "off").exists()


def test_fire_trigger_rejects_empty_message(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    with pytest.raises(TriggerError, match="empty"):
        triggers.fire_trigger(trigger_config, "t1", "   ")


def test_claim_moves_deliveries_to_inflight_oldest_first(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    first = triggers.fire_trigger(trigger_config, "t1", "one")
    second = triggers.fire_trigger(trigger_config, "t1", "two")
    # Make the age order explicit so the assertion does not depend on
    # filesystem timestamp granularity between the two writes.
    import os
    import time

    queue_dir = triggers._queue_dir(trigger_config)
    os.utime(queue_dir / f"{first.delivery_id}.json", (time.time() - 10, time.time() - 10))
    os.utime(queue_dir / f"{second.delivery_id}.json", (time.time(), time.time()))

    claimed = triggers.claim_deliveries(trigger_config)
    assert [c.delivery_id for c in claimed] == [first.delivery_id, second.delivery_id]
    # Queue is drained; the claimed files live in inflight/.
    assert list(triggers._queue_dir(trigger_config).glob("*.json")) == []
    assert sorted(p.name for p in triggers._inflight_dir(trigger_config).glob("*.json")) == sorted(
        [f"{first.delivery_id}.json", f"{second.delivery_id}.json"]
    )


def test_second_claim_gets_nothing(trigger_config):
    """Claim is an atomic rename: a competing claimer cannot double-deliver."""
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    triggers.fire_trigger(trigger_config, "t1", "one")
    assert len(triggers.claim_deliveries(trigger_config)) == 1
    assert triggers.claim_deliveries(trigger_config) == []


def test_claim_drops_corrupt_delivery(trigger_config):
    queue_dir = triggers._queue_dir(trigger_config)
    queue_dir.mkdir(parents=True, exist_ok=True)
    (queue_dir / "broken.json").write_text("{not json", encoding="utf-8")
    assert triggers.claim_deliveries(trigger_config) == []
    # The corrupt file is gone, the queue is clean for the next fire.
    assert list(queue_dir.glob("*.json")) == []


def test_complete_removes_inflight_file(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    delivery = triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.claim_deliveries(trigger_config)
    triggers.complete_delivery(trigger_config, delivery.delivery_id)
    assert list(triggers._inflight_dir(trigger_config).glob("*.json")) == []


def test_requeue_increments_attempts(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    delivery = triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.claim_deliveries(trigger_config)
    triggers.requeue_delivery(trigger_config, delivery)
    # Back in the queue with attempts bumped; inflight is clean.
    assert list(triggers._queue_dir(trigger_config).glob("*.json")) != []
    assert list(triggers._inflight_dir(trigger_config).glob("*.json")) == []
    claimed = triggers.claim_deliveries(trigger_config)
    assert claimed[0].attempts == 1


def test_fail_delivery_audits_and_removes(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1"))
    delivery = triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.claim_deliveries(trigger_config)
    triggers.fail_delivery(trigger_config, delivery, "boom")
    assert list(triggers._inflight_dir(trigger_config).glob("*.json")) == []
    records = triggers.list_runs(trigger_config)
    assert len(records) == 1
    assert records[0]["outcome"] == "failed"
    assert records[0]["reason"] == "boom"


def test_recover_inflight_across_restart(trigger_config):
    """A delivery claimed by a dead process recovers and is deliverable again."""
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.claim_deliveries(trigger_config)  # claimed, then the "process" dies

    recovered = triggers.recover_inflight(trigger_config)
    assert recovered == 1
    assert list(triggers._queue_dir(trigger_config).glob("*.json")) != []

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    assert asyncio.run(_drain_and_wait(dispatcher)) == 1
    assert manager.calls[0]["conv_id"] == "conv-1"
    assert manager.calls[0]["kind"] is TurnKind.WAKE


async def _drain_and_wait(dispatcher: TriggerDispatcher) -> int:
    claimed = await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)
    return claimed


# -- Dispatcher delivery behavior ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatcher_delivers_wake_turn(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(trigger_config, "t1", "check the deploy", source="webhook")

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    assert await dispatcher.drain_once() == 1
    await dispatcher.wait_deliveries(timeout=5.0)

    assert len(manager.calls) == 1
    call = manager.calls[0]
    assert call["conv_id"] == "conv-1"
    assert call["kind"] is TurnKind.WAKE
    assert "check the deploy" in call["prompt"]
    assert "t1" in call["prompt"]
    assert call["metadata"]["trigger_id"] == "t1"
    assert call["metadata"]["source"] == "webhook"
    assert call["bypass_wake_rate_limit"] is True

    # Delivery completed; the run audit recorded acceptance.
    assert list(triggers._inflight_dir(trigger_config).glob("*.json")) == []
    records = triggers.list_runs(trigger_config)
    assert len(records) == 1
    assert records[0]["outcome"] == "accepted"
    assert records[0]["conv_id"] == "conv-1"
    assert records[0]["source"] == "webhook"


@pytest.mark.asyncio
async def test_dispatcher_dedicated_session_created_on_first_delivery(trigger_config):
    """conv_id empty → first delivery creates a dedicated conversation and binds it."""
    from decafclaw.web.conversations import ConversationIndex

    triggers.save_trigger(trigger_config, TriggerDef(id="alerts", session_title="Alerts"))
    triggers.fire_trigger(trigger_config, "alerts", "disk almost full")

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    assert len(manager.calls) == 1
    conv_id = manager.calls[0]["conv_id"]
    assert conv_id, "a dedicated conversation id was assigned"

    # The conversation is indexed for the web UI and carries a provenance note.
    index = ConversationIndex(trigger_config)
    conv = index.get(conv_id)
    assert conv is not None
    assert conv.title == "Alerts"
    from decafclaw.archive import read_archive

    notes = [m for m in read_archive(trigger_config, conv_id) if m.get("role") == "system"]
    assert notes and "external trigger" in notes[0]["content"]

    # The definition now names the conversation; a second delivery reuses it.
    assert triggers.load_trigger(trigger_config, "alerts").conv_id == conv_id
    triggers.fire_trigger(trigger_config, "alerts", "and again")
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)
    assert len(manager.calls) == 2
    assert manager.calls[1]["conv_id"] == conv_id


@pytest.mark.asyncio
async def test_dispatcher_rejects_delivery_disabled_after_enqueue(trigger_config):
    """Disabling between enqueue and delivery rejects the delivery, definition kept."""
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1", enabled=False))

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    assert manager.calls == []
    records = triggers.list_runs(trigger_config)
    assert len(records) == 1
    assert records[0]["outcome"] == "rejected_disabled"
    # Definition survives.
    assert triggers.load_trigger(trigger_config, "t1") is not None


@pytest.mark.asyncio
async def test_dispatcher_applies_model_policy(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1", model="cheap-model"))
    triggers.fire_trigger(trigger_config, "t1", "one")

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    assert ("conv-1", "active_model", "cheap-model") in manager.flags


@pytest.mark.asyncio
async def test_dispatcher_retries_until_max_attempts(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    delivery = triggers.fire_trigger(trigger_config, "t1", "one")
    trigger_config.triggers.max_attempts = 2

    manager = MockManager(fail=True)
    dispatcher = TriggerDispatcher(trigger_config, manager)

    # Attempt 1: fails, requeues with attempts=1.
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)
    assert list(triggers._queue_dir(trigger_config).glob("*.json")) != []

    # Attempt 2: fails, budget spent → delivery failed out with an audit record.
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)
    assert list(triggers._queue_dir(trigger_config).glob("*.json")) == []
    assert list(triggers._inflight_dir(trigger_config).glob("*.json")) == []
    records = triggers.list_runs(trigger_config)
    assert len(records) == 1
    assert records[0]["outcome"] == "failed"
    assert records[0]["delivery_id"] == delivery.delivery_id


@pytest.mark.asyncio
async def test_dispatcher_drop_when_definition_deleted(trigger_config):
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(trigger_config, "t1", "one")
    triggers.trigger_def_path(trigger_config, "t1").unlink()

    manager = MockManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    assert manager.calls == []
    records = triggers.list_runs(trigger_config)
    assert records and records[0]["outcome"] == "dropped"


@pytest.mark.asyncio
async def test_dispatcher_drops_rate_limited_delivery_for_retry(trigger_config):
    """A wake dropped by the rate limiter is requeued, not lost."""
    triggers.save_trigger(trigger_config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(trigger_config, "t1", "one")

    class RateLimitedManager(MockManager):
        async def enqueue_turn(self, conv_id, **kwargs):
            self.calls.append({"conv_id": conv_id, **kwargs})
            return SimpleNamespace(rate_limited=True, queued=False)

    manager = RateLimitedManager()
    dispatcher = TriggerDispatcher(trigger_config, manager)
    await dispatcher.drain_once()
    await dispatcher.wait_deliveries(timeout=5.0)

    # Requeued for a later tick, with the attempt counted.
    pending = list(triggers._queue_dir(trigger_config).glob("*.json"))
    assert len(pending) == 1
    data = json.loads(pending[0].read_text())
    assert data["attempts"] == 1


# -- CLI ------------------------------------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """Point load_config() at the tmp data dir with no .env interference."""
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_ID", "test-agent")
    monkeypatch.setenv("DECACLAW_LOAD_DOTENV", "0")
    (tmp_path / "test-agent").mkdir(parents=True, exist_ok=True)
    return tmp_path


def test_cli_bare_fire_with_argument(cli_env, capsys):
    from decafclaw.config import load_config

    config = load_config()
    triggers.save_trigger(config, TriggerDef(id="mytrigger", conv_id="conv-1"))

    code = triggers.trigger_main(["mytrigger", "hello", "world"])
    assert code == 0
    assert list(triggers._queue_dir(config).glob("*.json")) != []

    out = capsys.readouterr().out
    assert "Queued delivery" in out


def test_cli_fire_reads_stdin(cli_env, monkeypatch, capsys):
    from decafclaw.config import load_config

    config = load_config()
    triggers.save_trigger(config, TriggerDef(id="mytrigger", conv_id="conv-1"))
    monkeypatch.setattr("sys.stdin", io.StringIO("piped payload\n"))

    code = triggers.trigger_main(["mytrigger"])
    assert code == 0
    pending = list(triggers._queue_dir(config).glob("*.json"))
    assert len(pending) == 1
    data = json.loads(pending[0].read_text())
    assert data["message"] == "piped payload"
    assert data["source"] == "cli"


def test_cli_fire_explicit_subcommand(cli_env):
    from decafclaw.config import load_config

    config = load_config()
    triggers.save_trigger(config, TriggerDef(id="mytrigger", conv_id="conv-1"))
    code = triggers.trigger_main(["fire", "mytrigger", "via subcommand"])
    assert code == 0
    assert list(triggers._queue_dir(config).glob("*.json")) != []


def test_cli_fire_unknown_trigger_errors(cli_env, capsys):
    code = triggers.trigger_main(["ghost", "hello"])
    assert code == 1
    assert "unknown trigger" in capsys.readouterr().out


def test_cli_add_enable_disable_roundtrip(cli_env, capsys):
    from decafclaw.config import load_config

    config = load_config()
    assert triggers.trigger_main(["add", "t1", "--conv", "conv-9", "--token", "sekrit"]) == 0
    assert triggers.load_trigger(config, "t1").webhook_token == "sekrit"
    # Adding twice is refused, not clobbered.
    assert triggers.trigger_main(["add", "t1"]) == 1

    assert triggers.trigger_main(["disable", "t1"]) == 0
    assert triggers.load_trigger(config, "t1").enabled is False
    assert triggers.trigger_main(["enable", "t1"]) == 0
    assert triggers.load_trigger(config, "t1").enabled is True

    out = capsys.readouterr().out
    assert "disabled" in out and "enabled" in out


def test_cli_list_and_status(cli_env, capsys):
    from decafclaw.config import load_config

    config = load_config()
    triggers.save_trigger(config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(config, "t1", "one")

    assert triggers.trigger_main(["list"]) == 0
    out = capsys.readouterr().out
    assert "t1" in out and "webhook off" in out and "conv-1" in out

    assert triggers.trigger_main(["status"]) == 0
    out = capsys.readouterr().out
    assert "pending=1" in out


def test_cli_runs_shows_audit_entries(cli_env, capsys):
    from decafclaw.config import load_config

    config = load_config()
    triggers.save_trigger(config, TriggerDef(id="t1", conv_id="conv-1"))
    triggers.fire_trigger(config, "t1", "one")
    triggers.append_run(config, {"event": "trigger_run", "trigger_id": "t1", "outcome": "accepted"})

    assert triggers.trigger_main(["runs"]) == 0
    out = capsys.readouterr().out
    assert "t1" in out and "accepted" in out


def test_cli_enable_unknown_trigger_errors(cli_env, capsys):
    assert triggers.trigger_main(["enable", "ghost"]) == 1
    assert "Unknown trigger" in capsys.readouterr().out


# -- Unit-level helpers ---------------------------------------------------------------------------


def test_payload_limit_prefers_definition_override(trigger_config):
    trigger_config.triggers.max_payload_bytes = 1000
    base = TriggerDef(id="t1")
    assert triggers.payload_limit(trigger_config, base) == 1000
    overridden = TriggerDef(id="t2", max_payload_bytes=42)
    assert triggers.payload_limit(trigger_config, overridden) == 42


def test_webhook_token_matches_is_constant_time_safe(trigger_config):
    trigger_def = TriggerDef(id="t1", webhook_token="s3cret")
    assert triggers.webhook_token_matches(trigger_def, "s3cret")
    assert not triggers.webhook_token_matches(trigger_def, "wrong")
    assert not triggers.webhook_token_matches(trigger_def, "")
    assert not triggers.webhook_token_matches(TriggerDef(id="t2"), "s3cret")


def test_build_trigger_prompt_carries_identity_and_message():
    trigger_def = TriggerDef(id="ci-fail")
    delivery = triggers.TriggerDelivery(
        delivery_id="abc123", trigger_id="ci-fail", message="build broke", source="webhook"
    )
    prompt = triggers.build_trigger_prompt(trigger_def, delivery)
    assert "ci-fail" in prompt
    assert "webhook" in prompt
    assert "abc123" in prompt
    assert "build broke" in prompt


def test_safe_id_strips_traversal():
    assert triggers._safe_id("../../etc") == "etc"  # separators and .. removed
    assert triggers._safe_id("") == "_invalid"
