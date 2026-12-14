"""Unit + wiring tests for the compaction assertions added for issue #1832.

Covers the four new ``expect`` fields in ``decafclaw.eval.runner``:

- ``compaction_occurred`` — asserts on the real ``compaction_end`` event
  published by ``compact_history`` on the case's event bus, not a proxy.
- ``history_tokens_after`` / ``message_count_after`` — comparative
  expressions (``"< 0.6 * before"``) against the pre-compaction value.
- ``archived_roles_not_contains`` — roles that must not survive into the
  compacted-history sidecar.

Also covers the ``expect``-key validation convention (unknown keys raise,
mirroring ``_KNOWN_SETUP_KEYS``) and the docs-parity keeper test.
"""

import pathlib
import re

import pytest
import yaml

from decafclaw.eval.runner import (
    _KNOWN_EXPECT_KEYS,
    _check_assertions,
    _eval_numeric_expr,
    _expect_of,
    _split_comparison,
    run_test,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _event(
    *,
    success=True,
    before_messages=12,
    after_messages=4,
    history_tokens_before=9000,
    history_tokens_after=3000,
    estimated_tokens_before=8000,
    estimated_tokens_after=2500,
):
    """Build a ``compaction_end`` event dict as published by compact_history."""
    return {
        "type": "compaction_end",
        "success": success,
        "before_messages": before_messages,
        "after_messages": after_messages,
        "elapsed_sec": 1.2,
        "estimated_tokens_before": estimated_tokens_before,
        "estimated_tokens_after": estimated_tokens_after,
        "history_tokens_before": history_tokens_before,
        "history_tokens_after": history_tokens_after,
    }


def _check(test_case, *, compaction_events=None, compacted_history=None):
    return _check_assertions(
        test_case,
        "response text",
        0,
        tool_errors=0,
        tool_names=[],
        compaction_events=compaction_events,
        compacted_history=compacted_history,
    )


# --- comparison expression splitting ---


def test_split_comparison_extracts_op_and_rhs():
    assert _split_comparison("< 0.6 * before") == ("<", "0.6 * before")
    assert _split_comparison("<= 6") == ("<=", "6")
    assert _split_comparison(">=before") == (">=", "before")
    assert _split_comparison("== 5") == ("==", "5")
    assert _split_comparison("!= 5") == ("!=", "5")
    assert _split_comparison("> 3") == (">", "3")


def test_split_comparison_requires_operator():
    with pytest.raises(ValueError, match="before"):
        # Error message should show the expected shape.
        _split_comparison("0.6 * before")


def test_split_comparison_requires_rhs():
    with pytest.raises(ValueError, match="right-hand side"):
        _split_comparison("<=")


# --- arithmetic evaluation over `before` ---


def test_eval_numeric_expr_resolves_before():
    assert _eval_numeric_expr("before", before=1000) == 1000


def test_eval_numeric_expr_arithmetic():
    assert _eval_numeric_expr("0.6 * before", before=1000) == 600
    assert _eval_numeric_expr("before / 2 + 10", before=100) == 60
    assert _eval_numeric_expr("-5", before=0) == -5


def test_eval_numeric_expr_rejects_unknown_name():
    with pytest.raises(ValueError, match="tokens"):
        _eval_numeric_expr("tokens * 2", before=1000)


def test_eval_numeric_expr_rejects_calls():
    with pytest.raises(ValueError, match="unsupported"):
        _eval_numeric_expr("len(before)", before=1000)


def test_eval_numeric_expr_rejects_string_literal():
    with pytest.raises(ValueError, match="numeric"):
        _eval_numeric_expr("'abc'", before=1000)


def test_eval_numeric_expr_rejects_bool_literal():
    with pytest.raises(ValueError, match="numeric"):
        _eval_numeric_expr("True", before=1000)


def test_eval_numeric_expr_syntax_error_raises_valueerror():
    with pytest.raises(ValueError, match="arithmetic"):
        _eval_numeric_expr("0.6 *", before=1000)


# --- compaction_occurred ---


def test_compaction_occurred_true_passes_on_success_event():
    test_case = {"expect": {"compaction_occurred": True}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert passed, reason


def test_compaction_occurred_true_fails_without_events():
    test_case = {"expect": {"compaction_occurred": True}}
    passed, reason = _check(test_case, compaction_events=[])
    assert not passed
    assert "compaction_end" in reason


def test_compaction_occurred_true_fails_when_all_passes_failed():
    """A pass that ran but errored is not a compaction that occurred."""
    test_case = {"expect": {"compaction_occurred": True}}
    passed, reason = _check(test_case, compaction_events=[_event(success=False)])
    assert not passed
    assert "failed" in reason


def test_compaction_occurred_false_passes_without_success():
    test_case = {"expect": {"compaction_occurred": False}}
    passed, reason = _check(test_case, compaction_events=[])
    assert passed, reason
    # A failed pass also counts as "no successful compaction".
    passed, reason = _check(test_case, compaction_events=[_event(success=False)])
    assert passed, reason


def test_compaction_occurred_false_fails_on_success_event():
    test_case = {"expect": {"compaction_occurred": False}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert not passed
    assert "compaction" in reason.lower()


def test_compaction_occurred_must_be_bool():
    """A quoted `true` (string) is an authoring mistake — raise, don't guess."""
    test_case = {"expect": {"compaction_occurred": "true"}}
    with pytest.raises(ValueError, match="compaction_occurred"):
        _check(test_case, compaction_events=[_event()])


def test_compaction_assertions_use_the_last_successful_event():
    """With several passes, comparative assertions read the latest success."""
    events = [_event(success=False), _event(history_tokens_before=1000, history_tokens_after=400)]
    test_case = {"expect": {"history_tokens_after": "< 0.6 * before"}}
    passed, reason = _check(test_case, compaction_events=events)
    assert passed, reason
    # 400 < 0.6 * 1000 = 600 → passes; the failed first event is ignored.


# --- history_tokens_after ---


def test_history_tokens_after_comparative_passes():
    test_case = {"expect": {"history_tokens_after": "< 0.6 * before"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert passed, reason  # 3000 < 0.6 * 9000 = 5400


def test_history_tokens_after_fails_loudly_when_history_did_not_shrink():
    """The #1823-shaped defect: compaction ran but history did not shrink."""
    test_case = {"expect": {"history_tokens_after": "< before"}}
    passed, reason = _check(
        test_case,
        compaction_events=[_event(history_tokens_before=9000, history_tokens_after=9000)],
    )
    assert not passed
    assert "9000" in reason  # the actual value is reported


def test_history_tokens_after_literal_threshold():
    test_case = {"expect": {"history_tokens_after": "< 5000"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert passed, reason  # 3000 < 5000
    test_case = {"expect": {"history_tokens_after": "< 1000"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert not passed  # 3000 >= 1000


def test_history_tokens_after_without_compaction_fails_loudly():
    test_case = {"expect": {"history_tokens_after": "< before"}}
    passed, reason = _check(test_case, compaction_events=[])
    assert not passed
    assert "compaction" in reason.lower()


def test_history_tokens_after_with_only_failed_compaction_fails():
    test_case = {"expect": {"history_tokens_after": "< before"}}
    passed, reason = _check(test_case, compaction_events=[_event(success=False)])
    assert not passed
    assert "failed" in reason


def test_history_tokens_after_non_string_spec_raises():
    test_case = {"expect": {"history_tokens_after": 5000}}
    with pytest.raises(ValueError, match="history_tokens_after"):
        _check(test_case, compaction_events=[_event()])


def test_history_tokens_after_missing_value_fails():
    """A success event without the post-compaction estimate cannot be compared."""
    event = _event()
    del event["history_tokens_after"]
    test_case = {"expect": {"history_tokens_after": "< before"}}
    passed, reason = _check(test_case, compaction_events=[event])
    assert not passed
    assert "history_tokens_after" in reason


def test_history_tokens_after_division_by_zero_fails_as_assertion():
    test_case = {"expect": {"history_tokens_after": "< 10 / before"}}
    passed, reason = _check(
        test_case,
        compaction_events=[_event(history_tokens_before=0, history_tokens_after=0)],
    )
    assert not passed
    assert "zero" in reason


# --- message_count_after ---


def test_message_count_after_comparative_passes():
    test_case = {"expect": {"message_count_after": "< before"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert passed, reason  # 4 < 12


def test_message_count_after_fails_when_not_shrunk():
    test_case = {"expect": {"message_count_after": "< before"}}
    passed, reason = _check(
        test_case,
        compaction_events=[_event(before_messages=10, after_messages=10)],
    )
    assert not passed
    assert "10" in reason


def test_message_count_after_literal_threshold():
    test_case = {"expect": {"message_count_after": "<= 4"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert passed, reason
    test_case = {"expect": {"message_count_after": "<= 3"}}
    passed, reason = _check(test_case, compaction_events=[_event()])
    assert not passed


def test_message_count_after_without_compaction_fails_loudly():
    test_case = {"expect": {"message_count_after": "< before"}}
    passed, reason = _check(test_case, compaction_events=[])
    assert not passed
    assert "compaction" in reason.lower()


# --- archived_roles_not_contains ---


def test_archived_roles_not_contains_fails_when_role_survives():
    test_case = {"expect": {"archived_roles_not_contains": "tool"}}
    compacted = [
        {"role": "user", "content": "[Conversation summary]: ..."},
        {"role": "tool", "tool_call_id": "c1", "content": "big result"},
    ]
    passed, reason = _check(test_case, compacted_history=compacted)
    assert not passed
    assert "tool" in reason


def test_archived_roles_not_contains_passes_when_absent():
    test_case = {"expect": {"archived_roles_not_contains": "tool"}}
    compacted = [
        {"role": "user", "content": "[Conversation summary]: ..."},
        {"role": "assistant", "content": "ok"},
    ]
    passed, reason = _check(test_case, compacted_history=compacted)
    assert passed, reason


def test_archived_roles_not_contains_list_form():
    test_case = {"expect": {"archived_roles_not_contains": ["tool", "wake_trigger"]}}
    compacted = [{"role": "user", "content": "summary"}, {"role": "wake_trigger", "content": "BACKGROUND_WAKE_OK"}]
    passed, reason = _check(test_case, compacted_history=compacted)
    assert not passed
    assert "wake_trigger" in reason


def test_archived_roles_not_contains_vacuous_without_sidecar():
    """No compaction sidecar → nothing survived → passes. Pair with
    ``compaction_occurred: true`` when the case must compact."""
    test_case = {"expect": {"archived_roles_not_contains": "tool"}}
    passed, reason = _check(test_case, compacted_history=None)
    assert passed, reason


# --- expect-key validation (typo convention, mirrors _KNOWN_SETUP_KEYS) ---


def test_unknown_expect_key_raises():
    with pytest.raises(ValueError, match="nonesuch"):
        _expect_of({"expect": {"nonesuch": 1}})


def test_typo_of_compaction_key_raises():
    """`compaction_occured` (missing an 'r') must fail, not silently skip."""
    with pytest.raises(ValueError, match="compaction_occured"):
        _expect_of({"expect": {"compaction_occured": True}})


def test_unknown_expect_key_error_lists_valid_keys():
    with pytest.raises(ValueError, match="compaction_occurred"):
        _expect_of({"expect": {"nonesuch": 1}})


def test_all_known_expect_keys_accepted():
    """Every documented key passes validation — the allowlist never drifts
    narrower than the readers."""
    expect = {
        "response_contains": "x",
        "response_contains_all": "x",
        "response_not_contains": "y",
        "max_tool_calls": 1,
        "max_tool_errors": 0,
        "expect_tool": "x",
        "expect_no_tool": "y",
        "expect_tool_count_by_name": {"x": 1},
        "expect_tool_args": {"tool": "x", "args": {}},
        "compaction_occurred": True,
        "history_tokens_after": "< before",
        "message_count_after": "< before",
        "archived_roles_not_contains": "tool",
    }
    assert set(expect) == set(_KNOWN_EXPECT_KEYS)
    assert _expect_of({"expect": expect}) == expect


def test_null_expect_treated_as_empty():
    assert _expect_of({"expect": None}) == {}
    assert _expect_of({}) == {}


def test_non_mapping_expect_raises():
    with pytest.raises(ValueError, match="expect must be a mapping"):
        _expect_of({"expect": ["response_contains"]})


def test_non_string_expect_key_raises_valueerror():
    """YAML resolves `on:` to True; the error must stay a clear ValueError."""
    with pytest.raises(ValueError, match="unknown expect key"):
        _expect_of({"expect": {True: 1}})


def test_known_expect_keys_match_docs():
    """`_KNOWN_EXPECT_KEYS` must match the docs/testing/eval-loop.md table.

    Same keeper pattern as ``test_known_setup_keys_match_docs``: adding an
    assertion requires touching both the code and the docs table, and
    forgetting either fails here.
    """
    doc = (_REPO_ROOT / "docs" / "testing" / "eval-loop.md").read_text()
    section = doc.split("### Expect assertions", 1)[1]
    section = section.split("\n### ", 1)[0]
    documented = set(re.findall(r"^\| `(\w+)` \|", section, re.M))
    assert documented == set(_KNOWN_EXPECT_KEYS), (
        f"docs-only: {sorted(documented - set(_KNOWN_EXPECT_KEYS))}, "
        f"code-only: {sorted(set(_KNOWN_EXPECT_KEYS) - documented)}"
    )


def _iter_eval_cases():
    root = _REPO_ROOT / "evals"
    for path in sorted(root.rglob("*.yaml")):
        cases = yaml.safe_load(path.read_text()) or []
        if not isinstance(cases, list):
            continue
        for case in cases:
            if isinstance(case, dict):
                yield path, case


def test_every_eval_yaml_expect_validates():
    """Run the production validator over every real eval case's expect block.

    A typo'd or misplaced assertion key fails here — free and instant —
    instead of partway through a paid eval run.
    """
    failures = []
    checked = 0
    for path, case in _iter_eval_cases():
        blocks = []
        if case.get("expect") is not None:
            blocks.append(case["expect"])
        for turn in case.get("turns") or []:
            if isinstance(turn, dict) and turn.get("expect") is not None:
                blocks.append(turn["expect"])
        for block in blocks:
            checked += 1
            try:
                _expect_of({"expect": block})
            except ValueError as exc:
                failures.append(f"{path.name}::{case.get('name')}: {exc}")
    assert not failures, "invalid expect in eval YAML:\n" + "\n".join(failures)
    # Guard against the walk going vacuous if the suite is restructured.
    assert checked > 50, f"expected many expect blocks, walked only {checked}"


# --- run_test wiring: the events come from the real bus, not a proxy ---


@pytest.mark.asyncio
async def test_run_test_captures_real_compaction_events(tmp_path, monkeypatch):
    """A compaction_end published on the case bus satisfies the assertions."""
    from decafclaw.media import ToolResult

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        await ctx.publish(
            "compaction_end",
            success=True,
            before_messages=12,
            after_messages=4,
            elapsed_sec=1.2,
            estimated_tokens_before=8000,
            estimated_tokens_after=2500,
            history_tokens_before=9000,
            history_tokens_after=3000,
        )
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    from decafclaw.config import Config
    from decafclaw.eval.runner import _build_test_config

    config = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(
        config,
        {
            "name": "compaction-occurred",
            "input": "hello",
            "expect": {
                "compaction_occurred": True,
                "history_tokens_after": "< before",
                "message_count_after": "< before",
            },
        },
    )
    assert result["status"] == "pass", result.get("failure_reason")


@pytest.mark.asyncio
async def test_run_test_fails_when_expected_compaction_absent(tmp_path, monkeypatch):
    from decafclaw.media import ToolResult

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    from decafclaw.config import Config
    from decafclaw.eval.runner import _build_test_config

    config = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(
        config,
        {"name": "no-compaction", "input": "hello", "expect": {"compaction_occurred": True}},
    )
    assert result["status"] == "fail"
    assert "compaction" in (result.get("failure_reason") or "").lower()


@pytest.mark.asyncio
async def test_run_test_archived_roles_reads_compacted_sidecar(tmp_path, monkeypatch):
    """`archived_roles_not_contains` inspects the persisted compacted
    history, so a tool row that survived compaction fails the case."""
    from decafclaw.archive import write_compacted_history
    from decafclaw.config import Config
    from decafclaw.eval.runner import _build_test_config
    from decafclaw.media import ToolResult

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        write_compacted_history(
            ctx.config,
            ctx.key(),
            [
                {"role": "user", "content": "[Conversation summary]: did some work"},
                {"role": "assistant", "content": "continuing"},
                {"role": "tool", "tool_call_id": "c1", "content": "stale tool output"},
            ],
        )
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    config = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(
        config,
        {
            "name": "tool-survived",
            "input": "hello",
            "expect": {"archived_roles_not_contains": "tool"},
        },
    )
    assert result["status"] == "fail"
    assert "tool" in (result.get("failure_reason") or "")

    # Same wiring, no surviving tool row → passes.
    async def _fake_turn_clean(ctx, user_message, history, *args, **kwargs):
        write_compacted_history(
            ctx.config,
            ctx.key(),
            [
                {"role": "user", "content": "[Conversation summary]: did some work"},
                {"role": "assistant", "content": "continuing"},
            ],
        )
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn_clean)
    result = await run_test(
        config,
        {
            "name": "tool-dropped",
            "input": "hello",
            "expect": {"archived_roles_not_contains": "tool"},
        },
    )
    assert result["status"] == "pass", result.get("failure_reason")


@pytest.mark.asyncio
async def test_run_test_unknown_expect_key_raises(tmp_path, monkeypatch):
    from decafclaw.config import Config
    from decafclaw.eval.runner import _build_test_config
    from decafclaw.media import ToolResult

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)
    config = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    with pytest.raises(ValueError, match="compaction_occured"):
        await run_test(
            config,
            {"name": "typo", "input": "hello", "expect": {"compaction_occured": True}},
        )


# --- eval-mode extension mounting (#1833) ---


@pytest.mark.asyncio
async def test_run_test_mounts_compaction_extension(tmp_path, monkeypatch):
    """Eval mode must mount the compaction extension on the case's bus.

    ``find_compaction_extension`` only sees extensions registered on this
    case's manager; without a compaction entry there it returns None,
    proactive compaction is skipped, and every compaction assertion fails
    with "no compaction_end event observed" no matter what the case
    configures. The fake turn inspects the live context: if the mounting
    regresses, nothing is found and the case fails.
    """
    from decafclaw.config import Config
    from decafclaw.eval.runner import _build_test_config, run_test
    from decafclaw.extensions.compaction import find_compaction_extension
    from decafclaw.media import ToolResult

    seen: list = []

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        seen.append(find_compaction_extension(ctx))
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    config = _build_test_config(Config(), {"setup": {}}, str(tmp_path))
    result = await run_test(config, {"name": "mount", "input": "hello", "expect": {}})
    assert result["status"] == "pass", result.get("failure_reason")
    assert seen and seen[0] is not None, "compaction extension was not mounted for eval turns"


@pytest.mark.asyncio
async def test_run_test_respects_explicit_compaction_disable(tmp_path, monkeypatch):
    """A base config with ``extensions.compaction.enabled: false`` keeps
    compaction off in eval mode — the default mount must not resurrect it."""
    from dataclasses import replace

    from decafclaw.config import Config
    from decafclaw.config_types import ExtensionConfig
    from decafclaw.eval.runner import _build_test_config, run_test
    from decafclaw.extensions.compaction import find_compaction_extension
    from decafclaw.media import ToolResult

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        assert find_compaction_extension(ctx) is None, "explicitly disabled compaction was mounted anyway"
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    base = replace(
        Config(),
        extensions={
            "compaction": ExtensionConfig(enabled=False, type="compaction", options={}),
        },
    )
    config = _build_test_config(base, {"setup": {}}, str(tmp_path))
    result = await run_test(config, {"name": "disabled", "input": "hello", "expect": {}})
    assert result["status"] == "pass", result.get("failure_reason")


@pytest.mark.asyncio
async def test_run_test_no_default_reflection_mount_under_noncanonical_key(tmp_path, monkeypatch):
    """A base config carrying a reflection-type extension under a
    non-canonical key name must not also receive the default reflection
    mount.

    The compaction side suppresses its default mount with a type-aware
    check; the reflection check must align, or a config with
    ``extensions: {judge: {type: reflection}}`` would get a second,
    default reflection extension mounted on top of the author's own.
    """
    from dataclasses import replace

    from decafclaw.config import Config
    from decafclaw.config_types import ExtensionConfig
    from decafclaw.eval.runner import _build_test_config, run_test
    from decafclaw.extensions.reflection import ReflectionExtension
    from decafclaw.media import ToolResult

    counts: list[int] = []

    async def _fake_turn(ctx, user_message, history, *args, **kwargs):
        manager = ctx.extension_manager
        counts.append(
            sum(
                1
                for name in manager.list_extensions()
                if manager.is_enabled(name) and isinstance(manager.get(name), ReflectionExtension)
            )
        )
        history.append({"role": "assistant", "content": "ok"})
        return ToolResult(text="ok")

    monkeypatch.setattr("decafclaw.eval.runner.run_agent_turn", _fake_turn)

    base = replace(
        Config(),
        extensions={
            "judge": ExtensionConfig(enabled=True, type="reflection", options={}),
        },
    )
    config = _build_test_config(base, {"setup": {}}, str(tmp_path))
    result = await run_test(config, {"name": "no-double-mount", "input": "hello", "expect": {}})
    assert result["status"] == "pass", result.get("failure_reason")
    assert counts == [1], f"expected exactly one reflection extension, got {counts}"
