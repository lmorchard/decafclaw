"""Per-conversation MCP server suppression (#2263).

Stored as a small human-readable sidecar beside the conversation's other
state (``sessions/{conv_id}/mcp_suppression.json``). Suppression only hides a
server's tools from that conversation's assembled request; the server stays
connected for every other conversation. Global ``enabled: false`` in
``mcp_servers.json`` wins over this file.
"""

from __future__ import annotations

import json
import logging

from .conversation_paths import sidecar_path

log = logging.getLogger(__name__)

FILENAME = "mcp_suppression.json"


def suppression_path(config, conv_id: str):
    """Resolve a conversation's MCP suppression sidecar."""
    return sidecar_path(config, conv_id, FILENAME)


def load_suppressed_servers(config, conv_id: str) -> set[str]:
    """Return the conversation's suppressed server names (fail-open empty)."""
    if not conv_id:
        return set()
    path = suppression_path(config, conv_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set()
    suppressed = data.get("suppressed") if isinstance(data, dict) else None
    if not isinstance(suppressed, list):
        return set()
    return {name for name in suppressed if isinstance(name, str) and name}


def save_suppressed_servers(config, conv_id: str, names: set[str]) -> None:
    """Persist a conversation's suppressed server names."""
    path = suppression_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"suppressed": sorted(names)}, indent=2) + "\n",
        encoding="utf-8",
    )


def set_server_suppressed(config, conv_id: str, server_name: str, suppressed: bool) -> set[str]:
    """Add or remove one server from a conversation's suppression list."""
    names = load_suppressed_servers(config, conv_id)
    if suppressed:
        names.add(server_name)
    else:
        names.discard(server_name)
    save_suppressed_servers(config, conv_id, names)
    return names
