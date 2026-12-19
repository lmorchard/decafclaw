"""Tests for the syntax-only JSON repair layer (``decafclaw.json_repair``).

The module originated for malformed tool-call arguments (#2223), where flat
objects dominate and the end-of-input closer injection masked a matching
bug: closer detection compared closing brackets against the stack of OPEN
brackets, so every legitimate closer was dropped as "stray". Flat inputs
still parsed (the injection re-supplied the closer), but nested structures —
arrays or objects inside an object — lost their inner closers and failed to
parse. These tests pin the nesting behavior.
"""

import pytest

from decafclaw.json_repair import JSONRepairError, repair_json


def test_flat_object_parses():
    assert repair_json('{"a": 1}') == {"a": 1}


def test_nested_array_inside_object_parses():
    text = '{"queries": ["alpha", "beta"], "depth": "deep"}'
    assert repair_json(text) == {"queries": ["alpha", "beta"], "depth": "deep"}


def test_nested_object_inside_object_parses():
    text = '{"outer": {"inner": [1, 2, 3]}}'
    assert repair_json(text) == {"outer": {"inner": [1, 2, 3]}}


def test_repeated_nested_arrays_parse():
    text = '{"a": [1, 2], "b": [3, 4], "c": {"d": [5]}}'
    assert repair_json(text) == {"a": [1, 2], "b": [3, 4], "c": {"d": [5]}}


def test_trailing_comma_still_repaired():
    assert repair_json('{"a": 1,}') == {"a": 1}


def test_missing_closers_still_supplied():
    assert repair_json('{"a": [1, 2') == {"a": [1, 2]}


def test_stray_closer_dropped():
    assert repair_json('{"a": 1}}') == {"a": 1}


def test_mismatched_closer_dropped_and_injected():
    # The inner "]" is missing; the wrong "}" is dropped, the end-of-input
    # pass supplies the correct closers.
    assert repair_json('{"a": [1, 2}}') == {"a": [1, 2]}


def test_single_quotes_still_converted():
    assert repair_json("{'a': ['x', 'y']}") == {"a": ["x", "y"]}


def test_unrepairable_raises():
    with pytest.raises(JSONRepairError):
        repair_json('{"a": ')
