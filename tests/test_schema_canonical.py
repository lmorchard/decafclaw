"""Lossless tool-schema canonicalization (#2261).

The load-bearing test here is ``test_accept_set_unchanged``: it does not merely
assert the emitted schema has no ``prefixItems``. It enumerates candidate
instances and asserts the original and canonicalized schemas classify every one
of them identically. A rewrite that only "stops the 400" could still narrow the
tool contract invisibly; this test is what makes "lossless" a checked claim
rather than a comment.
"""

import json
import pathlib

import pytest
from jsonschema import Draft202012Validator

from decafclaw.llm.providers.schema_canonical import (
    canonicalize_schema,
    canonicalize_tools,
)

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _load_homarr():
    return json.loads((FIXTURES / "homarr_tuple_schemas.json").read_text())


def _accepts(schema: dict, instance) -> bool:
    """Check ``instance`` against ``schema`` using an independent implementation.

    ``jsonschema`` is the reference implementation, not our code under test, so
    agreement here means the two schemas genuinely describe the same instances
    rather than that our transformer agrees with itself.

    Imported at module scope and not via ``importorskip``: ``jsonschema`` is a
    declared dependency, and a skip here would quietly retire the only test that
    proves the transform is lossless.
    """
    return Draft202012Validator(schema).is_valid(instance)


# --- the central claim: the transform does not change meaning ---------------

RGB = {
    "prefixItems": [{"type": "integer", "minimum": 0, "maximum": 255}] * 3,
    "items": False,
    "minItems": 3,
    "maxItems": 3,
    "type": "array",
}

RGB_INSTANCES = [
    [],  # too short
    [0, 0, 0],  # exact
    [255, 128, 1],  # exact, in range
    [256, 0, 0],  # value out of range
    [-1, 0, 0],  # value out of range
    [0, 0],  # too short
    [0, 0, 0, 0],  # too long
    [0, 0, "x"],  # wrong type
    [0.5, 0, 0],  # float, not integer
]


@pytest.mark.parametrize("instance", RGB_INSTANCES)
def test_accept_set_unchanged_rgb(instance):
    """Collapsing the real rgb tuple preserves accept/reject for each instance."""
    canonical, diags = canonicalize_schema(RGB)

    assert "prefixItems" not in canonical, "tuple should have collapsed"
    assert not diags

    assert _accepts(RGB, instance) == _accepts(canonical, instance)


def test_accept_set_unchanged_homarr_rgb():
    """Same claim, driven by the schema captured from the live Homarr server."""
    schema = _load_homarr()["mcp__homarr__smartHome_executeAction"]["properties"]["rgb"]
    canonical, diags = canonicalize_schema(schema)

    assert "prefixItems" not in canonical
    assert not diags

    for instance in RGB_INSTANCES:
        assert _accepts(schema, instance) == _accepts(canonical, instance), instance


def test_accept_set_unchanged_homarr_theme_colors():
    """The 10-entry string tuple: items already matches the entries."""
    schema = _load_homarr()["mcp__homarr__theme_update"]["properties"]["customTheme"]["anyOf"][0]["properties"][
        "theme"
    ]["properties"]["colors"]["additionalProperties"]
    canonical, diags = canonicalize_schema(schema)

    assert "prefixItems" not in canonical
    assert not diags
    assert canonical["items"] == {"type": "string"}
    assert canonical["minItems"] == 10

    instances = [
        {},  # a color map with no required keys
        {"a": "red"},  # one key, array too short
        {k: "x" for k in "abcdefghij"},  # exact length
        {k: "x" for k in "abcdefghij" + "k"},  # too long
        {k: 1 for k in "abcdefghij"},  # wrong value type
    ]
    for instance in instances:
        assert _accepts(schema, instance) == _accepts(canonical, instance), instance


# --- the real payloads that failed in production ---------------------------


def test_homarr_payloads_emit_no_prefix_items():
    """Both tools that produced the 400 now emit no prefixItems anywhere."""
    tools = [
        {"type": "function", "function": {"name": name, "parameters": schema}}
        for name, schema in _load_homarr().items()
    ]

    out = canonicalize_tools(tools)

    raw = json.dumps(out)
    assert "prefixItems" not in raw
    assert len(out) == len(tools)
    # The tools themselves survive, only their schemas are re-encoded.
    assert {t["function"]["name"] for t in out} == set(_load_homarr())


# --- no-op guarantees ------------------------------------------------------


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "string"}}},
        {"type": "array", "items": {"type": "string"}},  # already canonical
        {"type": "object", "properties": {}},
        {},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"type": "object", "properties": {"x": {"const": 1, "exclusiveMinimum": 0}}},
    ],
)
def test_no_tuple_means_no_change(schema):
    """Schemas without a uniform tuple come back untouched, with no diagnostics."""
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema
    assert not diags


def test_returns_same_list_when_nothing_changed():
    """An already-valid tool list is returned by identity, not rebuilt."""
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]

    assert canonicalize_tools(tools) is tools


def test_does_not_mutate_input():
    """The canonical registry schema must never be mutated in place."""
    schema = json.loads(json.dumps(RGB))
    before = json.dumps(schema, sort_keys=True)

    canonicalize_schema(schema)

    assert json.dumps(schema, sort_keys=True) == before


# --- the cases that must NOT be collapsed ----------------------------------


def _diagnoses(schema):
    _, diags = canonicalize_schema(schema)
    return diags


# Each entry is (name, schema, an instance whose verdict FLIPS under a naive
# unconditional collapse). The instance is chosen so that collapsing would
# change the accept/reject verdict — that is what makes these tests fail if a
# guard is removed, rather than merely re-asserting the schema came back
# unchanged. The direction of the flip is not asserted: a guard can be needed
# because the naive form narrows the contract (rejects something it should
# accept) or because it widens it (accepts something it should reject).
NON_COLLAPSIBLE = [
    (
        "non-uniform",
        {
            "prefixItems": [{"type": "integer"}, {"type": "string"}],
            "items": False,
            "minItems": 2,
            "maxItems": 2,
        },
        [1, "a"],  # naive items:{type:integer} rejects the string
    ),
    (
        "no items",
        {"prefixItems": [{"type": "integer"}] * 2, "minItems": 2},
        [1, 2, "trailing"],  # naive items:{type:integer} rejects the trailing value
    ),
    (
        "differing items",
        {
            "prefixItems": [{"type": "integer"}] * 2,
            "items": {"type": "string"},
            "minItems": 2,
        },
        [1, 2, "ok"],  # accepted originally; naive items:{type:integer} rejects it
    ),
    (
        "inconsistent bounds",
        {"prefixItems": [{"type": "string"}] * 2, "items": False, "maxItems": 5},
        ["a", "b", "c"],  # rejected originally (items:false caps at 2); naive accepts it
    ),
]


@pytest.mark.parametrize("name,schema,accepted", NON_COLLAPSIBLE, ids=[c[0] for c in NON_COLLAPSIBLE])
def test_non_collapsible_cases_are_left_alone(name, schema, accepted):
    """A tuple with no lossless collapse is reported and sent unchanged."""
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema, f"{name} must not be rewritten"
    assert diags, f"{name} must produce a diagnostic"


@pytest.mark.parametrize("name,schema,instance", NON_COLLAPSIBLE, ids=[c[0] for c in NON_COLLAPSIBLE])
def test_non_collapsible_cases_would_change_meaning_if_collapsed(name, schema, instance):
    """Prove each guarded case genuinely needs the guard.

    Asserts that the naive transform the guard prevents classifies this
    instance differently from the original. Without this test, a transformer
    that collapsed unconditionally would still satisfy every shape assertion.
    """
    naive = {k: v for k, v in schema.items() if k != "prefixItems"}
    naive["items"] = schema["prefixItems"][0]

    assert _accepts(schema, instance) != _accepts(naive, instance), (
        f"{name}: fixture instance does not discriminate — the guard may be untested"
    )


def test_non_uniform_tuple_is_reported_not_mangled():
    """Mixed positions have no lossless collapse: report, leave intact."""
    schema = {
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "items": False,
        "minItems": 2,
        "maxItems": 2,
    }
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema
    assert any("non-uniform" in d for d in diags)


def test_uniform_tuple_without_items_is_reported():
    """No `items` means trailing values are allowed; `items: A` would reject them."""
    schema = {"prefixItems": [{"type": "integer"}] * 2, "minItems": 2}
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema
    assert any("no `items`" in d for d in diags)


def test_uniform_tuple_with_differing_items_is_reported():
    """`items` constrains trailing values differently; collapse would change meaning."""
    schema = {
        "prefixItems": [{"type": "integer"}] * 2,
        "items": {"type": "string"},
        "minItems": 2,
    }
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema
    assert any("differs" in d for d in diags)


def test_items_false_gets_max_items_bound():
    """`items: false` with no maxItems: collapsing must keep the length cap."""
    schema = {"prefixItems": [{"type": "string"}] * 2, "items": False}
    canonical, diags = canonicalize_schema(schema)

    assert "prefixItems" not in canonical
    assert canonical["items"] == {"type": "string"}
    assert canonical["maxItems"] == 2
    assert not diags

    for instance in [["a"], ["a", "b"], ["a", "b", "c"], [1, 2]]:
        assert _accepts(schema, instance) == _accepts(canonical, instance), instance


def test_inconsistent_items_false_bounds_not_collapsed():
    """`items: false` with maxItems != tuple length is self-contradictory."""
    schema = {"prefixItems": [{"type": "string"}] * 2, "items": False, "maxItems": 5}
    canonical, diags = canonicalize_schema(schema)

    assert canonical == schema
    assert any("inconsistent bounds" in d for d in diags)


# --- recursion -------------------------------------------------------------


def test_collapses_tuples_nested_in_combinators_and_maps():
    """Tuples are found through properties, anyOf, defs and additionalProperties."""
    tuple_schema = {"prefixItems": [{"type": "integer"}] * 3, "items": False, "minItems": 3, "maxItems": 3}
    schema = {
        "type": "object",
        "properties": {"direct": tuple_schema},
        "anyOf": [{"type": "object", "properties": {"deep": tuple_schema}}],
        "defs": {"T": tuple_schema},
        "additionalProperties": tuple_schema,
    }
    canonical, diags = canonicalize_schema(schema)

    assert "prefixItems" not in json.dumps(canonical)
    assert not diags


def test_diagnostic_path_points_at_the_offending_site():
    """A diagnostic names where the uncollapsed tuple sits, to be actionable."""
    schema = {
        "type": "object",
        "properties": {"outer": {"anyOf": [{"prefixItems": [{"type": "a"}, {"type": "b"}], "items": False}]}},
    }
    _, diags = canonicalize_schema(schema)

    assert diags
    assert "properties.outer.anyOf[0]" in diags[0]


# --- the invariant the issue actually asks for -----------------------------


def test_no_code_path_decides_schema_shape_from_model_id():
    """Schema shape must not be inferred from a model id (issue #2261).

    The canonicalizer is the only place shape decisions are made, and it takes
    no model argument at all.
    """
    import inspect

    from decafclaw.llm.providers import schema_canonical

    for name in ("canonicalize_schema", "canonicalize_tools"):
        params = inspect.signature(getattr(schema_canonical, name)).parameters
        assert not any("model" in p.lower() for p in params), name
