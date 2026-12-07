"""Loop-responsiveness tripwires for the three async handlers in #2251.

Three handlers ran synchronous disk/JSON/SSL work directly on the event
loop, which stalled the whole server — the ``/ping`` liveness canary went
deaf while the blocking call ran:

1. ``list_sessions`` / ``list_session_conversations`` walked the archive
   directory inline via ``discover_child_convs`` (``iterdir`` + ``stat`` per
   archive file) during session listing.
2. ntfy's ``_deliver`` built a fresh ``httpx.AsyncClient`` per delivery,
   invoking synchronous ``ssl.create_default_context()`` on the loop.
3. The retrieval telemetry subscriber called ``append_record`` →
   ``rotate_if_needed``, which parsed the full JSONL file inline on the
   turn path.

The pattern follows ``contrib/skills/scavenger/test_env_exec_event_loop.py``
(#2216): a ticker task counts event-loop iterations while a fake blocking
call waits for the ticker to advance. Run inline on the loop, the ticker
cannot advance and the sample is 0 — exactly the production freeze.
Offloaded to a thread, the ticker keeps ticking.

A failing test here means the handler is back to blocking the loop.
"""

import asyncio
import time

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import retrieval_telemetry
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.notification_channels import ntfy as ntfy_mod
from decafclaw.retrieval_telemetry import _retrieval_path, make_retrieval_telemetry_subscriber
from decafclaw.web.auth import create_token

# Ticks the probe requires before returning; the ticker fires every 5 ms,
# so a healthy loop reaches this in ~25 ms while a blocked loop never does.
NEEDED_TICKS = 5
PROBE_TIMEOUT_SEC = 2.0


async def _ticker(ticks: list, done: asyncio.Event) -> None:
    """Count event-loop iterations until ``done`` is set."""
    while not done.is_set():
        ticks.append(1)
        await asyncio.sleep(0.005)


def _loop_probe(sample: dict, ticks: list, result=None):
    """Build a fake blocking call that only completes once the loop proves
    it is still turning.

    The probe waits until the ticker has advanced ``NEEDED_TICKS`` times
    while the call is in flight, then records how far it got in
    ``sample["advanced"]``. Run inline on the loop, the ticker is frozen,
    the probe times out, and ``advanced`` stays below ``NEEDED_TICKS`` —
    the regression signal. The probe returns ``result`` like the real
    function would.
    """

    def probe(*args, **kwargs):
        start = len(ticks)
        deadline = time.monotonic() + PROBE_TIMEOUT_SEC
        while len(ticks) - start < NEEDED_TICKS and time.monotonic() < deadline:
            time.sleep(0.005)
        sample["advanced"] = len(ticks) - start
        return result

    return probe


class _FakeResponse:
    @staticmethod
    def raise_for_status():
        return None


# -- 1. Session listing: the archive walk must be off the loop --------------


@pytest.mark.asyncio
async def test_session_listing_does_not_block_loop_during_archive_walk(config, monkeypatch):
    """``GET /api/sessions`` must offload ``discover_child_convs``.

    The fake archive walk waits for the loop to prove it is still turning.
    Inline, the sample is 0 — the sidebar request freezes the whole server
    (#2251). Offloaded, the ticker advances and the request completes.
    """
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18880
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    app = create_app(config, EventBus())

    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        "decafclaw.web.conversations.discover_child_convs",
        _loop_probe(sample, ticks, result=[]),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = create_token(config, "testuser")
        resp = await client.post("/api/auth/login", json={"token": token})
        client.cookies = resp.cookies
        ticker_task = asyncio.create_task(_ticker(ticks, done))
        try:
            resp = await client.get("/api/sessions")
        finally:
            done.set()
            await ticker_task

    assert resp.status_code == 200
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the archive walk — discover_child_convs is back inline on the loop (#2251)"
    )


# -- 2. ntfy delivery: one shared client, built off the loop ----------------


@pytest.mark.asyncio
async def test_ntfy_delivery_reuses_one_client_built_off_loop(config, monkeypatch):
    """ntfy deliveries must not run SSL setup on the loop per delivery.

    The fake ``httpx.AsyncClient`` waits for loop liveness during its
    construction (the synchronous ``ssl.create_default_context()`` work),
    and two deliveries must share a single client instead of rebuilding it.
    """
    cfg = config.notifications.channels.ntfy
    cfg.enabled = True
    cfg.server_url = "https://ntfy.example"
    cfg.topic = "agent-alerts"
    cfg.access_token = ""

    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    constructions: list = []

    class _SlowClient:
        """Stands in for ``httpx.AsyncClient``; construction is the blocking part."""

        def __init__(self, **kwargs):
            constructions.append(self)
            _loop_probe(sample, ticks)()  # waits for loop liveness mid-construction

        async def post(self, url, json=None, headers=None):
            return _FakeResponse()

    monkeypatch.setattr(ntfy_mod.httpx, "AsyncClient", _SlowClient)

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await ntfy_mod._deliver(cfg, {"topic": "agent-alerts", "title": "First"})
        await ntfy_mod._deliver(cfg, {"topic": "agent-alerts", "title": "Second"})
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "client construction — the per-delivery SSL setup is back on the loop (#2251)"
    )
    assert len(constructions) == 1, (
        f"httpx.AsyncClient was built {len(constructions)} time(s) across two deliveries — "
        "the client must be shared, not rebuilt per delivery (#2251)"
    )


# -- 3. Retrieval telemetry: the JSONL parse must be off the turn path ------


@pytest.mark.asyncio
async def test_retrieval_telemetry_does_not_parse_jsonl_on_loop(config, monkeypatch):
    """The telemetry subscriber must offload ``append_record`` off the loop.

    The fake ``rotate_if_needed`` (the full-file JSONL parse) waits for loop
    liveness while it runs; inline, the turn path freezes for the duration
    of the parse (#2251). The record must still be written afterwards.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(retrieval_telemetry, "rotate_if_needed", _loop_probe(sample, ticks))

    handler = make_retrieval_telemetry_subscriber(config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await handler({"type": "retrieval_event", "conv_id": "c1", "candidates": []})
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "telemetry rotation — append_record is back inline on the turn path (#2251)"
    )
    # The offload must not drop the write itself.
    lines = _retrieval_path(config).read_text().strip().splitlines()
    assert len(lines) == 1
