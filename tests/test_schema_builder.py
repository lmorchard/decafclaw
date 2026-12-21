"""Tests for the signature -> tool-definition schema builder (#1371, step 9.6).

The core assertion for vault (migrated in step 9.7): each tool's model-facing
``parameters`` schema matches a pinned contract (property names, types, and the
required list). Before the migration this was cross-checked against the
hand-written ``TOOL_DEFINITIONS`` literal; now that the definitions are
generated from the signatures, the pin is what keeps a signature change from
silently altering what the LLM sees.

Descriptions are prose a signature cannot express, so the structural comparison
ignores them; callers supply descriptions explicitly.
"""

import pytest

from decafclaw.skills.vault import tools as vault_tools
from decafclaw.tools.schema_builder import (
    _UNSET,
    build_tool_definition,
    signature_to_parameters,
)


def _structural(params: dict) -> dict:
    """Reduce a ``parameters`` schema to its structural skeleton.

    Drops every ``description`` key (at any nesting depth) so a generated
    schema can be compared against a hand-written one that carries prose the
    signature cannot reproduce. Property order and required order are preserved.
    """

    def _strip(node):
        if isinstance(node, dict):
            return {k: _strip(v) for k, v in node.items() if k != "description"}
        if isinstance(node, list):
            return [_strip(v) for v in node]
        return node

    return _strip(params)


# Every vault tool name that has a matching ``tool_<name>`` function. Collected
# at import so the parametrized case below covers the whole module — all 15 of
# the definitions this builder generates.
_VAULT_TOOL_NAMES = [
    name
    for name in (d["function"]["name"] for d in vault_tools.TOOL_DEFINITIONS)
    if hasattr(vault_tools, f"tool_{name}")
]


# The model-facing parameters schema for every vault tool, pinned as the wire
# contract (step 9.7). Before the migration this was cross-checked against the
# hand-written literal; now that the definitions are generated from the
# signatures, a signature change that would alter what the LLM sees fails here
# and forces a deliberate contract update.
_EXPECTED_PARAMETERS = {
    "vault_read": {
        "type": "object",
        "properties": {
            "page": {"type": "string"},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
            # #2115: body-free inspection modes so scans skip the page body.
            "metadata_only": {"type": "boolean"},
            "headings_only": {"type": "boolean"},
        },
        "required": ["page"],
    },
    "vault_write": {
        "type": "object",
        "properties": {
            "page": {"type": "string"},
            "content": {"type": "string"},
            "frontmatter": {"type": "object"},
            "break_links": {"type": "boolean"},
            "sources": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["page", "content"],
    },
    "vault_delete": {
        "type": "object",
        "properties": {
            "page": {"type": "string"},
            "allow_broken_links": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
        },
        "required": ["page"],
    },
    "vault_rename": {
        "type": "object",
        "properties": {"page": {"type": "string"}, "rename_to": {"type": "string"}},
        "required": ["page", "rename_to"],
    },
    "vault_grant_folder": {
        "type": "object",
        "properties": {"folder": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["folder", "reason"],
    },
    "vault_journal_append": {
        "type": "object",
        "properties": {"tags": {"type": "array", "items": {"type": "string"}}, "content": {"type": "string"}},
        "required": ["tags", "content"],
    },
    "vault_search": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "source_type": {"type": "string"},
            "days": {"type": "integer"},
            "folder": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "any_tag": {"type": "boolean"},
        },
        # No required params: `query` is optional so a tags-only call is possible (#669).
        "required": [],
    },
    "vault_list": {
        "type": "object",
        "properties": {
            "folder": {"type": "string"},
            "pattern": {"type": "string"},
            # #2288: pagination + summary mode for large vaults.
            "limit": {"type": "integer"},
            "offset": {"type": "integer"},
            "summary_only": {"type": "boolean"},
        },
        "required": [],
    },
    "vault_recent": {
        "type": "object",
        "properties": {"days": {"type": "integer"}, "folder": {"type": "string"}, "source_type": {"type": "string"}},
        "required": [],
    },
    "vault_tags": {"type": "object", "properties": {}, "required": []},
    "vault_backlinks": {
        "type": "object",
        "properties": {"page": {"type": "string"}},
        "required": ["page"],
    },
    "vault_edit": {
        "type": "object",
        "properties": {
            "page": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "replace_all": {"type": "boolean"},
            "expected_version": {"type": "string"},
        },
        "required": ["page", "old_text", "new_text"],
    },
    "vault_append": {
        "type": "object",
        "properties": {"page": {"type": "string"}, "content": {"type": "string"}},
        "required": ["page", "content"],
    },
    "vault_replace_lines": {
        "type": "object",
        "properties": {
            "page": {"type": "string"},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
            "content": {"type": "string"},
            "before": {"type": "string"},
            "after": {"type": "string"},
        },
        "required": ["page"],
    },
    "vault_update_frontmatter": {
        "type": "object",
        "properties": {"page": {"type": "string"}, "fields": {"type": "object"}, "overwrite": {"type": "boolean"}},
        "required": ["page", "fields"],
    },
    # #2663: claim-level retraction record (all params optional; claim is
    # required at runtime unless list=true).
    "vault_retract": {
        "type": "object",
        "properties": {
            "claim": {"type": "string"},
            "page": {"type": "string"},
            "superseded_by": {"type": "string"},
            "source_ref": {"type": "string"},
            "reason": {"type": "string"},
            "list": {"type": "boolean"},
        },
        "required": [],
    },
}


@pytest.mark.parametrize("tool_name", _VAULT_TOOL_NAMES)
def test_vault_parameters_match_pinned_contract(tool_name: str) -> None:
    """A vault tool's model-facing parameters schema matches the pinned contract."""
    defn = next(d for d in vault_tools.TOOL_DEFINITIONS if d["function"]["name"] == tool_name)
    assert _structural(defn["function"]["parameters"]) == _EXPECTED_PARAMETERS[tool_name]


def test_vault_read_full_definition_shape() -> None:
    """build_tool_definition assembles a valid, provider-shaped definition."""
    fn = vault_tools.tool_vault_read
    defn = build_tool_definition(fn, priority="critical", writes=False)

    assert defn["type"] == "function"
    assert defn["priority"] == "critical"
    assert defn["writes"] is False
    # timeout left unset -> key omitted, dispatch applies the configured default.
    assert "timeout" not in defn
    # The runtime ctx is never exposed to the model.
    assert "ctx" not in defn["function"]["parameters"]["properties"]

    assert defn["function"]["name"] == "vault_read"
    assert _structural(defn["function"]["parameters"]) == _EXPECTED_PARAMETERS["vault_read"]


def test_name_derivation_strips_tool_prefix() -> None:
    def tool_widget_read(page: str) -> str:
        return page

    def helper(page: str) -> str:
        return page

    assert build_tool_definition(tool_widget_read)["function"]["name"] == "widget_read"
    # No tool_ prefix: the raw function name is kept.
    assert build_tool_definition(helper)["function"]["name"] == "helper"


def test_explicit_name_and_description_win() -> None:
    def tool_thing(page: str) -> str:
        """Docstring first line."""
        return page

    defn = build_tool_definition(tool_thing, name="custom_name", description="Custom prose.")
    assert defn["function"]["name"] == "custom_name"
    assert defn["function"]["description"] == "Custom prose."


def test_description_falls_back_to_docstring() -> None:
    def tool_thing(page: str) -> str:
        """Docstring first line.

        More detail on later lines that must not leak into the description.
        """
        return page

    assert build_tool_definition(tool_thing)["function"]["description"] == "Docstring first line."


def test_metadata_fields_omitted_when_unset() -> None:
    def tool_thing(page: str) -> str:
        return page

    defn = build_tool_definition(tool_thing)
    assert "priority" not in defn
    assert "writes" not in defn
    # timeout left at the _UNSET sentinel -> key omitted (dispatch uses default).
    assert "timeout" not in defn


def test_timeout_none_is_explicit_opt_out() -> None:
    def tool_thing(page: str) -> str:
        return page

    defn = build_tool_definition(tool_thing, timeout=None)
    assert "timeout" in defn and defn["timeout"] is None


def test_timeout_value_is_carried() -> None:
    def tool_thing(page: str) -> str:
        return page

    defn = build_tool_definition(tool_thing, timeout=45)
    assert defn["timeout"] == 45


# --- Per-parameter descriptions (the prose a signature cannot express). ----


def test_param_descriptions_are_merged() -> None:
    def tool_thing(ctx, page: str, count: int = 1) -> str:
        return page

    defn = build_tool_definition(
        tool_thing,
        param_descriptions={"page": "The page.", "count": "How many."},
    )

    props = defn["function"]["parameters"]["properties"]
    assert "ctx" not in props  # the runtime ctx is never exposed to the model
    assert props["page"] == {"type": "string", "description": "The page."}
    assert props["count"] == {"type": "integer", "description": "How many."}


def test_param_descriptions_key_order_matches_handwritten() -> None:
    """Description lands after type/items, as in hand-written definitions."""

    def tool_thing(ctx, tags: list[str]) -> str:
        return ",".join(tags)

    props = build_tool_definition(tool_thing, param_descriptions={"tags": "The tags."})["function"]["parameters"][
        "properties"
    ]
    assert list(props["tags"]) == ["type", "items", "description"]


def test_param_descriptions_unknown_name_raises() -> None:
    """A typo'd parameter name must fail loudly, not silently drop prose."""

    def tool_thing(ctx, page: str) -> str:
        return page

    with pytest.raises(ValueError, match="unknown parameter 'pag'"):
        build_tool_definition(tool_thing, param_descriptions={"pag": "Typo."})


def test_param_descriptions_none_leaves_schema_bare() -> None:
    def tool_thing(ctx, page: str) -> str:
        return page

    props = build_tool_definition(tool_thing)["function"]["parameters"]["properties"]
    assert "description" not in props["page"]


# --- Type-mapping unit tests, exercised through signature_to_parameters. ----
# Each stub declares one parameter of a given type; the builder must map it to
# the matching JSON Schema fragment.


def _params_for(fn) -> dict:
    # These mapper stubs have no leading ctx parameter, so nothing is skipped.
    return signature_to_parameters(fn, skip_first=False)["properties"]


def test_type_mapping_scalars() -> None:
    def f(s: str, i: int, flt: float, b: bool) -> None:
        pass

    props = _params_for(f)
    assert props["s"] == {"type": "string"}
    assert props["i"] == {"type": "integer"}
    assert props["flt"] == {"type": "number"}
    # bool must map to boolean, not integer (bool subclasses int).
    assert props["b"] == {"type": "boolean"}


def test_type_mapping_optional_and_unions() -> None:
    def f(a: int | None = None, b: str | None = None) -> None:
        pass

    props = _params_for(f)
    assert props["a"] == {"type": "integer"}
    assert props["b"] == {"type": "string"}


def test_type_mapping_containers() -> None:
    def f(items: list[str], mapping: dict, pairs: dict[str, int]) -> None:
        pass

    props = _params_for(f)
    assert props["items"] == {"type": "array", "items": {"type": "string"}}
    assert props["mapping"] == {"type": "object"}
    assert props["pairs"] == {"type": "object"}


def test_type_mapping_optional_container() -> None:
    def f(tags: list[str] | None = None) -> None:
        pass

    assert _params_for(f)["tags"] == {"type": "array", "items": {"type": "string"}}


def test_required_tracks_defaults() -> None:
    # Python requires defaulted params to trail non-defaulted ones, so the
    # optional param comes last; required must still list only the two that lack defaults.
    def f(req_a: str, req_c: bool, opt_b: int = 3) -> None:
        pass

    params = signature_to_parameters(f, skip_first=False)
    assert params["required"] == ["req_a", "req_c"]


def test_ctx_is_skipped_and_varargs_ignored() -> None:
    def f(ctx, page: str, *extra) -> None:
        pass

    params = signature_to_parameters(f)
    assert "ctx" not in params["properties"]
    assert "extra" not in params["properties"]  # *args is never model-facing
    assert list(params["properties"]) == ["page"]
    assert params["required"] == ["page"]


def test_unresolvable_string_annotation_fails_open() -> None:
    """A string annotation that cannot be resolved maps to an open schema.

    This is the ``from __future__ import annotations`` / quoted-name case where
    the referenced name is absent at runtime (e.g. a TYPE_CHECKING-only import).
    Failing open to ``{}`` keeps the definition valid rather than raising.
    """

    def f(page: "SomeUnresolvableType") -> None:  # noqa: F821 - intentionally unresolvable
        pass

    assert _params_for(f)["page"] == {}


def test_empty_signature_yields_empty_object() -> None:
    def f(ctx) -> None:
        pass

    params = signature_to_parameters(f)
    assert params == {"type": "object", "properties": {}, "required": []}


def test_unset_sentinel_is_module_constant() -> None:
    """The timeout sentinel is a distinct object, not None or a value."""
    assert _UNSET is not None
