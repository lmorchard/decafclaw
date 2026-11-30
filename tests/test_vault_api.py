"""Tests for vault REST API endpoints."""

import asyncio
import os
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from decafclaw import embeddings
from decafclaw.events import EventBus
from decafclaw.http_server import create_app
from decafclaw.web.auth import create_token


@pytest.fixture
def http_config(config, monkeypatch, tmp_path):
    config.http.enabled = True
    config.http.secret = "test-secret"
    config.http.host = "127.0.0.1"
    config.http.port = 18880
    config.http.base_url = ""
    # Use a relative data_home so vault_root is relative — this triggers
    # the bug where resolve_page() returns absolute but vault_root is relative.
    monkeypatch.chdir(tmp_path)
    config.agent.data_home = "data"
    config.vault.vault_path = "workspace/vault/"
    config.vault.agent_folder = "agent/"
    config.agent_path.mkdir(parents=True, exist_ok=True)
    config.vault_root.mkdir(parents=True, exist_ok=True)
    config.vault_agent_pages_dir.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def bus():
    return EventBus()


@pytest.fixture
def app(http_config, bus):
    return create_app(http_config, bus)


@pytest.fixture
async def client(app, http_config):
    """Client with a valid auth cookie."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        token = create_token(http_config, "testuser")
        resp = await c.post("/api/auth/login", json={"token": token})
        c.cookies = resp.cookies
        yield c


# -- vault_list ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_list_empty(client):
    resp = await client.get("/api/vault")
    assert resp.status_code == 200
    data = resp.json()
    assert data["folder"] == ""
    assert data["pages"] == []
    assert isinstance(data["folders"], list)


@pytest.mark.asyncio
async def test_vault_list_with_pages(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Foo.md").write_text("# Foo")
    (pages_dir / "Bar.md").write_text("# Bar")
    resp = await client.get("/api/vault?folder=agent/pages")
    assert resp.status_code == 200
    data = resp.json()
    assert data["folder"] == "agent/pages"
    paths = [p["path"] for p in data["pages"]]
    assert "agent/pages/Bar" in paths
    assert "agent/pages/Foo" in paths


@pytest.mark.asyncio
async def test_vault_list_root_shows_folders(client, http_config):
    """Root listing should show 'agent' as a subfolder."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Foo.md").write_text("# Foo")
    resp = await client.get("/api/vault")
    assert resp.status_code == 200
    data = resp.json()
    folder_names = [f["name"] for f in data["folders"]]
    assert "agent" in folder_names
    assert data["pages"] == []


@pytest.mark.asyncio
async def test_vault_list_invalid_folder(client):
    resp = await client.get("/api/vault?folder=../etc")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_vault_list_nonexistent_folder(client):
    resp = await client.get("/api/vault?folder=does/not/exist")
    assert resp.status_code == 404


# -- vault_read ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_read_page(client, http_config):
    """Read a page — resolved path must work with relative vault root.

    Regression test: resolve_page returns absolute paths but _vault_root
    was relative, causing relative_to() to fail with ValueError.
    """
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "TestPage.md").write_text("# Test\n\nHello world.")
    resp = await client.get("/api/vault/agent/pages/TestPage")
    assert resp.status_code == 200
    data = resp.json()
    assert data["title"] == "TestPage"
    assert data["path"] == "agent/pages/TestPage"
    assert "Hello world." in data["body"]


@pytest.mark.asyncio
async def test_vault_read_splits_frontmatter(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Split.md").write_text("---\nimportance: 0.7\ntags:\n- a\n---\n# Split\n\nBody text.\n")
    resp = await client.get("/api/vault/agent/pages/Split")
    assert resp.status_code == 200
    data = resp.json()
    assert data["frontmatter"] == {"importance": 0.7, "tags": ["a"]}
    assert data["body"] == "# Split\n\nBody text.\n"
    assert "---" not in data["body"]
    assert data["frontmatter_raw"] == "importance: 0.7\ntags:\n- a"
    assert "frontmatter_error" not in data
    assert "content" not in data


@pytest.mark.asyncio
async def test_vault_read_no_frontmatter(client, http_config):
    """frontmatter_raw is "" — not null — when there is no block."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Plain.md").write_text("# Plain\n\nJust body.\n")
    resp = await client.get("/api/vault/agent/pages/Plain")
    data = resp.json()
    assert data["frontmatter"] == {}
    assert data["frontmatter_raw"] == ""
    assert data["body"] == "# Plain\n\nJust body.\n"
    assert "frontmatter_error" not in data


@pytest.mark.asyncio
async def test_vault_read_malformed_frontmatter(client, http_config):
    """Malformed YAML surfaces as an error plus the raw block, not silence.

    frontmatter_raw is present on well-formed pages too, so the raw editor
    can be seeded with real bytes rather than a re-serialized dict.
    """
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Bad.md").write_text("---\nthis: is: not: valid\n---\nBody.\n")
    resp = await client.get("/api/vault/agent/pages/Bad")
    assert resp.status_code == 200
    data = resp.json()
    assert data["frontmatter"] == {}
    assert data["frontmatter_raw"] == "this: is: not: valid"
    assert data["frontmatter_error"]
    assert data["body"] == "Body.\n"


@pytest.mark.asyncio
async def test_vault_read_date_frontmatter_serializes(client, http_config):
    """An unquoted ISO date must not 500 the read.

    PyYAML resolves `date: 2026-06-22` to a `datetime.date`, which
    `json.dumps` rejects — so a single such line took down the whole page
    view with a 500 rather than degrading. Dates come back as ISO strings.
    """
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Dated.md").write_text("---\ndate: 2026-06-22\nweek: 2026-W26\ntags:\n- blog\n---\nBody.\n")
    resp = await client.get("/api/vault/agent/pages/Dated")
    assert resp.status_code == 200
    data = resp.json()
    assert data["frontmatter"] == {
        "date": "2026-06-22",
        # Not a YAML timestamp, so it was always a plain string.
        "week": "2026-W26",
        "tags": ["blog"],
    }
    assert data["body"] == "Body.\n"
    # The raw block is still the real bytes, unquoted, for the raw editor.
    assert "date: 2026-06-22" in data["frontmatter_raw"]


@pytest.mark.asyncio
async def test_vault_read_nested_date_serializes(client, http_config):
    """Dates nested under a mapping/sequence are coerced too, not just top level."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Nested.md").write_text("---\nreview:\n  due: 2026-07-01\nseen:\n- 2026-01-01\n---\nBody.\n")
    resp = await client.get("/api/vault/agent/pages/Nested")
    assert resp.status_code == 200
    assert resp.json()["frontmatter"] == {
        "review": {"due": "2026-07-01"},
        "seen": ["2026-01-01"],
    }


@pytest.mark.asyncio
async def test_vault_write_date_frontmatter_serializes(client, http_config):
    """The write response echoes frontmatter, so it had the same 500.

    The date must survive in the file unquoted — coercion is a JSON-boundary
    concern, so it must not leak back into what gets written to disk.
    """
    path = http_config.vault_agent_pages_dir / "DatedWrite.md"
    path.write_text("---\ndate: 2026-06-22\n---\nOld body.\n")

    resp = await client.put(
        "/api/vault/agent/pages/DatedWrite",
        json={"frontmatter": {"summary": "A summary."}},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["frontmatter"] == {"date": "2026-06-22", "summary": "A summary."}
    assert "date: 2026-06-22" in path.read_text()


@pytest.mark.asyncio
async def test_vault_read_by_stem(client, http_config):
    """Read a page by stem name (without full path)."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "SomePage.md").write_text("# Some Page")
    resp = await client.get("/api/vault/SomePage")
    assert resp.status_code == 200
    assert resp.json()["title"] == "SomePage"


@pytest.mark.asyncio
async def test_vault_read_not_found(client):
    resp = await client.get("/api/vault/NonExistent")
    assert resp.status_code == 404


# -- vault_write ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_write_new_page(client, http_config):
    resp = await client.put(
        "/api/vault/agent/pages/NewPage",
        json={"content": "# New Page\n\nContent."},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    path = http_config.vault_agent_pages_dir / "NewPage.md"
    assert path.exists()
    assert "Content." in path.read_text()


@pytest.mark.asyncio
async def test_vault_write_returns_before_embedding_finishes(client, app, monkeypatch):
    """The PUT must not wait for the 1-2s embedding call (#1767)."""
    started = asyncio.Event()
    release = asyncio.Event()
    seen: dict[str, str] = {}

    async def slow_index_entry(config, file_path, entry_text, source_type="memory"):
        seen["path"] = file_path
        seen["text"] = entry_text
        started.set()
        await release.wait()

    monkeypatch.setattr(embeddings, "index_entry", slow_index_entry)

    resp = await asyncio.wait_for(
        client.put("/api/vault/agent/pages/Async", json={"content": "# Async"}),
        timeout=2,
    )
    assert resp.status_code == 200

    task = app.state.vault_index_tasks["agent/pages/Async.md"]
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert seen == {"path": "agent/pages/Async.md", "text": "# Async"}
    finally:
        release.set()
    await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_vault_write_index_tasks_chain_per_path(client, app, monkeypatch):
    """Two quick saves must index in order, so the older embed cannot win."""
    first_started = asyncio.Event()
    first_release = asyncio.Event()
    order: list[str] = []

    async def index_entry(config, file_path, entry_text, source_type="memory"):
        if entry_text == "# First":
            first_started.set()
            await first_release.wait()
        order.append(entry_text)

    monkeypatch.setattr(embeddings, "index_entry", index_entry)

    first = await client.put("/api/vault/agent/pages/Chain", json={"content": "# First"})
    assert first.status_code == 200
    await asyncio.wait_for(first_started.wait(), timeout=1)

    second = await client.put("/api/vault/agent/pages/Chain", json={"content": "# Second"})
    assert second.status_code == 200
    second_task = app.state.vault_index_tasks["agent/pages/Chain.md"]

    # Yield to the scheduler: the second embed must still be waiting on the first.
    for _ in range(5):
        await asyncio.sleep(0)
    assert order == []

    first_release.set()
    await asyncio.wait_for(second_task, timeout=1)
    assert order == ["# First", "# Second"]


@pytest.mark.asyncio
async def test_vault_write_body_only_preserves_frontmatter(client, http_config):
    """A body-only PUT must leave the frontmatter block byte-identical.

    Regression test: the web UI had no frontmatter awareness, so Milkdown
    parsed the YAML into markdown nodes and serialized the mangled result
    back over the file on save.
    """
    path = http_config.vault_agent_pages_dir / "Fm.md"
    original_block = "---\nimportance: 0.7\ntags:\n- 0din\n---\n"
    path.write_text(original_block + "# 0din\n\nOld body.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Fm",
        json={"content": "# 0din\n\nNew body.\n"},
    )
    assert resp.status_code == 200

    text = path.read_text()
    assert text.startswith(original_block)
    assert text == original_block + "# 0din\n\nNew body.\n"


@pytest.mark.asyncio
async def test_vault_write_body_only_preserves_malformed_frontmatter(
    client,
    http_config,
):
    """Malformed YAML must survive a body write untouched.

    parse_frontmatter returns ({}, body) on YAMLError, so reserializing via
    serialize_frontmatter would silently delete the block entirely.
    """
    path = http_config.vault_agent_pages_dir / "Broken.md"
    original_block = "---\nthis: is: not: valid: yaml\n---\n"
    path.write_text(original_block + "Body.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Broken",
        json={"content": "New body.\n"},
    )
    assert resp.status_code == 200
    assert path.read_text() == original_block + "New body.\n"


@pytest.mark.asyncio
async def test_vault_write_body_only_preserves_key_order_and_comments(
    client,
    http_config,
):
    """Hand-authored formatting must survive a body write.

    yaml.dump defaults to sort_keys=True and drops comments, so this is what
    catches a regression back to reserializing on the body path.
    """
    path = http_config.vault_agent_pages_dir / "Hand.md"
    original_block = "---\n# why this matters\ntags:\n- zeta\nimportance: 0.4\n---\n"
    path.write_text(original_block + "Body.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Hand",
        json={"content": "Edited.\n"},
    )
    assert resp.status_code == 200
    assert path.read_text() == original_block + "Edited.\n"


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_merges(client, http_config):
    path = http_config.vault_agent_pages_dir / "Patch.md"
    path.write_text("---\nimportance: 0.4\ntags:\n- keep\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Patch",
        json={"frontmatter": {"summary": "A summary."}},
    )
    assert resp.status_code == 200
    assert resp.json()["frontmatter"]["summary"] == "A summary."
    assert resp.json()["frontmatter_raw"] == "importance: 0.4\nsummary: A summary.\ntags:\n- keep"

    from decafclaw.frontmatter import parse_frontmatter

    meta, body = parse_frontmatter(path.read_text())
    assert meta == {
        "importance": 0.4,
        "tags": ["keep"],
        "summary": "A summary.",
    }
    assert body == "Body.\n"


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_coerces(client, http_config):
    """importance 1.7 -> 1.0 proves merge_frontmatter is really in the path."""
    path = http_config.vault_agent_pages_dir / "Coerce.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Coerce",
        json={"frontmatter": {"importance": 1.7, "tags": "solo"}},
    )
    assert resp.status_code == 200
    data = resp.json()["frontmatter"]
    assert data["importance"] == 1.0
    assert data["tags"] == ["solo"]


@pytest.mark.asyncio
async def test_vault_write_frontmatter_null_removes_key(client, http_config):
    """A patch cannot delete by omission, so null means remove.

    merge_frontmatter would otherwise write a literal `tags: null`.
    """
    path = http_config.vault_agent_pages_dir / "Del.md"
    path.write_text("---\nimportance: 0.4\ntags:\n- gone\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Del",
        json={"frontmatter": {"tags": None}},
    )
    assert resp.status_code == 200
    assert "tags" not in resp.json()["frontmatter"]
    text = path.read_text()
    assert "tags" not in text
    assert "null" not in text
    assert "importance: 0.4" in text


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_leaves_body_alone(
    client,
    http_config,
):
    path = http_config.vault_agent_pages_dir / "BodySafe.md"
    path.write_text("---\nimportance: 0.4\n---\n# Head\n\nExact body.\n")
    resp = await client.put(
        "/api/vault/agent/pages/BodySafe",
        json={"frontmatter": {"summary": "S"}},
    )
    assert resp.status_code == 200
    assert path.read_text().endswith("# Head\n\nExact body.\n")


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_on_malformed_is_rejected(
    client,
    http_config,
):
    """Merging into an unparseable block would silently discard it."""
    path = http_config.vault_agent_pages_dir / "BadPatch.md"
    original = "---\nthis: is: not: valid\n---\nBody.\n"
    path.write_text(original)

    resp = await client.put(
        "/api/vault/agent/pages/BadPatch",
        json={"frontmatter": {"summary": "S"}},
    )
    assert resp.status_code == 400
    assert "malformed" in resp.json()["error"]
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_write_frontmatter_and_body_one_write(client, http_config):
    path = http_config.vault_agent_pages_dir / "Both.md"
    path.write_text("---\nimportance: 0.4\n---\nOld.\n")
    resp = await client.put(
        "/api/vault/agent/pages/Both",
        json={"frontmatter": {"summary": "S"}, "body": "New.\n"},
    )
    assert resp.status_code == 200
    text = path.read_text()
    assert "summary: S" in text
    assert text.endswith("New.\n")


@pytest.mark.asyncio
async def test_vault_write_frontmatter_stale_modified_conflicts(
    client,
    http_config,
):
    """A merge against a stale read would resurrect a just-deleted key."""
    path = http_config.vault_agent_pages_dir / "Stale.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")
    resp = await client.put(
        "/api/vault/agent/pages/Stale",
        json={"frontmatter": {"summary": "S"}, "modified": 1.0},
    )
    assert resp.status_code == 409
    data = resp.json()
    assert data["error"] == "conflict"
    # Unified conflict payload: the server's current mtime under `modified`.
    assert data["modified"] == pytest.approx(path.stat().st_mtime)


@pytest.mark.asyncio
async def test_vault_write_requires_a_payload(client, http_config):
    resp = await client.put("/api/vault/agent/pages/Nothing", json={})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_vault_write_path_traversal(client):
    resp = await client.put(
        "/api/vault/../../../etc/passwd",
        json={"content": "hack"},
    )
    # Starlette normalizes the path, so this may be 400 or 404 — either way, not 200
    assert resp.status_code != 200


@pytest.mark.asyncio
async def test_vault_write_malformed_json_returns_400(client):
    """A body that is not valid JSON must be a clean 400, not an unhandled 500."""
    resp = await client.put(
        "/api/vault/agent/pages/BadJson",
        content=b"{not valid json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert "invalid JSON body" in resp.json()["error"]


# -- vault_create --------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_create_page(client, http_config):
    resp = await client.post(
        "/api/vault",
        json={"name": "agent/pages/Created"},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    path = http_config.vault_agent_pages_dir / "Created.md"
    assert path.exists()


@pytest.mark.asyncio
async def test_vault_create_duplicate(client, http_config):
    (http_config.vault_agent_pages_dir / "Dupe.md").write_text("exists")
    resp = await client.post(
        "/api/vault",
        json={"name": "agent/pages/Dupe"},
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_vault_create_allows_dots_in_name(client, http_config):
    """A name that merely *contains* `..` is an ordinary file, not a hop.

    Regression: the old substring check `".." in name` rejected `foo..bar`,
    which resolves to a plain file inside the vault rather than a parent
    directory. It must be accepted and written.
    """
    resp = await client.post(
        "/api/vault",
        json={"name": "agent/pages/foo..bar"},
    )
    assert resp.status_code == 200
    path = http_config.vault_agent_pages_dir / "foo..bar.md"
    assert path.exists()


@pytest.mark.asyncio
async def test_vault_create_rejects_traversal(client):
    """A real `..` component is still refused."""
    resp = await client.post(
        "/api/vault",
        json={"name": "../evil"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_vault_create_rejects_absolute(client):
    """An absolute path is still refused."""
    resp = await client.post(
        "/api/vault",
        json={"name": "/etc/passwd"},
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_vault_create_malformed_json_returns_400(client):
    """A body that is not valid JSON must be a clean 400, not an unhandled 500."""
    resp = await client.post(
        "/api/vault",
        content=b"{not valid json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert "invalid JSON body" in resp.json()["error"]


# -- vault_rename --------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_rename_page(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "OldName.md").write_text("# Old")
    resp = await client.put(
        "/api/vault/agent/pages/OldName",
        json={"rename_to": "agent/pages/NewName"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["path"] == "agent/pages/NewName"
    assert not (pages_dir / "OldName.md").exists()
    assert (pages_dir / "NewName.md").exists()


@pytest.mark.asyncio
async def test_vault_rename_to_new_folder(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "MovMe.md").write_text("# Move me")
    resp = await client.put(
        "/api/vault/agent/pages/MovMe",
        json={"rename_to": "agent/subfolder/MovMe"},
    )
    assert resp.status_code == 200
    vault = http_config.vault_root
    assert (vault / "agent" / "subfolder" / "MovMe.md").exists()
    assert not (pages_dir / "MovMe.md").exists()


@pytest.mark.asyncio
async def test_vault_rename_conflict(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "A.md").write_text("# A")
    (pages_dir / "B.md").write_text("# B")
    resp = await client.put(
        "/api/vault/agent/pages/A",
        json={"rename_to": "agent/pages/B"},
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_vault_rename_not_found(client):
    resp = await client.put(
        "/api/vault/agent/pages/NonExistent",
        json={"rename_to": "agent/pages/Whatever"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_vault_rename_traversal(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Safe.md").write_text("# Safe")
    resp = await client.put(
        "/api/vault/agent/pages/Safe",
        json={"rename_to": "../../../etc/passwd"},
    )
    assert resp.status_code == 400


# -- vault_create_folder -------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_create_folder(client, http_config):
    resp = await client.post(
        "/api/vault/folders",
        json={"folder": "agent/pages/newfolder"},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert (http_config.vault_root / "agent" / "pages" / "newfolder").is_dir()


@pytest.mark.asyncio
async def test_vault_create_folder_duplicate(client, http_config):
    (http_config.vault_root / "agent" / "pages" / "existing").mkdir(parents=True)
    resp = await client.post(
        "/api/vault/folders",
        json={"folder": "agent/pages/existing"},
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_vault_create_folder_malformed_json_returns_400(client):
    """A body that is not valid JSON must be a clean 400, not an unhandled 500."""
    resp = await client.post(
        "/api/vault/folders",
        content=b"{not valid json",
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert "invalid JSON body" in resp.json()["error"]


# -- vault_delete --------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_delete_page(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "ToDelete.md").write_text("# Delete me")
    resp = await client.delete("/api/vault/agent/pages/ToDelete")
    assert resp.status_code == 200
    assert not (pages_dir / "ToDelete.md").exists()


@pytest.mark.asyncio
async def test_vault_delete_not_found(client):
    resp = await client.delete("/api/vault/agent/pages/NonExistent")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_vault_delete_cleans_empty_dirs(client, http_config):
    vault = http_config.vault_root
    sub = vault / "agent" / "temp" / "deep"
    sub.mkdir(parents=True)
    (sub / "Only.md").write_text("# Only page")
    resp = await client.delete("/api/vault/agent/temp/deep/Only")
    assert resp.status_code == 200
    # Both temp/ and temp/deep/ should be cleaned up
    assert not (vault / "agent" / "temp").exists()


# -- vault_recent --------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_recent_empty(client):
    resp = await client.get("/api/vault/recent")
    assert resp.status_code == 200
    assert resp.json()["pages"] == []


@pytest.mark.asyncio
async def test_vault_recent_sorted_by_mtime(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    pages_dir.mkdir(parents=True, exist_ok=True)
    old_page = pages_dir / "Old.md"
    new_page = pages_dir / "New.md"
    old_page.write_text("# Old")
    new_page.write_text("# New")
    os.utime(old_page, (1_700_000_000, 1_700_000_000))
    os.utime(new_page, (1_700_000_100, 1_700_000_100))

    resp = await client.get("/api/vault/recent")
    assert resp.status_code == 200
    pages = resp.json()["pages"]
    assert len(pages) >= 2
    titles = [p["title"] for p in pages]
    assert titles.index("New") < titles.index("Old")


@pytest.mark.asyncio
async def test_vault_recent_respects_limit(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    pages_dir.mkdir(parents=True, exist_ok=True)
    for i in range(5):
        (pages_dir / f"Page{i}.md").write_text(f"# Page {i}")

    resp = await client.get("/api/vault/recent?limit=2")
    assert resp.status_code == 200
    assert len(resp.json()["pages"]) == 2


@pytest.mark.asyncio
async def test_vault_recent_includes_subfolders(client, http_config):
    sub = http_config.vault_agent_pages_dir / "people"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "Deep.md").write_text("# Deep")

    resp = await client.get("/api/vault/recent")
    pages = resp.json()["pages"]
    deep = [p for p in pages if p["title"] == "Deep"]
    assert len(deep) == 1
    assert "people" in deep[0]["folder"]


@pytest.mark.asyncio
async def test_vault_recent_excludes_user_pages(client, http_config):
    """Pages outside the agent dir should not appear in recent changes."""
    vault = http_config.vault_root
    (vault / "UserNote.md").write_text("# My personal note")
    pages_dir = http_config.vault_agent_pages_dir
    pages_dir.mkdir(parents=True, exist_ok=True)
    (pages_dir / "AgentPage.md").write_text("# Agent page")

    resp = await client.get("/api/vault/recent")
    pages = resp.json()["pages"]
    titles = [p["title"] for p in pages]
    assert "AgentPage" in titles
    assert "UserNote" not in titles


# -- vault_tags ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_vault_tags_empty(client):
    resp = await client.get("/api/vault/tags")
    assert resp.status_code == 200
    assert resp.json()["tags"] == []


@pytest.mark.asyncio
async def test_vault_tags_sorted_by_count_desc(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Rust.md").write_text("---\ntags: [Rust]\n---\nabout rust")
    (pages_dir / "Async.md").write_text("body mentions #Rust and #async")

    resp = await client.get("/api/vault/tags")
    assert resp.status_code == 200
    data = resp.json()
    assert data["tags"] == [
        {
            "tag": "Rust",
            "count": 2,
            "pages": ["agent/pages/Async.md", "agent/pages/Rust.md"],
        },
        {"tag": "async", "count": 1, "pages": ["agent/pages/Async.md"]},
    ]


@pytest.mark.asyncio
async def test_vault_list_includes_summary(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "WithFm.md").write_text("---\nsummary: A short summary.\n---\n# Body\n")
    (pages_dir / "NoFm.md").write_text("# Body only\n")
    resp = await client.get("/api/vault?folder=agent/pages")
    assert resp.status_code == 200
    pages = {p["title"]: p for p in resp.json()["pages"]}
    assert pages["WithFm"]["summary"] == "A short summary."
    assert pages["NoFm"]["summary"] == ""


@pytest.mark.asyncio
async def test_vault_list_summary_survives_malformed_frontmatter(
    client,
    http_config,
):
    """A broken page must not break the whole listing."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Bad.md").write_text("---\nthis: is: not: valid\n---\nBody.\n")
    resp = await client.get("/api/vault?folder=agent/pages")
    assert resp.status_code == 200
    pages = {p["title"]: p for p in resp.json()["pages"]}
    assert pages["Bad"]["summary"] == ""


@pytest.mark.asyncio
async def test_vault_list_summary_survives_undecodable_page(client, http_config):
    """Invalid UTF-8 raises UnicodeDecodeError, not OSError — catch both."""
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Binary.md").write_bytes(b"---\nsummary: x\n---\n\xff\xfe\n")
    resp = await client.get("/api/vault?folder=agent/pages")
    assert resp.status_code == 200
    pages = {p["title"]: p for p in resp.json()["pages"]}
    assert pages["Binary"]["summary"] == ""


@pytest.mark.asyncio
async def test_vault_recent_includes_summary(client, http_config):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "Recent.md").write_text("---\nsummary: Recent one.\n---\nB\n")
    resp = await client.get("/api/vault/recent")
    assert resp.status_code == 200
    pages = {p["title"]: p for p in resp.json()["pages"]}
    assert pages["Recent"]["summary"] == "Recent one."


# -- vault_changed event publishing -------------------------------------------
#
# These tests verify the REST handlers publish `vault_changed` events on the
# success path so the WebSocket forwarder can broadcast them to clients.


def _vault_changed_events(bus) -> list[dict]:
    """Subscribe a list-collector to `bus` and return the list.

    Use BEFORE issuing the request so events emitted during the call land
    in the returned list.
    """
    captured: list[dict] = []

    async def _capture(event: dict) -> None:
        if event.get("type") == "vault_changed":
            captured.append(event)

    bus.subscribe(_capture)
    return captured


@pytest.mark.asyncio
async def test_rest_vault_create_publishes_vault_changed(client, bus):
    events = _vault_changed_events(bus)
    resp = await client.post(
        "/api/vault",
        json={"name": "agent/pages/EventCreate"},
    )
    assert resp.status_code == 200
    assert len(events) == 1
    assert events[0]["kind"] == "create"
    assert events[0]["path"] == "agent/pages/EventCreate.md"


@pytest.mark.asyncio
async def test_rest_vault_create_folder_publishes_vault_changed(client, bus):
    events = _vault_changed_events(bus)
    resp = await client.post(
        "/api/vault/folders",
        json={"folder": "agent/pages/event-folder"},
    )
    assert resp.status_code == 200
    assert len(events) == 1
    assert events[0]["kind"] == "create"
    assert events[0]["path"] == "agent/pages/event-folder"


@pytest.mark.asyncio
async def test_rest_vault_write_new_page_publishes_create(client, bus):
    events = _vault_changed_events(bus)
    resp = await client.put(
        "/api/vault/agent/pages/EventWrite",
        json={"content": "# New"},
    )
    assert resp.status_code == 200
    assert len(events) == 1
    assert events[0]["kind"] == "create"
    assert events[0]["path"] == "agent/pages/EventWrite.md"


@pytest.mark.asyncio
async def test_rest_vault_write_existing_page_publishes_update(
    client,
    http_config,
    bus,
):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "EventUpdate.md").write_text("# Old")
    events = _vault_changed_events(bus)
    resp = await client.put(
        "/api/vault/agent/pages/EventUpdate",
        json={"content": "# New"},
    )
    assert resp.status_code == 200
    assert len(events) == 1
    assert events[0]["kind"] == "update"
    assert events[0]["path"] == "agent/pages/EventUpdate.md"


@pytest.mark.asyncio
async def test_rest_vault_rename_publishes_vault_changed(
    client,
    http_config,
    bus,
):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "RenameMe.md").write_text("# Old")
    events = _vault_changed_events(bus)
    resp = await client.put(
        "/api/vault/agent/pages/RenameMe",
        json={"rename_to": "agent/pages/Renamed"},
    )
    assert resp.status_code == 200
    # Only the rename publish should fire — the write branch is bypassed.
    assert len(events) == 1
    assert events[0]["kind"] == "rename"
    assert events[0]["path"] == "agent/pages/Renamed.md"


@pytest.mark.asyncio
async def test_rest_vault_delete_publishes_vault_changed(
    client,
    http_config,
    bus,
):
    pages_dir = http_config.vault_agent_pages_dir
    (pages_dir / "DeleteMe.md").write_text("# Bye")
    events = _vault_changed_events(bus)
    resp = await client.delete("/api/vault/agent/pages/DeleteMe")
    assert resp.status_code == 200
    assert len(events) == 1
    assert events[0]["kind"] == "delete"
    assert events[0]["path"] == "agent/pages/DeleteMe.md"


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_replaces(client, http_config):
    """Replace, not merge: a key absent from the submission is gone.

    This is the test that distinguishes the two paths — it fails if the raw
    field is wired to merge_frontmatter.
    """
    path = http_config.vault_agent_pages_dir / "Raw.md"
    path.write_text("---\nimportance: 0.4\ntags:\n- gone\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/Raw",
        json={"frontmatter_raw": "summary: Only this.\n"},
    )
    assert resp.status_code == 200
    assert resp.json()["frontmatter"] == {"summary": "Only this."}
    text = path.read_text()
    assert "tags" not in text
    assert "importance" not in text
    assert text.endswith("Body.\n")


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_preserves_user_text(
    client,
    http_config,
):
    """Stored verbatim, so hand-written comments and key order survive."""
    path = http_config.vault_agent_pages_dir / "RawVerbatim.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/RawVerbatim",
        json={"frontmatter_raw": "# a note\nzeta: 1\nalpha: 2\n"},
    )
    assert resp.status_code == 200
    assert path.read_text() == ("---\n# a note\nzeta: 1\nalpha: 2\n---\nBody.\n")


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_empty_removes_block(
    client,
    http_config,
):
    path = http_config.vault_agent_pages_dir / "RawEmpty.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")
    resp = await client.put(
        "/api/vault/agent/pages/RawEmpty",
        json={"frontmatter_raw": "   \n"},
    )
    assert resp.status_code == 200
    assert path.read_text() == "Body.\n"
    assert resp.json()["frontmatter"] == {}


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_emptying_removes_block(
    client,
    http_config,
):
    """Nulling every key drops the block entirely, not `{}` or bare delimiters.

    _dump_frontmatter returns None for an empty dict and join_frontmatter then
    omits the delimiters. Asserted so the behavior is intentional rather than
    incidental.
    """
    path = http_config.vault_agent_pages_dir / "PatchEmpty.md"
    path.write_text("---\nimportance: 0.4\ntags:\n- a\n---\nBody.\n")
    resp = await client.put(
        "/api/vault/agent/pages/PatchEmpty",
        json={"frontmatter": {"importance": None, "tags": None}},
    )
    assert resp.status_code == 200
    assert resp.json()["frontmatter"] == {}
    assert resp.json()["frontmatter_raw"] == ""
    assert path.read_text() == "Body.\n"


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_malformed_is_rejected(
    client,
    http_config,
):
    path = http_config.vault_agent_pages_dir / "RawBad.md"
    original = "---\nimportance: 0.4\n---\nBody.\n"
    path.write_text(original)
    resp = await client.put(
        "/api/vault/agent/pages/RawBad",
        json={"frontmatter_raw": "this: is: not: valid\n"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_non_mapping_is_rejected(
    client,
    http_config,
):
    path = http_config.vault_agent_pages_dir / "RawList.md"
    original = "---\nimportance: 0.4\n---\nBody.\n"
    path.write_text(original)
    resp = await client.put(
        "/api/vault/agent/pages/RawList",
        json={"frontmatter_raw": "- just\n- a list\n"},
    )
    assert resp.status_code == 400
    assert "mapping" in resp.json()["error"]
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_with_delimiter_is_rejected(
    client,
    http_config,
):
    """A bare `---` line inside the block would split the file in two."""
    path = http_config.vault_agent_pages_dir / "RawDelim.md"
    original = "---\nimportance: 0.4\n---\nBody.\n"
    path.write_text(original)
    resp = await client.put(
        "/api/vault/agent/pages/RawDelim",
        json={"frontmatter_raw": "a: 1\n---\nb: 2\n"},
    )
    assert resp.status_code == 400
    assert "---" in resp.json()["error"]
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_write_frontmatter_both_shapes_rejected(
    client,
    http_config,
):
    """Patch and replace cannot be reconciled in one write."""
    path = http_config.vault_agent_pages_dir / "RawBoth.md"
    original = "---\nimportance: 0.4\n---\nBody.\n"
    path.write_text(original)
    resp = await client.put(
        "/api/vault/agent/pages/RawBoth",
        json={"frontmatter": {"summary": "S"}, "frontmatter_raw": "a: 1\n"},
    )
    assert resp.status_code == 400
    assert "mutually exclusive" in resp.json()["error"]
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_write_empty_payload_names_every_accepted_key(
    client,
    http_config,
):
    """A payload with no writable key must name all three shapes, not just body."""
    path = http_config.vault_agent_pages_dir / "Empty.md"
    original = "---\nimportance: 0.4\n---\nBody.\n"
    path.write_text(original)
    resp = await client.put("/api/vault/agent/pages/Empty", json={})
    assert resp.status_code == 400
    error = resp.json()["error"]
    for key in ("body", "content", "frontmatter", "frontmatter_raw"):
        assert key in error, f"400 message does not mention {key!r}: {error!r}"
    assert path.read_text() == original


@pytest.mark.asyncio
async def test_vault_rename_rejects_combined_write_payloads(client, http_config):
    """Every write key must collide with rename_to, not just `content`.

    A payload the endpoint accepts but silently discards is worse than a 400.
    """
    path = http_config.vault_agent_pages_dir / "Combo.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")
    for key, value in [
        ("content", "x"),
        ("body", "x"),
        ("frontmatter", {"summary": "s"}),
        ("frontmatter_raw", "a: 1\n"),
    ]:
        resp = await client.put(
            "/api/vault/agent/pages/Combo",
            json={"rename_to": "agent/pages/Renamed", key: value},
        )
        assert resp.status_code == 400, f"{key} did not collide with rename_to"
        assert key in resp.json()["error"]
    assert path.exists(), "no rename should have happened"


@pytest.mark.asyncio
async def test_vault_write_patch_preserves_pre_existing_bare_key(
    client,
    http_config,
):
    """A typed patch must only delete the keys *it* nulled.

    A bare `aliases:` (very common in Obsidian, and what any empty scalar
    parses to) reads back as `{"aliases": None}`. Stripping every null from
    the merged dict would delete it on any unrelated patch — the user drags
    the importance slider and silently loses their aliases.
    """
    path = http_config.vault_agent_pages_dir / "BareKey.md"
    path.write_text(
        "---\nimportance: 0.4\naliases:\nsummary: S\n---\nBody.\n",
    )

    resp = await client.put(
        "/api/vault/agent/pages/BareKey",
        json={"frontmatter": {"importance": 0.7}},
    )
    assert resp.status_code == 200
    assert "aliases" in resp.json()["frontmatter"]
    text = path.read_text()
    assert "aliases" in text
    assert "importance: 0.7" in text
    assert "summary: S" in text


@pytest.mark.asyncio
async def test_vault_write_frontmatter_raw_allows_indented_delimiter(
    client,
    http_config,
):
    """Only a column-0 `---` terminates the block, so an indented one is fine.

    PyYAML emits exactly this when folding a multi-line value, so the typed
    path can produce a block the raw editor used to refuse to save back.
    """
    path = http_config.vault_agent_pages_dir / "RawIndented.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")

    resp = await client.put(
        "/api/vault/agent/pages/RawIndented",
        json={"frontmatter_raw": "summary: |\n  line one\n  ---\n  line two\n"},
    )
    assert resp.status_code == 200
    # The stored block is `fm_raw.strip("\n")`, so the literal scalar loses
    # its trailing newline — the `---` line surviving intact is the point.
    assert resp.json()["frontmatter"]["summary"] == "line one\n---\nline two"
    # The indented `---` must not have split the file on the way back out.
    assert path.read_text().endswith("Body.\n")
    get_resp = await client.get("/api/vault/agent/pages/RawIndented")
    assert get_resp.json()["body"] == "Body.\n"
    assert get_resp.json()["frontmatter"]["summary"] == "line one\n---\nline two"


@pytest.mark.asyncio
async def test_vault_write_body_only_reports_frontmatter_error(
    client,
    http_config,
):
    """A body write over malformed YAML succeeds by splicing it back verbatim.

    That leaves `frontmatter: {}` with an unparseable block on disk, so the
    response has to say so — otherwise `{}` is ambiguous between "empty" and
    "we couldn't read it".
    """
    path = http_config.vault_agent_pages_dir / "BodyOverBad.md"
    path.write_text("---\nthis: is: not: valid\n---\nOld.\n")

    resp = await client.put(
        "/api/vault/agent/pages/BodyOverBad",
        json={"body": "New.\n"},
    )
    assert resp.status_code == 200
    assert resp.json()["frontmatter"] == {}
    assert resp.json()["frontmatter_error"]
    assert path.read_text() == "---\nthis: is: not: valid\n---\nNew.\n"


@pytest.mark.asyncio
async def test_vault_write_frontmatter_patch_reports_no_error(client, http_config):
    """The metadata paths validate first, so they never leave a parse error."""
    path = http_config.vault_agent_pages_dir / "PatchNoErr.md"
    path.write_text("---\nimportance: 0.4\n---\nBody.\n")
    resp = await client.put(
        "/api/vault/agent/pages/PatchNoErr",
        json={"frontmatter": {"summary": "S"}},
    )
    assert resp.status_code == 200
    assert resp.json()["frontmatter_error"] == ""


@pytest.mark.asyncio
async def test_vault_write_bad_body_type_names_the_field_sent(
    client,
    http_config,
):
    """`content` is an alias for `body`; the error must name what was sent."""
    resp = await client.put(
        "/api/vault/agent/pages/BadType",
        json={"content": 123},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "content must be a string"

    resp = await client.put(
        "/api/vault/agent/pages/BadType",
        json={"body": 123},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "body must be a string"


def test_resolve_frontmatter_helper():
    from decafclaw.web.vault_routes import _resolve_frontmatter

    # 1. No changes (neither fm_raw nor fm_patch provided)
    new_raw, err = _resolve_frontmatter("title: Test", {"title": "Test"}, None, None, None)
    assert new_raw == "title: Test"
    assert err is None

    # 2. Raw frontmatter replacement (verbatim storage)
    new_raw, err = _resolve_frontmatter("title: Test", {"title": "Test"}, None, "title: New\n# comment\n", None)
    assert new_raw == "title: New\n# comment"
    assert err is None

    # 3. Raw frontmatter containing column-0 '---' error
    new_raw, err = _resolve_frontmatter("title: Test", {"title": "Test"}, None, "title: Test\n---\n", None)
    assert new_raw is None
    assert err["status_code"] == 400
    assert "---" in err["error"]

    # 4. Raw frontmatter with non-mapping YAML error
    new_raw, err = _resolve_frontmatter("title: Test", {"title": "Test"}, None, "- item1\n- item2", None)
    assert new_raw is None
    assert err["status_code"] == 400
    assert "mapping" in err["error"]

    # 5. Patch update with existing metadata
    new_raw, err = _resolve_frontmatter(
        "title: Test\nimportance: 0.5", {"title": "Test", "importance": 0.5}, None, None, {"importance": 0.8}
    )
    assert new_raw is not None
    assert "importance: 0.8" in new_raw
    assert err is None

    # 6. Patch explicit-null deletion
    new_raw, err = _resolve_frontmatter(
        "title: Test\nimportance: 0.5", {"title": "Test", "importance": 0.5}, None, None, {"importance": None}
    )
    assert new_raw is not None
    assert "importance" not in new_raw
    assert err is None

    # 7. Patch with malformed existing frontmatter error (fm_error present)
    new_raw, err = _resolve_frontmatter(None, {}, "invalid yaml syntax", None, {"title": "New"})
    assert new_raw is None
    assert err["status_code"] == 400
    assert "malformed" in err["error"]


# -- validate_vault_page_name --------------------------------------------------
#
# Direct unit tests of the shared traversal validator. These pin the contract:
# a real `..` component or an absolute path is rejected with one canonical
# message, while names that merely *contain* the `..` substring are allowed.


def test_validate_vault_page_name_accepts_ordinary_names():
    from decafclaw.web.vault_routes import validate_vault_page_name

    assert validate_vault_page_name("agent/pages/Normal") is None
    # Contains `..` as a substring but not as a path component — allowed.
    assert validate_vault_page_name("foo..bar") is None
    # Three dots is an ordinary name, not a traversal step.
    assert validate_vault_page_name("...") is None


def test_validate_vault_page_name_rejects_traversal():
    from decafclaw.web.vault_routes import validate_vault_page_name

    # Every unsafe shape returns the same canonical message.
    assert validate_vault_page_name("../evil") == "invalid vault page name"
    assert validate_vault_page_name("a/../b") == "invalid vault page name"
    assert validate_vault_page_name("..") == "invalid vault page name"


def test_validate_vault_page_name_rejects_absolute():
    from decafclaw.web.vault_routes import validate_vault_page_name

    assert validate_vault_page_name("/etc/passwd") == "invalid vault page name"


def test_validate_vault_page_name_rejects_empty():
    from decafclaw.web.vault_routes import validate_vault_page_name

    assert validate_vault_page_name("") == "invalid vault page name"


# -- vault_search (#2021) ------------------------------------------------------


def _index_vault_page(config, rel_path: str, body: str, source_type: str = "page") -> None:
    """Write a page and put it in the existing FTS/dense index."""
    from decafclaw import embeddings

    page = config.vault_root / rel_path
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(body, encoding="utf-8")
    embeddings.index_entry_sync(
        config,
        rel_path,
        body,
        [0.0] * config.embedding.dimensions,
        source_type=source_type,
    )


@pytest.mark.asyncio
async def test_vault_search_returns_indexed_content(client, http_config):
    _index_vault_page(http_config, "agent/pages/Routing.md", "Homelab edge routing uses Caddy.")
    _index_vault_page(http_config, "agent/pages/Other.md", "Unrelated notes about lunch.")

    resp = await client.get("/api/vault/search?q=caddy")
    assert resp.status_code == 200
    data = resp.json()
    assert data["complete"] is True
    assert [r["path"] for r in data["results"]] == ["agent/pages/Routing"]
    result = data["results"][0]
    assert result["title"] == "Routing"
    assert result["source_type"] == "page"
    assert "Caddy" in result["snippet"]


@pytest.mark.asyncio
async def test_vault_search_blank_query_returns_nothing(client, http_config):
    _index_vault_page(http_config, "agent/pages/Routing.md", "Homelab edge routing uses Caddy.")

    for query in ("", "   "):
        resp = await client.get("/api/vault/search", params={"q": query})
        assert resp.status_code == 200
        assert resp.json() == {"results": [], "complete": True}


@pytest.mark.asyncio
async def test_vault_search_limit_is_clamped(client, http_config, monkeypatch):
    from unittest.mock import AsyncMock

    _index_vault_page(http_config, "agent/pages/Routing.md", "Homelab edge routing uses Caddy.")
    hits = [
        {
            "file_path": "agent/pages/Routing.md",
            "entry_text": "Homelab edge routing uses Caddy.",
            "source_type": "page",
            "rrf_score_normalized": 0.9,
        }
        for _ in range(60)
    ]
    search = AsyncMock(return_value=hits)
    monkeypatch.setattr("decafclaw.memory_context.search_vault_content", search)

    resp = await client.get("/api/vault/search?q=caddy&limit=999")
    assert resp.status_code == 200
    data = resp.json()
    assert search.await_args.kwargs["limit"] == 51  # 50 cap + the truncation probe
    assert len(data["results"]) == 50
    assert data["complete"] is False


@pytest.mark.asyncio
async def test_vault_search_source_type_filters(client, http_config):
    _index_vault_page(http_config, "agent/pages/Routing.md", "Caddy routing notes.", "page")
    _index_vault_page(http_config, "agent/journal/2026-01-01.md", "Caddy routing journal.", "journal")

    resp = await client.get("/api/vault/search", params={"q": "caddy", "source_type": "journal"})
    assert resp.status_code == 200
    data = resp.json()
    assert [r["path"] for r in data["results"]] == ["agent/journal/2026-01-01"]
    assert all(r["source_type"] == "journal" for r in data["results"])


@pytest.mark.asyncio
async def test_vault_search_requires_auth(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/vault/search?q=caddy")
        assert resp.status_code == 401
        assert resp.json() == {"error": "not authenticated"}
