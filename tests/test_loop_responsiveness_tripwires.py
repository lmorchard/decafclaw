"""Loop-responsiveness tripwires for the async handlers in #2251/#2324/#2325/#2384.

Handlers that ran synchronous disk/JSON/SSL/``rglob`` work directly on the
event loop stalled the whole server — the ``/ping`` liveness canary went
deaf while the blocking call ran:

1. ``list_sessions`` / ``list_session_conversations`` walked the archive
   directory inline via ``discover_child_convs`` (``iterdir`` + ``stat`` per
   archive file) during session listing.
2. ntfy's ``_deliver`` built a fresh ``httpx.AsyncClient`` per delivery,
   invoking synchronous ``ssl.create_default_context()`` on the loop.
3. The retrieval telemetry subscriber called ``append_record`` →
   ``rotate_if_needed``, which parsed the full JSONL file inline on the
   turn path (#2251).
4. The tool telemetry and reflection metrics subscribers had the same
   inline ``append_record`` → ``rotate_if_needed`` pattern (#2325).
5. The backlinks subscriber walked the vault with ``rglob`` and rewrote
   ``backlinks.json`` inline on every ``vault_changed`` event (#2325).
6. Vault retrieval ran synchronous SQLite queries, per-candidate file
   reads, and a ``vault.rglob("*.md")`` scan per unresolved wiki-link
   inline on the turn path (#2324).
7. The newsletter digest tools ran the synchronous vault ``rglob`` scan,
   conversation-archive JSON reads, and Qdrant queries inline on the loop;
   the ``/ping`` canary went deaf during the nightly newsletter scan
   (#2384).
8. ``HostSampler._run`` and the ``/api/host`` endpoint ran synchronous
   ``/proc`` reads, ``os.statvfs``, and ``os.listdir`` directly on the
   loop — the watchdog caught ``_read_text`` on ``MainThread`` mid-freeze
   (#2366).
9. The garden skill's ``tool_vault_link_opportunities`` compiled a giant
   alternation regex over every agent-page title and ran ``finditer`` plus
   per-match line counting inline on the loop during scheduled garden runs;
   the watchdog caught ``pattern.finditer`` on ``MainThread`` mid-freeze
   (#2747).
10. The config watcher's ``_apply_safe_changes`` ran the full skill-catalog
    rediscovery (every ``SKILL.md`` read plus a ``tools.py`` AST parse per
    skill) inline on the main loop when a config edit touched a skill-catalog
    key; the watchdog caught ``ast.parse`` on ``MainThread`` mid-freeze while
    ``/ping`` missed three probes (#2814).

The pattern follows ``contrib/skills/scavenger/test_env_exec_event_loop.py``
(#2216): a ticker task counts event-loop iterations while a fake blocking
call waits for the ticker to advance. Run inline on the loop, the ticker
cannot advance and the sample is 0 — exactly the production freeze.
Offloaded to a thread, the ticker keeps ticking.

A failing test here means the handler is back to blocking the loop.
"""

import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import (
    backlinks,
    host_metrics,
    memory_context,
    reflection_metrics,
    retrieval_telemetry,
    tool_execution,
    tool_telemetry,
)
from decafclaw.context import Context
from decafclaw.conversation_manager import ConversationManager
from decafclaw.events import EventBus
from decafclaw.extensions.vault_retrieval import VaultRetrievalExtension
from decafclaw.http_server import create_app
from decafclaw.media import ToolResult
from decafclaw.notification_channels import ntfy as ntfy_mod
from decafclaw.retrieval_telemetry import _retrieval_path, make_retrieval_telemetry_subscriber
from decafclaw.skills.garden import tools as garden_tools
from decafclaw.skills.newsletter import tools as newsletter_tools
from decafclaw.skills.vault import tools as vault_tools
from decafclaw.web import vault_routes
from decafclaw.web.auth import create_token
from decafclaw.web.message_types import WSMessageType
from decafclaw.web.websocket import _handle_load_history

# Ticks the probe requires before returning; the ticker fires every 5 ms,
# so a healthy loop reaches this in ~25 ms while a blocked loop never does.
NEEDED_TICKS = 5
PROBE_TIMEOUT_SEC = 2.0
MAX_TOOL_OUTPUT_BYTES = 200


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


# -- 4. Tool telemetry: the JSONL parse must be off the tool path ------------


@pytest.mark.asyncio
async def test_tool_telemetry_does_not_parse_jsonl_on_loop(config, monkeypatch):
    """The tool telemetry subscriber must offload ``append_record`` (#2325).

    Inline, every ``tool_end`` on the tool execution path froze the loop
    for a full-file JSONL scan once ``tool_usage.jsonl`` grew (17 MB in
    production). The record must still be written after the offload.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(tool_telemetry, "rotate_if_needed", _loop_probe(sample, ticks))

    handler = tool_telemetry.make_tool_telemetry_subscriber(config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await handler({"type": "tool_end", "tool": "notes_search", "result_text": "found"})
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "tool telemetry rotation — append_record is back inline on the tool path (#2325)"
    )
    lines = tool_telemetry._usage_path(config).read_text().strip().splitlines()
    assert len(lines) == 1


# -- 5. Reflection metrics: the JSONL parse must be off the turn path -------


@pytest.mark.asyncio
async def test_reflection_metrics_does_not_parse_jsonl_on_loop(config, monkeypatch):
    """The reflection metrics subscriber must offload ``append_record`` (#2325)."""
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(reflection_metrics, "rotate_if_needed", _loop_probe(sample, ticks))

    handler = reflection_metrics.make_reflection_metrics_subscriber(config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await handler({"type": "reflection_turn", "conv_id": "c1", "outcome": "passed_first"})
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "reflection metrics rotation — append_record is back inline on the turn path (#2325)"
    )
    lines = reflection_metrics._metrics_path(config).read_text().strip().splitlines()
    assert len(lines) == 1


# -- 6. Backlinks: the vault walk / index rewrite must be off the loop ------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "offloaded_function"),
    [
        ("update", "update_for_page"),
        ("delete", "rebuild_index"),
    ],
)
async def test_backlinks_subscriber_does_not_walk_vault_on_loop(config, monkeypatch, kind, offloaded_function):
    """Both backlink paths must run on a worker thread (#2325).

    UPDATE rescans the changed page and rewrites the index; DELETE/RENAME
    take the full ``rglob`` rebuild. Either inline froze the publishing
    turn for the duration of the vault walk.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    calls: list = []

    def probe(*args, **kwargs):
        calls.append(args)
        return _loop_probe(sample, ticks)()

    monkeypatch.setattr(backlinks, offloaded_function, probe)

    handler = backlinks.make_backlinks_subscriber(config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await handler({"type": "vault_changed", "kind": kind, "path": "PageA.md"})
    finally:
        done.set()
        await ticker_task

    assert calls, f"the subscriber never called {offloaded_function}"
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        f"{offloaded_function} — the vault walk is back inline on the loop (#2325)"
    )


# -- 7. WebSocket history: archive/inbox/sidecar reads off the loop ---------


@pytest.mark.asyncio
async def test_websocket_history_load_does_not_block_loop_on_inbox_read(config, monkeypatch):
    """``_handle_load_history`` must offload its inbox/archive reads (#2326).

    The watchdog capture showed ``_read_inbox`` → ``sidecar_path`` →
    ``resolve`` on ``MainThread`` during history loading. The fake inbox read
    waits for the loop to prove it is still turning; inline, the sample is 0
    and every other websocket/HTTP request freezes for the duration.
    """
    bus = EventBus()
    manager = ConversationManager(config, bus)
    state = {
        "config": config,
        "manager": manager,
        "event_bus": bus,
        "conv_subscriptions": {},
    }
    conv_id = "conv-tripwire"
    index = {conv_id: MagicMock(user_id="alice", conv_id=conv_id)}
    ws_send = AsyncMock()
    state["ws_send"] = ws_send

    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        "decafclaw.inbox._read_inbox",
        _loop_probe(sample, ticks, result=[]),
    )

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await _handle_load_history(ws_send, index, "alice", {"conv_id": conv_id}, state)
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the inbox read — _handle_load_history is back to blocking on disk (#2326)"
    )
    frames = [call.args[0] for call in ws_send.await_args_list]
    assert any(frame.get("type") == WSMessageType.CONV_HISTORY for frame in frames), "the history frame was never sent"


# -- 8. Vault routes: tag collection / recent walk off the loop -------------


def _vault_app(config):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18880
    config.http.base_url = ""
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.vault_agent_dir.mkdir(parents=True, exist_ok=True)
    return create_app(config, EventBus())


async def _authed_client(app, config):
    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")
    token = create_token(config, "testuser")
    resp = await client.post("/api/auth/login", json={"token": token})
    client.cookies = resp.cookies
    return client


@pytest.mark.asyncio
async def test_vault_tags_does_not_block_loop_during_vault_scan(config, monkeypatch):
    """``GET /api/vault/tags`` must offload ``collect_all_tags`` (#2326).

    Inline, the full-vault ``rglob`` and per-file frontmatter parse froze the
    server while the tags panel loaded. Offloaded, the ticker keeps ticking.
    """
    app = _vault_app(config)
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        vault_routes,
        "collect_all_tags",
        _loop_probe(sample, ticks, result={}),
    )

    client = await _authed_client(app, config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        resp = await client.get("/api/vault/tags")
    finally:
        done.set()
        await ticker_task
        await client.aclose()

    assert resp.status_code == 200
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the vault tag scan — collect_all_tags is back inline on the loop (#2326)"
    )


@pytest.mark.asyncio
async def test_vault_recent_does_not_block_loop_during_vault_walk(config, monkeypatch):
    """``GET /api/vault/recent`` must offload the recursive page walk (#2326).

    Inline, ``rglob("*.md")`` plus a frontmatter read per page froze the
    server on large vaults. Offloaded, the ticker keeps ticking.
    """
    app = _vault_app(config)
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        vault_routes,
        "_scan_recent_pages",
        _loop_probe(sample, ticks, result=[]),
    )

    client = await _authed_client(app, config)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        resp = await client.get("/api/vault/recent")
    finally:
        done.set()
        await ticker_task
        await client.aclose()

    assert resp.status_code == 200
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the vault walk — the recent-pages scan is back inline on the loop (#2326)"
    )


# -- 9. Vault skill tools: scans off the loop -------------------------------


def _tool_ctx(config):
    """Minimal Context stand-in for tool functions that only read ``config``."""
    return SimpleNamespace(config=config)


@pytest.mark.asyncio
async def test_vault_read_suggestions_do_not_block_loop(config, monkeypatch):
    """``vault_read`` must offload its ``resolve_page`` / ``suggest_pages`` scans (#2327).

    When the page is missing, the tool falls back to ``suggest_pages``, which
    walks the whole vault with ``rglob`` and runs ``difflib``. Inline, that
    froze every other request while the model waited for a typo suggestion.
    """
    config.vault_root.mkdir(parents=True, exist_ok=True)
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(vault_tools, "resolve_page", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        vault_tools,
        "suggest_pages",
        _loop_probe(sample, ticks, result=["agent/pages/Alpha"]),
    )

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        result = await vault_tools.tool_vault_read(_tool_ctx(config), "Missing Page")
    finally:
        done.set()
        await ticker_task

    assert "Did you mean: agent/pages/Alpha?" in result.text
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the missing-page suggestion scan — suggest_pages is back inline on the loop (#2327)"
    )


@pytest.mark.asyncio
async def test_vault_search_substring_fallback_does_not_block_loop(config, monkeypatch):
    """``vault_search``'s substring fallback must offload ``_substring_search`` (#2327).

    The fallback walks the whole vault and reads every ``.md`` file; inline it
    froze the server for seconds on a large vault.
    """
    config.vault_root.mkdir(parents=True, exist_ok=True)
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        vault_tools,
        "_substring_search",
        _loop_probe(sample, ticks, result=ToolResult(text="found it")),
    )

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        result = await vault_tools.tool_vault_search(_tool_ctx(config), "needle")
    finally:
        done.set()
        await ticker_task

    assert result.text == "found it"
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the substring vault scan — _substring_search is back inline on the loop (#2327)"
    )


@pytest.mark.asyncio
async def test_vault_list_does_not_block_loop_during_page_walk(config, monkeypatch):
    """``vault_list`` must offload its recursive page walk and ``stat`` calls (#2327).

    Inline, the ``rglob`` plus a ``stat`` per page froze the server while the
    model listed a folder.
    """
    config.vault_root.mkdir(parents=True, exist_ok=True)
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        vault_tools,
        "_list_vault_pages",
        _loop_probe(sample, ticks, result="0 page(s)"),
    )

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        result = await vault_tools.tool_vault_list(_tool_ctx(config))
    finally:
        done.set()
        await ticker_task

    assert result == "0 page(s)"
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the vault listing walk — _list_vault_pages is back inline on the loop (#2327)"
    )


@pytest.mark.asyncio
async def test_vault_tags_tool_does_not_block_loop_during_vault_scan(config, monkeypatch):
    """``vault_tags`` must offload ``collect_all_tags`` (#2327).

    The scan reads frontmatter from every page and journal entry; inline it
    froze the server while the tag vocabulary was assembled.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        vault_tools,
        "collect_all_tags",
        _loop_probe(sample, ticks, result={}),
    )

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        result = await vault_tools.tool_vault_tags(_tool_ctx(config))
    finally:
        done.set()
        await ticker_task

    assert result.data == {"tags": []}
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the vault tag scan — collect_all_tags is back inline on the loop (#2327)"
    )


# -- 10. Vault retrieval: sync SQLite/filesystem work off the loop -----------
#
# ``retrieve_memory_context`` / ``search_vault_content`` ran synchronous SQLite
# queries, per-candidate file reads, and a ``vault.rglob("*.md")`` scan per
# unresolved wiki-link inline on the turn path (#2324). Each probe below stands
# in for one of those blocking steps and only returns once the loop has ticked.


def _retrieval_hit(**extra):
    hit = {
        "id": 1,
        "entry_text": "retrieved body",
        "source_type": "page",
        "similarity": 0.9,
        "file_path": "",
    }
    hit.update(extra)
    return hit


async def _run_while_ticking(call, ticks, done):
    """Run ``call()`` with the event-loop ticker live."""
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        return await call()
    finally:
        done.set()
        await ticker_task


def _assert_advanced(label, sample):
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        f"{label} — it is back inline on the loop (#2324)"
    )


@pytest.mark.asyncio
async def test_retrieve_memory_context_offloads_search_and_expansion(config, monkeypatch):
    ticks: list = []
    done = asyncio.Event()
    dense_sample: dict = {}
    lexical_sample: dict = {}
    expansion_sample: dict = {}

    monkeypatch.setattr(
        memory_context,
        "search_similar_sync",
        _loop_probe(dense_sample, ticks, result=[_retrieval_hit()]),
    )
    monkeypatch.setattr(
        memory_context,
        "search_fts_sync",
        _loop_probe(lexical_sample, ticks, result=[]),
    )

    def fake_expand(config, results, similarity_discount=0.7):
        _loop_probe(expansion_sample, ticks)()
        return results

    monkeypatch.setattr(memory_context, "_expand_graph_links", fake_expand)

    results = await _run_while_ticking(
        lambda: memory_context.retrieve_memory_context(config, "hello"),
        ticks,
        done,
    )

    assert len(results) == 1
    _assert_advanced("dense search", dense_sample)
    _assert_advanced("lexical search", lexical_sample)
    _assert_advanced("graph expansion", expansion_sample)


@pytest.mark.asyncio
async def test_retrieve_memory_context_offloads_enrichment(config, monkeypatch):
    ticks: list = []
    done = asyncio.Event()
    enrich_sample: dict = {}

    monkeypatch.setattr(memory_context, "search_similar_sync", lambda *args, **kwargs: [_retrieval_hit()])
    monkeypatch.setattr(memory_context, "search_fts_sync", lambda *args, **kwargs: [])

    def fake_enrich(config, results):
        _loop_probe(enrich_sample, ticks)()
        return results

    monkeypatch.setattr(memory_context, "_enrich_results", fake_enrich)
    monkeypatch.setattr(
        memory_context,
        "_expand_graph_links",
        lambda config, results, similarity_discount=0.7: results,
    )

    results = await _run_while_ticking(
        lambda: memory_context.retrieve_memory_context(config, "hello"),
        ticks,
        done,
    )

    assert len(results) == 1
    _assert_advanced("result enrichment", enrich_sample)


@pytest.mark.asyncio
async def test_search_vault_content_offloads_sync_branches(config, monkeypatch):
    ticks: list = []
    done = asyncio.Event()
    dense_sample: dict = {}
    lexical_sample: dict = {}

    monkeypatch.setattr(
        memory_context,
        "search_similar_sync",
        _loop_probe(dense_sample, ticks, result=[_retrieval_hit()]),
    )
    monkeypatch.setattr(
        memory_context,
        "search_fts_sync",
        _loop_probe(lexical_sample, ticks, result=[]),
    )

    results = await _run_while_ticking(
        lambda: memory_context.search_vault_content(config, "hello"),
        ticks,
        done,
    )

    assert len(results) == 1
    _assert_advanced("vault search dense branch", dense_sample)
    _assert_advanced("vault search lexical branch", lexical_sample)


@pytest.mark.asyncio
async def test_vault_retrieval_pre_compose_offloads_retrieval(config, ctx, monkeypatch):
    """The PRE_COMPOSE hook keeps the loop responsive end to end (#2324)."""
    ticks: list = []
    done = asyncio.Event()
    dense_sample: dict = {}
    lexical_sample: dict = {}

    monkeypatch.setattr(
        memory_context,
        "search_similar_sync",
        _loop_probe(dense_sample, ticks, result=[_retrieval_hit()]),
    )
    monkeypatch.setattr(
        memory_context,
        "search_fts_sync",
        _loop_probe(lexical_sample, ticks, result=[]),
    )
    monkeypatch.setattr(
        memory_context,
        "_expand_graph_links",
        lambda config, results, similarity_discount=0.7: results,
    )

    extension = VaultRetrievalExtension({}, config)
    contribution = await _run_while_ticking(
        lambda: extension.pre_compose_hook(ctx, "hello", []),
        ticks,
        done,
    )

    assert contribution is not None
    _assert_advanced("pre-compose retrieval", dense_sample)
    _assert_advanced("pre-compose lexical search", lexical_sample)


# -- 11. Newsletter skill tools: vault/archive/Qdrant scans off the loop -----
#
# The newsletter digest tools ran synchronous ``rglob`` vault walks,
# conversation-archive JSON reads, and Qdrant queries inline on the event
# loop; the ``/ping`` liveness canary went deaf while the nightly newsletter
# scan ran (watchdog capture ``freeze-20261209T070108Z.txt``, #2384). Each
# probe below stands in for one blocking scan and only returns once the loop
# has ticked.


@pytest.mark.asyncio
async def test_newsletter_list_vault_changes_does_not_block_loop_during_vault_walk(config, monkeypatch):
    """``newsletter_list_vault_changes`` must offload ``collect_recent_pages`` (#2384).

    The scan runs a synchronous ``rglob("*.md")`` walk plus a ``stat()`` per
    page; inline it froze the whole server during the nightly newsletter
    scan. Offloaded, the ticker keeps ticking.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        newsletter_tools,
        "collect_recent_pages",
        _loop_probe(sample, ticks, result=[]),
    )

    result = await _run_while_ticking(
        lambda: newsletter_tools.newsletter_list_vault_changes(_tool_ctx(config), window="24h"),
        ticks,
        done,
    )

    assert result.data["changes"] == []
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the vault change scan — collect_recent_pages is back inline on the loop (#2384)"
    )


@pytest.mark.asyncio
async def test_newsletter_list_scheduled_activity_does_not_block_loop_during_archive_reads(config, monkeypatch):
    """``newsletter_list_scheduled_activity`` must offload ``collect_scheduled_activity`` (#2384).

    The collector iterates, reads, and parses conversation archive JSON files;
    inline it froze the loop while the newsletter scanned scheduled runs.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        newsletter_tools,
        "collect_scheduled_activity",
        _loop_probe(sample, ticks, result=[]),
    )

    result = await _run_while_ticking(
        lambda: newsletter_tools.newsletter_list_scheduled_activity(_tool_ctx(config), window="24h"),
        ticks,
        done,
    )

    assert result.data["activity"] == []
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the scheduled-activity archive scan — collect_scheduled_activity is back inline "
        "on the loop (#2384)"
    )


@pytest.mark.asyncio
async def test_newsletter_scheduled_faults_does_not_block_loop_during_archive_reads(config, monkeypatch):
    """``newsletter_scheduled_faults`` must offload ``collect_scheduled_activity`` (#2384).

    Same archive walk as ``newsletter_list_scheduled_activity``; the faults
    checklist shares the blocking collector.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        newsletter_tools,
        "collect_scheduled_activity",
        _loop_probe(sample, ticks, result=[]),
    )

    result = await _run_while_ticking(
        lambda: newsletter_tools.newsletter_scheduled_faults(_tool_ctx(config), window="24h"),
        ticks,
        done,
    )

    assert result.data["faults"] == []
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the scheduled-faults archive scan — collect_scheduled_activity is back inline "
        "on the loop (#2384)"
    )


@pytest.mark.asyncio
async def test_newsletter_list_recent_memories_does_not_block_loop_during_qdrant_query(config, monkeypatch):
    """``newsletter_list_recent_memories`` must offload ``_collect_recent_memories`` (#2384).

    The collector runs synchronous Qdrant ``client.scroll()`` network/disk
    queries; inline it stalled the loop while Mem0 memories were fetched.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        newsletter_tools,
        "_collect_recent_memories",
        _loop_probe(sample, ticks, result=(True, [], None)),
    )

    result = await _run_while_ticking(
        lambda: newsletter_tools.newsletter_list_recent_memories(_tool_ctx(config), window="24h"),
        ticks,
        done,
    )

    assert result.data["enabled"] is True
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the Qdrant memory query — _collect_recent_memories is back inline on the loop (#2384)"
    )


# -- 12. Host metrics: /proc reads, statvfs, and listdir off the loop --------
#
# ``HostSampler._run`` called ``sample_once`` directly on the event loop at
# every interval, and ``/api/host`` called ``get_sampler().snapshot()``
# inline on every UI poll. The synchronous ``/proc`` reads, ``os.statvfs``,
# and ``os.listdir`` froze the whole server mid-read: the watchdog capture
# ``freeze-20261208T195532Z.txt`` shows ``_read_text`` on ``MainThread``
# while ``/ping`` missed three probes (#2366). Each probe below stands in
# for that blocking work and only returns once the loop has ticked.


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    """Await ``predicate()`` becoming true, bounded by ``timeout``."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_host_sampler_run_offloads_sampling_off_loop(monkeypatch):
    """``HostSampler._run`` must sample on a worker thread (#2366).

    The fake ``collect_static`` (the /proc reads, ``statvfs``, and listdir)
    waits for the loop to prove it is still turning. Run inline on the loop,
    the ticker freezes, the probe times out, and ``advanced`` stays below
    ``NEEDED_TICKS`` — the production freeze.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        host_metrics,
        "collect_static",
        _loop_probe(sample, ticks, result={"timestamp": time.time()}),
    )

    sampler = host_metrics.HostSampler(interval=0.01)
    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        sampler.start()
        await _wait_until(lambda: bool(sampler.history()))
    finally:
        done.set()
        await ticker_task
        await sampler.stop()

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "host sampling — sample_once is back inline on the loop (#2366)"
    )


@pytest.mark.asyncio
async def test_api_host_endpoint_offloads_snapshot_off_loop(config, monkeypatch):
    """``GET /api/host`` must not run /proc work on the loop (#2366).

    The UI strip polls this endpoint; an inline ``snapshot()`` meant every
    poll ran synchronous ``/proc`` reads, ``os.statvfs``, and ``os.listdir``
    on the event loop. The fake ``collect_static`` waits for loop liveness;
    inline, the sample is 0 and the whole server freezes for the duration.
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
    # A fresh cold sampler so the endpoint exercises the sampling path.
    monkeypatch.setattr(host_metrics, "_sampler", None)
    monkeypatch.setattr(
        host_metrics,
        "collect_static",
        _loop_probe(sample, ticks, result={"timestamp": time.time()}),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        token = create_token(config, "testuser")
        resp = await client.post("/api/auth/login", json={"token": token})
        client.cookies = resp.cookies
        ticker_task = asyncio.create_task(_ticker(ticks, done))
        try:
            resp = await client.get("/api/host")
        finally:
            done.set()
            await ticker_task

    assert resp.status_code == 200
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the /api/host snapshot — collect_static is back inline on the loop (#2366)"
    )


# -- 13. Garden skill tool: link-opportunity regex scan off the loop ---------
#
# ``tool_vault_link_opportunities`` collated every agent-page title into one
# giant alternation regex, compiled it, and ran ``finditer`` plus per-match
# line counting inline on the event loop during scheduled garden runs; the
# ``/ping`` canary went deaf while the scan ran (watchdog capture
# ``freeze-20261220T030318Z.txt`` shows ``pattern.finditer`` on ``MainThread``,
# #2747). The scan now lives in ``_scan_link_opportunities`` and is run
# through ``asyncio.to_thread``.


@pytest.mark.asyncio
async def test_vault_link_opportunities_does_not_block_loop_during_title_scan(config, monkeypatch):
    """``tool_vault_link_opportunities`` must offload its title scan (#2747).

    The scan compiles a regex alternation over every page title and evaluates
    it across every page body — CPU-bound work that froze the whole server
    during the nightly garden run. The fake scan only returns once the loop
    has proven it is still turning; run inline on the loop, the ticker cannot
    advance and the sample is 0 — exactly the production freeze.
    """
    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    monkeypatch.setattr(
        garden_tools,
        "_scan_link_opportunities",
        _loop_probe(sample, ticks, result=ToolResult(text="scan complete", data={"opportunities": []})),
    )

    result = await _run_while_ticking(
        lambda: garden_tools.tool_vault_link_opportunities(_tool_ctx(config)),
        ticks,
        done,
    )

    assert result.data == {"opportunities": []}
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the link-opportunity title scan — _scan_link_opportunities is back inline on the loop (#2747)"
    )


# -- 14. Config watcher: skill rediscovery off the loop -----------------------
#
# When a config.json edit touched a skill-catalog key, the config watcher ran
# the full skill rediscovery inline on the main event loop inside
# ``_apply_safe_changes``: discovery walks every skill root across all tiers,
# reads each ``SKILL.md`` frontmatter, and AST-parses each ``tools.py`` for
# name-collision checks. The watchdog capture ``freeze-20261223T033121Z.txt``
# recorded ``ast.parse`` on ``MainThread`` for over six seconds while ``/ping``
# missed three probes (#2814). The rediscovery now runs via ``asyncio.to_thread``,
# matching the other async ``rediscover_skills`` callers.


@pytest.mark.asyncio
async def test_config_watcher_skill_catalog_change_does_not_block_loop(config, monkeypatch):
    """``_apply_safe_changes`` must offload skill rediscovery (#2814).

    The fake ``rediscover_skills`` (full-catalog discovery: every ``SKILL.md``
    read plus a ``tools.py`` AST parse per skill) only returns once the loop
    has proven it is still turning. Run inline on the loop, the ticker cannot
    advance and the sample is 0 — exactly the production freeze where a config
    edit silenced the ``/ping`` canary.
    """
    from decafclaw import config_watcher

    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    calls: list = []

    def fake_rediscover(cfg):
        calls.append(cfg)
        _loop_probe(sample, ticks, result=[])()
        return []

    monkeypatch.setattr("decafclaw.tools.skill_tools.rediscover_skills", fake_rediscover)

    published: list = []

    async def publish(event):
        published.append(event)

    app_ctx = SimpleNamespace(event_bus=SimpleNamespace(publish=publish))
    new_config = copy.copy(config)
    new_config.extra_skill_paths = ["/srv/extra-skills"]

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        await config_watcher._apply_safe_changes(app_ctx, config, new_config, ["extra_skill_paths"])
    finally:
        done.set()
        await ticker_task

    assert calls == [config]
    assert config.extra_skill_paths == ["/srv/extra-skills"]
    assert published and published[0]["type"] == "config_changed"
    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "skill rediscovery — _rediscover_skills is back inline on the config watcher's loop (#2814)"
    )


# -- 15. Oversized tool output: the spill capture must be off the loop ------


def _exec_ctx(config):
    """Context shaped for ``execute_single_tool`` with its own conversation."""
    bus = EventBus()
    ctx = Context(config=config, event_bus=bus)
    ctx.conv_id = "conv-2829"
    ctx.channel_id = "conv-2829"
    ctx.user_id = "tripwire"
    return ctx


def _register_bulky_tool(ctx, name: str) -> None:
    """Register a tool whose output exceeds ``max_tool_output_bytes``."""

    async def bulky(_ctx):
        return "x" * (MAX_TOOL_OUTPUT_BYTES * 4)

    ctx.tools.extra[name] = bulky
    ctx.tools.extra_definitions.append(
        {
            "type": "function",
            "function": {
                "name": name,
                "description": "Fake bulky tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )


@pytest.mark.asyncio
async def test_oversized_tool_output_capture_does_not_block_loop(config, monkeypatch):
    """``capture`` must be offloaded, not awaited inline (#2829).

    ``capture`` scrubs the whole body with several secret regexes and then
    writes it. Inline on the turn's loop it held the GIL on MainThread long
    enough for three ``/ping`` probes to miss, which the watchdog reported as a
    freeze (``scrub_text`` in the captured stack at 2026-12-25T20:00:59Z).
    """
    from decafclaw.tool_outputs import CaptureResult

    ticks: list = []
    done = asyncio.Event()
    sample: dict = {}
    ctx = _exec_ctx(config)
    ctx.config.max_tool_output_bytes = MAX_TOOL_OUTPUT_BYTES
    _register_bulky_tool(ctx, "bulky")

    captured = CaptureResult(
        handle="toolout://conv-2829/tc-bulky.txt",
        state="complete",
        path=None,
        stored_bytes=MAX_TOOL_OUTPUT_BYTES * 4,
        total_bytes=MAX_TOOL_OUTPUT_BYTES * 4,
    )
    monkeypatch.setattr(tool_execution, "capture", _loop_probe(sample, ticks, result=captured))

    ticker_task = asyncio.create_task(_ticker(ticks, done))
    try:
        tool_msg, _ = await tool_execution.execute_single_tool(
            ctx.fork_for_tool_call("tc-bulky"),
            {"id": "tc-bulky", "function": {"name": "bulky", "arguments": "{}"}},
            asyncio.Semaphore(1),
        )
    finally:
        done.set()
        await ticker_task

    assert sample.get("advanced", 0) >= NEEDED_TICKS, (
        f"event loop was starved: only {sample.get('advanced', 0)} tick(s) advanced during "
        "the oversized-output capture — capture is back inline on the loop (#2829)"
    )
    assert captured.handle in tool_msg["content"], "the capture handle note must still reach the tool message"
