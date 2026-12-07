"""Lossless JSON Schema canonicalization for tool parameter schemas.

Tool schemas arrive from MCP servers and other consumers of full JSON Schema
(2020-12). Some backends we front do not implement the whole vocabulary and
reject the entire request over a single declaration. The concrete case (#2261):
Gemini, reached through an OpenAI-compatible gateway, does not implement tuple
validation, so a schema using ``prefixItems`` fails with *"Input should be a
valid dictionary or object to extract fields from"*.

The fix deliberately does **not** consult the model id or a provider flag to
guess what a remote backend accepts. Inference from an arbitrary string is
brittle, and an aggregator's routing is not client-visible. Instead this applies
only rewrites that are true for *every* backend: re-encodings that change the
schema text without changing which instances the schema accepts or rejects.

A rewrite that cannot be shown to preserve the accept set is **not** applied.
It is reported to the caller instead, because silently narrowing a schema
corrupts the tool contract in a way neither the model nor the operator can see.

The one transform currently implemented collapses a uniform tuple::

    {"prefixItems": [A, A, A], "items": ..., "minItems": n, "maxItems": m}
    -> {"items": A, "minItems": n, "maxItems": m}

Two conditions make that a semantic no-op (proved in tests/test_schema_canonical):

- every ``prefixItems`` entry is structurally identical, and
- either ``items`` is that same entry already, or ``items`` is ``False`` with
  ``maxItems`` capping the array at exactly the tuple's length.

Outside those conditions there is no lossless collapse — see
``_collapse_uniform_tuple`` for which condition each case fails and why.
"""

from __future__ import annotations

import json
import logging
from typing import Any

log = logging.getLogger(__name__)

# Keys whose value is a single subschema.
_SCHEMA_KEYS = frozenset(
    {
        "items",
        "additionalProperties",
        "additionalItems",
        "not",
        "contains",
        "propertyNames",
        "if",
        "then",
        "else",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)

# Keys whose value is a map of name -> subschema.
_SCHEMA_MAP_KEYS = frozenset(
    {"properties", "patternProperties", "defs", "$defs", "dependentSchemas"}
)

# Keys whose value is a list of subschemas. ``prefixItems`` is included so its
# entries are canonicalized before the tuple check inspects them.
_SCHEMA_LIST_KEYS = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})

_MISSING = object()

# Tool names already reported, so a per-request re-canonicalization does not
# repeat the same material diagnostic on every turn (#1147 does the same for
# the Vertex normalizer).
_reported: set[str] = set()


def _dumps(value: Any) -> str:
    """Structural fingerprint for schema comparison.

    ``sort_keys`` makes key order irrelevant, and going through JSON avoids
    Python's ``True == 1`` equality, which would treat a boolean schema
    constraint as equal to a numeric one.
    """
    return json.dumps(value, sort_keys=True, default=str)


def _collapse_uniform_tuple(node: dict, path: str, diags: list[str]) -> dict:
    """Collapse a uniform ``prefixItems`` tuple to ``items``, or report why not.

    Returns the node unchanged when no lossless collapse exists.
    """
    entries = node.get("prefixItems")
    if not isinstance(entries, list) or not entries:
        return node

    where = path or "$"
    count = len(entries)
    first = entries[0]

    if not isinstance(first, dict):
        diags.append(f"{where}: prefixItems entry is not a schema object; left as-is")
        return node

    if any(_dumps(entry) != _dumps(first) for entry in entries[1:]):
        diags.append(
            f"{where}: non-uniform prefixItems ({count} distinct positions); "
            "no lossless collapse exists, left as-is"
        )
        return node

    items = node.get("items", _MISSING)

    if items is _MISSING:
        # With no `items` constraint the tuple permits trailing values, so
        # `items: A` would reject arrays the original accepted.
        diags.append(
            f"{where}: uniform {count}-tuple has no `items`; collapsing would "
            "reject trailing values, left as-is"
        )
        return node

    out = dict(node)

    if items is False:
        # `items: false` forbids any element past the tuple prefix, so the array
        # is exactly `count` long. Keeping that bound preserves the accept set.
        max_items = out.get("maxItems")
        if max_items is None:
            out["maxItems"] = count
        elif max_items != count:
            diags.append(
                f"{where}: uniform {count}-tuple with `items: false` but "
                f"maxItems={max_items!r}; inconsistent bounds, left as-is"
            )
            return node
    elif _dumps(items) != _dumps(first):
        # `items` constrains trailing values differently from the tuple
        # positions, so replacing it with the entry would change the accept set.
        diags.append(
            f"{where}: uniform {count}-tuple has an `items` schema that differs "
            "from its entries; left as-is"
        )
        return node

    del out["prefixItems"]
    out["items"] = first
    log.debug("canonicalized uniform %d-tuple at %s", count, where)
    return out


def _walk(node: Any, path: str, diags: list[str]) -> Any:
    """Rebuild a schema depth-first, collapsing tiers on the way back up."""
    if not isinstance(node, dict):
        return node

    out = dict(node)

    for key, value in node.items():
        if key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
            out[key] = {name: _walk(sub, f"{path}.{key}.{name}", diags) for name, sub in value.items()}
        elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            out[key] = [_walk(sub, f"{path}.{key}[{i}]", diags) for i, sub in enumerate(value)]
        elif key in _SCHEMA_KEYS:
            out[key] = _walk(value, f"{path}.{key}", diags)

    return _collapse_uniform_tuple(out, path, diags)


def canonicalize_schema(schema: dict) -> tuple[dict, list[str]]:
    """Return a losslessly canonicalized copy of ``schema`` plus diagnostics.

    The input is never mutated: every returned value is freshly constructed, so
    the canonical registry schema stays pristine. Diagnostics describe points
    where a transformation was *possible* but not lossless, and the schema was
    therefore left alone.
    """
    if not isinstance(schema, dict):
        raise TypeError(f"schema must be a dict, got {type(schema).__name__}")
    diags: list[str] = []
    return _walk(schema, "", diags), diags


def _report(tool_name: str, diags: list[str]) -> None:
    """Surface a diagnostic once per tool name, then at debug."""
    for diag in diags:
        if tool_name not in _reported:
            log.warning("Tool schema left uncollapsed, tool %s: %s", tool_name, diag)
        else:
            log.debug("Tool schema left uncollapsed, tool %s: %s", tool_name, diag)
    if diags:
        _reported.add(tool_name)


def canonicalize_tools(tools: list[dict] | None) -> list[dict] | None:
    """Canonicalize the ``parameters`` of every tool in an OpenAI-style list.

    Applied at the provider boundary because it is lossless on every backend: a
    gateway that would have accepted the schema accepts the canonical form too,
    and one that rejects tuples now receives a form it can read. Tools whose
    schema needs no change are returned as the identical object.
    """
    if not tools:
        return tools

    changed = False
    out: list[dict] = []

    for tool in tools:
        if not isinstance(tool, dict):
            out.append(tool)
            continue

        fn = tool.get("function")
        if not isinstance(fn, dict):
            out.append(tool)
            continue

        params = fn.get("parameters")
        if not isinstance(params, dict):
            out.append(tool)
            continue

        canon, diags = canonicalize_schema(params)

        if diags:
            _report(str(fn.get("name") or "?"), diags)

        if canon == params:
            out.append(tool)
            continue

        new_tool = dict(tool)
        new_fn = dict(fn)
        new_fn["parameters"] = canon
        new_tool["function"] = new_fn
        out.append(new_tool)
        changed = True

    return out if changed else tools
