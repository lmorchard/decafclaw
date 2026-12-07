"""The standing guard for Vertex tool declarations (#2254).

Why this file exists
--------------------
Vertex's ``FunctionDeclaration`` carries the parameter schema in one of two
fields:

* ``parameters`` — a 25-field OpenAPI-3.0-ish protobuf. Unknown keywords are
  rejected with HTTP 400 ``Unknown name "X"``. Adapting schemas to it required a
  denylist, and every new MCP server that emitted an unfamiliar keyword broke
  every Vertex request. The denylist was patched at least three times
  (#424 ``$schema``, then ``const``/``exclusiveMinimum``/``not``) and was
  always one MCP server behind.
* ``parametersJsonSchema`` — typed ``any``, "in JSON Schema format". Accepts
  the full spec.

We now emit ``parametersJsonSchema``. That removes the denylist, but it also
removes Google's validation: a malformed declaration fails only at request
time, or silently produces a model calling tools with wrong arguments. This
module restores the check locally, against Google's own published contract.

The contract comes from Google's discovery document, which
``google-api-python-client`` (already a dependency) knows how to read. No new
dependency, no hand-maintained keyword list.

Two traps that make a naive version of this guard useless
---------------------------------------------------------
1. **JSON Schema ignores unknown keywords; protobuf rejects them.** Without
   ``additionalProperties: false`` on the symbol definitions, every invalid
   declaration validates and the guard silently passes everything.
2. **The discovery doc is not valid JSON Schema as-is.** ``type: "any"`` is a
   Google pseudo-type, ``$ref`` holds a bare type name, and enums are proto
   names (``OBJECT``) while the wire accepts lowercase (``object``).

The checked-in snapshot means CI never needs the network. Refresh it with
``python scripts/refresh_vertex_discovery_doc.py`` when Google publishes a new
contract.
"""

import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

from decafclaw.llm.providers.vertex import (  # noqa: E402
    _build_request_body,
    _normalize_tool_schema,
)

DOC_PATH = Path(__file__).parent / "fixtures" / "vertex_discovery_v1.json"


def _load_contract() -> dict:
    """Load the committed discovery snapshot and make it a usable validator."""
    doc = json.loads(DOC_PATH.read_text())
    schemas = doc["schemas"]

    def normalize(node):
        if isinstance(node, list):
            return [normalize(x) for x in node]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key == "type" and value == "any":
                # Google's unconstrained pseudo-type; JSON Schema spells it {}.
                continue
            if key == "$ref" and isinstance(value, str) and not value.startswith("#"):
                out[key] = f"#/definitions/{value}"
            elif key == "enum" and isinstance(value, list) and all(isinstance(v, str) for v in value):
                # Proto names (OBJECT) vs wire values (object).
                out[key] = [v.lower() for v in value]
            else:
                out[key] = normalize(value)
        return out

    schemas = normalize(schemas)
    # Trap 1: close every symbol so unknown keywords are rejected, as protobuf
    # does. Open-world JSON Schema validation would accept anything.
    for schema in schemas.values():
        if isinstance(schema, dict) and "properties" in schema:
            schema["additionalProperties"] = False

    root = dict(schemas["GoogleCloudAiplatformV1FunctionDeclaration"])
    root["$schema"] = "http://json-schema.org/draft-07/schema#"
    root["definitions"] = schemas
    return root


@pytest.fixture(scope="module")
def contract() -> dict:
    if not DOC_PATH.exists():
        pytest.skip(f"discovery snapshot missing: {DOC_PATH}")
    return _load_contract()


def _errors(declaration: dict, contract: dict) -> list[str]:
    validator = jsonschema.Draft7Validator(contract)
    return [
        f"{'/'.join(str(p) for p in err.absolute_path) or '<root>'}: {err.message}"
        for err in validator.iter_errors(declaration)
    ]


# -- The guard: our emitted declarations validate against Google's contract -----


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param({"type": "object", "properties": {"a": {"type": "string"}}}, id="plain"),
        pytest.param(
            {"type": "object", "properties": {"kind": {"type": "string", "const": "empty"}}},
            id="const",
        ),
        pytest.param(
            {"type": "object", "properties": {"n": {"type": "integer", "exclusiveMinimum": 0}}},
            id="exclusiveMinimum",
        ),
        pytest.param(
            {"type": "object", "properties": {"either": {"oneOf": [{"type": "string"}]}}},
            id="oneOf",
        ),
        pytest.param({"type": "object", "properties": {"n": {"type": ["string", "null"]}}}, id="type-list"),
        pytest.param(
            {"type": "object", "properties": {"t": {"type": "array", "items": False}}},
            id="boolean-items",
        ),
        pytest.param(
            {"type": "object", "properties": {"t": {"type": "array", "prefixItems": [{"type": "string"}]}}},
            id="prefixItems",
        ),
        pytest.param(
            {
                "type": "object",
                "properties": {"t": {"type": "array", "items": {"type": "string"}, "uniqueItems": True}},
            },
            id="uniqueItems",
        ),
    ],
)
def test_emitted_declaration_satisfies_the_published_contract(schema, contract):
    """Every construct that used to be stripped must now survive and validate.

    This is the inverted form of the old denylist tests: the point is that the
    keyword is *present* in the emitted declaration, and that the whole
    declaration still validates.
    """
    body = _build_request_body(
        [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "t", "description": "d", "parameters": schema}}],
    )
    declaration = body["tools"][0]["functionDeclarations"][0]

    assert "parametersJsonSchema" in declaration, "must emit parametersJsonSchema (#2254)"
    assert "parameters" not in declaration, "the narrow proto field must not be used"

    errors = _errors(declaration, contract)
    assert not errors, f"declaration rejected by Google's contract: {errors}"


def test_the_guard_actually_catches_a_broken_declaration(contract):
    """Prove the guard is not vacuous.

    Protobuf rejects ``const`` under ``parameters`` with HTTP 400. If this
    assertion ever passes silently, the guard has lost its teeth (most likely
    because ``additionalProperties: false`` was dropped while normalizing).
    """
    bad = {
        "name": "t",
        "description": "d",
        "parameters": {
            "type": "object",
            "properties": {"kind": {"type": "string", "const": "empty"}},
        },
    }
    errors = _errors(bad, contract)
    assert errors, "guard failed to reject `const` under the narrow proto field"
    assert any("const" in e for e in errors), errors


def test_guard_rejects_keywords_outside_the_proto_contract(contract):
    """A few representative rejections, each naming the offending keyword."""
    cases = {
        "const": {"type": "object", "properties": {"k": {"type": "string", "const": "x"}}},
        "exclusiveMinimum": {"type": "object", "properties": {"n": {"type": "integer", "exclusiveMinimum": 0}}},
        "oneOf": {"type": "object", "properties": {"e": {"oneOf": [{"type": "string"}]}}},
        "$schema": {"type": "object", "$schema": "https://json-schema.org/draft/2020-12/schema", "properties": {}},
    }
    for keyword, schema in cases.items():
        decl = {"name": "t", "description": "d", "parameters": schema}
        errors = _errors(decl, contract)
        assert any(keyword in e for e in errors), f"{keyword} not reported: {errors}"


# -- Dialect normalization -----------------------------------------------------


def test_defs_and_refs_are_relocated_to_vertex_dialect():
    """Vertex has no ``$defs``/``$ref``; it has root ``defs`` and ``ref``."""
    schema = {
        "$defs": {"Color": {"type": "string", "enum": ["red"]}},
        "type": "object",
        "properties": {"c": {"$ref": "#/$defs/Color"}},
    }
    normalized, _ = _normalize_tool_schema(schema)

    assert "$defs" not in normalized and "$ref" not in json.dumps(normalized)
    assert "Color" in normalized["defs"]
    assert normalized["properties"]["c"]["ref"] == "#/defs/Color"


def test_required_field_ref_cycle_is_cut():
    """Vertex refuses a ref loop through required fields; this is the only
    structural edit we still make. Confirm it is cut and the rest survives."""
    schema = {
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "child": {"$ref": "#/$defs/Node"},
                },
                "required": ["name", "child"],
            }
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Node"}},
    }
    normalized, diags = _normalize_tool_schema(schema)

    assert any("reference cycle" in d for d in diags), diags
    node = normalized["defs"]["Node"]
    # Non-cyclic constraints survive untouched.
    assert node["properties"]["name"] == {"type": "string"}
    assert node["required"] == ["name", "child"]
    # The looping edge is a stub, not a dangling ref.
    assert "ref" not in node["properties"]["child"]
    assert node["properties"]["child"]["type"] == "object"


def test_optional_ref_cycle_is_left_alone():
    """Vertex *accepts* a loop through a nullable/optional path, so cutting it
    would throw away real structure for no reason."""
    schema = {
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"child": {"anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}]}},
            }
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Node"}},
    }
    normalized, diags = _normalize_tool_schema(schema)
    child = normalized["defs"]["Node"]["properties"]["child"]
    assert child["anyOf"][0].get("ref") == "#/defs/Node", "optional loop should be preserved"
    assert not any("cycle" in d for d in diags), diags


def test_optional_property_cycle_is_left_alone():
    """A loop through a non-required property is satisfiable (omit the
    property), so Vertex accepts it and we must not cut it."""
    schema = {
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "child": {"$ref": "#/$defs/Node"}},
                "required": ["name"],
            }
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Node"}},
    }
    normalized, diags = _normalize_tool_schema(schema)
    assert normalized["defs"]["Node"]["properties"]["child"].get("ref") == "#/defs/Node"
    assert not any("cycle" in d for d in diags), diags


def test_zero_length_array_cycle_is_left_alone():
    """An array that may be empty can terminate the recursion, so Vertex
    accepts the loop."""
    schema = {
        "$defs": {
            "Tree": {
                "type": "object",
                "properties": {"kids": {"type": "array", "items": {"$ref": "#/$defs/Tree"}}},
            }
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Tree"}},
    }
    normalized, diags = _normalize_tool_schema(schema)
    assert normalized["defs"]["Tree"]["properties"]["kids"]["items"].get("ref") == "#/defs/Tree"
    assert not any("cycle" in d for d in diags), diags


def test_min_items_forced_array_cycle_is_cut():
    """With ``minItems: 1`` the array cannot terminate the recursion, so the
    loop is genuinely unsafe and must be cut."""
    schema = {
        "$defs": {
            "Tree": {
                "type": "object",
                "properties": {
                    "kids": {
                        "type": "array",
                        "items": {"$ref": "#/$defs/Tree"},
                        "minItems": 1,
                    }
                },
                "required": ["kids"],
            }
        },
        "type": "object",
        "properties": {"root": {"$ref": "#/$defs/Tree"}},
    }
    normalized, diags = _normalize_tool_schema(schema)
    assert any("cycle" in d for d in diags), diags


def test_external_ref_is_reported_and_dropped():
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "https://example.com/s.json#/Foo", "description": "keep me"}},
    }
    normalized, diags = _normalize_tool_schema(schema)
    assert any("non-local ref" in d for d in diags), diags
    assert "ref" not in normalized["properties"]["x"]
    assert normalized["properties"]["x"]["description"] == "keep me"


def test_normalization_does_not_mutate_the_canonical_schema():
    """The registry schema is shared with other providers; it must survive."""
    schema = {
        "$defs": {"N": {"type": "object", "properties": {"c": {"$ref": "#/$defs/N"}}, "required": ["c"]}},
        "type": "object",
        "properties": {"n": {"$ref": "#/$defs/N"}, "k": {"type": "string", "const": "x"}},
    }
    canonical = json.loads(json.dumps(schema))
    _normalize_tool_schema(schema)
    assert schema == canonical
