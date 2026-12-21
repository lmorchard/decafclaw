"""Tests for the out-of-band aside mechanism (#2150, the "Reverse BTW" channel)."""

import asyncio
import copy
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from decafclaw import aside_actions, asides
from decafclaw.asides import RateGate
from decafclaw.config_types import ExtensionConfig
from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.extensions import aside_observer as observer
from decafclaw.extensions import clear_extension_types, init_extensions
from decafclaw.extensions.aside_observer import AsideObserverExtension, _detect_trigger

_ASIDE = {"topic": "stochastic foraging", "prompt": "Want a vault page for stochastic foraging?"}


def _llm_reply(stub_llm, payload=None):
    stub_llm.response = {
        "content": json.dumps(payload if payload is not None else _ASIDE),
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }


def _extension(config, *, model="test-model", clock=None, **options):
    options.setdefault("model", model)
    kwargs = {} if clock is None else {"clock": clock}
    return AsideObserverExtension(options, config, **kwargs)


def _concept_transcript():
    return [
        {"role": "user", "content": 'let us call it "stochastic foraging" for now'},
        {"role": "assistant", "content": "Noted."},
    ]


def _quiet_transcript():
    return [
        {"role": "user", "content": "run the tests"},
        {"role": "assistant", "content": "All 42 passed."},
    ]


def _tool_run_transcript():
    messages = [{"role": "user", "content": 'what is "stochastic foraging" again'}]
    messages.extend({"role": "tool", "content": "ok"} for _ in range(12))
    return messages


# ---------------------------------------------------------------------------
# Store (asides.jsonl)
# ---------------------------------------------------------------------------


def test_append_read_roundtrip(config):
    aside = asides.new_aside(origin_conv_id="conv-1", topic="t", prompt="p")
    asides.append_aside(config, aside)
    records = asides.read_asides(config)
    assert len(records) == 1
    assert records[0]["id"] == aside["id"]
    assert records[0]["topic"] == "t"
    assert records[0]["prompt"] == "p"
    assert records[0]["origin_conv_id"] == "conv-1"
    assert records[0]["created_at"].endswith("Z")
    assert records[0]["status"] == "pending"


def test_read_tolerates_malformed_lines(config, caplog):
    path = asides.asides_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    good = asides.new_aside(origin_conv_id="c", topic="t", prompt="p")
    path.write_text("not json\n[1,2]\n" + json.dumps(good) + "\n", encoding="utf-8")
    with caplog.at_level("WARNING"):
        records = asides.read_asides(config)
    assert len(records) == 1
    assert "malformed" in caplog.text.lower() or "non-object" in caplog.text.lower()


def test_resolve_aside_updates_and_preserves_unrelated_lines(config):
    a1 = asides.new_aside(origin_conv_id="c", topic="one", prompt="p")
    a2 = asides.new_aside(origin_conv_id="c", topic="two", prompt="p")
    asides.append_aside(config, a1)
    asides.append_aside(config, a2)

    updated = asides.resolve_aside(config, a1["id"], "answered", extra={"answer": "yes, file it"})
    assert updated is not None
    assert updated["status"] == "answered"
    assert updated["answer"] == "yes, file it"
    assert updated["resolved_at"]

    records = {r["id"]: r for r in asides.read_asides(config)}
    assert records[a1["id"]]["status"] == "answered"
    assert records[a2["id"]]["status"] == "pending"
    assert asides.get_aside(config, "missing") is None
    assert asides.resolve_aside(config, "missing", "dismissed") is None


def test_resolve_aside_rejects_unknown_status(config):
    with pytest.raises(ValueError):
        asides.resolve_aside(config, "x", "exploded")


def test_resolve_aside_ignores_already_terminal_status(config):
    aside = asides.new_aside(origin_conv_id="c", topic="one", prompt="p")
    asides.append_aside(config, aside)

    updated = asides.resolve_aside(config, aside["id"], "dismissed")
    assert updated is not None
    assert updated["status"] == "dismissed"

    # Attempting to re-resolve (e.g. answering or re-dismissing) returns None and leaves file intact
    assert asides.resolve_aside(config, aside["id"], "answered", extra={"answer": "too late"}) is None
    record = asides.get_aside(config, aside["id"])
    assert record is not None
    assert record["status"] == "dismissed"
    assert record["answer"] is None


def test_record_aside_answer_writes_journal_entry(config):
    aside = asides.new_aside(origin_conv_id="c", topic="pen plotter on a CRT", prompt="p")
    assert asides.record_aside_answer(config, aside, "Yes, keep the CRT motif.") is True
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    text = journal_files[0].read_text(encoding="utf-8")
    assert "Yes, keep the CRT motif." in text
    assert "pen plotter on a CRT" in text
    assert "aside" in text


def test_record_aside_answer_fails_open(config, monkeypatch):
    def _boom(*args, **kwargs):
        raise OSError("vault unreadable")

    monkeypatch.setattr("builtins.open", _boom, raising=False)
    aside = asides.new_aside(origin_conv_id="c", topic="t", prompt="p")
    assert asides.record_aside_answer(config, aside, "answer") is False


# ---------------------------------------------------------------------------
# Rate gate
# ---------------------------------------------------------------------------


def _gate(clock, **kwargs):
    kwargs.setdefault("min_interval_seconds", 1800.0)
    kwargs.setdefault("max_per_day", 3)
    return RateGate(clock=lambda: clock[0], **kwargs)


def test_rate_gate_min_interval():
    clock = [0.0]
    gate = _gate(clock)
    assert gate.allowed() is True
    gate.record_emit()
    assert gate.allowed() is False
    clock[0] = 1799.0
    assert gate.allowed() is False
    clock[0] = 1800.0
    assert gate.allowed() is True


def test_rate_gate_daily_cap():
    clock = [0.0]
    gate = _gate(clock, min_interval_seconds=0.0, max_per_day=3)
    for _ in range(3):
        assert gate.allowed() is True
        gate.record_emit()
        clock[0] += 1.0
    assert gate.allowed() is False
    # The rolling window slides: after the oldest emission ages out, one fits.
    clock[0] = 86400.0
    assert gate.allowed() is True


def test_rate_gate_max_per_day_zero_is_unlimited():
    clock = [0.0]
    gate = _gate(clock, min_interval_seconds=0.0, max_per_day=0)
    for _ in range(10):
        assert gate.allowed() is True
        gate.record_emit()


def test_rate_gate_snooze(tmp_path):
    clock = [1000.0]
    snooze_file = tmp_path / "snooze.json"
    gate = _gate(clock, snooze_file=snooze_file)
    assert gate.is_snoozed() is False
    asides.write_snooze(None, 3600, path=snooze_file, now=clock[0])
    assert gate.is_snoozed() is True
    assert gate.allowed() is False


def test_rate_gate_emissions_persistence(tmp_path):
    clock = [1000.0]
    emissions_file = tmp_path / "emissions.json"
    gate1 = _gate(clock, emissions_file=emissions_file, min_interval_seconds=1800.0)
    assert gate1.allowed() is True
    gate1.record_emit()
    assert gate1.allowed() is False
    assert emissions_file.is_file()

    # New RateGate instance (simulating server restart) reads persisted emission history
    gate2 = _gate(clock, emissions_file=emissions_file, min_interval_seconds=1800.0)
    assert gate2.allowed() is False

    clock[0] += 1801.0
    assert gate2.allowed() is True


def test_read_snooze_missing_file_is_zero(tmp_path):
    assert asides.read_snooze(None, path=tmp_path / "nope.json") == 0.0


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        ('call it "stochastic foraging"', "concept"),
        ("this reminds me of the old pen plotter days", "metaphor"),
        ("I am not sure which directory you meant", "ambiguity"),
    ],
)
def test_trigger_kinds(content, kind):
    trigger = _detect_trigger([{"role": "user", "content": content}])
    assert trigger is not None
    assert trigger.kind == kind


@pytest.mark.parametrize(
    "content",
    ["run the tests", "all good, thanks", "please retry the request", "the build finished"],
)
def test_quiet_turns_do_not_trigger(content):
    assert _detect_trigger([{"role": "user", "content": content}]) is None


def test_triggers_ignore_tool_messages():
    transcript = [{"role": "tool", "content": 'output of "stochastic foraging"'}]
    assert _detect_trigger(transcript) is None


# ---------------------------------------------------------------------------
# Extension behavior
# ---------------------------------------------------------------------------


def test_clean_transcript_costs_zero_llm_calls(config, ctx, stub_llm):
    ext = _extension(config)
    asyncio.run(ext.on_turn_settle_hook(ctx, _quiet_transcript()))
    assert stub_llm == []
    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_triggered_turn_appends_and_publishes_aside(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    bus = EventBus()
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)
    ext = _extension(config)
    ext.enable(bus)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    records = asides.read_asides(config)
    assert len(records) == 1
    assert records[0]["topic"] == _ASIDE["topic"]
    assert records[0]["prompt"] == _ASIDE["prompt"]
    assert records[0]["origin_conv_id"] == "test-conv"
    assert records[0]["status"] == "pending"
    assert stub_llm[0]["model_name"] == "test-model"
    pushes = [e for e in published if e.get("type") == "aside_created"]
    assert len(pushes) == 1
    assert pushes[0]["aside"]["id"] == records[0]["id"]


@pytest.mark.asyncio
async def test_model_skip_produces_no_aside(config, ctx, stub_llm):
    _llm_reply(stub_llm, {"skip": True})
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_missing_model_skips_without_llm(config, ctx, stub_llm):
    config.default_model = ""
    ext = _extension(config, model=None)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert stub_llm == []
    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_rate_limit_blocks_burst_asides(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    clock = [0.0]
    ext = _extension(config, clock=lambda: clock[0], min_interval_seconds=1800)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())
    assert len(asides.read_asides(config)) == 1

    # A second aside inside the cooldown window is suppressed with zero LLM cost.
    await ext.on_turn_settle_hook(ctx, _concept_transcript())
    assert len(asides.read_asides(config)) == 1
    assert len(stub_llm) == 1

    clock[0] = 1801.0
    await ext.on_turn_settle_hook(ctx, _concept_transcript())
    assert len(asides.read_asides(config)) == 2


@pytest.mark.asyncio
async def test_daily_cap_limits_asides(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    clock = [0.0]
    ext = _extension(config, clock=lambda: clock[0], min_interval_seconds=0, max_per_day=2)

    for _ in range(5):
        await ext.on_turn_settle_hook(ctx, _concept_transcript())
        clock[0] += 1.0

    assert len(asides.read_asides(config)) == 2


@pytest.mark.asyncio
async def test_snooze_suppresses_emission(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    ext = _extension(config)
    asides.write_snooze(config, 3600)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert stub_llm == []
    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_high_tempo_tool_run_is_suppressed(config, ctx, stub_llm):
    ext = _extension(config, max_tool_messages=8)

    await ext.on_turn_settle_hook(ctx, _tool_run_transcript())

    assert stub_llm == []
    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_hook_never_mutates_transcript_or_conversation_history(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    transcript = _concept_transcript()
    before = copy.deepcopy(transcript)
    ctx.history = list(transcript)
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, transcript)

    assert transcript == before
    assert ctx.history == before


@pytest.mark.asyncio
async def test_evaluation_failure_fails_open(config, ctx, stub_llm, monkeypatch, caplog):
    async def _boom(*args, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(observer.llm, "call_llm", _boom)
    ext = _extension(config)

    with caplog.at_level("WARNING", logger="decafclaw.extensions.aside_observer"):
        await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert not asides.asides_path(config).exists()
    assert any("provider exploded" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_parser_accepts_fenced_json(config, ctx, stub_llm):
    stub_llm.response = {
        "content": "```json\n" + json.dumps(_ASIDE) + "\n```",
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert len(asides.read_asides(config)) == 1


@pytest.mark.asyncio
async def test_unparseable_output_produces_no_aside(config, ctx, stub_llm):
    stub_llm.response = {"content": "not json at all", "role": "assistant", "tool_calls": None, "usage": {}}
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert not asides.asides_path(config).exists()


# ---------------------------------------------------------------------------
# Pre-screen bypass and vault context (#2666)
# ---------------------------------------------------------------------------


def _vault_hit(path="agent/pages/stochastic-foraging.md", summary="A coined concept page for randomized foraging."):
    return {"source_type": "page", "file_path": path, "entry_text": summary, "summary": summary, "similarity": 0.82}


def _stub_vault_search(monkeypatch, results=None, *, error=None):
    """Replace memory_context.search_vault_content with a recording fake."""
    calls: list[dict] = []

    async def fake_search(config_arg, query, *, limit=20, source_type=None):
        calls.append({"query": query, "limit": limit, "source_type": source_type})
        if error is not None:
            raise error
        return list(results or [])

    monkeypatch.setattr("decafclaw.memory_context.search_vault_content", fake_search)
    return calls


def test_pre_screen_defaults_to_true(config):
    assert _extension(config).pre_screen is True


@pytest.mark.asyncio
async def test_pre_screen_disabled_evaluates_quiet_turn(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, results=[])
    ext = _extension(config, pre_screen=False)

    await ext.on_turn_settle_hook(ctx, _quiet_transcript())

    records = asides.read_asides(config)
    assert len(records) == 1
    assert records[0]["topic"] == _ASIDE["topic"]
    assert stub_llm[0]["model_name"] == "test-model"
    user_message = stub_llm[0]["messages"][1]["content"]
    # The regex pre-screen never matched, so the evaluator is told the trigger
    # was bypassed rather than a lexical one.
    assert "Trigger: auto" in user_message
    assert "run the tests" in user_message


@pytest.mark.asyncio
async def test_pre_screen_bypass_still_suppresses_high_tempo_tool_runs(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, results=[])
    ext = _extension(config, pre_screen=False)

    await ext.on_turn_settle_hook(ctx, _tool_run_transcript())

    assert stub_llm == []
    assert not asides.asides_path(config).exists()


@pytest.mark.asyncio
async def test_pre_screen_bypass_respects_rate_gate(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, results=[])
    clock = [0.0]
    ext = _extension(config, clock=lambda: clock[0], pre_screen=False)

    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert len(asides.read_asides(config)) == 1

    # A second aside inside the cooldown window is suppressed with zero LLM cost.
    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert len(asides.read_asides(config)) == 1
    assert len(stub_llm) == 1

    clock[0] = 1801.0
    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert len(asides.read_asides(config)) == 2


@pytest.mark.asyncio
async def test_vault_context_injected_into_evaluator_prompt(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    calls = _stub_vault_search(monkeypatch, results=[_vault_hit()])
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert len(asides.read_asides(config)) == 1
    assert len(calls) == 1
    # The lookup query is built from the settled turn's salient text.
    assert "stochastic foraging" in calls[0]["query"].lower()
    user_message = stub_llm[0]["messages"][1]["content"]
    assert "<vault_retrieval>" in user_message
    assert "stochastic-foraging.md" in user_message
    assert "randomized foraging" in user_message


@pytest.mark.asyncio
async def test_vault_context_omitted_when_no_hits(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, results=[])
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert len(asides.read_asides(config)) == 1
    user_message = stub_llm[0]["messages"][1]["content"]
    assert "<vault_retrieval>" not in user_message


@pytest.mark.asyncio
async def test_vault_lookup_failure_fails_open(config, ctx, stub_llm, monkeypatch, caplog):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, error=RuntimeError("embeddings exploded"))
    ext = _extension(config)

    with caplog.at_level("WARNING", logger="decafclaw.extensions.aside_observer"):
        await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert len(asides.read_asides(config)) == 1
    assert any("embeddings exploded" in record.message for record in caplog.records)
    user_message = stub_llm[0]["messages"][1]["content"]
    assert "<vault_retrieval>" not in user_message


@pytest.mark.asyncio
async def test_vault_context_respects_retrieval_disabled(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    calls = _stub_vault_search(monkeypatch, results=[_vault_hit()])
    config.vault_retrieval.enabled = False
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    assert calls == []
    assert len(asides.read_asides(config)) == 1
    user_message = stub_llm[0]["messages"][1]["content"]
    assert "<vault_retrieval>" not in user_message


@pytest.mark.asyncio
async def test_retracted_vault_pages_excluded_from_context(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    _stub_vault_search(monkeypatch, results=[_vault_hit()])
    monkeypatch.setattr(
        observer,
        "retracted_candidate_paths",
        lambda config_arg, results: {"agent/pages/stochastic-foraging.md"},
    )
    ext = _extension(config)

    await ext.on_turn_settle_hook(ctx, _concept_transcript())

    # The aside still fires, but the retracted page is not offered as context.
    assert len(asides.read_asides(config)) == 1
    user_message = stub_llm[0]["messages"][1]["content"]
    assert "<vault_retrieval>" not in user_message


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_enabled_config_registers_listener(config, ctx, stub_llm):
    clear_extension_types()
    config.extensions["aside_observer"] = ExtensionConfig(
        enabled=True,
        type="aside_observer",
        options={"model": "test-model"},
    )
    _llm_reply(stub_llm)
    bus = EventBus()

    manager = init_extensions(config, bus)

    assert manager.is_enabled("aside_observer")
    hooks = bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE)
    assert len(hooks) == 1
    assert hooks[0] == manager.get("aside_observer").on_turn_settle_hook

    asyncio.run(hooks[0](ctx, _concept_transcript()))
    assert len(asides.read_asides(config)) == 1


def test_disable_detaches_listener(config):
    ext = _extension(config)
    bus = EventBus()
    ids = ext.enable(bus)
    assert len(ids) == 1
    assert len(bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE)) == 1

    ext.disable(bus)
    assert bus.get_lifecycle_hooks(TurnLifecycle.ON_TURN_SETTLE) == []


def test_extension_does_not_mutate_config(config):
    before = repr(config)
    ext = _extension(config)
    bus = EventBus()
    ext.enable(bus)
    ext.disable(bus)
    assert repr(config) == before


# ---------------------------------------------------------------------------
# Micro-commit evaluator/executor (#2667)
# ---------------------------------------------------------------------------


def _decision_reply(stub_llm, payload):
    stub_llm.response = {
        "content": json.dumps(payload),
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }


def _aside_record(**kwargs):
    params = {"origin_conv_id": "origin-conv", "topic": "stochastic foraging", "prompt": "File a page?"}
    params.update(kwargs)
    return asides.new_aside(**params)


@pytest.mark.asyncio
async def test_evaluate_answer_without_model_returns_plain_note(config, stub_llm):
    config.default_model = ""
    aside = _aside_record()
    decision = await aside_actions.evaluate_answer(config, aside, "Yes, keep the CRT motif.")
    assert decision.action == "none"
    assert stub_llm == []


@pytest.mark.asyncio
async def test_evaluate_answer_sends_aside_context_to_model(config, stub_llm):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "none"})
    aside = _aside_record(topic="workbench gravity", prompt="File a stub?")
    decision = await aside_actions.evaluate_answer(config, aside, "Yes, file a stub tagged #metaphor")
    assert decision.action == "none"
    assert len(stub_llm) == 1
    user_content = stub_llm[0]["messages"][-1]["content"]
    assert "workbench gravity" in user_content
    assert "File a stub?" in user_content
    assert "origin-conv" in user_content
    assert "Yes, file a stub tagged #metaphor" in user_content


@pytest.mark.asyncio
async def test_run_micro_commit_vault_page_action(config, stub_llm, monkeypatch):
    config.default_model = "test-model"
    _decision_reply(
        stub_llm,
        {
            "action": "vault_page",
            "page": "Workbench Gravity",
            "content": "A stub about workbench gravity.",
            "frontmatter": {"tags": ["metaphor"]},
        },
    )
    indexed = []

    async def _fake_index(cfg, rel_path, text, source_type="memory", **kwargs):
        indexed.append((rel_path, source_type))

    monkeypatch.setattr("decafclaw.embeddings.index_entry", _fake_index)
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, file a stub tagged #metaphor")
    assert outcome.ok is True
    assert outcome.action == "vault_page"
    page = config.vault_root / "agent" / "Workbench Gravity.md"
    assert page.is_file()
    assert "workbench gravity" in page.read_text(encoding="utf-8").lower()
    # The write went through the standard vault helper, so it is indexed.
    assert any("Workbench Gravity" in rel for rel, _ in indexed)


@pytest.mark.asyncio
async def test_run_micro_commit_journal_action(config, stub_llm, monkeypatch):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "journal", "content": "The CRT motif stays.", "tags": ["#aesthetics"]})
    indexed = []

    async def _fake_index(cfg, rel_path, text, source_type="memory", **kwargs):
        indexed.append((rel_path, source_type))

    monkeypatch.setattr("decafclaw.embeddings.index_entry", _fake_index)
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Log that the CRT motif stays, tagged #aesthetics")
    assert outcome.ok is True
    assert outcome.action == "journal"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    text = journal_files[0].read_text(encoding="utf-8")
    assert "The CRT motif stays." in text
    assert "aesthetics" in text
    # Journal entries are indexed with the journal source type.
    assert indexed and indexed[0][1] == "journal"


@pytest.mark.asyncio
async def test_run_micro_commit_plain_note_journals_via_fallback(config, stub_llm):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "none"})
    aside = _aside_record(topic="pen plotter on a CRT")
    outcome = await aside_actions.run_micro_commit(config, aside, "All good, thanks.")
    assert outcome.ok is True
    assert outcome.action == "note"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    text = journal_files[0].read_text(encoding="utf-8")
    assert "All good, thanks." in text
    assert "pen plotter on a CRT" in text


@pytest.mark.asyncio
async def test_run_micro_commit_executor_failure_falls_back_to_journal(config, stub_llm, monkeypatch):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "vault_page", "page": "P", "content": "body"})

    async def _boom(ctx, *args, **kwargs):
        raise RuntimeError("vault exploded")

    monkeypatch.setattr(aside_actions, "tool_vault_write", _boom)
    aside = _aside_record(topic="pen plotter on a CRT")
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, keep the CRT motif.")
    assert outcome.ok is False
    assert outcome.action == "note"
    assert "vault exploded" in outcome.detail
    # The answer is never lost: the plain journal append still ran.
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    text = journal_files[0].read_text(encoding="utf-8")
    assert "Yes, keep the CRT motif." in text
    assert "pen plotter on a CRT" in text


@pytest.mark.asyncio
async def test_run_micro_commit_tool_error_result_falls_back(config, stub_llm):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "vault_page", "page": "../escape", "content": "body"})
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, file a stub.")
    # The invalid page name is refused by the vault tool (error ToolResult);
    # the executor reports failure and the answer journals cleanly.
    assert outcome.ok is False
    assert outcome.action == "note"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, file a stub." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_run_micro_commit_provider_error_falls_back(config, stub_llm, monkeypatch):
    config.default_model = "test-model"

    async def _boom(*args, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(aside_actions.llm, "call_llm", _boom)
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, keep the CRT motif.")
    # Evaluation failure degrades to the plain-note path by design: the
    # answer still journals cleanly and the outcome reports success.
    assert outcome.ok is True
    assert outcome.action == "note"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, keep the CRT motif." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_run_micro_commit_unparseable_output_falls_back(config, stub_llm):
    config.default_model = "test-model"
    stub_llm.response = {"content": "not json at all", "role": "assistant", "tool_calls": None, "usage": {}}
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, keep the CRT motif.")
    assert outcome.ok is True
    assert outcome.action == "note"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert len(journal_files) == 1
    assert "Yes, keep the CRT motif." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_run_micro_commit_fenced_json_is_parsed(config, stub_llm, monkeypatch):
    config.default_model = "test-model"
    stub_llm.response = {
        "content": "```json\n" + json.dumps({"action": "journal", "content": "Fenced.", "tags": ["x"]}) + "\n```",
        "role": "assistant",
        "tool_calls": None,
        "usage": {},
    }
    monkeypatch.setattr("decafclaw.embeddings.index_entry", AsyncMock())
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Log the fenced decision.")
    assert outcome.ok is True
    assert outcome.action == "journal"
    journal_files = list(config.vault_agent_journal_dir.rglob("*.md"))
    assert "Fenced." in journal_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_run_micro_commit_never_writes_conversation_archive(config, stub_llm, monkeypatch):
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "vault_page", "page": "P", "content": "body"})
    monkeypatch.setattr("decafclaw.embeddings.index_entry", AsyncMock())
    aside = _aside_record()
    await aside_actions.run_micro_commit(config, aside, "Yes, file a stub.")
    # The primary conversation (and any archive) is untouched: the executor
    # runs in an isolated child context with skip_archive=True.
    assert list(Path(config.agent.data_home).rglob("archive.jsonl")) == []


@pytest.mark.asyncio
async def test_run_micro_commit_vault_page_stays_outside_confirmation_gate(config, stub_llm, monkeypatch):
    """A page name that would need interactive confirmation is relocated under
    the agent's own vault folder, where the non-interactive write gate allows
    it — the micro-commit must never stall on a confirmation nobody can answer."""
    config.default_model = "test-model"
    _decision_reply(stub_llm, {"action": "vault_page", "page": "User Notes/Workbench Gravity", "content": "body"})
    monkeypatch.setattr("decafclaw.embeddings.index_entry", AsyncMock())
    aside = _aside_record()
    outcome = await aside_actions.run_micro_commit(config, aside, "Yes, file a stub.")
    assert outcome.ok is True
    assert outcome.action == "vault_page"
    assert (config.vault_root / "agent" / "User Notes" / "Workbench Gravity.md").is_file()
    # Nothing landed at the vault root (the confirmation-gated location).
    assert not (config.vault_root / "User Notes").exists()


# ---------------------------------------------------------------------------
# Auto-tuck of ignored asides (#2669)
# ---------------------------------------------------------------------------


def _seed_pending_aside(config, conv_id="test-conv", **kwargs):
    params = {"origin_conv_id": conv_id, "topic": "stochastic foraging", "prompt": "File a page?"}
    params.update(kwargs)
    aside = asides.new_aside(**params)
    asides.append_aside(config, aside)
    return aside


def _capturing_bus():
    bus = EventBus()
    published = []

    async def _record(event):
        published.append(event)

    bus.subscribe(_record)
    return bus, published


def test_tuck_sweep_counts_ignored_turns(config):
    """The counter persists on the record: first turn counts, second tucks."""
    seeded = _seed_pending_aside(config)
    assert asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=True) == []
    record = asides.get_aside(config, seeded["id"])
    assert record is not None and record["status"] == "pending"
    assert record["ignored_turns"] == 1

    transitioned = asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=True)
    assert [r["id"] for r in transitioned] == [seeded["id"]]
    record = asides.get_aside(config, seeded["id"])
    assert record["status"] == "tucked"
    assert record["resolved_at"]
    assert record["tuck_reason"] == "turns"


def test_tuck_sweep_ignores_other_conversations_and_non_interactive(config):
    seeded = _seed_pending_aside(config)
    assert asides.tuck_ignored_asides(config, conv_id="other-conv", interactive=True) == []
    assert asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=False) == []
    assert asides.tuck_ignored_asides(config, conv_id=None, interactive=True) == []
    record = asides.get_aside(config, seeded["id"])
    assert record["status"] == "pending"
    assert record["ignored_turns"] == 0


def test_tuck_sweep_age_rule(config):
    """Age tucks with injected time, even without a conversation match."""
    now = time.time()
    aged = _seed_pending_aside(config, now=datetime.fromtimestamp(now - 25 * 3600, tz=timezone.utc))
    fresh = _seed_pending_aside(
        config, conv_id="other-conv", now=datetime.fromtimestamp(now - 23 * 3600, tz=timezone.utc)
    )

    transitioned = asides.tuck_ignored_asides(config, conv_id=None, interactive=False, now=now)
    assert [r["id"] for r in transitioned] == [aged["id"]]
    record = asides.get_aside(config, aged["id"])
    assert record["status"] == "tucked"
    assert record["resolved_at"]
    assert record["tuck_reason"] == "age"
    assert asides.get_aside(config, fresh["id"])["status"] == "pending"


def test_tuck_snooze_pauses_retention(config):
    """A snooze is an explicit "not now": deferred cards are not aged away."""
    seeded = _seed_pending_aside(config)
    asides.write_snooze(config, 3600)
    assert asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=True) == []
    record = asides.get_aside(config, seeded["id"])
    assert record["status"] == "pending"
    assert record["ignored_turns"] == 0

    # Once the deadline passes, retention resumes.
    asides.write_snooze(config, 60, now=time.time() - 3660)
    assert asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=True) == []
    record = asides.get_aside(config, seeded["id"])
    assert record["ignored_turns"] == 1


def test_tuck_sweep_preserves_legacy_terminal_and_malformed_lines(config):
    path = asides.asides_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = asides.new_aside(origin_conv_id="test-conv", topic="legacy", prompt="p")
    legacy.pop("ignored_turns", None)  # pre-#2669 record shape
    bad_created = asides.new_aside(origin_conv_id="test-conv", topic="bad-date", prompt="p")
    bad_created["created_at"] = "not-a-date"
    gone = asides.new_aside(origin_conv_id="test-conv", topic="gone", prompt="p")
    lines = [
        "not json at all",
        json.dumps(legacy),
        json.dumps(bad_created),
        json.dumps({**gone, "status": "dismissed"}),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert asides.tuck_ignored_asides(config, conv_id="test-conv", interactive=True) == []
    records = {r["topic"]: r for r in asides.read_asides(config)}
    assert records["legacy"]["ignored_turns"] == 1  # legacy missing counter reads as 0
    assert records["bad-date"]["status"] == "pending"  # unparseable created_at skips only the age rule
    assert records["gone"]["status"] == "dismissed"
    raw = path.read_text(encoding="utf-8")
    assert raw.splitlines()[0] == "not json at all"
    assert '"topic": "gone"' in raw


def test_resolve_aside_accepts_tucked_and_is_idempotent(config):
    aside = _seed_pending_aside(config)
    updated = asides.resolve_aside(config, aside["id"], "tucked")
    assert updated is not None and updated["status"] == "tucked"
    # A second resolution of a tucked record is a no-op (#2150 idempotence).
    assert asides.resolve_aside(config, aside["id"], "tucked") is None
    assert asides.get_aside(config, aside["id"])["status"] == "tucked"


@pytest.mark.asyncio
async def test_auto_tuck_expires_aside_after_configured_settled_turns(config, ctx, stub_llm):
    seeded = _seed_pending_aside(config)
    bus, published = _capturing_bus()
    ext = _extension(config, tuck_after_turns=2)
    ext.enable(bus)

    # First settled turn after the aside: below the threshold — stays pending.
    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    record = asides.get_aside(config, seeded["id"])
    assert record is not None and record["status"] == "pending"
    assert record["ignored_turns"] == 1

    # Second settled turn: the conversation moved on without a click — tuck it.
    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    record = asides.get_aside(config, seeded["id"])
    assert record is not None, "a tucked aside stays in asides.jsonl"
    assert record["status"] == "tucked"
    assert record["tuck_reason"] == "turns"
    assert record["resolved_at"]
    pushes = [e for e in published if e.get("type") == "aside_resolved"]
    assert len(pushes) == 1
    assert pushes[0]["id"] == seeded["id"]
    assert pushes[0]["status"] == "tucked"


@pytest.mark.asyncio
async def test_auto_tuck_threshold_one_tucks_on_next_turn(config, ctx, stub_llm):
    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=1)
    await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert asides.get_aside(config, seeded["id"])["status"] == "tucked"


@pytest.mark.asyncio
async def test_auto_tuck_zero_disables_turn_rule(config, ctx, stub_llm):
    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=0)
    for _ in range(5):
        await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    record = asides.get_aside(config, seeded["id"])
    assert record["status"] == "pending"
    assert record["ignored_turns"] == 0


@pytest.mark.asyncio
async def test_auto_tuck_ignores_other_conversations(config, ctx, stub_llm):
    seeded = _seed_pending_aside(config, conv_id="other-conv")
    ext = _extension(config, tuck_after_turns=1)
    for _ in range(3):
        await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert asides.get_aside(config, seeded["id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_auto_tuck_skips_unattended_turns(config, ctx, stub_llm):
    """Scheduled, wake, and child turns must not consume a card while away."""
    from decafclaw.context_types import TaskMode

    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=1)
    ctx.task_mode = TaskMode.UNATTENDED
    for _ in range(3):
        await ext.on_turn_settle_hook(ctx, _quiet_transcript())
    assert asides.get_aside(config, seeded["id"])["status"] == "pending"


@pytest.mark.asyncio
async def test_auto_tuck_runs_during_high_tempo_tool_runs(config, ctx, stub_llm):
    """Tucking is independent of the emission governors: a settled transcript
    dominated by tool chatter suppresses new asides but still counts as a
    subsequent turn for pending ones."""
    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=1, max_tool_messages=2)
    await ext.on_turn_settle_hook(ctx, _tool_run_transcript())
    assert asides.get_aside(config, seeded["id"])["status"] == "tucked"


@pytest.mark.asyncio
async def test_auto_tuck_does_not_block_emission(config, ctx, stub_llm):
    _llm_reply(stub_llm)
    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=1, min_interval_seconds=0.0)
    await ext.on_turn_settle_hook(ctx, _concept_transcript())
    records = {r["id"]: r for r in asides.read_asides(config)}
    assert records[seeded["id"]]["status"] == "tucked"
    assert len(records) == 2, "the new aside raised this turn is still appended"
    fresh = [r for r in records.values() if r["id"] != seeded["id"]]
    assert fresh[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_auto_tuck_still_sweeps_when_evaluator_declines(config, ctx, stub_llm):
    """The sweep runs before the emission governors, so a declining turn
    still ages stale pending asides."""
    _llm_reply(stub_llm, {"skip": True})
    seeded = _seed_pending_aside(config)
    ext = _extension(config, tuck_after_turns=1)
    await ext.on_turn_settle_hook(ctx, _concept_transcript())
    assert asides.get_aside(config, seeded["id"])["status"] == "tucked"
    assert len(asides.read_asides(config)) == 1, "the declined turn raised no new aside"


@pytest.mark.asyncio
async def test_auto_tuck_fails_open(config, ctx, stub_llm, monkeypatch):
    _llm_reply(stub_llm)
    ext = _extension(config, tuck_after_turns=1)

    def _boom(*args, **kwargs):
        raise OSError("asides store unreadable")

    monkeypatch.setattr(asides, "tuck_ignored_asides", _boom)
    await ext.on_turn_settle_hook(ctx, _concept_transcript())  # must not raise
    records = asides.read_asides(config)
    assert len(records) == 1
    assert records[0]["status"] == "pending"
