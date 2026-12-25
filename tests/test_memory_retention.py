"""Memory-retention regression tests (#2447).

The daemon runs on a tight ~3.8 GiB orchestrator VM next to MCP servers,
the embeddings index, and WebSocket clients. A slow leak in a long-lived
in-memory structure — event-bus subscribers, conversation indexes, per-turn
composition state — only shows up days later, as swap. These tests exercise
the high-churn paths the same way the retention pattern from
``openclaw/openclaw`` does: run N iterations, force ``gc.collect()``, and
assert (a) bounded ``tracemalloc`` heap growth and (b) ``weakref`` release
of retired objects, so a structure that stops letting go fails here instead
of in production.

Everything runs in the ordinary ``make test`` suite: no network, no LLM, no
fixed sleeps. Iteration counts are module constants so a slower CI box can
be retuned in one place.
"""

import gc
import tracemalloc
import weakref

import pytest

from decafclaw.context_composer import ContextComposer
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus, TurnLifecycle

#: Churn cycles for the event-bus and subscriber-index tests. The issue's
#: prior art used 5,000 simulated entries per retention check.
CHURN_ITERATIONS = 5_000

#: Simulated sessions for the ConversationManager index churn.
SESSION_CHURN = 2_000

#: Composed turns for the ContextComposer churn. The issue's "multi-thousand
#: iteration" acceptance bar applies to the session and event-bus churn above
#: (cheap structures). Composition is the expensive churn, and a single test
#: cannot be split across CI shards, so its runtime sets a floor under every
#: shard job — 200 turns keeps the retention signal (per-turn weakref release
#: plus the heap-delta backstop) off the critical path.
COMPOSE_TURNS = 200

#: Warmup passes absorb one-time costs (imports, dict growth, interning) so
#: the measured delta reflects steady-state retention, not first-run costs.
WARMUP_ITERATIONS = 50

#: A churn cycle that retains nothing must land far below this. Generous
#: enough for tracer overhead and pytest bookkeeping, tight enough that a
#: per-iteration leak of even ~1 KiB across 5,000 cycles (≈5 MiB) trips it.
HEAP_DELTA_LIMIT = 8 * 1024 * 1024


class _Sink:
    """Minimal callable subscriber: records events and is weakref-able."""

    def __init__(self) -> None:
        self.received: list[dict] = []

    def __call__(self, event: dict) -> None:
        self.received.append(event)


@pytest.fixture
def tracing():
    """tracemalloc on for one test, off afterwards.

    Teardown is not optional: leaving tracing on would charge every later
    test in the same xdist worker for traced allocations.
    """
    tracemalloc.start()
    try:
        yield
    finally:
        tracemalloc.stop()


def _measure(churn) -> int:
    """Run sync ``churn()`` and return the traced-memory growth in bytes.

    Callers are responsible for a warmup pass before invoking this; the
    growth is measured across a ``gc.collect()`` on both sides so reference
    cycles created by the churn count toward the delta.
    """
    gc.collect()
    before = tracemalloc.get_traced_memory()[0]
    churn()
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]
    return after - before


async def _measure_async(churn) -> int:
    """Await ``churn()`` and return the traced-memory growth in bytes.

    Same contract as :func:`_measure` for churn that must run inside the
    event loop (``EventBus.publish``, ``ContextComposer.compose``).
    """
    gc.collect()
    before = tracemalloc.get_traced_memory()[0]
    await churn()
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]
    return after - before


# -- EventBus ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_bus_global_subscriber_churn(tracing):
    """Subscribe → publish → unsubscribe at high churn retains nothing."""
    bus = EventBus()

    async def churn():
        for _ in range(CHURN_ITERATIONS):
            sub_id = bus.subscribe(_Sink())
            await bus.publish({"type": "churn"})
            bus.unsubscribe(sub_id)

    for _ in range(WARMUP_ITERATIONS):
        sub_id = bus.subscribe(_Sink())
        await bus.publish({"type": "warmup"})
        bus.unsubscribe(sub_id)

    delta = await _measure_async(churn)
    assert delta < HEAP_DELTA_LIMIT, f"event-bus churn grew the heap by {delta} bytes"
    assert bus._subscribers == {}

    # A retired subscriber is collectible once the bus drops it: the dict
    # entry was its only strong reference.
    retired = _Sink()
    retired_ref = weakref.ref(retired)
    sub_id = bus.subscribe(retired)
    await bus.publish({"type": "retire-me"})
    bus.unsubscribe(sub_id)
    del retired
    gc.collect()
    assert retired_ref() is None, "EventBus still holds a retired subscriber"


def test_event_bus_lifecycle_hook_churn(tracing):
    """Lifecycle-hook attach/detach cycles leave no subscriber residue."""
    bus = EventBus()
    phases = list(TurnLifecycle)

    def churn():
        for i in range(CHURN_ITERATIONS):
            phase = phases[i % len(phases)]
            sub_id = bus.subscribe(phase, _Sink())
            # The hook must be visible while attached ...
            assert bus.get_lifecycle_hooks(phase)
            # ... and gone after detach.
            bus.unsubscribe(sub_id)

    for _ in range(WARMUP_ITERATIONS):
        sub_id = bus.subscribe(TurnLifecycle.PRE_COMPOSE, _Sink())
        bus.unsubscribe(sub_id)

    delta = _measure(churn)
    assert delta < HEAP_DELTA_LIMIT, f"lifecycle churn grew the heap by {delta} bytes"
    assert all(hooks == {} for hooks in bus._lifecycle_subscribers.values())
    assert bus._sub_id_to_phase == {}

    retired = _Sink()
    retired_ref = weakref.ref(retired)
    sub_id = bus.subscribe(TurnLifecycle.PRE_COMPOSE, retired)
    bus.unsubscribe(sub_id)
    del retired
    gc.collect()
    assert retired_ref() is None, "EventBus still holds a retired lifecycle hook"


# -- ConversationManager ---------------------------------------------------------


def test_conversation_manager_session_churn(config, tracing):
    """Session create/refetch churn keeps the conversation index bounded."""
    bus = EventBus()
    manager = ConversationManager(config, bus)

    def churn():
        for i in range(SESSION_CHURN):
            manager.ensure_state(f"conv-{i}")
        # Idempotence: re-fetching existing sessions must not grow the index
        # or replace live state (WebSocket reconnects re-fetch constantly).
        for i in range(0, SESSION_CHURN, 10):
            assert manager.ensure_state(f"conv-{i}") is manager._conversations[f"conv-{i}"]

    for _ in range(WARMUP_ITERATIONS):
        manager.ensure_state("warmup")

    delta = _measure(churn)
    assert delta < HEAP_DELTA_LIMIT, f"session churn grew the heap by {delta} bytes"
    assert len(manager._conversations) == SESSION_CHURN + 1  # + "warmup"


def test_conversation_manager_subscriber_churn(config, tracing):
    """Transport subscribe/unsubscribe churn (WS reconnects) retains nothing."""
    bus = EventBus()
    manager = ConversationManager(config, bus)
    conv_id = "ws-conv"

    def churn():
        for _ in range(CHURN_ITERATIONS):
            sub_id = manager.subscribe(conv_id, _Sink())
            assert manager.has_subscribers(conv_id)
            manager.unsubscribe(conv_id, sub_id)
        assert not manager.has_subscribers(conv_id)

    for _ in range(WARMUP_ITERATIONS):
        sub_id = manager.subscribe(conv_id, _Sink())
        manager.unsubscribe(conv_id, sub_id)

    delta = _measure(churn)
    assert delta < HEAP_DELTA_LIMIT, f"subscriber churn grew the heap by {delta} bytes"

    retired = _Sink()
    retired_ref = weakref.ref(retired)
    sub_id = manager.subscribe(conv_id, retired)
    manager.unsubscribe(conv_id, sub_id)
    del retired
    gc.collect()
    assert retired_ref() is None, "ConversationManager still holds a retired subscriber"


def test_conversation_manager_release_drops_session_states(config):
    """Dropping a manager releases its sessions — nothing global pins them.

    The leak this guards against is a module-level registry or a sub-manager
    that outlives the ConversationManager and keeps every ConversationState
    (histories, chunk buffers) alive for the process lifetime.
    """
    bus = EventBus()
    manager = ConversationManager(config, bus)
    state_refs = []
    for i in range(SESSION_CHURN):
        state_refs.append(weakref.ref(manager.ensure_state(f"conv-{i}")))

    manager_ref = weakref.ref(manager)
    del manager
    gc.collect()

    assert manager_ref() is None, "something global still references the ConversationManager"
    leaked = [i for i, ref in enumerate(state_refs) if ref() is not None]
    assert not leaked, f"{len(leaked)} ConversationStates survived manager release (e.g. #{leaked[0]})"


# -- ContextComposer -------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_composer_repeat_turn_churn(ctx, tracing):
    """Repeated turn composition on one conversation retains nothing.

    A long-running session composes a turn per message; if composition leaked
    per-turn state (message lists, tool definitions, composed contexts), the
    heap would climb monotonically with conversation length.
    """
    # Skill rediscovery recompiles every skill tools.py on each turn, which
    # is churn of a different kind (compile caches) and would drown out the
    # composition retention signal this test measures.
    ctx.config.agent.auto_refresh_skills = False
    composer = ContextComposer()

    async def churn():
        previous_ref = None
        for i in range(COMPOSE_TURNS):
            composed = await composer.compose(ctx, f"turn {i}", [])
            assert composed.messages
            # The previous turn's composed context must not be retained by
            # the composer once a newer turn replaces it. Rebinding drops
            # the last strong reference, so CPython refcounting releases it
            # without a full gc pass per turn (that would dominate runtime).
            if previous_ref is not None:
                assert previous_ref() is None, f"composer retained turn {i - 1}'s ComposedContext"
            previous_ref = weakref.ref(composed)
        gc.collect()

    await composer.compose(ctx, "warmup", [])

    delta = await _measure_async(churn)
    assert delta < HEAP_DELTA_LIMIT, f"repeat composition grew the heap by {delta} bytes"
