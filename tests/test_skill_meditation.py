"""Tests for the skill meditation pass (#2170).

Covers the deterministic audit core in ``decafclaw.skill_meditation``:
friction harvesting (postmortem pages, journal ``#postmortem`` entries,
improvement inbox, shell scope denial ledger), registered-skill enumeration
(no hallucinated paths), and the supervised proposal barrier — amendments
are written as unified-diff artifacts under ``workspace/skill_meditations/``
and NEVER mutate a SKILL.md in place.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from decafclaw import skill_meditation
from decafclaw.improvement_inbox import append_item, new_item
from decafclaw.shell_scope_rules import scope_ledger_path
from decafclaw.skills import SkillInfo

_NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def _make_skill(tmp_path, name: str, body: str = "# Body\n\nOriginal guidance.\n", tier: str = "bundled") -> SkillInfo:
    """Create a skill directory with a SKILL.md and a matching SkillInfo."""
    skill_dir = tmp_path / "skillroot" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: test skill {name}\n---\n\n{body}",
        encoding="utf-8",
    )
    return SkillInfo(name=name, description=f"test skill {name}", location=skill_dir, trust_tier=tier)


def _registry(*infos: SkillInfo, config=None):
    config.discovered_skills = list(infos)


def _postmortem_page(config, filename: str, body: str, *, age_days: int = 0) -> None:
    directory = config.vault_agent_pages_dir / "postmortems"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(body, encoding="utf-8")
    if age_days:
        import os

        old = (datetime.now(timezone.utc) - timedelta(days=age_days)).timestamp()
        os.utime(path, (old, old))


def _journal_file(config, day: str, entries: str) -> None:
    path = config.vault_agent_journal_dir / day[:4] / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(entries, encoding="utf-8")


def _ledger_entry(config, pattern: str, decision: str, *, scope: str = "git", command: str = "git push") -> None:
    path = scope_ledger_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": "2026-12-12T10:00:00+00:00",
        "conv_id": "conv-1",
        "scope": scope,
        "pattern": pattern,
        "command": command,
        "cwd": "/repo",
        "decision": decision,
        "approved": decision == "allow",
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


# ---------------------------------------------------------------- harvesting


def test_harvest_postmortems_reads_recent_pages_only(config):
    _postmortem_page(
        config,
        "2026-12-12-1000-hooks.md",
        "---\nsummary: Git hooks keep rejecting commits\ntags: [postmortem]\n---\n\n## Anomaly\nHooks failed.\n",
    )
    _postmortem_page(
        config,
        "2026-11-01-0900-old.md",
        "---\nsummary: Ancient friction\ntags: [postmortem]\n---\n\n## Anomaly\nOld.\n",
        age_days=90,
    )

    records = skill_meditation.harvest_postmortems(config, days=14, now=_NOW)

    assert len(records) == 1
    rec = records[0]
    assert rec.source == "postmortem"
    assert rec.summary == "Git hooks keep rejecting commits"
    assert "Hooks failed." in rec.detail
    assert rec.locator.endswith("2026-12-12-1000-hooks.md")


def test_harvest_postmortems_missing_directory_is_empty(config):
    assert skill_meditation.harvest_postmortems(config, now=_NOW) == []


def test_harvest_journal_finds_postmortem_tagged_entries(config):
    _journal_file(
        config,
        "2026-12-12",
        "\n## 2026-12-12 09:00\n\n- **tags:** postmortem, work\n\nShell quoting broke the deploy.\n"
        "\n## 2026-12-12 11:00\n\n- **tags:** work\n\nNothing to see here.\n",
    )

    records = skill_meditation.harvest_journal(config, days=14, now=_NOW)

    assert len(records) == 1
    assert records[0].source == "journal"
    assert "Shell quoting broke the deploy." in records[0].detail


def test_harvest_journal_window_excludes_old_entries(config):
    _journal_file(
        config,
        "2026-11-01",
        "\n## 2026-11-01 09:00\n\n- **tags:** postmortem\n\nOld postmortem.\n",
    )

    assert skill_meditation.harvest_journal(config, days=14, now=_NOW) == []


def test_harvest_inbox_returns_actionable_items_only(config):
    for status, title in [("pending", "SSH quoting fails"), ("archived", "Done and dusted"), ("dismissed", "Nope")]:
        item = new_item(
            conversation_id="conv-1",
            trigger="tool_error",
            title=title,
            observed_friction=f"observed: {title}",
            suggested_improvement="pipe scripts through stdin",
            now=_NOW,
            status=status,
        )
        append_item(config, item)

    records = skill_meditation.harvest_inbox(config)

    titles = [rec.summary for rec in records]
    assert titles == ["SSH quoting fails"]
    assert records[0].source == "inbox"
    assert "pipe scripts through stdin" in records[0].detail


def test_harvest_shell_ledger_flags_repeated_denials(config):
    _ledger_entry(config, "git push*", "deny", command="git push origin main")
    _ledger_entry(config, "git push*", "deny", command="git push --force")
    _ledger_entry(config, "git push*", "allow", command="git push")
    _ledger_entry(config, "rm -rf*", "deny", command="rm -rf build")  # one-off, not repeated

    records = skill_meditation.harvest_shell_ledger(config)

    assert len(records) == 1
    rec = records[0]
    assert rec.source == "shell_ledger"
    assert "git push*" in rec.summary
    assert "2" in rec.summary  # denial count
    assert "git push --force" in rec.detail


def test_harvest_combines_all_sources(config):
    _postmortem_page(config, "p.md", "---\nsummary: page friction\n---\n\nbody\n")
    _journal_file(config, "2026-12-12", "\n## 2026-12-12 09:00\n\n- **tags:** postmortem\n\njournal friction.\n")
    append_item(
        config,
        new_item(
            conversation_id="conv-1",
            trigger="user_correction",
            title="inbox friction",
            observed_friction="obs",
            suggested_improvement="imp",
            now=_NOW,
        ),
    )
    _ledger_entry(config, "curl*", "deny")
    _ledger_entry(config, "curl*", "deny")

    records = skill_meditation.harvest(config, days=14, now=_NOW)
    sources = {rec.source for rec in records}
    assert sources == {"postmortem", "journal", "inbox", "shell_ledger"}


# ------------------------------------------------------- registry and hints


def test_registered_skills_enumerates_names_tiers_paths(tmp_path, config):
    # Same name at two tiers: the workspace entry (highest priority) wins.
    _registry(
        _make_skill(tmp_path, "postmortem", tier="workspace"),
        _make_skill(tmp_path, "postmortem", tier="bundled"),
        config=config,
    )

    skills = skill_meditation.registered_skills(config)

    names = [s["name"] for s in skills]
    assert names == ["postmortem"]  # deduped by name, highest priority first
    assert skills[0]["tier"] == "workspace"
    assert skills[0]["path"].endswith("SKILL.md")


def test_hint_records_matches_only_registered_skill_names(config):
    _registry(_make_skill(Path(config.workspace_path), "ghflow-build"), config=config)
    records = [
        skill_meditation.FrictionRecord(
            source="inbox",
            summary="build timeouts in ghflow-build runs",
            detail="the ghflow-build skill timed out",
        ),
        skill_meditation.FrictionRecord(source="inbox", summary="something about nonexistent-skill"),
    ]

    skill_meditation.hint_records(records, skill_meditation.registered_skills(config))

    assert records[0].skill_hints == ["ghflow-build"]
    assert records[1].skill_hints == []


def test_build_digest_markdown_lists_sources_and_skills(config):
    _registry(_make_skill(Path(config.workspace_path), "dream"), config=config)
    records = [skill_meditation.FrictionRecord(source="inbox", summary="a friction", detail="d")]
    skill_meditation.hint_records(records, skill_meditation.registered_skills(config))

    digest = skill_meditation.build_digest_markdown(records, skill_meditation.registered_skills(config))

    assert "inbox" in digest
    assert "a friction" in digest
    assert "dream" in digest


# ------------------------------------------------------- proposal barrier


def test_propose_amendment_rejects_unknown_skill(config):
    _registry(_make_skill(__import__("pathlib").Path(config.workspace_path), "dream"), config=config)

    with pytest.raises(ValueError) as excinfo:
        skill_meditation.propose_amendment(
            config, skill="nonexistent-skill", mode="append", content="new rule", now=_NOW
        )

    assert "dream" in str(excinfo.value)  # error lists registered names
    assert not (config.workspace_path / "skill_meditations").exists()


def test_propose_append_writes_diff_and_never_touches_skill(config, tmp_path):
    info = _make_skill(tmp_path, "dream", body="## Rules\n\n- be brief\n")
    _registry(info, config=config)
    skill_md = info.location / "SKILL.md"
    before = skill_md.read_text(encoding="utf-8")

    amendment = skill_meditation.propose_amendment(
        config, skill="dream", mode="append", content="## Negative constraints\n\n- Never force-push.\n", now=_NOW
    )

    # The behavioral barrier: the SKILL.md itself is untouched.
    assert skill_md.read_text(encoding="utf-8") == before
    # The proposal artifacts exist and carry the amendment.
    assert amendment.diff_path.exists()
    assert amendment.proposed_path.exists()
    assert "+## Negative constraints" in amendment.diff
    assert "+- Never force-push." in amendment.diff
    proposed = amendment.proposed_path.read_text(encoding="utf-8")
    assert "Never force-push." in proposed
    assert "be brief" in proposed  # append preserves existing content


def test_propose_replace_section_replaces_only_target_section(config, tmp_path):
    body = "## What this is\n\nOriginal text.\n\n## Rules\n\n- keep this\n"
    info = _make_skill(tmp_path, "dream", body=body)
    _registry(info, config=config)

    amendment = skill_meditation.propose_amendment(
        config,
        skill="dream",
        mode="replace_section",
        heading="What this is",
        content="Tightened text.",
        now=_NOW,
    )

    proposed = amendment.proposed_path.read_text(encoding="utf-8")
    assert "Tightened text." in proposed
    assert "Original text." not in proposed
    assert "- keep this" in proposed  # other sections untouched
    assert "name: dream" in proposed  # frontmatter untouched


def test_propose_replace_section_missing_heading_lists_available(config, tmp_path):
    info = _make_skill(tmp_path, "dream", body="## Alpha\n\nx\n\n## Beta\n\ny\n")
    _registry(info, config=config)

    with pytest.raises(ValueError) as excinfo:
        skill_meditation.propose_amendment(
            config, skill="dream", mode="replace_section", heading="Gamma", content="z", now=_NOW
        )

    message = str(excinfo.value)
    assert "Alpha" in message and "Beta" in message  # available headings listed


def test_propose_rejects_identical_content(config, tmp_path):
    info = _make_skill(tmp_path, "dream", body="## Rules\n\n- be brief\n")
    _registry(info, config=config)

    with pytest.raises(ValueError):
        skill_meditation.propose_amendment(
            config, skill="dream", mode="replace_section", heading="Rules", content="- be brief\n", now=_NOW
        )


def test_propose_rejects_empty_content(config, tmp_path):
    info = _make_skill(tmp_path, "dream")
    _registry(info, config=config)

    with pytest.raises(ValueError):
        skill_meditation.propose_amendment(config, skill="dream", mode="append", content="   ", now=_NOW)


def test_propose_rejects_unknown_mode(config, tmp_path):
    info = _make_skill(tmp_path, "dream")
    _registry(info, config=config)

    with pytest.raises(ValueError):
        skill_meditation.propose_amendment(config, skill="dream", mode="overwrite", content="x", now=_NOW)


# --------------------------------------------------------------------- CLI


def test_cli_writes_digest_artifacts(config, monkeypatch, capsys):
    import decafclaw.config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda *a, **k: config)
    _registry(_make_skill(Path(config.workspace_path), "dream"), config=config)
    append_item(
        config,
        new_item(
            conversation_id="conv-1",
            trigger="tool_error",
            title="cli friction",
            observed_friction="obs",
            suggested_improvement="imp",
            now=_NOW,
        ),
    )

    exit_code = skill_meditation.main(["--write", "--json"])

    assert exit_code == 0
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{") :])  # skip the --write info line
    assert payload["record_count"] == 1
    digest_dir = config.workspace_path / "skill_meditations"
    assert digest_dir.exists()
    stamps = list(digest_dir.iterdir())
    assert len(stamps) == 1
    assert (stamps[0] / "friction-digest.md").exists()
    assert (stamps[0] / "friction.json").exists()


# ------------------------------------------------------------- skill tools


@pytest.fixture
def meditate_tools():
    """Import the bundled meditate skill's tools module directly."""
    import importlib

    return importlib.import_module("decafclaw.skills.meditate.tools")


@pytest.fixture
def skill_ctx(ctx, tmp_path):
    """A ctx whose discovered_skills is a controlled two-skill registry."""
    ctx.config.discovered_skills = [
        _make_skill(tmp_path, "dream", body="## Rules\n\n- be brief\n"),
        _make_skill(tmp_path, "postmortem"),
    ]
    return ctx


def test_meditation_scan_returns_digest(skill_ctx, meditate_tools):
    append_item(
        skill_ctx.config,
        new_item(
            conversation_id="conv-1",
            trigger="tool_error",
            title="scanned friction",
            observed_friction="obs",
            suggested_improvement="imp",
        ),
    )

    result = asyncio.run(meditate_tools.meditation_scan(skill_ctx))

    assert "scanned friction" in result.text
    assert "dream" in result.text and "postmortem" in result.text
    assert result.data is not None


def test_meditation_scan_coerces_bad_days(skill_ctx, meditate_tools):
    result = asyncio.run(meditate_tools.meditation_scan(skill_ctx, days="not-a-number"))

    assert not result.text.startswith("[error")


def test_meditation_propose_returns_diff_and_blocks_inplace(skill_ctx, meditate_tools):
    result = asyncio.run(
        meditate_tools.meditation_propose(
            skill_ctx,
            skill="dream",
            mode="append",
            content="## Negative constraints\n\n- Never force-push.\n",
        )
    )

    assert "+## Negative constraints" in result.text
    assert "skill_meditations" in result.text  # artifact location surfaced
    # Original untouched — the proposal barrier is behavioral, not just documented.
    skill_md = skill_ctx.config.discovered_skills[0].location / "SKILL.md"
    assert "Never force-push." not in skill_md.read_text(encoding="utf-8")


def test_meditation_read_skill_returns_body(skill_ctx, meditate_tools):
    result = asyncio.run(meditate_tools.meditation_read_skill(skill_ctx, skill="dream"))

    assert "## Rules" in result.text
    assert "be brief" in result.text
    assert not result.text.startswith("[error")


def test_meditation_read_skill_unknown_skill_is_error(skill_ctx, meditate_tools):
    result = asyncio.run(meditate_tools.meditation_read_skill(skill_ctx, skill="nope"))

    assert result.text.startswith("[error:")
    assert "dream" in result.text  # registered names help the model recover


def test_read_skill_body_rejects_unregistered_skill(config, tmp_path):
    _registry(_make_skill(tmp_path, "dream"), config=config)

    with pytest.raises(ValueError):
        skill_meditation.read_skill_body(config, "nonexistent")


def test_meditation_propose_unknown_skill_is_error(skill_ctx, meditate_tools):
    result = asyncio.run(meditate_tools.meditation_propose(skill_ctx, skill="nope", mode="append", content="x"))

    assert result.text.startswith("[error:")
    assert "dream" in result.text  # registered names help the model recover
