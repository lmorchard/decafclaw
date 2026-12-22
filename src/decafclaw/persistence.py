"""Per-conversation state persistence — skills, skill data, and other sidecars."""

import json
import logging
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .conversation_paths import sidecar_path
from .ephemeral import is_ephemeral

log = logging.getLogger(__name__)


def _skills_path(config, conv_id: str) -> Path:
    return sidecar_path(config, conv_id, "skills.json")


def write_skills_state(config, conv_id: str, skills: dict[str, str]) -> None:
    """Persist activated skill names and hashes for a conversation to a sidecar file.

    No-op for ephemeral conversations (#2798): this mode keeps no persistent
    state, so activated skills live only for the process lifetime.
    """
    if is_ephemeral(conv_id):
        return
    path = _skills_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(skills, indent=2) + "\n")


def read_skills_state(config, conv_id: str) -> dict[str, str]:
    """Read persisted activated skill states, or empty dict if none."""
    path = _skills_path(config, conv_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict):
            return data
        elif isinstance(data, list):
            return {name: "" for name in data}
        return {}
    except (json.JSONDecodeError, OSError):
        return {}


def _skill_data_path(config, conv_id: str) -> Path:
    return sidecar_path(config, conv_id, "skill_data.json")


def write_skill_data(config, conv_id: str, data: dict) -> None:
    """Persist skill_data dict for a conversation to a sidecar file.

    No-op for ephemeral conversations (#2798) — see ``write_skills_state``.
    """
    if is_ephemeral(conv_id):
        return
    path = _skill_data_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n")


def read_skill_data(config, conv_id: str) -> dict:
    """Read persisted skill_data, or empty dict if none."""
    path = _skill_data_path(config, conv_id)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


# -- Agent-profile binding sidecar (#2300) ------------------------------------
#
# A delegated child's identity used to live only in `run_child_turn`'s
# ephemeral `setup` closure, so any other turn kind landing on the child
# conversation (a `session_send` WAKE, a resume) booted it with the global
# prompt and full toolset. The binding below persists that identity per
# conversation — analogous to the skills sidecar above — so every turn can
# restore it.


@dataclass
class AgentProfileBinding:
    """The persisted agent-profile binding of one conversation (#2300).

    Written by `delegate.py`'s child setup when a child spawns; read back
    by `agent.py`'s `_setup_turn_state` on every turn that targets the
    conversation, regardless of turn kind. JSON round-trips via
    ``dataclasses.asdict`` / ``AgentProfileBinding(**d)``.
    """

    #: Specialist profile name (``agents/<name>.md``); "" for a generic child.
    agent_profile: str = ""
    #: True when this conversation is a delegated child.
    is_child: bool = False
    #: Session-root conversation id the child belongs to ("" when not a child).
    parent_conv_id: str = ""
    #: Tool allowlist resolved at spawn time, as a sorted name list. ``None``
    #: records "no restriction"; a list — possibly empty — restricts the
    #: conversation to exactly those tools on every later turn.
    allowed_tools: list[str] | None = None
    #: Tools denied at spawn time: the profile's own deny list plus the
    #: default shell family unless it opted in. Applied on every restored
    #: turn, so a later turn cannot re-grant them.
    disallowed_tools: list[str] = field(default_factory=list)
    #: Pinned/resolved model name ("" = none).
    model: str = ""


def _agent_profile_path(config, conv_id: str) -> Path:
    return sidecar_path(config, conv_id, "agent_profile.json")


def write_agent_profile_binding(config, conv_id: str, binding: AgentProfileBinding) -> None:
    """Persist a conversation's agent-profile binding to its sidecar file.

    No-op for ephemeral conversations (#2798): the binding is persistent
    state, and this mode survives only for the process lifetime.
    """
    if is_ephemeral(conv_id):
        return
    path = _agent_profile_path(config, conv_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(binding), indent=2) + "\n")


def read_agent_profile_binding(config, conv_id: str) -> AgentProfileBinding | None:
    """Read a conversation's agent-profile binding, or None when unbound.

    A malformed or unknown-shaped sidecar is treated as unbound (fail-open
    with a log) — a corrupt file must not brick the conversation's turns.
    """
    path = _agent_profile_path(config, conv_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read agent-profile sidecar %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        log.warning("Agent-profile sidecar %s is not a JSON object; ignoring", path)
        return None
    known = {f.name for f in fields(AgentProfileBinding)}
    filtered = {k: v for k, v in data.items() if k in known}
    try:
        return AgentProfileBinding(**filtered)
    except TypeError as exc:
        log.warning("Agent-profile sidecar %s has unusable values: %s", path, exc)
        return None
