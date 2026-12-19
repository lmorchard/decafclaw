"""Tests for the Linkding save tool and warm vault ingestion (#2154)."""

import json
import threading

import httpx
import pytest

from decafclaw import embeddings, linkding
from decafclaw.linkding import LinkdingError, create_bookmark, save_bookmark, suggest_tags
from decafclaw.media import ToolResult
from decafclaw.tools.bookmark_tools import BOOKMARK_TOOL_DEFINITIONS, tool_linkding_save

LD_URL = "https://ld.example.test"
LD_TOKEN = "ld-token-123"


@pytest.fixture
def ld_config(config):
    """Config with Linkding credentials set."""
    config.linkding.url = LD_URL
    config.linkding.token = LD_TOKEN
    return config


@pytest.fixture
def ld_requests():
    """Records requests made through the monkeypatched Linkding client."""
    return []


@pytest.fixture
def mock_linkding(monkeypatch, ld_requests):
    """Replace the Linkding HTTP client with a MockTransport-backed one.

    Returns a setter for the response handler; the default handler answers
    201 with a bookmark body.
    """
    state = {"handler": None}

    def default_handler(request: httpx.Request) -> httpx.Response:
        if state["handler"] is not None:
            return state["handler"](request)
        return httpx.Response(
            201,
            json={
                "id": 42,
                "url": str(request.url),
                "title": "mocked",
                "tag_names": [],
            },
        )

    def _make_client(timeout: float) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            ld_requests.append(request)
            return default_handler(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(linkding, "_make_client", _make_client)
    return state


@pytest.fixture
def index_calls(monkeypatch):
    """Record embedding index/delete calls instead of embedding anything."""
    calls = {"indexed": [], "deleted": []}

    async def fake_index_entry(config, file_path, entry_text, source_type="memory", **kwargs):
        calls["indexed"].append({"path": file_path, "text": entry_text, "source_type": source_type})
        return True

    def fake_delete_entries(config, file_path, source_type=None):
        calls["deleted"].append({"path": file_path, "source_type": source_type})

    monkeypatch.setattr(linkding, "index_entry", fake_index_entry)
    monkeypatch.setattr(linkding, "delete_entries", fake_delete_entries)
    return calls


@pytest.fixture
def vault_pages(config):
    d = config.vault_agent_pages_dir
    d.mkdir(parents=True, exist_ok=True)
    return d


# -- create_bookmark -----------------------------------------------------------


async def test_create_bookmark_posts_expected_payload(ld_config, mock_linkding, ld_requests):
    body = await create_bookmark(
        ld_config,
        url="https://example.test/article",
        title="An Article",
        description="About things",
        tags=["python", "testing"],
        unread=False,
    )
    assert body["id"] == 42
    assert len(ld_requests) == 1
    request = ld_requests[0]
    assert request.method == "POST"
    assert request.url.path == "/api/bookmarks/"
    assert request.url.params["disable_scraping"] == "true"
    assert request.headers["Authorization"] == f"Token {LD_TOKEN}"

    payload = json.loads(request.content)
    assert payload == {
        "url": "https://example.test/article",
        "title": "An Article",
        "description": "About things",
        "tag_names": ["python", "testing"],
        "unread": False,
    }


async def test_create_bookmark_omits_empty_optional_fields(ld_config, mock_linkding, ld_requests):
    await create_bookmark(ld_config, url="https://example.test/x")
    payload = json.loads(ld_requests[0].content)
    assert payload == {"url": "https://example.test/x", "unread": True}
    assert "title" not in payload
    assert "description" not in payload
    assert "tag_names" not in payload


async def test_create_bookmark_unconfigured_raises(config):
    # No url/token on the plain `config` fixture.
    with pytest.raises(LinkdingError, match="not configured"):
        await create_bookmark(config, url="https://example.test/x")


async def test_create_bookmark_error_status_raises(ld_config, mock_linkding):
    mock_linkding["handler"] = lambda request: httpx.Response(500, text="boom")
    with pytest.raises(LinkdingError, match="500"):
        await create_bookmark(ld_config, url="https://example.test/x")


async def test_create_bookmark_transport_error_raises(ld_config, mock_linkding):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    mock_linkding["handler"] = handler
    with pytest.raises(LinkdingError, match="request failed"):
        await create_bookmark(ld_config, url="https://example.test/x")


# -- tag auto-suggestion ---------------------------------------------------------


def _page_with_tags(pages_dir, name, tags, body="body text"):
    front = "tags: [" + ", ".join(tags) + "]"
    (pages_dir / f"{name}.md").write_text(f"---\n{front}\nsummary: s\n---\n\n# {name}\n\n{body}\n")


def test_suggest_tags_matches_vault_taxonomy(ld_config, vault_pages):
    _page_with_tags(vault_pages, "Python Notes", ["python", "testing"])
    _page_with_tags(vault_pages, "Rust Notes", ["rust"])
    _page_with_tags(vault_pages, "Unused", ["gardening"])

    suggestions = suggest_tags(ld_config, "A deep dive into Python testing practices")
    assert "python" in suggestions
    assert "testing" in suggestions
    assert "rust" not in suggestions
    assert "gardening" not in suggestions


def test_suggest_tags_respects_limit_and_determinism(ld_config, vault_pages):
    _page_with_tags(vault_pages, "A", ["alpha", "beta", "gamma", "delta"])
    text = "alpha beta gamma delta all in one title"
    first = suggest_tags(ld_config, text, limit=2)
    second = suggest_tags(ld_config, text, limit=2)
    assert first == second
    assert len(first) == 2


def test_suggest_tags_empty_without_match(ld_config, vault_pages):
    _page_with_tags(vault_pages, "Rust Notes", ["rust"])
    assert suggest_tags(ld_config, "nothing relevant here") == []


def test_suggest_tags_empty_vault(ld_config):
    assert suggest_tags(ld_config, "python testing rust") == []


# -- warm vault ingestion ----------------------------------------------------------


async def test_save_bookmark_end_to_end(ld_config, mock_linkding, index_calls, vault_pages):
    result = await save_bookmark(
        ld_config,
        url="https://example.test/article",
        title="An Article",
        description="About things",
        content="The warm readability text of the page.",
    )
    assert result["vault_note"] is not None
    rel = result["vault_note"]["path"]
    assert result["vault_note"]["created"] is True
    assert rel.endswith(".md")
    note_path = ld_config.vault_root / rel
    assert note_path.exists()
    text = note_path.read_text()
    assert "The warm readability text of the page." in text
    assert "source_url: https://example.test/article" in text
    # Indexed immediately so it is searchable without a batch pass.
    assert len(index_calls["indexed"]) == 1
    assert index_calls["indexed"][0]["path"] == rel
    assert index_calls["indexed"][0]["source_type"] == "page"
    assert "The warm readability text of the page." in index_calls["indexed"][0]["text"]


async def test_save_bookmark_autosuggests_tags(ld_config, mock_linkding, ld_requests, index_calls, vault_pages):
    _page_with_tags(vault_pages, "Python Notes", ["python", "testing"])
    result = await save_bookmark(
        ld_config,
        url="https://example.test/python-article",
        title="Python article",
        content="warm text",
    )
    assert result["suggested_tags"], "expected auto-suggested tags"
    assert "python" in [str(t).lower() for t in result["suggested_tags"]]
    assert result["tags"] == result["suggested_tags"]
    payload = json.loads(ld_requests[0].content)
    assert payload["tag_names"] == result["suggested_tags"]


async def test_save_bookmark_uses_given_tags_without_suggesting(
    ld_config, mock_linkding, ld_requests, index_calls, vault_pages
):
    _page_with_tags(vault_pages, "Python Notes", ["python"])
    result = await save_bookmark(
        ld_config,
        url="https://example.test/article",
        title="Python article",
        tags=["manual-tag"],
        content="warm text",
    )
    assert result["suggested_tags"] == []
    assert result["tags"] == ["manual-tag"]
    payload = json.loads(ld_requests[0].content)
    assert payload["tag_names"] == ["manual-tag"]


async def test_save_source_note_skipped_without_content(ld_config, mock_linkding, index_calls, vault_pages):
    result = await save_bookmark(ld_config, url="https://example.test/article", title="T")
    assert result["vault_note"] is None
    assert index_calls["indexed"] == []


async def test_save_source_note_updates_existing_on_same_url(ld_config, mock_linkding, index_calls, vault_pages):
    from decafclaw.linkding import save_source_note

    first = await save_source_note(ld_config, url="https://example.test/article", title="First", content="first body")
    second = await save_source_note(
        ld_config, url="https://example.test/article", title="Second", content="second body"
    )
    assert first["created"] is True
    assert second["created"] is False
    assert first["path"] == second["path"]
    text = (ld_config.vault_root / second["path"]).read_text()
    assert "second body" in text
    assert "first body" not in text
    # One note per URL, re-indexed on update.
    assert len(index_calls["indexed"]) == 2


async def test_save_source_note_reports_not_indexed_on_embedding_failure(
    ld_config, mock_linkding, vault_pages, monkeypatch
):
    async def failing_index(*args, **kwargs):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(linkding, "index_entry", failing_index)
    monkeypatch.setattr(linkding, "delete_entries", lambda *args, **kwargs: None)
    result = await linkding.save_source_note(ld_config, url="https://example.test/article", title="T", content="warm")
    assert result is not None
    assert result["indexed"] is False
    # The note survives the indexing failure and is still readable.
    assert (ld_config.vault_root / result["path"]).exists()


async def test_save_source_note_reports_not_indexed_without_vector(ld_config, mock_linkding, vault_pages, monkeypatch):
    async def no_vector(*args, **kwargs):
        return False

    monkeypatch.setattr(linkding, "index_entry", no_vector)
    monkeypatch.setattr(linkding, "delete_entries", lambda *args, **kwargs: None)
    result = await linkding.save_source_note(ld_config, url="https://example.test/article", title="T", content="warm")
    assert result["indexed"] is False


async def test_save_source_note_reports_not_indexed_when_store_rejects_vector(
    ld_config, mock_linkding, vault_pages, monkeypatch
):
    # The embedding exists, but the store refuses it (e.g. a dimension
    # mismatch after a model change). The save must report the real outcome.
    def rejected_by_store(*args, **kwargs):
        return False

    monkeypatch.setattr(embeddings, "index_entry_sync", rejected_by_store)
    monkeypatch.setattr(linkding, "delete_entries", lambda *args, **kwargs: None)
    result = await linkding.save_source_note(ld_config, url="https://example.test/article", title="T", content="warm")
    assert result is not None
    assert result["indexed"] is False


async def test_save_source_note_publishes_vault_changed(ctx, ld_config, index_calls, vault_pages, mock_linkding):
    from decafclaw.linkding import save_source_note

    events: list[dict] = []

    async def capture(event):
        if event.get("type") == "vault_changed":
            events.append(event)

    ctx.event_bus.subscribe(capture)
    first = await save_source_note(
        ld_config, url="https://example.test/article", title="First", content="one", event_bus=ctx.event_bus
    )
    second = await save_source_note(
        ld_config, url="https://example.test/article", title="Second", content="two", event_bus=ctx.event_bus
    )
    assert events == [
        {"type": "vault_changed", "kind": "create", "path": first["path"]},
        {"type": "vault_changed", "kind": "update", "path": second["path"]},
    ]


async def test_save_source_note_filesystem_work_runs_off_event_loop(
    ld_config, mock_linkding, index_calls, vault_pages, monkeypatch
):
    from decafclaw.linkding import save_source_note

    main_thread = threading.main_thread()
    threads: list[threading.Thread] = []
    original_find = linkding._find_note_by_url
    original_read = linkding._read_note

    def find_spy(*args):
        threads.append(threading.current_thread())
        return original_find(*args)

    def read_spy(*args):
        threads.append(threading.current_thread())
        return original_read(*args)

    monkeypatch.setattr(linkding, "_find_note_by_url", find_spy)
    monkeypatch.setattr(linkding, "_read_note", read_spy)

    await save_source_note(ld_config, url="https://example.test/article", title="T", content="one")
    await save_source_note(ld_config, url="https://example.test/article", title="T", content="two")

    assert threads, "expected the note lookup and read to run"
    assert all(thread is not main_thread for thread in threads)


async def test_save_bookmark_note_failure_reported_not_raised(
    ld_config, mock_linkding, index_calls, vault_pages, monkeypatch
):
    def boom(*args, **kwargs):
        raise OSError("disk on fire")

    monkeypatch.setattr(linkding, "_write_text", boom)
    result = await save_bookmark(ld_config, url="https://example.test/article", title="T", content="warm")
    assert result["vault_note"] is None
    assert "disk on fire" in result["vault_note_error"]


# -- tool surface -------------------------------------------------------------------


async def test_tool_success_reports_note_and_tags(ctx, ld_config, mock_linkding, index_calls, vault_pages):
    _page_with_tags(vault_pages, "Python Notes", ["python"])
    result = await tool_linkding_save(
        ctx,
        url="https://example.test/python-thing",
        title="Python thing",
        content="warm body text",
    )
    assert isinstance(result, ToolResult)
    assert not result.text.startswith("[error:")
    assert "Saved bookmark" in result.text
    assert "Vault source note created" in result.text
    assert result.data["vault_note"]["created"] is True
    assert "python" in [str(t).lower() for t in result.data["suggested_tags"]]


async def test_tool_unconfigured_returns_error(ctx, mock_linkding):
    # ctx.config has no Linkding credentials.
    result = await tool_linkding_save(ctx, url="https://example.test/x")
    assert result.text.startswith("[error:")
    assert "not configured" in result.text


async def test_tool_empty_url_returns_error(ctx, ld_config, mock_linkding):
    result = await tool_linkding_save(ctx, url="   ")
    assert result.text.startswith("[error:")
    assert "url is required" in result.text


async def test_tool_reports_index_failure_honestly(ctx, ld_config, mock_linkding, vault_pages, monkeypatch):
    async def failing_index(*args, **kwargs):
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(linkding, "index_entry", failing_index)
    monkeypatch.setattr(linkding, "delete_entries", lambda *args, **kwargs: None)
    result = await tool_linkding_save(ctx, url="https://example.test/article", title="T", content="warm body")
    assert not result.text.startswith("[error:")
    assert result.data["vault_note"]["indexed"] is False
    assert "indexed for search" not in result.text
    assert "not searchable yet" in result.text


async def test_tool_without_content_notes_skip(ctx, ld_config, mock_linkding, index_calls, vault_pages):
    result = await tool_linkding_save(ctx, url="https://example.test/x", title="T")
    assert not result.text.startswith("[error:")
    assert "vault note skipped" in result.text
    assert result.data["vault_note"] is None


def test_tool_definition_shape():
    defs = {td["function"]["name"]: td for td in BOOKMARK_TOOL_DEFINITIONS}
    assert "linkding_save" in defs
    definition = defs["linkding_save"]["function"]
    properties = definition["parameters"]["properties"]
    assert set(properties) == {"url", "title", "description", "tags", "unread", "content"}
    assert definition["parameters"]["required"] == ["url"]
    assert BOOKMARK_TOOL_DEFINITIONS[0]["writes"] is True


# -- config resolution ------------------------------------------------------------------


def test_load_config_reads_linkding_env(monkeypatch, tmp_path):
    from decafclaw.config import load_config

    monkeypatch.setenv("DECACLAW_LOAD_DOTENV", "0")
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_ID", "test-agent")
    monkeypatch.setenv("LINKDING_URL", LD_URL + "/")
    monkeypatch.setenv("LINKDING_TOKEN", LD_TOKEN)
    config = load_config()
    url, token = linkding.credentials(config)
    assert url == LD_URL  # trailing slash normalized
    assert token == LD_TOKEN
    assert linkding.configured(config)


def test_load_config_linkding_defaults_empty(monkeypatch, tmp_path):
    from decafclaw.config import load_config

    monkeypatch.setenv("DECACLAW_LOAD_DOTENV", "0")
    monkeypatch.setenv("DATA_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_ID", "test-agent")
    monkeypatch.delenv("LINKDING_URL", raising=False)
    monkeypatch.delenv("LINKDING_TOKEN", raising=False)
    config = load_config()
    assert not linkding.configured(config)
