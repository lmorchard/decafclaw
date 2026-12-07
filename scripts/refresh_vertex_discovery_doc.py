"""Refresh the committed Vertex discovery-doc snapshot used by the schema guard.

``tests/test_vertex_schema_contract.py`` validates our emitted tool declarations
against Google's published contract. CI must not depend on the network, so the
relevant slice of the discovery document is committed at
``tests/data/vertex_discovery_v1.json``.

Run this when Google publishes a new contract revision, or when a model starts
rejecting a keyword that the snapshot allows:

    uv run python scripts/refresh_vertex_discovery_doc.py

Then re-run the guard tests and review the diff — a widened contract can mean a
declaration that used to be rejected is now fine (or vice versa).
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

DISCOVERY_URL = "https://aiplatform.googleapis.com/$discovery/rest?version={version}"
VERSION = "v1"
# The type carrying tool-parameter schemas; everything reachable from it is kept.
ROOT_TYPE = "GoogleCloudAiplatformV1FunctionDeclaration"
OUT_PATH = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "vertex_discovery_v1.json"


def _collect_refs(node: object, found: set[str]) -> None:
    """Gather every ``$ref`` type name under ``node``.

    Discovery documents use bare type names (``"$ref": "Foo"``) rather than
    JSON pointers, so this is a name lookup rather than a path walk.
    """
    if isinstance(node, list):
        for item in node:
            _collect_refs(item, found)
        return
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if key == "$ref" and isinstance(value, str):
            found.add(value)
        else:
            _collect_refs(value, found)


def _reachable(schemas: dict, root: str) -> set[str]:
    """Type names reachable from ``root``.

    Keeping only the reachable slice takes the snapshot from ~1.8 MB to ~10 KB:
    almost all of the document describes endpoints we never validate against.
    """
    seen: set[str] = set()
    queue = [root]
    while queue:
        name = queue.pop()
        if name in seen or name not in schemas:
            continue
        seen.add(name)
        found: set[str] = set()
        _collect_refs(schemas[name], found)
        queue.extend(found - seen)
    return seen


def main() -> int:
    url = DISCOVERY_URL.format(version=VERSION)
    print(f"fetching {url}")
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            doc = json.load(response)
    except Exception as exc:  # noqa: BLE001 - surface the reason, not a traceback
        print(f"error: could not fetch discovery document: {exc}", file=sys.stderr)
        return 1

    schemas = doc.get("schemas") or {}
    if ROOT_TYPE not in schemas:
        print(f"error: {ROOT_TYPE} missing from discovery document", file=sys.stderr)
        return 1

    keep = _reachable(schemas, ROOT_TYPE)
    snapshot = {
        "name": doc.get("name"),
        "version": doc.get("version"),
        "revision": doc.get("revision"),
        "root": ROOT_TYPE,
        "schemas": {name: schemas[name] for name in sorted(keep)},
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(snapshot, indent=1, sort_keys=True) + "\n")
    print(
        f"wrote {OUT_PATH} "
        f"(revision {snapshot['revision']}, {len(keep)} reachable types, "
        f"{OUT_PATH.stat().st_size} bytes)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
