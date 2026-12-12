"""Normalized work-item adapter contract tests (#2168).

The contract bridges external and local work sources into one uniform
NDJSON stream of work items for the ``mise.json`` backlog section, with a
standard ``done <id>`` completion hook per adapter.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from decafclaw.config_types import WorkItemsConfig
from decafclaw.mise import STATUS_FAULT, STATUS_IDLE, STATUS_RIPE, MiseRegistry, probe_backlog
from decafclaw.work_items import (
    WorkItem,
    WorkItemAdapter,
    WorkItemError,
    WorkItemRegistry,
    collect_work_items,
    main,
    mark_work_item_done,
    parse_work_items,
    registry_from_config,
)


def write_exe(tmp_path: Path, name: str, body: str) -> list[str]:
    """A portable fake adapter command: ``[python, script]`` runs ``body``."""
    script = tmp_path / name
    script.write_text(f"import sys\n{body}\n", encoding="utf-8")
    return [sys.executable, str(script)]


def item_payload(item_id: str = "w1", **overrides) -> dict:
    payload = {
        "id": item_id,
        "title": f"title {item_id}",
        "source": "fake",
        "status": "open",
        "priority": "high",
        "url": f"https://example.invalid/{item_id}",
        "tags": ["alpha"],
    }
    payload.update(overrides)
    return payload


class TestWorkItem:
    def test_round_trip_and_defaults(self):
        item = WorkItem(id="w1", title="Do the thing")
        assert item.status == "open"
        assert item.priority == ""
        assert item.url == ""
        assert item.tags == []
        assert item.to_dict() == {
            "id": "w1",
            "title": "Do the thing",
            "source": "",
            "status": "open",
            "priority": "",
            "url": "",
            "tags": [],
        }

    def test_rejects_blank_id_or_title(self):
        with pytest.raises(ValueError):
            WorkItem(id="", title="t")
        with pytest.raises(ValueError):
            WorkItem(id="w1", title="   ")
        with pytest.raises(ValueError):
            WorkItem(id=None, title="t")  # type: ignore[arg-type]

    def test_from_mapping_ignores_unknown_keys(self):
        item = WorkItem.from_mapping(item_payload(extra="ignored", also=1))
        assert item.id == "w1"
        assert item.title == "title w1"
        assert item.priority == "high"
        assert item.tags == ["alpha"]

    def test_from_mapping_requires_id_and_title(self):
        with pytest.raises(ValueError):
            WorkItem.from_mapping({"title": "no id"})
        with pytest.raises(ValueError):
            WorkItem.from_mapping({"id": "w1"})

    def test_from_mapping_coerces_tags_to_strings(self):
        item = WorkItem.from_mapping({"id": "w1", "title": "t", "tags": ["a", 2, None]})
        assert item.tags == ["a", "2", "None"]


class TestParseWorkItems:
    def test_parses_ndjson_lines(self):
        record = json.dumps({"id": "w1", "title": "title w1"})
        text = record + "\n" + json.dumps({"id": "w2", "title": "title w2"}) + "\n"
        items, errors = parse_work_items(text, default_source="ghflow")
        assert [item.id for item in items] == ["w1", "w2"]
        assert errors == []
        assert items[0].source == "ghflow"

    def test_default_source_fills_empty_source(self):
        items, _ = parse_work_items(json.dumps({"id": "w1", "title": "t"}), default_source="adapter-x")
        assert items[0].source == "adapter-x"

    def test_explicit_source_wins_over_default(self):
        items, _ = parse_work_items(json.dumps(item_payload(source="mine")), default_source="adapter-x")
        assert items[0].source == "mine"

    def test_malformed_lines_become_errors(self):
        text = "not json\n" + json.dumps(item_payload("w1")) + "\n" + "[1,2]\n"
        items, errors = parse_work_items(text)
        assert [item.id for item in items] == ["w1"]
        assert len(errors) == 2
        assert any("line 1" in e for e in errors)

    def test_blank_lines_are_skipped(self):
        items, errors = parse_work_items("\n\n" + json.dumps(item_payload()) + "\n\n")
        assert len(items) == 1
        assert errors == []


class TestAdapterSpec:
    def test_from_mapping_accepts_list_argv(self):
        adapter = WorkItemAdapter.from_mapping({"name": "a", "sync": ["cmd", "sync"], "done": ["cmd", "done"]})
        assert adapter.sync == ["cmd", "sync"]
        assert adapter.done == ["cmd", "done"]

    def test_from_mapping_splits_string_commands(self):
        adapter = WorkItemAdapter.from_mapping({"name": "a", "sync": "mycmd --flag", "done": "mydone"})
        assert adapter.sync == ["mycmd", "--flag"]
        assert adapter.done == ["mydone"]

    def test_rejects_missing_name_or_empty_sync(self):
        with pytest.raises(ValueError):
            WorkItemAdapter.from_mapping({"sync": ["cmd"]})
        with pytest.raises(ValueError):
            WorkItemAdapter.from_mapping({"name": "a", "sync": []})
        with pytest.raises(ValueError):
            WorkItemAdapter.from_mapping({"name": "a", "sync": "   "})

    def test_done_argv_appends_item_id(self):
        adapter = WorkItemAdapter.from_mapping({"name": "a", "sync": ["s"], "done": ["d", "--id"]})
        assert adapter.done_argv("w1") == ["d", "--id", "w1"]

    def test_done_argv_without_done_hook_raises(self):
        adapter = WorkItemAdapter.from_mapping({"name": "a", "sync": ["s"]})
        assert adapter.done is None
        with pytest.raises(WorkItemError):
            adapter.done_argv("w1")


class TestRegistryFromConfig:
    def test_builds_adapters_from_config(self, config):
        config.work_items = WorkItemsConfig(
            adapters=[
                {"name": "github", "sync": ["gh-sync"], "done": ["gh-done"]},
                {"name": "inbox", "sync": ["inbox-sync"]},
            ]
        )
        registry = registry_from_config(config)
        assert registry.names() == ["github", "inbox"]
        assert registry.get("github").sync == ["gh-sync"]
        assert registry.get("inbox").done is None

    def test_invalid_entries_are_skipped(self, config):
        config.work_items = WorkItemsConfig(
            adapters=[
                {"name": "", "sync": ["x"]},
                "not-a-dict",
                {"name": "good", "sync": ["x"]},
            ]
        )
        registry = registry_from_config(config)
        assert registry.names() == ["good"]

    def test_missing_config_block_yields_empty_registry(self):
        registry = registry_from_config(SimpleNamespace())
        assert registry.names() == []

    def test_duplicate_names_rejected(self):
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "a", "sync": ["x"]}))
        with pytest.raises(ValueError):
            registry.register(WorkItemAdapter.from_mapping({"name": "a", "sync": ["y"]}))


class TestCollectWorkItems:
    async def test_success_items_and_ok_reports(self, tmp_path):
        argv = write_exe(
            tmp_path,
            "sync_ok.py",
            f"print({json.dumps(item_payload('w1'))!r})",
        )
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": argv}))
        collection = await collect_work_items(registry)
        assert [item.id for item in collection.items] == ["w1"]
        assert collection.items[0].source == "fake"
        assert collection.faults == []
        assert collection.reports[0].status == "ok"
        assert collection.reports[0].count == 1

    async def test_nonzero_exit_is_a_fault_report(self, tmp_path):
        argv = write_exe(tmp_path, "sync_fail.py", "sys.stderr.write('boom'); sys.exit(3)")
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": argv}))
        collection = await collect_work_items(registry)
        assert collection.items == []
        assert len(collection.faults) == 1
        assert "boom" in collection.faults[0].error

    async def test_timeout_is_a_fault_report(self, tmp_path):
        argv = write_exe(tmp_path, "sync_slow.py", "import time; time.sleep(30)")
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": argv}))
        collection = await collect_work_items(registry, sync_timeout_sec=0.2)
        assert collection.items == []
        assert len(collection.faults) == 1
        assert "timed out" in collection.faults[0].error

    async def test_missing_executable_is_a_fault_report(self):
        registry = WorkItemRegistry()
        registry.register(
            WorkItemAdapter.from_mapping({"name": "fake", "sync": ["/definitely/not/a/real/command-xyz"]})
        )
        collection = await collect_work_items(registry)
        assert len(collection.faults) == 1

    async def test_no_adapters_returns_empty_collection(self):
        collection = await collect_work_items(WorkItemRegistry())
        assert collection.items == []
        assert collection.reports == []

    async def test_all_adapters_run_concurrently(self, tmp_path):
        # Each adapter writes its own start marker (named by its last argv
        # element) and exits non-zero unless the peer's marker appears within
        # 2s. Serial execution would starve both adapters into faults;
        # concurrent execution succeeds.
        marker_dir = tmp_path / "markers"
        script = write_exe(
            tmp_path,
            "sync_peer.py",
            f"""
import time
from pathlib import Path
markers = Path({str(marker_dir)!r})
me = sys.argv[-1]
markers.mkdir(exist_ok=True)
(markers / f'start-{{me}}').write_text('x')
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline:
    if len(list(markers.glob('start-*'))) >= 2:
        break
    time.sleep(0.05)
else:
    sys.exit('no peer marker appeared')
print({json.dumps(item_payload())!r})
""",
        )
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "a", "sync": [*script, "a"]}))
        registry.register(WorkItemAdapter.from_mapping({"name": "b", "sync": [*script, "b"]}))
        collection = await collect_work_items(registry, sync_timeout_sec=4.0)
        # Both adapters saw each other only if they ran concurrently.
        assert len(collection.items) == 2
        assert collection.faults == []


class TestMarkWorkItemDone:
    async def test_done_hook_receives_item_id_as_last_argument(self, tmp_path):
        argv = write_exe(tmp_path, "done_ok.py", "print(' '.join(sys.argv[1:]))")
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": ["true"], "done": argv}))
        result = await mark_work_item_done(registry, "fake", "w1")
        assert result.strip() == "w1"

    async def test_unknown_adapter_raises(self):
        with pytest.raises(WorkItemError):
            await mark_work_item_done(WorkItemRegistry(), "nope", "w1")

    async def test_missing_done_hook_raises(self, tmp_path):
        argv = write_exe(tmp_path, "done_ok.py", "pass")
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": argv}))
        with pytest.raises(WorkItemError):
            await mark_work_item_done(registry, "fake", "w1")

    async def test_nonzero_exit_raises(self, tmp_path):
        argv = write_exe(tmp_path, "done_fail.py", "sys.stderr.write('nope'); sys.exit(4)")
        registry = WorkItemRegistry()
        registry.register(WorkItemAdapter.from_mapping({"name": "fake", "sync": ["true"], "done": argv}))
        with pytest.raises(WorkItemError):
            await mark_work_item_done(registry, "fake", "w1")


class TestProbeBacklog:
    async def test_idle_without_adapters(self, ctx):
        section = await probe_backlog(ctx)
        assert section.status == STATUS_IDLE
        assert section.data.get("backlog") == []

    async def test_unified_backlog_in_section_data(self, ctx, tmp_path):
        argv = write_exe(
            tmp_path,
            "sync_ok.py",
            f"print({json.dumps(item_payload('w1'))!r})",
        )
        ctx.config.work_items = WorkItemsConfig(adapters=[{"name": "fake", "sync": argv}])
        registry = MiseRegistry(include_core=False)
        registry.register("backlog", probe_backlog)
        snapshot = await registry.collect(ctx, sections=["backlog"])
        section = snapshot.section("backlog")
        assert section is not None
        assert section.status == STATUS_RIPE
        assert section.attention_count == 1
        assert [item["id"] for item in section.data["backlog"]] == ["w1"]
        assert section.data["item_count"] == 1
        assert section.data["adapters"][0]["name"] == "fake"
        assert section.data["adapters"][0]["status"] == "ok"
        assert section.pointers == ["https://example.invalid/w1"]

    async def test_fault_when_an_adapter_fails(self, ctx, tmp_path):
        ok_argv = write_exe(
            tmp_path,
            "sync_ok.py",
            f"print({json.dumps(item_payload('w1'))!r})",
        )
        bad_argv = write_exe(tmp_path, "sync_fail.py", "sys.exit(1)")
        ctx.config.work_items = WorkItemsConfig(
            adapters=[{"name": "ok", "sync": ok_argv}, {"name": "bad", "sync": bad_argv}]
        )
        registry = MiseRegistry(include_core=False)
        registry.register("backlog", probe_backlog)
        snapshot = await registry.collect(ctx, sections=["backlog"])
        section = snapshot.section("backlog")
        assert section is not None
        assert section.status == STATUS_FAULT
        assert len(section.data["backlog"]) == 1
        assert section.error and "bad" in section.error

    async def test_core_registry_includes_backlog(self):
        assert "backlog" in MiseRegistry().names()


class TestWorkItemCli:
    def _config(self, tmp_path, adapters) -> "object":
        from decafclaw.config import Config
        from decafclaw.config_types import AgentConfig

        config = Config(agent=AgentConfig(data_home=str(tmp_path), id="test-agent"))
        config.work_items = WorkItemsConfig(adapters=adapters)
        return config

    def test_done_success_returns_zero(self, tmp_path, capsys):
        log = tmp_path / "done.log"
        argv = write_exe(tmp_path, "done_ok.py", f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')")
        config = self._config(tmp_path, [{"name": "fake", "sync": ["true"], "done": argv}])
        code = main(["done", "fake", "w1"], config=config)
        assert code == 0
        assert log.read_text().strip() == "w1"

    def test_done_failure_returns_one(self, tmp_path, capsys):
        config = self._config(tmp_path, [{"name": "fake", "sync": ["true"]}])
        code = main(["done", "fake", "w1"], config=config)
        assert code == 1
        assert "done" in capsys.readouterr().err.lower()

    def test_unknown_command_returns_two(self, capsys):
        code = main(["nonsense"])
        assert code == 2
