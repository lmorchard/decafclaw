"""Vault path helpers — page/folder resolution and path-safety.

Extracted from ``tools.py`` (#1366). Pure path/name manipulation: resolve a
page or folder to a vault-contained file path, sanitize page names for
cross-platform filesystems, and reject inputs that would escape the vault.

No dependency on the confirmation gate, tool results, or event machinery —
those stay in ``tools.py``.
"""

import re
from pathlib import Path

from decafclaw.util import find_fuzzy_matches


def _vault_root(config) -> Path:
    return config.vault_root


def build_page_index(config) -> dict[str, list[Path]]:
    """Index every vault page by bare filename stem in one filesystem walk.

    ``resolve_page`` otherwise scans ``vault.rglob("*.md")`` for every
    unresolved link. Callers such as graph expansion resolve many names at
    once and should build this map once per pass (#2324).
    """
    vault = _vault_root(config).resolve()
    index: dict[str, list[Path]] = {}
    if not vault.is_dir():
        return index
    for path in vault.rglob("*.md"):
        try:
            if not path.resolve().is_relative_to(vault):
                continue
        except OSError:
            continue
        index.setdefault(path.name[:-3], []).append(path)
    for paths in index.values():
        paths.sort(key=lambda p: str(p))
    return index


def _agent_dir(config) -> Path:
    return config.vault_agent_dir


def resolve_page(
    config,
    page: str,
    from_page: str | None = None,
    *,
    page_index: dict[str, list[Path]] | None = None,
) -> Path | None:
    """Resolve a page name to a file path within the vault.

    Resolution order:
    1. Exact path match (relative to vault root)
    2. Search all subdirectories for stem match, preferring closest to from_page
    Returns None if the page doesn't exist or the name is invalid.

    Pass ``page_index`` (from :func:`build_page_index`) to reuse one vault
    scan across many resolutions instead of running ``rglob`` per call.
    """
    if not page or ".." in page or page.startswith("/"):
        return None
    # A wiki-link match or tool argument can carry a newline-spanning span or
    # an unrepresentable component (ENAMETOOLONG). Reject it before touching
    # the filesystem so one bad link cannot abort retrieval (#2324).
    if "\n" in page or "\r" in page or "\x00" in page:
        return None
    if any(len(part.encode("utf-8")) > 255 for part in page.split("/")):
        return None
    # Strip .md suffix if the caller included it (prevents Foo.md.md)
    if page.endswith(".md"):
        page = page[:-3]
    vault = _vault_root(config).resolve()
    if not vault.is_dir():
        return None

    # Try direct path first
    try:
        direct = (vault / f"{page}.md").resolve()
        if direct.is_relative_to(vault) and direct.exists():
            return direct
    except OSError:
        # Invalid/oversized filesystem path — fall through to a safe miss.
        return None

    # Search subdirectories by comparing bare names. Do NOT use Path(...).stem
    # here: it truncates at the last dot, so a title containing a period
    # ("Consciousness vs. Collective Systems") would never match (#1748).
    target_name = page.rsplit("/", 1)[-1]
    if page_index is not None:
        matches = list(page_index.get(target_name, ()))
    else:
        matches = [
            path
            for path in vault.rglob("*.md")
            if path.name[:-3] == target_name and path.resolve().is_relative_to(vault)
        ]

    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]

    # Multiple matches — sort by path for deterministic results,
    # then prefer closest to from_page's directory if provided
    matches.sort(key=lambda p: str(p))
    if from_page:
        from_dir = (vault / from_page).parent

        def _distance(p: Path) -> int:
            """Count path components between from_dir and p's parent."""
            try:
                rel = p.parent.relative_to(from_dir)
                return len(rel.parts)
            except ValueError:
                try:
                    rel = from_dir.relative_to(p.parent)
                    return len(rel.parts)
                except ValueError:
                    return 999

        matches.sort(key=_distance)

    return matches[0]


def _match_tier(target: str, key: str) -> int:
    """Rank case-insensitive structural matches between a query and a key.

    Returns 0 for prefix, 1 for word/token-boundary, 2 for substring, or 3
    when the target does not structurally match (defer to difflib fuzzy
    ranking). Compares both the full key and its final path component so a
    folder-qualified query can still match the page name (#2287).
    """
    if not target:
        return 3
    tl = target.lower()
    best = 3
    for candidate in (key, key.rsplit("/", 1)[-1]):
        cl = candidate.lower()
        if cl.startswith(tl):
            return 0
        if any(tok.startswith(tl) for tok in re.split(r"[^a-z0-9]+", cl) if tok):
            best = min(best, 1)
        elif tl in cl:
            best = min(best, 2)
    return best


def suggest_pages(config, page: str) -> list[str]:
    """Return up to three existing page names close to a missing ``page``.

    A bare name is compared with page stems; a name with a folder is compared
    with vault-relative paths. Suggestions are vault-relative paths without
    ``.md``, the form ``vault_read`` accepts. This never resolves the page.

    Case-insensitive prefix, word/token-boundary, and substring matches rank
    ahead of ``difflib`` edit-distance neighbors, so short queries against
    longer hyphenated stems ("purple" vs
    "purple-aesthetic-preference") suggest the right page even when the
    SequenceMatcher ratio falls below the fuzzy cutoff (#2287). Duplicate
    names are dropped and the result stays bounded at three.
    """
    if not page:
        return []
    if ".." in page or page.startswith("/"):
        return []
    if page.endswith(".md"):
        page = page[:-3]
    vault = _vault_root(config).resolve()
    if not vault.is_dir():
        return []

    # Map each comparison key to the page names it stands for. Several
    # pages in different folders can share a stem.
    by_key: dict[str, list[str]] = {}
    match_on_stem = "/" not in page
    for path in sorted(vault.rglob("*.md")):
        name = path.relative_to(vault).with_suffix("").as_posix()
        # path.stem truncates dotted titles ("X vs. Y" -> "X vs"), which would
        # make fuzzy suggestions miss real pages (#1748).
        key = path.name[:-3] if match_on_stem else name
        by_key.setdefault(key, []).append(name)

    target = page.rsplit("/", 1)[-1] if match_on_stem else page
    suggestions: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            suggestions.append(name)

    # Structural matches first: prefix > token-boundary > substring. Within
    # a tier, shorter keys are more specific; alphabetical breaks ties.
    structural = [key for key in by_key if (tier := _match_tier(target, key)) < 3]
    structural.sort(key=lambda key: (_match_tier(target, key), len(key), key))
    for key in structural:
        if len(suggestions) >= 3:
            break
        for name in by_key[key]:
            _add(name)

    # Fall back to difflib edit-distance ranking for whatever slots remain.
    remaining = [key for key in by_key if not any(name in seen for name in by_key[key])]
    for key in find_fuzzy_matches(target, remaining):
        if len(suggestions) >= 3:
            break
        for name in by_key[key]:
            _add(name)

    return suggestions[:3]


def sanitize_vault_page_name(page: str) -> str:
    """Sanitize a vault page path for cross-platform compatibility (Android/Windows).

    Replaces colons and pipes with spaced dashes ('-') and removes characters
    forbidden on Android / Windows filesystems (: * ? " < > | \\).
    """
    if not isinstance(page, str) or not page.strip():
        return page
    has_md = page.endswith(".md")
    raw = page[:-3] if has_md else page

    parts = raw.split("/")
    cleaned = []
    for part in parts:
        if not part:
            cleaned.append(part)
            continue
        # Replace colons and pipes with spaced dashes
        s = re.sub(r"\s*[:|]\s*", " - ", part)
        # Strip illegal characters and control chars
        s = re.sub(r"[\x00-\x1f?*\"<>\\^]", "", s)
        # Collapse whitespace
        s = re.sub(r"\s+", " ", s).strip()
        # Windows / Android forbid trailing dots or spaces in path segments
        s = s.rstrip(". ")
        cleaned.append(s)

    result = "/".join(cleaned)
    if has_md:
        result += ".md"
    return result


def _safe_write_path(config, page: str, sanitize: bool = False) -> Path | None:
    """Validate and return a safe write path within the vault root.

    Returns None for invalid names (empty, trailing slash, path traversal)
    or paths that would escape the vault directory. When sanitize=True,
    cleans illegal characters (: * ? " < > | \\) in page names.
    """
    if not isinstance(page, str):
        return None
    page = page.strip()
    if not page:
        return None
    if sanitize:
        page = sanitize_vault_page_name(page)
    if ".." in page or page.startswith("/") or page.endswith("/"):
        return None
    # Strip .md suffix if the caller included it (prevents Foo.md.md)
    if page.endswith(".md"):
        page = page[:-3]
    # After stripping, the final path component must still be a real name —
    # reject inputs like "" / "foo/" / ".md" that would resolve to a hidden
    # ".md" file with an empty stem.
    if not Path(page).name:
        return None
    vault = _vault_root(config).resolve()
    path = (vault / f"{page}.md").resolve()
    if not path.is_relative_to(vault):
        return None
    return path


def _is_in_agent_dir(config, path: Path) -> bool:
    """Check if a path is within the agent's folder."""
    try:
        agent = _agent_dir(config).resolve()
        return path.resolve().is_relative_to(agent)
    except (ValueError, OSError):
        return False


def _safe_folder(config, folder: str) -> Path | None:
    """Validate a folder path within the vault. Returns resolved path or None."""
    if not folder:
        return _vault_root(config)
    if ".." in folder or folder.startswith("/"):
        return None
    vault = _vault_root(config)
    resolved = (vault / folder).resolve()
    if not resolved.is_relative_to(vault.resolve()):
        return None
    return resolved
