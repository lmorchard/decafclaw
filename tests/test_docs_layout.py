"""Docs layout standard (#2347): subsystem docs share one predictable shape.

Every page under ``docs/architecture/``, ``docs/behavior/``,
``docs/interfaces/``, ``docs/memory/``, ``docs/setup/``, ``docs/skills/``, and
``docs/tools/`` must open with a 1–2 sentence summary of what the subsystem
does and where it lives, and provide ``## How it works``, ``## Configuration``,
and ``## See also`` sections.

Excluded: the generated ``docs/interfaces/websocket-messages.md`` and category
index pages (``docs/*/index.md``), which keep their directory-navigation
format. Historical trees (``docs/specs/``, ``docs/dev-sessions/``) live outside
the scope directories.
"""

import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

SCOPE_DIRS = ("architecture", "behavior", "interfaces", "memory", "setup", "skills", "tools")
EXCLUDED_FILES = frozenset({"docs/interfaces/websocket-messages.md"})
REQUIRED_SECTIONS = ("How it works", "Configuration", "See also")
_MIN_PAGES = 60


def _in_scope_pages() -> list[pathlib.Path]:
    pages: list[pathlib.Path] = []
    for name in SCOPE_DIRS:
        for path in sorted((REPO_ROOT / "docs" / name).rglob("*.md")):
            rel = path.relative_to(REPO_ROOT)
            if path.name == "index.md" or str(rel) in EXCLUDED_FILES:
                continue
            pages.append(path)
    return pages


def _has_opening_summary(text: str) -> bool:
    """True when prose appears between the H1 and the first H2."""
    in_code = False
    for line in text.splitlines()[1:]:
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code:
            continue
        if stripped.startswith("## "):
            return False
        if stripped and not stripped.startswith(("#", "-", "*", ">", "|", "!")):
            return True
    return False


def test_subsystem_docs_have_standard_layout():
    pages = _in_scope_pages()
    assert len(pages) >= _MIN_PAGES, f"docs scope shrank unexpectedly: {len(pages)} pages"
    offenders: list[str] = []
    for path in pages:
        rel = path.relative_to(REPO_ROOT)
        text = path.read_text()
        headings = {m.group(1).strip() for m in re.finditer(r"^##\s+(.+?)\s*$", text, re.MULTILINE)}
        missing = [h for h in REQUIRED_SECTIONS if h not in headings]
        if missing:
            offenders.append(f"{rel}: missing section(s) {missing}")
        if not _has_opening_summary(text):
            offenders.append(f"{rel}: no opening summary paragraph after the H1")
    assert not offenders, (
        "subsystem docs must follow the standard layout — an opening summary "
        "plus 'How it works', 'Configuration', and 'See also' sections:\n  " + "\n  ".join(offenders)
    )
