"""System prompt assembly from markdown files.

Loads prompt fragments from bundled files and optional workspace overrides.
Each section is wrapped in an XML tag at assembly time so the model can
distinguish identity from instructions from per-deployment facts from
skill metadata from skill bodies. See docs/architecture/context-composer.md.
"""

import html
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Bundled prompt files (shipped with the code)
_PROMPTS_DIR = Path(__file__).parent

# Prompt files loaded in order, paired with their wrapping XML tag
_PROMPT_FILES: list[tuple[str, str]] = [
    ("AGENT.md", "agent_role"),
]


def wrap_xml(tag: str, body: str) -> str:
    """Wrap body in <tag>\n…\n</tag>; return "" if body is empty.

    Callers rely on the empty-case returning "" so they can skip the
    section entirely — no dangling `<tag></tag>` wrappers.
    """
    if not body:
        return ""
    return f"<{tag}>\n{body}\n</{tag}>"


def load_system_prompt(config, rejections: list | None = None):
    """Assemble the system prompt from markdown files.

    For each prompt file (AGENT.md):
    1. Check agent directory: data/{agent_id}/{file}
    2. Fall back to bundled: src/decafclaw/prompts/{file}

    Then append USER.md and CUSTOM.md from the agent directory if they
    exist (both per-deployment; CUSTOM.md is the agent-writable custom
    section, see update_system_prompt, #24), the skill catalog if any
    skills were discovered, and the bodies of always-loaded bundled
    skills. Each section is wrapped in an XML tag; see
    docs/architecture/context-composer.md.

    Returns:
        (prompt_text, discovered_skills) tuple

    Pass `rejections` (a list) to collect SkillRejection entries for
    skills found-but-rejected during discovery (surfaced by refresh_skills).
    """
    from ..skills import build_catalog_text, discover_skills

    agent_dir = config.agent_path
    sections: list[str] = []

    for filename, tag in _PROMPT_FILES:
        # Check workspace override first
        agent_file = agent_dir / filename
        if agent_file.exists():
            text = agent_file.read_text().strip()
            log.info(f"Loaded prompt {filename} from {agent_dir}")
        else:
            bundled_file = _PROMPTS_DIR / filename
            if bundled_file.exists():
                text = bundled_file.read_text().strip()
            else:
                continue
        wrapped = wrap_xml(tag, text)
        if wrapped:
            sections.append(wrapped)

    # USER.md only from workspace (not bundled — it's per-deployment)
    user_file = agent_dir / "USER.md"
    if user_file.exists():
        text = user_file.read_text().strip()
        wrapped = wrap_xml("user_context", text)
        if wrapped:
            sections.append(wrapped)
            log.info("Loaded USER.md from workspace")

    # CUSTOM.md — the agent-writable custom prompt section (#24), maintained
    # via the confirmation-gated update_system_prompt tool. Same gating as
    # USER.md: agent dir only, and only when present with non-empty content.
    custom_file = agent_dir / "CUSTOM.md"
    if custom_file.exists():
        text = custom_file.read_text().strip()
        wrapped = wrap_xml("custom_context", text)
        if wrapped:
            sections.append(wrapped)
            log.info("Loaded CUSTOM.md from workspace")

    # Discover skills and append catalog
    skills = discover_skills(config, rejections=rejections)
    catalog = build_catalog_text(skills)
    wrapped = wrap_xml("skill_catalog", catalog)
    if wrapped:
        sections.append(wrapped)

    # Delegation-eligible specialist profiles (#2302): a one-line catalog
    # of names + descriptions the orchestrator can target via
    # delegate_task(agent=...). Only names/descriptions ride in the prompt
    # prefix; profile bodies load when a child is spawned.
    from ..agents import render_agent_catalog  # deferred: breaks prompts→agents import cycle

    agent_catalog = render_agent_catalog(config)
    wrapped = wrap_xml("agent_catalog", agent_catalog)
    if wrapped:
        sections.append(wrapped)

    # Append always-loaded skill bodies to system prompt. Trusted
    # tiers (bundled / admin / extra) are eligible; workspace skills
    # already had the always-loaded flag stripped at discovery, but
    # the trust_tier check below also defends against a workspace
    # skill that slipped through. Each body nests inside
    # <loaded_skills> as a <skill name="…"> block.
    skill_blocks: list[str] = []
    for skill in skills:
        if not skill.always_loaded or not skill.body:
            continue
        if skill.trust_tier == "workspace":
            log.warning(f"Ignoring always-loaded on workspace skill '{skill.name}' at {skill.location}")
            continue
        # Escape the name for XML attribute safety. Skill names come from
        # YAML frontmatter with no character validation at ingest today,
        # so defensively quote-escape here rather than assume they can't
        # contain `"`, `<`, `>`, or `&`.
        safe_name = html.escape(skill.name, quote=True)
        skill_blocks.append(f'<skill name="{safe_name}">\n{skill.body}\n</skill>')
        log.info(f"Always-loaded skill '{skill.name}' body appended to system prompt")

    if skill_blocks:
        sections.append("<loaded_skills>\n" + "\n".join(skill_blocks) + "\n</loaded_skills>")

    return "\n\n".join(sections), skills
