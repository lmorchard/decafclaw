"""Tests for the rolling event buffer (#2166).

External scripts and daemon hooks emit lightweight events into a bounded
append-only JSONL log; events never trigger an LLM turn on their own. The
mise collector rolls recent unhandled events into ``mise.json`` so scheduled
passes weigh them calmly alongside backlog work.
"""

import json

import pytest

from decafclaw.event_buffer import (
    ATTENTION_EVENT_TYPES,
    BUFFER_LIMIT,
    RECENT_EVENTS_LIMIT,
    STANDARD_EVENT_TYPES,
    emit_event,
    events_ndjson_path,
    main,
    read_events,
)
from decafclaw.mise import (
    CORE_SECTIONS,
    LIGHTWEIGHT_SECTIONS,
    MiseRegistry,
)

EXPECTED_STANDARD_TYPES = {
    "ci.failed",
    "ci.passed",
    "backup.failed",
    "backup.completed",
    "alert.firing",
    "alert.resolved",
    "stage.completed",
    "stage.failed",
    "merge.conflict",
}


class TestEmit:
    def test_emit_appends_ndjson_record(self, config):
        event = emit_event(config, "ci.failed", payload={"run": 42}, source="gha")
        path = events_ndjson_path(config)
        assert path == config.workspace_path / "events.ndjson"
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["event_type"] == "ci.failed"
        assert record["payload"] == {"run": 42}
        assert record["source"] == "gha"
        assert record["event_id"].startswith("evt_")
        assert record["created_at"]
        assert event.event_type == "ci.failed"
        assert event.payload == {"run": 42}

    def test_emit_default_payload_is_empty_dict(self, config):
        emit_event(config, "merge.conflict")
        record = json.loads(events_ndjson_path(config).read_text(encoding="utf-8"))
        assert record["payload"] == {}

    def test_emit_rejects_blank_event_type(self, config):
        for bad in ("", "   ", None):
            with pytest.raises(ValueError):
                emit_event(config, bad)
        assert not events_ndjson_path(config).exists()

    def test_emit_rejects_non_object_payload(self, config):
        with pytest.raises(ValueError):
            emit_event(config, "ci.passed", payload=["not", "an", "object"])

    def test_emit_assigns_distinct_ids(self, config):
        first = emit_event(config, "ci.passed")
        second = emit_event(config, "ci.passed")
        assert first.event_id != second.event_id


class TestRetention:
    def test_buffer_keeps_trailing_limit_events(self, config):
        total = BUFFER_LIMIT + 50
        for i in range(total):
            emit_event(config, "ci.passed", payload={"i": i})
        events = read_events(config)
        assert len(events) == BUFFER_LIMIT
        # Oldest events rolled out; newest survived.
        assert events[0].payload == {"i": 50}
        assert events[-1].payload == {"i": total - 1}

    def test_read_events_skips_malformed_lines(self, config):
        emit_event(config, "alert.firing")
        path = events_ndjson_path(config)
        with path.open("a", encoding="utf-8") as f:
            f.write("{not json\n")
            f.write("\n")
            f.write("[1, 2]\n")
        events = read_events(config)
        assert [e.event_type for e in events] == ["alert.firing"]

    def test_read_events_limit_returns_newest(self, config):
        for i in range(5):
            emit_event(config, "stage.completed", payload={"i": i})
        events = read_events(config, limit=2)
        assert [e.payload["i"] for e in events] == [3, 4]

    def test_read_events_missing_file_returns_empty(self, config):
        assert read_events(config) == []


class TestStandardEventTypes:
    def test_constant_lists_all_standard_types(self):
        assert set(STANDARD_EVENT_TYPES) == EXPECTED_STANDARD_TYPES

    @pytest.mark.parametrize(
        "event_type",
        sorted(EXPECTED_STANDARD_TYPES),
    )
    def test_standard_type_is_emittable(self, config, event_type):
        emit_event(config, event_type)
        assert read_events(config)[-1].event_type == event_type

    def test_attention_types_are_standard(self):
        assert ATTENTION_EVENT_TYPES <= set(STANDARD_EVENT_TYPES)
        assert {"ci.failed", "backup.failed", "alert.firing", "stage.failed", "merge.conflict"} <= ATTENTION_EVENT_TYPES


class TestEmitHasNoLLMOverhead:
    def test_emit_is_sync_and_never_calls_a_provider(self, config, monkeypatch):
        # A daemon hook calls emit_event() directly, with no event loop and no
        # LLM provider: emitting must be a plain file append.
        def _boom(*args, **kwargs):
            raise AssertionError("emit must not call LLM providers")

        monkeypatch.setattr("decafclaw.llm.call_llm", _boom)
        emit_event(config, "backup.completed")
        assert read_events(config)[-1].event_type == "backup.completed"


class TestCLI:
    def test_emit_records_event(self, config, monkeypatch, capsys):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        assert main(["emit", "alert.firing", "--payload", '{"title": "disk full"}']) == 0
        event = read_events(config)[-1]
        assert event.event_type == "alert.firing"
        assert event.payload == {"title": "disk full"}
        assert "alert.firing" in capsys.readouterr().out

    def test_emit_rejects_invalid_payload_json(self, config, monkeypatch):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        assert main(["emit", "alert.firing", "--payload", "not json"]) != 0
        assert read_events(config) == []

    def test_emit_rejects_non_object_payload(self, config, monkeypatch):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        assert main(["emit", "alert.firing", "--payload", "[1, 2]"]) != 0
        assert read_events(config) == []

    def test_emit_requires_event_type(self, config, monkeypatch):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        with pytest.raises(SystemExit):
            main(["emit"])

    def test_recent_json_output(self, config, monkeypatch, capsys):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        emit_event(config, "ci.passed", payload={"run": 7})
        assert main(["recent", "--json"]) == 0
        records = json.loads(capsys.readouterr().out)
        assert records[-1]["event_type"] == "ci.passed"
        assert records[-1]["payload"] == {"run": 7}

    def test_recent_text_output(self, config, monkeypatch, capsys):
        monkeypatch.setattr("decafclaw.config.load_config", lambda: config)
        emit_event(config, "backup.failed")
        assert main(["recent"]) == 0
        assert "backup.failed" in capsys.readouterr().out


class TestMiseProbe:
    async def test_events_section_idle_when_empty(self, ctx):
        snapshot = await MiseRegistry().collect(ctx, sections=["events"])
        section = snapshot.section("events")
        assert section is not None
        assert section.status == "idle"
        assert section.attention_count == 0

    async def test_missing_buffer_is_idle_not_fault(self, ctx):
        snapshot = await MiseRegistry().collect(ctx, sections=["events"])
        section = snapshot.section("events")
        assert section.status == "idle"
        assert section.error is None

    async def test_attention_event_makes_section_ripe(self, ctx):
        emit_event(ctx.config, "ci.failed", payload={"run": 7})
        snapshot = await MiseRegistry().collect(ctx, sections=["events"])
        section = snapshot.section("events")
        assert section.status == "ripe"
        assert section.attention_count == 1
        recent = section.data["recent_events"]
        assert recent[-1]["event_type"] == "ci.failed"
        assert recent[-1]["payload"] == {"run": 7}

    async def test_informational_events_stay_ok(self, ctx):
        emit_event(ctx.config, "ci.passed")
        emit_event(ctx.config, "alert.resolved")
        snapshot = await MiseRegistry().collect(ctx, sections=["events"])
        section = snapshot.section("events")
        assert section.status == "ok"
        assert section.attention_count == 0
        assert len(section.data["recent_events"]) == 2

    async def test_probe_slice_is_bounded(self, ctx):
        for i in range(RECENT_EVENTS_LIMIT + 10):
            emit_event(ctx.config, "ci.passed", payload={"i": i})
        snapshot = await MiseRegistry().collect(ctx, sections=["events"])
        section = snapshot.section("events")
        assert len(section.data["recent_events"]) == RECENT_EVENTS_LIMIT
        assert section.data["recent_events"][-1]["payload"] == {"i": RECENT_EVENTS_LIMIT + 9}

    def test_events_section_is_core_and_lightweight(self):
        assert "events" in CORE_SECTIONS
        assert "events" in LIGHTWEIGHT_SECTIONS
