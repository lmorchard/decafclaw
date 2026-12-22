"""Per-module tool sources for the built-in registry.

Every built-in tool module pairs its dispatch table with its schema
definitions. This module imports those modules and records the pairing in
registry order so ``tools/__init__`` can derive ``TOOLS`` and
``TOOL_DEFINITIONS`` from one source (#1338).

The skill-tools module is deliberately *not* imported here. ``skill_tools``
reads ``BUILTIN_TOOL_NAMES`` to detect shadowed/phantom built-in names, so a
module-level import of ``skill_tools`` would close the cycle this split exists
to break (#1339). ``compose_tool_sources`` places the skill-tools entry in its
registry position from ``tools/__init__`` instead.
"""

from .admin_tools import ADMIN_TOOL_DEFINITIONS, ADMIN_TOOLS
from .ask_tools import ASK_TOOL_DEFINITIONS, ASK_TOOLS
from .attachment_tools import ATTACHMENT_TOOL_DEFINITIONS, ATTACHMENT_TOOLS
from .bookmark_tools import BOOKMARK_TOOL_DEFINITIONS, BOOKMARK_TOOLS
from .browser_tools import BROWSER_TOOL_DEFINITIONS, BROWSER_TOOLS
from .calendar_tools import CALENDAR_TOOL_DEFINITIONS, CALENDAR_TOOLS
from .canvas_tools import CANVAS_TOOL_DEFINITIONS, CANVAS_TOOLS
from .checklist_tools import CHECKLIST_TOOL_DEFINITIONS, CHECKLIST_TOOLS
from .conversation_tools import CONVERSATION_TOOL_DEFINITIONS, CONVERSATION_TOOLS
from .core import CORE_TOOL_DEFINITIONS, CORE_TOOLS
from .delegate import DELEGATE_TOOL_DEFINITIONS, DELEGATE_TOOLS
from .email_tools import EMAIL_TOOL_DEFINITIONS, EMAIL_TOOLS
from .health import HEALTH_TOOL_DEFINITIONS, HEALTH_TOOLS
from .heartbeat_tools import HEARTBEAT_TOOL_DEFINITIONS, HEARTBEAT_TOOLS
from .http_tools import HTTP_TOOL_DEFINITIONS, HTTP_TOOLS
from .llm_tools import LLM_TOOL_DEFINITIONS, LLM_TOOLS
from .notes_tools import NOTES_TOOL_DEFINITIONS, NOTES_TOOLS
from .notification_tools import NOTIFICATION_TOOL_DEFINITIONS, NOTIFICATION_TOOLS
from .prompt_tools import PROMPT_TOOL_DEFINITIONS, PROMPT_TOOLS
from .schedule_tools import SCHEDULE_TOOL_DEFINITIONS, SCHEDULE_TOOLS
from .session_tools import SESSION_TOOL_DEFINITIONS, SESSION_TOOLS
from .shell_tools import SHELL_TOOL_DEFINITIONS, SHELL_TOOLS
from .ssh_tools import SSH_TOOL_DEFINITIONS, SSH_TOOLS
from .sticky_tools import STICKY_TOOL_DEFINITIONS, STICKY_TOOLS
from .subagent_tools import SUBAGENT_TOOL_DEFINITIONS, SUBAGENT_TOOLS
from .tool_output_tools import TOOL_OUTPUT_TOOL_DEFINITIONS, TOOL_OUTPUT_TOOLS
from .watch_tools import WATCH_TOOL_DEFINITIONS, WATCH_TOOLS
from .workspace_tools import WORKSPACE_TOOL_DEFINITIONS, WORKSPACE_TOOLS

# Registry order, minus the skill-tools entry (see module docstring). Later
# modules override earlier ones in the dispatch table, and TOOL_DEFINITIONS
# concatenates entries in this order.
BUILTIN_TOOL_SOURCES = (
    (CORE_TOOLS, CORE_TOOL_DEFINITIONS),
    (ASK_TOOLS, ASK_TOOL_DEFINITIONS),
    (ADMIN_TOOLS, ADMIN_TOOL_DEFINITIONS),
    (CHECKLIST_TOOLS, CHECKLIST_TOOL_DEFINITIONS),
    (CONVERSATION_TOOLS, CONVERSATION_TOOL_DEFINITIONS),
    (WORKSPACE_TOOLS, WORKSPACE_TOOL_DEFINITIONS),
    (SHELL_TOOLS, SHELL_TOOL_DEFINITIONS),
    (TOOL_OUTPUT_TOOLS, TOOL_OUTPUT_TOOL_DEFINITIONS),
    (HTTP_TOOLS, HTTP_TOOL_DEFINITIONS),
    (BROWSER_TOOLS, BROWSER_TOOL_DEFINITIONS),
    (LLM_TOOLS, LLM_TOOL_DEFINITIONS),
    (HEALTH_TOOLS, HEALTH_TOOL_DEFINITIONS),
    (HEARTBEAT_TOOLS, HEARTBEAT_TOOL_DEFINITIONS),
    (DELEGATE_TOOLS, DELEGATE_TOOL_DEFINITIONS),
    (SUBAGENT_TOOLS, SUBAGENT_TOOL_DEFINITIONS),
    (ATTACHMENT_TOOLS, ATTACHMENT_TOOL_DEFINITIONS),
    (EMAIL_TOOLS, EMAIL_TOOL_DEFINITIONS),
    (NOTIFICATION_TOOLS, NOTIFICATION_TOOL_DEFINITIONS),
    (CANVAS_TOOLS, CANVAS_TOOL_DEFINITIONS),
    (CALENDAR_TOOLS, CALENDAR_TOOL_DEFINITIONS),
    (BOOKMARK_TOOLS, BOOKMARK_TOOL_DEFINITIONS),
    (SSH_TOOLS, SSH_TOOL_DEFINITIONS),
    (NOTES_TOOLS, NOTES_TOOL_DEFINITIONS),
    (PROMPT_TOOLS, PROMPT_TOOL_DEFINITIONS),
    (SCHEDULE_TOOLS, SCHEDULE_TOOL_DEFINITIONS),
    (SESSION_TOOLS, SESSION_TOOL_DEFINITIONS),
    (STICKY_TOOLS, STICKY_TOOL_DEFINITIONS),
    (WATCH_TOOLS, WATCH_TOOL_DEFINITIONS),
)

# Definition names, not dispatch names: ``delegate_tasks`` is registered for
# dispatch but intentionally definition-less, so it is not a built-in name for
# shadow/phantom detection — matching the previous TOOL_DEFINITIONS-derived
# set exactly.
BUILTIN_TOOL_NAMES = frozenset(
    td.get("function", {}).get("name", "") for _tools, defs in BUILTIN_TOOL_SOURCES for td in defs
)


def compose_tool_sources(skill_tools: dict, skill_definitions: list) -> tuple:
    """Return the full registry order with the skill-tools entry inserted.

    Skill tools sit after the LLM tools in registry order (#1338). Insert by
    module identity so reordering the tuple above cannot silently move the
    skill entry to the wrong slot.
    """
    sources = list(BUILTIN_TOOL_SOURCES)
    insert_at = next(i for i, (tools, _defs) in enumerate(sources) if tools is HEALTH_TOOLS)
    sources.insert(insert_at, (skill_tools, skill_definitions))
    return tuple(sources)
