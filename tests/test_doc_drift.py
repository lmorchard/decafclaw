"""Doc-drift guards (#2346): keep docs, code comments, and the surfaces they
describe from drifting apart silently.

Three families of checks:

1. **Internal markdown links** — every relative link target across
   ``docs/**/*.md`` (excluding the session-record tree ``docs/dev-sessions/``),
   ``README.md``, ``CLAUDE.md``, and ``contrib/**/*.md`` must resolve to an
   existing file or directory. Fenced code blocks and inline code spans are
   ignored: docs routinely *teach* link syntax with template targets like
   ``[label](url)``, which are not links.
2. **Source-cited doc paths** — every ``docs/**.md`` path cited in
   ``CLAUDE.md``, the ``Makefile``, and the ``scripts/``, ``tests/``, and
   ``src/`` trees must exist. For Python files only comments and docstrings
   are scanned (via ``tokenize``/``ast``), so fixture strings inside test
   bodies — which use ``docs/...`` names as arbitrary data — are not false
   positives.
3. **Surface coverage** — the reference pages must describe every surface:
   every top-level ``Config`` field appears in ``docs/setup/config.md``, every
   bundled skill appears in ``docs/skills/overview.md``, and every
   ``make <target>`` cited in ``README.md`` / ``docs/setup/installation.md``
   is a real Makefile target.

Each failure message names the offending path and the fix, so a drift
regression is actionable at the point it lands.
"""

import ast
import bisect
import dataclasses
import pathlib
import re
import tokenize

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Markdown scanning helpers
# ---------------------------------------------------------------------------

_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_LINK_RE = re.compile(r"\[[^\]]*\]\(\s*([^)\s]+)")
# A target with a URI scheme (http:, mailto:, workspace:, ...) is not a file.
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# Template/placeholder targets are not resolvable paths.
_PLACEHOLDER_RE = re.compile(r"[*?{}<>$]")


def _markdown_code_and_prose(text: str) -> tuple[str, str]:
    """Split markdown into (code, prose) text.

    Code = fenced code-block bodies plus inline code spans; prose = everything
    else. Link checking uses prose only (example links inside code are
    templates); make-target checking uses code only (prose like "make sense
    of it" is not a command citation).
    """
    code_parts: list[str] = []
    prose_parts: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        m = _FENCE_OPEN_RE.match(stripped)
        if fence is not None:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            else:
                code_parts.append(line)
            continue
        if m:
            fence = m.group(1)
            continue
        code_parts.extend(_INLINE_CODE_RE.findall(line))
        prose_parts.append(_INLINE_CODE_RE.sub(" ", line))
    return "\n".join(code_parts), "\n".join(prose_parts)


def _markdown_files() -> list[pathlib.Path]:
    docs = REPO_ROOT / "docs"
    files = [
        p
        for p in sorted(docs.rglob("*.md"))
        # Session records are dated snapshots of past decisions; their links
        # are historical and must not be rewritten by doc edits.
        if "dev-sessions" not in p.relative_to(docs).parts
    ]
    files += [REPO_ROOT / "README.md", REPO_ROOT / "CLAUDE.md"]
    files += sorted(
        p
        for p in (REPO_ROOT / "contrib").rglob("*.md")
        # Vendored third-party trees (npm's node_modules under contrib/, e.g.
        # the Android app) ship their own docs whose relative links only
        # resolve inside their package; they are not our documentation.
        if "node_modules" not in p.relative_to(REPO_ROOT).parts
    )
    return files


# ---------------------------------------------------------------------------
# 1. Internal markdown links
# ---------------------------------------------------------------------------


def test_markdown_relative_links_resolve():
    offenders: list[str] = []
    for path in _markdown_files():
        _, prose = _markdown_code_and_prose(path.read_text())
        rel = path.relative_to(REPO_ROOT)
        for lineno, line in enumerate(prose.splitlines(), 1):
            for m in _LINK_RE.finditer(line):
                target = m.group(1).split("#", 1)[0]
                if not target or target.startswith("#") or _SCHEME_RE.match(target) or _PLACEHOLDER_RE.search(target):
                    continue
                resolved = (path.parent / target).resolve()
                if not resolved.exists():
                    offenders.append(f"{rel}:{lineno}: link target '{target}' does not exist")
    assert not offenders, "broken relative markdown links — fix the link or create the target:\n  " + "\n  ".join(
        offenders
    )


# ---------------------------------------------------------------------------
# 2. Source-cited doc paths
# ---------------------------------------------------------------------------

_DOC_REF_RE = re.compile(r"docs/[A-Za-z0-9_][A-Za-z0-9_./-]*\.md")


_JS_STRING_RE = re.compile(
    r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`",
    re.DOTALL,
)
_JS_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx"}


def _js_comment_citations(path: pathlib.Path) -> list[tuple[int, str]]:
    """(line, text) for ``//`` and ``/* */`` comments in a JS/TS file.

    String and template literals are masked out first, so fixture data
    inside test bodies (e.g. a stub index path in a workspace-search test)
    is not a cited doc path — only comments are.
    """
    try:
        text = path.read_text()
    except (UnicodeDecodeError, OSError):
        return []
    masked = _JS_STRING_RE.sub(lambda m: " " * len(m.group()), text)
    line_before = [0]
    for line in text.splitlines():
        line_before.append(line_before[-1] + len(line) + 1)

    def lineno(offset: int) -> int:
        return bisect.bisect_right(line_before, offset)

    return [(lineno(m.start()), m.group(0)) for m in _JS_COMMENT_RE.finditer(masked)]


def _python_citations(path: pathlib.Path) -> list[tuple[int, str]]:
    """(line, text) for comments and docstrings in a Python file.

    Docstrings are the first string-expression statement of a module, class,
    or function; comments come from the tokenizer. Strings inside function
    bodies (test fixtures, mock payloads) are deliberately excluded — they
    cite ``docs/...`` names as arbitrary data, not as documentation.
    """
    citations: list[tuple[int, str]] = []
    with path.open("rb") as fh:
        try:
            for tok in tokenize.tokenize(fh.readline):
                if tok.type == tokenize.COMMENT:
                    citations.append((tok.start[0], tok.string))
        except (tokenize.TokenError, IndentationError, SyntaxError):
            # Malformed Python is caught by lint/typecheck; do not crash here.
            pass
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError:
        return citations
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = getattr(node, "body", None)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            citations.append((getattr(node, "lineno", 1), body[0].value.value))
    return citations


def _source_cited_doc_refs() -> dict[str, list[str]]:
    """Map each ``docs/**.md`` path cited outside docs/ to the files citing it."""
    sources: list[pathlib.Path] = [REPO_ROOT / "CLAUDE.md", REPO_ROOT / "Makefile"]
    for tree in ("scripts", "tests", "src"):
        sources += sorted(
            p
            for p in (REPO_ROOT / tree).rglob("*")
            # Vendored third-party trees (npm's node_modules under static/)
            # ship their own docs/ trees; they are not our citations.
            if p.is_file() and "node_modules" not in p.relative_to(REPO_ROOT).parts
        )
    refs: dict[str, list[str]] = {}
    for path in sources:
        if path.suffix == ".py":
            chunks = _python_citations(path)
        elif path.suffix in _JS_SUFFIXES:
            chunks = _js_comment_citations(path)
        else:
            try:
                chunks = [(i, line) for i, line in enumerate(path.read_text().splitlines(), 1)]
            except (UnicodeDecodeError, OSError):
                continue
        rel = str(path.relative_to(REPO_ROOT))
        for _, text in chunks:
            for m in _DOC_REF_RE.finditer(text):
                refs.setdefault(m.group(0), []).append(f"{rel} (line context: {text.strip()[:80]})")
    return refs


def test_source_cited_doc_paths_exist():
    missing = {ref: cites for ref, cites in _source_cited_doc_refs().items() if not (REPO_ROOT / ref).exists()}
    assert not missing, (
        "docs paths cited in code no longer exist — update the citation or "
        "restore the doc:\n  " + "\n  ".join(f"{ref} <- {cites[0]}" for ref, cites in sorted(missing.items()))
    )


# ---------------------------------------------------------------------------
# 3. Surface coverage
# ---------------------------------------------------------------------------


def test_config_top_level_fields_documented():
    from decafclaw.config import Config

    doc = (REPO_ROOT / "docs" / "setup" / "config.md").read_text()
    missing = [
        f.name
        for f in dataclasses.fields(Config)
        # Runtime-only fields are populated by the process, not by config.json.
        if not f.metadata.get("runtime_only") and not re.search(rf"\b{re.escape(f.name)}\b", doc)
    ]
    assert not missing, (
        f"Config fields missing from docs/setup/config.md: {missing}. Document each "
        "in the Top-level fields table or its config-group section."
    )


def test_bundled_skills_documented():
    doc = (REPO_ROOT / "docs" / "skills" / "overview.md").read_text()
    bundled = sorted(
        d.name
        for d in (REPO_ROOT / "src" / "decafclaw" / "skills").iterdir()
        if d.is_dir() and (d / "SKILL.md").exists()
    )
    assert bundled, "no bundled skills found — the check would pass vacuously"
    missing = [name for name in bundled if not re.search(rf"\b{re.escape(name)}\b", doc)]
    assert not missing, (
        f"bundled skills missing from docs/skills/overview.md: {missing}. Add each to the Bundled skills list."
    )


_MAKE_REF_RE = re.compile(r"\bmake\s+([A-Za-z0-9][A-Za-z0-9_.-]*)")


def _makefile_targets() -> set[str]:
    targets: set[str] = set()
    for line in (REPO_ROOT / "Makefile").read_text().splitlines():
        # `name: deps` rules; `(?!=)` skips variable assignments like `foo := bar`,
        # and the leading-alnum class skips `.PHONY`-style special targets.
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*:(?!=)", line)
        if m:
            targets.add(m.group(1))
    return targets


def test_make_targets_cited_in_docs_exist():
    targets = _makefile_targets()
    assert targets, "no Makefile targets parsed — the check would pass vacuously"
    offenders: list[str] = []
    for rel in ("README.md", "docs/setup/installation.md"):
        code, _ = _markdown_code_and_prose((REPO_ROOT / rel).read_text())
        for m in _MAKE_REF_RE.finditer(code):
            if m.group(1) not in targets:
                offenders.append(f"{rel}: `make {m.group(1)}`")
    assert not offenders, (
        "docs cite make targets that do not exist — fix the citation or add the "
        "target to the Makefile:\n  " + "\n  ".join(offenders)
    )
