"""Committed prompt-surface snapshot guard (#2441).

The stock system prompt and active ``tools[]`` surface are rendered from a
hermetic temp agent home (no user ``USER.md``/``CUSTOM.md``, no MCP servers,
no network) and compared byte-for-byte against the fixtures committed under
``tests/fixtures/prompt_surface/``. Any change to prompt text, tool
descriptions, schemas, or the tool-context blocks must therefore show up in
review as an explicit fixture diff.

When this test fails, the finding names the changed section/tool and prints
the regeneration command; after reviewing a deliberate change, run::

    uv run python scripts/prompt_surface.py render

and commit the fixture diff.
"""

from pathlib import Path

import pytest

from decafclaw.testing import prompt_surface

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "prompt_surface"


@pytest.fixture
def surface(monkeypatch):
    # A registry left initialized by another test in this worker would leak
    # MCP tools into the snapshot; the stock surface has none.
    monkeypatch.setattr("decafclaw.mcp_client._registry", None)
    return prompt_surface.build_stock_surface()


def test_prompt_surface_matches_committed_fixture(surface):
    findings = prompt_surface.compare_surface(
        prompt_surface.load_committed(FIXTURE_DIR),
        prompt_surface.render_artifacts(surface),
    )
    if findings:
        pytest.fail("Prompt-surface drift detected:\n" + "\n".join(findings))


def test_stock_surface_render_is_deterministic(monkeypatch):
    """Two hermetic renders in one process must agree byte-for-byte.

    Catches accidental order/time/host dependence (unsorted discovery,
    per-run ids, wall-clock text) before it can churn the committed
    fixture on every regeneration.
    """
    monkeypatch.setattr("decafclaw.mcp_client._registry", None)
    first = prompt_surface.build_stock_surface()
    second = prompt_surface.build_stock_surface()
    assert prompt_surface.render_artifacts(first) == prompt_surface.render_artifacts(second)
