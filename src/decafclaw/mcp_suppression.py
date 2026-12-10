"""Per-conversation MCP server suppression (#2263) and on-demand opt-in (#2381).

Stored as a small human-readable sidecar beside the conversation's other
state (``sessions/{conv_id}/mcp_suppression.json``). Suppression only hides a
server's tools from that conversation's assembled request; the server stays
connected for every other conversation. Global ``enabled: false`` in
``mcp_servers.json`` wins over this file.

The sidecar holds two lists:

- ``suppressed`` — servers the conversation explicitly hid (#2263).
- ``activated`` — on-demand servers the conversation explicitly pulled in
  (#2381). ``mode: "on_demand"`` servers are suppressed by default, so
  unsuppressing one must *record* the activation; without it the next turn
  would fall back to default suppression. The set is only consulted for
  on-demand servers, so entries for ``always``-mode servers are inert.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .conversation_paths import sidecar_path

log = logging.getLogger(__name__)

FILENAME = "mcp_suppression.json"


def suppression_path(config, conv_id: str):
    """Resolve a conversation's MCP suppression sidecar."""
    return sidecar_path(config, conv_id, FILENAME)


def _load_state(config, conv_id: str) -> tuple[set[str], set[str]]:
    """Return ``(suppressed, activated)`` server-name sets (fail-open empty)."""
    if not conv_id:
        return set(), set()
    path = suppression_path(config, conv_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set(), set()
    if not isinstance(data, dict):
        return set(), set()

    def _names(key: str) -> set[str]:
        value = data.get(key)
        if not isinstance(value, list):
            return set()
        return {name for name in value if isinstance(name, str) and name}

    return _names("suppressed"), _names("activated")


def _save_state(config, conv_id: str, suppressed: set[str], activated: set[str]) -> None:
    """Persist both lists of a conversation's MCP sidecar."""
    path = suppression_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"suppressed": sorted(suppressed), "activated": sorted(activated)}, indent=2) + "\n",
        encoding="utf-8",
    )


def load_suppressed_servers(config, conv_id: str) -> set[str]:
    """Return the conversation's explicitly suppressed server names."""
    return _load_state(config, conv_id)[0]


def load_activated_servers(config, conv_id: str) -> set[str]:
    """Return the on-demand servers this conversation explicitly activated (#2381)."""
    return _load_state(config, conv_id)[1]


def save_suppressed_servers(config, conv_id: str, names: set[str]) -> None:
    """Persist a conversation's suppressed server names, preserving activations."""
    _, activated = _load_state(config, conv_id)
    _save_state(config, conv_id, names, activated)


def set_server_suppressed(config, conv_id: str, server_name: str, suppressed: bool) -> set[str]:
    """Add or remove one server from a conversation's suppression list.

    Un-suppressing also records the server in the conversation's ``activated``
    set (#2381): for an ``on_demand`` server that is the difference between
    "restored" and "suppressed again by default on the next turn".
    """
    suppressed_names, activated = _load_state(config, conv_id)
    if suppressed:
        suppressed_names.add(server_name)
        activated.discard(server_name)
    else:
        suppressed_names.discard(server_name)
        activated.add(server_name)
    _save_state(config, conv_id, suppressed_names, activated)
    return suppressed_names


def effective_suppressed_servers(
    config,
    conv_id: str,
    *,
    registry: Any = None,
    agent_profile: Any = None,
) -> set[str]:
    """Servers this conversation must keep out of the active tool payload.

    The effective set is the conversation's explicit suppression list plus
    every ``on_demand`` server that neither the conversation has activated
    nor the active specialist profile declares (#2381/#2298).
    """
    suppressed, activated = _load_state(config, conv_id)
    result = set(suppressed)
    if registry is not None:
        profile_servers = set(getattr(agent_profile, "mcp_servers", None) or ()) if agent_profile else set()
        for name, state in getattr(registry, "servers", {}).items():
            if getattr(state.config, "mode", "always") != "on_demand":
                continue
            if name in activated or name in profile_servers:
                continue
            result.add(name)
    return result
