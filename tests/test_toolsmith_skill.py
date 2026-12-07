"""Tests for the toolsmith skill (#2156): discovery, frontmatter contract,
body rot-guard, and the toolsmith_scan catalog tool."""

import json
from pathlib import Path

import pytest

from decafclaw.media import ToolResult
from decafclaw.skills import validate_skill_md
from decafclaw.skills.toolsmith import tools

SKILL_MD = Path(__file__).resolve().parents[1] / "src" / "decafclaw" / "skills" / "toolsmith" / "SKILL.md"


def _write_tool(tools_dir: Path, filename: str, meta: dict, body: str = "", executable: bool = True) -> Path:
    """Create a catalog-candidate script with toolsmith-v1 header lines."""
    tools_dir.mkdir(parents=True, exist_ok=True)
    header = "#!/usr/bin/env python3\n" + "".join(f"# toolsmith-v1: {k}={v}\n" for k, v in meta.items())
    path = tools_dir / filename
    path.write_text(header + body)
    if executable:
        path.chmod(0o755)
    return path


def _scan(ctx, **kwargs):
    """Run toolsmith_scan and return (result, data) with data narrowed to a dict."""
    result = tools.tool_toolsmith_scan(ctx, **kwargs)
    assert isinstance(result, ToolResult)
    assert result.data is not None
    return result, result.data


# -- skill discovery & frontmatter contract --


def test_toolsmith_discovered_as_bundled_native_skill(config):
    from decafclaw.skills import discover_skills

    by_name = {s.name: s for s in discover_skills(config)}
    assert "toolsmith" in by_name, f"bundled toolsmith not discovered; got {sorted(by_name)}"
    ts = by_name["toolsmith"]
    assert ts.has_native_tools is True, "toolsmith must expose toolsmith_scan"
    assert ts.always_loaded is False, "toolsmith must stay lazy (not always-loaded)"
    assert ts.trust_tier == "bundled"
    assert ts.description.strip()
    assert ts.body.strip()


def test_toolsmith_frontmatter_contract():
    result = validate_skill_md(SKILL_MD)
    assert result.ok is True, result.first_failure
    meta = result.meta
    assert meta["name"] == "toolsmith"
    assert meta["user-invocable"] is True
    # The description is the activation trigger: it must name the pattern and
    # the search-before-writing rule.
    desc = meta["description"].lower()
    assert "third time automate" in desc
    assert "catalog" in desc


def test_toolsmith_body_documents_contract():
    """Rot-guard: the load-bearing rules must stay in the skill prose."""
    body = validate_skill_md(SKILL_MD).body.lower()
    # Delegation workflow uses delegate_task with a structured brief.
    assert "delegate_task" in body
    assert "brief" in body
    # Authoring standards.
    assert "--dry-run" in body
    assert "--help" in body
    assert "toolsmith-v1:" in body
    assert "stderr" in body
    # Catalog location + search-first rule.
    assert "workspace/tools/" in body or "tools/" in body
    assert "toolsmith_scan" in body
    # Escalation ladder ends at a real skill.
    assert "skill-creator" in body


# -- toolsmith_scan: catalog generation --


def test_scan_catalogs_valid_tools_and_writes_catalog(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(
        tools_dir,
        "log-trawl",
        {"name": "log-trawl", "purpose": "Summarize error patterns in logs", "mutates": "false"},
        body="import argparse\n",
    )
    _write_tool(
        tools_dir,
        "fetch-jira",
        {"name": "fetch-jira", "purpose": "Fetch a Jira issue as JSON", "mutates": "false", "tags": "jira,api"},
        body="import argparse\n",
    )

    result, data = _scan(ctx)
    assert data["exists"] is True
    names = [t["name"] for t in data["tools"]]
    assert names == ["fetch-jira", "log-trawl"]  # sorted
    assert data["violations"] == []

    catalog_md = Path(data["catalog_md"])
    catalog_json = Path(data["catalog_json"])
    assert catalog_md.exists() and catalog_json.exists()
    md_text = catalog_md.read_text()
    assert "`log-trawl`" in md_text
    assert "`fetch-jira`" in md_text
    assert "do not edit by hand" in md_text

    payload = json.loads(catalog_json.read_text())
    assert payload["version"] == 1
    assert [t["name"] for t in payload["tools"]] == ["fetch-jira", "log-trawl"]
    assert payload["violations"] == []


def test_scan_missing_dir_is_friendly_not_an_error(ctx):
    result, data = _scan(ctx, path=str(ctx.config.workspace_path / "nope"))
    assert data["exists"] is False
    assert data["tools"] == []
    assert not result.text.startswith("[error")


def test_scan_skips_generated_catalog_files(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(
        tools_dir,
        "log-trawl",
        {"name": "log-trawl", "purpose": "Summarize errors"},
        body="import argparse\n",
    )
    # First scan writes CATALOG.md/catalog.json; a second scan must not
    # treat the generated files (which mention toolsmith-v1 in prose) as tools.
    first, data = _scan(ctx)
    assert len(data["tools"]) == 1
    second, data = _scan(ctx)
    assert len(data["tools"]) == 1


def test_scan_write_catalog_false_changes_nothing(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "log-trawl", {"name": "log-trawl", "purpose": "Summarize errors"}, body="import argparse\n")

    result, data = _scan(ctx, write_catalog=False)
    assert len(data["tools"]) == 1
    assert not (tools_dir / "CATALOG.md").exists()
    assert not (tools_dir / "catalog.json").exists()
    assert data["catalog_md"] is None


def test_scan_relative_path_resolves_under_workspace(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "log-trawl", {"name": "log-trawl", "purpose": "Summarize errors"}, body="import argparse\n")

    result, data = _scan(ctx, path="tools")
    assert data["exists"] is True
    assert data["scan_root"] == str(tools_dir)


def test_scan_absolute_path_outside_workspace(ctx, tmp_path):
    shared = tmp_path / "shared-tools"
    _write_tool(shared, "probe-api", {"name": "probe-api", "purpose": "Probe an API"}, body="import argparse\n")

    result, data = _scan(ctx, path=str(shared))
    assert data["exists"] is True
    assert [t["name"] for t in data["tools"]] == ["probe-api"]


def test_scan_recursive_subdirectories(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(
        tools_dir / "logs",
        "log-trawl",
        {"name": "log-trawl", "purpose": "Summarize errors"},
        body="import argparse\n",
    )

    result, data = _scan(ctx)
    assert [t["path"] for t in data["tools"]] == ["logs/log-trawl"]


# -- toolsmith_scan: contract violations --


def test_scan_missing_required_keys_is_violation(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "half-baked", {"purpose": "No name key"}, body="import argparse\n")

    result, data = _scan(ctx)
    assert data["tools"] == []
    problems = " ".join(v["problem"] for v in data["violations"])
    assert "name" in problems
    assert "half-baked" in result.text


def test_scan_duplicate_name_is_violation(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "a", {"name": "dup", "purpose": "First"}, body="import argparse\n")
    _write_tool(tools_dir, "b", {"name": "dup", "purpose": "Second"}, body="import argparse\n")

    result, data = _scan(ctx)
    assert len(data["tools"]) == 1
    assert data["tools"][0]["path"] == "a"
    problems = " ".join(v["problem"] for v in data["violations"])
    assert "duplicate" in problems.lower()


def test_scan_mutator_requires_dry_run(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(
        tools_dir,
        "cleanup",
        {"name": "cleanup", "purpose": "Delete stale files", "mutates": "true"},
        body="import argparse\n",
    )

    result, data = _scan(ctx)
    # Still cataloged (reality), but flagged.
    assert [t["name"] for t in data["tools"]] == ["cleanup"]
    assert data["tools"][0]["mutates"] is True
    problems = " ".join(v["problem"] for v in data["violations"])
    assert "--dry-run" in problems

    # Adding --dry-run support clears the violation.
    (tools_dir / "cleanup").write_text(
        "#!/usr/bin/env python3\n"
        "# toolsmith-v1: name=cleanup\n"
        "# toolsmith-v1: purpose=Delete stale files\n"
        "# toolsmith-v1: mutates=true\n"
        "import argparse\n"
        "parser = argparse.ArgumentParser()\n"
        'parser.add_argument("--dry-run", action="store_true")\n'
    )
    (tools_dir / "cleanup").chmod(0o755)
    result2, data = _scan(ctx)
    assert data["violations"] == []


def test_scan_missing_help_is_violation(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "quiet", {"name": "quiet", "purpose": "Does something"}, body="print('hi')\n")

    result, data = _scan(ctx)
    assert len(data["tools"]) == 1
    problems = " ".join(v["problem"] for v in data["violations"])
    assert "--help" in problems


def test_scan_non_executable_is_violation(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(
        tools_dir,
        "shy",
        {"name": "shy", "purpose": "Does something"},
        body="import argparse\n",
        executable=False,
    )

    result, data = _scan(ctx)
    assert len(data["tools"]) == 1
    problems = " ".join(v["problem"] for v in data["violations"])
    assert "executable" in problems.lower()


def test_scan_ignores_files_without_headers(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    tools_dir.mkdir(parents=True)
    (tools_dir / "notes.md").write_text("# just notes\n")
    (tools_dir / "script.py").write_text("print('no metadata here')\n")

    result, data = _scan(ctx)
    assert data["tools"] == []
    assert data["violations"] == []


def test_scan_key_value_separator_alternative(ctx):
    tools_dir = ctx.config.workspace_path / "tools"
    tools_dir.mkdir(parents=True)
    path = tools_dir / "alt"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "# toolsmith-v1: name: alt-tool\n"
        "# toolsmith-v1: purpose: Uses the colon separator\n"
        "import argparse\n"
    )
    path.chmod(0o755)

    result, data = _scan(ctx)
    assert [t["name"] for t in data["tools"]] == ["alt-tool"]


@pytest.mark.parametrize("header", ["# toolsmith-v1: name=x\n", "# not-a-header toolsmith-v1: name=x\n"])
def test_scan_ignores_non_header_comment_lines(ctx, header):
    """Only real `# toolsmith-v1:` comment lines parse; lookalikes do not."""
    tools_dir = ctx.config.workspace_path / "tools"
    _write_tool(tools_dir, "x", {}, body=header + "import argparse\n")

    result, data = _scan(ctx)
    # A lone name= line with no purpose is a violation (missing required key),
    # but a non-comment lookalike line must not register at all.
    if header.startswith("# toolsmith-v1:"):
        assert data["tools"] == []
        assert data["violations"], "lone name header should violate on missing purpose"
    else:
        assert data["tools"] == []
        assert data["violations"] == []
