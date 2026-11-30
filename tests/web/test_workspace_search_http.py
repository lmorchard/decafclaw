"""Tests for the workspace path-search endpoint (#2021).

The workspace index stores relative paths only — no content index exists. These
tests pin both the substring matching and that documented limitation: a term
that appears only inside a file must return no results.
"""

from pathlib import Path

import pytest


def _stub_index(monkeypatch, paths: list[str]) -> None:
    async def _files(_config):
        return list(paths)

    monkeypatch.setattr("decafclaw.workspace_index.get_workspace_files", _files)


@pytest.mark.asyncio
async def test_workspace_search_matches_path_substring(client, http_config, monkeypatch):
    workspace: Path = http_config.workspace_path
    (workspace / "docs").mkdir()
    (workspace / "docs" / "api-notes.md").write_text("release checklist")
    (workspace / "other.txt").write_text("unrelated")
    _stub_index(monkeypatch, ["docs/api-notes.md", "other.txt"])

    resp = await client.get("/api/workspace/search?q=API-NOTES")
    assert resp.status_code == 200
    data = resp.json()
    assert data["complete"] is True
    assert [r["path"] for r in data["results"]] == ["docs/api-notes.md"]
    entry = data["results"][0]
    assert entry["name"] == "api-notes.md"
    assert entry["kind"] == "text"
    assert entry["secret"] is False


@pytest.mark.asyncio
async def test_workspace_search_matches_folder_segment(client, http_config, monkeypatch):
    workspace: Path = http_config.workspace_path
    (workspace / "docs").mkdir()
    (workspace / "docs" / "api-notes.md").write_text("release checklist")
    _stub_index(monkeypatch, ["docs/api-notes.md"])

    resp = await client.get("/api/workspace/search?q=docs")
    assert resp.status_code == 200
    assert [r["path"] for r in resp.json()["results"]] == ["docs/api-notes.md"]


@pytest.mark.asyncio
async def test_workspace_search_does_not_search_contents(client, http_config, monkeypatch):
    """A term only inside a file is not found — the documented limitation."""
    workspace: Path = http_config.workspace_path
    (workspace / "notes.md").write_text("zebra crossing")
    _stub_index(monkeypatch, ["notes.md"])

    resp = await client.get("/api/workspace/search?q=zebra")
    assert resp.status_code == 200
    assert resp.json() == {"results": [], "complete": True}


@pytest.mark.asyncio
async def test_workspace_search_blank_query_returns_nothing(client, http_config, monkeypatch):
    workspace: Path = http_config.workspace_path
    (workspace / "notes.md").write_text("anything")
    _stub_index(monkeypatch, ["notes.md"])

    for query in ("", "   "):
        resp = await client.get("/api/workspace/search", params={"q": query})
        assert resp.status_code == 200
        assert resp.json() == {"results": [], "complete": True}


@pytest.mark.asyncio
async def test_workspace_search_limit_clamped_and_stable(client, http_config, monkeypatch):
    workspace: Path = http_config.workspace_path
    paths = [f"match/file-{i:02d}.txt" for i in range(60)]
    for rel in paths:
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text("x")
    # Feed the index out of order to prove the endpoint sorts its matches.
    _stub_index(monkeypatch, list(reversed(paths)))

    resp = await client.get("/api/workspace/search?q=match&limit=999")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["results"]) == 50
    assert data["complete"] is False
    returned = [r["path"] for r in data["results"]]
    assert returned == sorted(returned)
    assert returned[0] == "match/file-00.txt"


@pytest.mark.asyncio
async def test_workspace_search_requires_auth(app):
    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.get("/api/workspace/search?q=notes")
        assert resp.status_code == 401
        assert resp.json() == {"error": "not authenticated"}
