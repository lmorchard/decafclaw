"""Tests for the delegate_tasks prefix-cache stagger gate (#2437).

Parallel same-model children used to start together and each pay a cold
provider prefix-cache prefill. The gate holds same-model siblings until the
leader child's first LLM signal (cache readable), the leader finishes, or
the stagger cap elapses. These tests cover the gate primitive directly and
the tool wiring: stagger ordering, timeout-cap fallback, cancellation
abort, single-task/differing-model bypass, and the disabled knob.
"""

import asyncio
import time
from unittest.mock import patch

import pytest

from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.tools._prefix_gate import PrefixCacheGate
from decafclaw.tools.delegate import tool_delegate_tasks


@pytest.fixture
def ctx(config):
    """ctx fixture with a ConversationManager attached (required for delegation)."""
    from decafclaw.context import Context

    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "test-conv"
    context.channel_id = "test-channel"
    context.user_id = "testuser"
    context.manager = ConversationManager(config, bus)
    return context


class TestPrefixCacheGate:
    """Unit tests for the gate primitive."""

    @pytest.mark.asyncio
    async def test_wait_blocks_until_leader_first_signal(self):
        """A same-model sibling blocks until the leader's first signal
        event reaches the bus, then proceeds."""
        bus = EventBus()
        gate = PrefixCacheGate(max_wait_s=30, event_bus=bus, leader_context_id="lead", leader_model="model-a")
        gate.start()

        waiter = asyncio.ensure_future(gate.wait("model-a"))
        await asyncio.sleep(0)  # let the waiter register
        assert not waiter.done(), "sibling must block while the gate is closed"

        await bus.publish({"type": "llm_end", "context_id": "lead"})
        assert await waiter == "released"
        assert gate.released
        assert gate.reason == "leader-first-signal"
        gate.stop()

    @pytest.mark.asyncio
    async def test_wait_ignores_other_conversations(self):
        """Only the leader's context_id releases the gate."""
        bus = EventBus()
        gate = PrefixCacheGate(max_wait_s=30, event_bus=bus, leader_context_id="lead")
        gate.start()

        await bus.publish({"type": "llm_end", "context_id": "someone-else"})
        assert not gate.released

        await bus.publish({"type": "llm_end", "context_id": "lead"})
        assert gate.released
        gate.stop()

    @pytest.mark.asyncio
    async def test_wait_timeout_cap_falls_through(self):
        """With no signal, the stagger cap elapses and the sibling starts
        anyway ("timeout") — the cap bounds the worst-case hold."""
        gate = PrefixCacheGate(max_wait_s=0.05, leader_model="model-a")
        assert await gate.wait("model-a") == "timeout"
        assert not gate.released

    @pytest.mark.asyncio
    async def test_wait_cancelled_when_parent_cancel(self):
        """A waiting sibling unblocks with "cancelled" the moment the
        parent's cancellation event fires — no orphaned LLM call."""
        gate = PrefixCacheGate(max_wait_s=30, leader_model="model-a")
        cancelled = asyncio.Event()

        waiter = asyncio.ensure_future(gate.wait("model-a", cancelled))
        await asyncio.sleep(0)  # let the waiter register
        assert not waiter.done()

        cancelled.set()
        assert await waiter == "cancelled"
        assert not gate.released

    @pytest.mark.asyncio
    async def test_wait_returns_cancelled_when_already_cancelled(self):
        """An already-cancelled parent skips the wait entirely."""
        gate = PrefixCacheGate(max_wait_s=30, leader_model="model-a")
        cancelled = asyncio.Event()
        cancelled.set()
        assert await gate.wait("model-a", cancelled) == "cancelled"

    @pytest.mark.asyncio
    async def test_wait_different_model_proceeds_immediately(self):
        """Children on a different model do not wait on each other: their
        provider cache entries are unrelated."""
        gate = PrefixCacheGate(max_wait_s=30, leader_model="model-a")

        # A differing model resolves without blocking (the wait_for guard
        # fails the test if the implementation ever blocks here).
        assert await asyncio.wait_for(gate.wait("model-b"), timeout=1) == "different-model"

        # The leader's own model still blocks.
        waiter = asyncio.ensure_future(gate.wait("model-a"))
        await asyncio.sleep(0)
        assert not waiter.done()
        gate.release("test")
        assert await waiter == "released"

    @pytest.mark.asyncio
    async def test_stop_unsubscribes_bus(self):
        """After stop(), leader signals no longer release the gate."""
        bus = EventBus()
        gate = PrefixCacheGate(max_wait_s=30, event_bus=bus, leader_context_id="lead")
        gate.start()
        gate.stop()
        gate.stop()  # idempotent

        await bus.publish({"type": "llm_end", "context_id": "lead"})
        assert not gate.released

    @pytest.mark.asyncio
    async def test_release_is_sticky(self):
        """The first release reason wins; later releases are no-ops."""
        gate = PrefixCacheGate(max_wait_s=30)
        gate.release("leader-first-signal")
        gate.release("leader-finished")
        assert gate.released
        assert gate.reason == "leader-first-signal"


class TestDelegateTasksStaggerWiring:
    """Tool-level tests: tool_delegate_tasks honors the gate."""

    @pytest.mark.asyncio
    async def test_leader_first_signal_releases_siblings(self, ctx):
        """The leader's llm_end event on the bus releases same-model
        siblings before the cap; they all run and complete."""
        ctx.config.agent.delegate_prefix_stagger_sec = 30  # cap must not fire
        hold = asyncio.Event()
        all_started = asyncio.Event()
        starts: list[str] = []
        started_count = {"n": 0}

        async def fake_run(parent_ctx, task, **kwargs):
            starts.append(task)
            started_count["n"] += 1
            if started_count["n"] >= 3:
                all_started.set()
            if task == "lead":
                # Simulate the provider's first chunk: the cache entry is
                # now readable. The leader then stays held so only the bus
                # signal (not leader completion) can release siblings.
                await parent_ctx.event_bus.publish(
                    {"type": "llm_end", "context_id": kwargs.get("event_context_id_override")}
                )
                await hold.wait()
            return (f"ok {task}", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            batch = asyncio.ensure_future(tool_delegate_tasks(ctx, ["lead", "sib1", "sib2"]))
            # If the signal path were broken, siblings would stay gated
            # (the leader never finishes) and this would time out.
            await asyncio.wait_for(all_started.wait(), timeout=5)
            hold.set()
            result = await asyncio.wait_for(batch, timeout=5)

        assert isinstance(result, ToolResult)
        assert result.data["summary"] == {"total": 3, "ok": 3, "failed": 0}
        assert starts[0] == "lead"  # the leader starts immediately
        assert set(starts) == {"lead", "sib1", "sib2"}

    @pytest.mark.asyncio
    async def test_stagger_cap_elapses_and_siblings_start(self, ctx):
        """With no leader signal, siblings start once the stagger cap
        elapses — and not before (proves the hold is real)."""
        ctx.config.agent.delegate_prefix_stagger_sec = 0.1
        starts: dict[str, float] = {}

        async def fake_run(parent_ctx, task, **kwargs):
            starts[task] = time.monotonic()
            if task == "lead":
                # Simulate a slow leader (longer than the cap) so the cap —
                # not leader completion — is the release path.
                await asyncio.sleep(0.4)
            return (f"ok {task}", None)

        t0 = time.monotonic()
        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            result = await asyncio.wait_for(tool_delegate_tasks(ctx, ["lead", "sib1", "sib2"]), timeout=5)

        assert result.data["summary"] == {"total": 3, "ok": 3, "failed": 0}
        # asyncio's timer cannot fire before the cap, and no signal or
        # leader completion can precede it, so siblings must not start
        # earlier. Without the hold this assertion fails.
        assert starts["sib1"] >= t0 + 0.09
        assert starts["sib2"] >= t0 + 0.09

    @pytest.mark.asyncio
    async def test_cancellation_unblocks_siblings_without_launching(self, ctx):
        """Parent cancellation unblocks waiting siblings immediately and
        they never launch orphaned LLM calls."""
        ctx.config.agent.delegate_prefix_stagger_sec = 30
        leader_started = asyncio.Event()
        hold = asyncio.Event()
        sibling_launches: list[str] = []
        # Arm the cancellation event BEFORE the batch starts so every
        # sibling's gate.wait holds this exact event object; setting it
        # later wakes the blocked waiters (and a not-yet-waiting sibling
        # sees it pre-set).
        cancelled = asyncio.Event()
        ctx.cancelled = cancelled
        two_siblings_done = asyncio.Event()
        done_count = {"n": 0}

        def _on_event(event: dict) -> None:
            if event.get("type") == "tool_status":
                done_count["n"] += 1
                if done_count["n"] >= 2:
                    two_siblings_done.set()

        ctx.event_bus.subscribe(_on_event)

        async def fake_run(parent_ctx, task, **kwargs):
            if task == "lead":
                leader_started.set()
                await hold.wait()
                return ("ok lead", None)
            sibling_launches.append(task)
            return (f"ok {task}", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            batch = asyncio.ensure_future(tool_delegate_tasks(ctx, ["lead", "sib1", "sib2"]))
            await asyncio.wait_for(leader_started.wait(), timeout=5)
            cancelled.set()
            # Wait until both cancelled siblings have actually returned
            # (each completion emits a tool_status) so the leader's later
            # completion cannot race them through the released path.
            await asyncio.wait_for(two_siblings_done.wait(), timeout=5)
            hold.set()
            result = await asyncio.wait_for(batch, timeout=5)

        assert sibling_launches == [], "cancelled siblings must not launch LLM calls"
        assert result.data["summary"] == {"total": 3, "ok": 1, "failed": 2}
        results = result.data["results"]
        assert results[0]["ok"] is True
        for entry in results[1:]:
            assert entry["ok"] is False
            assert "cancelled" in entry["error"]

    @pytest.mark.asyncio
    async def test_single_task_bypasses_stagger(self, ctx):
        """A batch of one never waits: no gate is created, so even a large
        cap cannot stall the leader."""
        ctx.config.agent.delegate_prefix_stagger_sec = 30

        async def fake_run(parent_ctx, task, **kwargs):
            return ("ok solo", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            # If child 0 were gated, nothing would release it and this
            # would time out.
            result = await asyncio.wait_for(tool_delegate_tasks(ctx, ["solo"]), timeout=2)

        assert result.data["summary"] == {"total": 1, "ok": 1, "failed": 0}

    @pytest.mark.asyncio
    async def test_stagger_disabled_when_zero(self, ctx):
        """`delegate_prefix_stagger_sec <= 0` disables the hold: all
        children enter run_child_turn immediately."""
        ctx.config.agent.delegate_prefix_stagger_sec = 0
        all_started = asyncio.Event()
        started_count = {"n": 0}

        async def fake_run(parent_ctx, task, **kwargs):
            started_count["n"] += 1
            if started_count["n"] >= 3:
                all_started.set()
            return (f"ok {task}", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            batch = asyncio.ensure_future(tool_delegate_tasks(ctx, ["a", "b", "c"]))
            # With stagger wrongly enabled, siblings would stay gated and
            # this would time out.
            await asyncio.wait_for(all_started.wait(), timeout=2)
            result = await asyncio.wait_for(batch, timeout=2)

        assert result.data["summary"] == {"total": 3, "ok": 3, "failed": 0}

    @pytest.mark.asyncio
    async def test_child_event_ids_do_not_collide_across_batches(self, ctx):
        """Concurrent batches namespace child event ids with a per-batch
        nonce, so a gate only ever sees its own leader's signals."""
        overrides: dict[str, str] = {}

        async def fake_run(parent_ctx, task, **kwargs):
            overrides[task] = kwargs.get("event_context_id_override")
            return ("ok", None)

        with patch("decafclaw.tools.delegate.run_child_turn", side_effect=fake_run):
            await asyncio.wait_for(
                asyncio.gather(
                    tool_delegate_tasks(ctx, ["a0", "a1"]),
                    tool_delegate_tasks(ctx, ["b0", "b1"]),
                ),
                timeout=5,
            )

        assert all(o and o.startswith("delegate-tasks-child-") for o in overrides.values())
        # Within a batch, ids stay distinct...
        assert overrides["a0"] != overrides["a1"]
        assert overrides["b0"] != overrides["b1"]
        # ...and across batches the same-position children no longer share
        # an id (pre-nonce both batches used delegate-tasks-child-0/1).
        assert overrides["a0"] != overrides["b0"]
        assert overrides["a1"] != overrides["b1"]
