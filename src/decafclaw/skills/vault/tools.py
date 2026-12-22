"""Vault tools — unified knowledge base operations.

Replaces the separate wiki and memory tool systems with a single vault
that supports curated pages, daily journal entries, and user content.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from decafclaw.media import ToolResult, WidgetRequest
from decafclaw.skills.vault._events import (
    KIND_CREATE,
    KIND_DELETE,
    KIND_JOURNAL,
    KIND_RENAME,
    KIND_UPDATE,
    publish_vault_changed,
)
from decafclaw.skills.vault._gate import (
    GateOutcome,  # noqa: F401 — re-exported for tests/test_vault_tools.py
    _check_user_write_allowed,
    _run_gate_or_confirm,
)
from decafclaw.skills.vault._grants import (
    add_grant,
    normalize_folder,
)
from decafclaw.skills.vault._journal import (
    format_recent_journal_for_context,
    read_recent_journal_entries,
)
from decafclaw.skills.vault._paths import (
    _agent_dir,
    _is_in_agent_dir,
    _safe_folder,
    _safe_write_path,
    _vault_root,
    resolve_page,
    sanitize_vault_page_name,
    suggest_pages,
)
from decafclaw.skills.vault._retraction import (
    RETRACTIONS_FILENAME,
    format_retractions,
    load_retractions,
    record_retraction,
    retractions_path,
)
from decafclaw.skills.vault._search import (
    _semantic_result_matches_tags,
    _semantic_results_widget,
    _substring_results_widget,  # noqa: F401 — re-exported for tests/test_widgets_vault_search.py
    _substring_search,
    _tag_filter_search,
)
from decafclaw.skills.vault._sections import HEADING_RE
from decafclaw.skills.vault._snapshots import SNAPSHOT_TOOL_DEFINITIONS, SNAPSHOT_TOOLS
from decafclaw.tags import (
    collect_all_tags,
    extract_tags,  # noqa: F401 — re-exported for tests; _search.py resolves it via the tools namespace
    normalize_tag,
    pages_with_tags,  # noqa: F401 — re-exported for tests; _search.py resolves it via the tools namespace
)
from decafclaw.text_patching import (
    AmbiguousMatch,
    AnchoredSpan,
    AnchorNotFound,
    InvalidLineRange,
    PatchError,
    TextNotFound,
    content_version,
    edit_not_found_hint,
    patch_anchored_span,
    patch_exact_match,
    patch_line_range,
    split_physical_lines,
    unified_diff,
)
from decafclaw.tools._file_common import MAX_DIFF_WIDGET_CHARS, MAX_DIFF_WIDGET_LINES
from decafclaw.tools.confirmation import request_confirmation
from decafclaw.tools.schema_builder import build_tool_definition

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Largest single write payload the vault write tools accept, in characters.
# Larger payloads are refused with this limit named, instead of failing
# downstream after the model has already emitted the content into the
# conversation (#2079). Pages grow by appending or editing, never by one
# oversized blob.
MAX_VAULT_WRITE_CHARS = 60_000

# Upper bound for `vault_list`'s per-call page count. Listing an entire large
# vault in one response burns conversation context and risks truncation, so
# `limit` is clamped to this ceiling (#2288).
MAX_VAULT_LIST_LIMIT = 200


def _format_vault_write_preview(config, path: Path, content: str, exists: bool) -> str:
    """Confirmation preview for vault_write. Mirrors email's preview helper."""
    try:
        rel = str(path.resolve().relative_to(config.vault_root.resolve()))
    except ValueError:
        rel = path.name
    state = "(overwrites existing page)" if exists else "(new page)"
    size_kb = len(content.encode("utf-8")) / 1024
    preview = content[:200] + ("..." if len(content) > 200 else "")
    return "\n".join(
        [
            f"Vault write to: {rel}",
            state,
            f"Content: {size_kb:.1f} KB",
            "---",
            preview,
        ]
    )


def _format_vault_delete_preview(config, path: Path) -> str:
    """Confirmation preview for vault_delete."""
    try:
        rel = str(path.resolve().relative_to(config.vault_root.resolve()))
    except ValueError:
        rel = path.name
    return f"Vault delete: {rel}\n(cannot be undone — page and embeddings will be removed)"


def _format_vault_update_frontmatter_preview(
    config,
    path: Path,
    fields: dict,
) -> str:
    """Confirmation preview for vault_update_frontmatter."""
    try:
        rel = str(path.resolve().relative_to(config.vault_root.resolve()))
    except ValueError:
        rel = path.name
    return f"Vault frontmatter update to: {rel}\nFields: {', '.join(sorted(fields))}"


def _format_vault_rename_preview(config, old_path: Path, new_path: Path) -> str:
    """Confirmation preview for vault_rename. Shows both paths."""

    def _rel(p: Path) -> str:
        try:
            return str(p.resolve().relative_to(config.vault_root.resolve()))
        except ValueError:
            return p.name

    return f"Vault rename: {_rel(old_path)} → {_rel(new_path)}"


class VaultSourceType(StrEnum):
    """Embedding source type for a vault file (#1386).

    String-valued so the embeddings index, search results, and any JSON
    round-trip keep the existing wire values; the enum makes a typo'd
    source type impossible to construct.
    """

    JOURNAL = "journal"  # under agent/journal/ (daily journal entries)
    PAGE = "page"  # elsewhere under agent/ (curated pages)
    USER = "user"  # outside agent/ (user content)


def _source_type_for_path(config, path: Path) -> VaultSourceType:
    """Determine the embedding source type based on file location."""
    resolved = path.resolve()
    try:
        if resolved.is_relative_to(config.vault_agent_journal_dir.resolve()):
            return VaultSourceType.JOURNAL
        if resolved.is_relative_to(config.vault_agent_dir.resolve()):
            return VaultSourceType.PAGE
    except (ValueError, OSError):
        pass
    return VaultSourceType.USER


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")


def _headings_with_lines(content: str) -> list[dict]:
    """ATX headings outside frontmatter and fenced code, with 1-based physical line numbers.

    Line numbers match the ones ``vault_read`` prints in its numbered slices,
    so a caller can feed one straight into ``start_line``.
    """
    from decafclaw.frontmatter import split_frontmatter

    raw, _body = split_frontmatter(content)
    # Frontmatter occupies its `---` delimiters plus the raw block lines.
    first_body_line = 0 if raw is None else raw.count("\n") + 2
    headings: list[dict] = []
    fence: str | None = None
    for offset, line in enumerate(split_physical_lines(content)[first_body_line:]):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence is None:
                fence = marker[0]
            elif marker[0] == fence:
                fence = None
            continue
        if fence is not None:
            continue
        heading = HEADING_RE.match(line)
        if heading:
            headings.append(
                {
                    "line": first_body_line + offset + 1,
                    "level": len(heading.group(1)),
                    "text": heading.group(2),
                }
            )
    return headings


async def tool_vault_read(
    ctx: "Context",
    page: str,
    start_line: int | None = None,
    end_line: int | None = None,
    metadata_only: bool = False,
    headings_only: bool = False,
) -> str | ToolResult:
    """Read a vault page by name or path, optionally a 1-based line range."""
    log.info(
        f"[tool:vault_read] page={page} start_line={start_line} end_line={end_line} "
        f"metadata_only={metadata_only} headings_only={headings_only}"
    )
    if metadata_only and headings_only:
        return ToolResult(text="[error: metadata_only and headings_only are mutually exclusive]")
    path = await asyncio.to_thread(resolve_page, ctx.config, page)
    if path is None:
        suggestions = await asyncio.to_thread(suggest_pages, ctx.config, page)
        if suggestions:
            return ToolResult(text=f"[error: vault page '{page}' not found. Did you mean: {', '.join(suggestions)}?]")
        return ToolResult(text=f"[error: vault page '{page}' not found]")
    content = await asyncio.to_thread(path.read_text, encoding="utf-8")
    # Structured metadata for programmatic callers (code_execution sandbox).
    # The body is never echoed in `data`, and neither is parsed frontmatter:
    # the raw YAML is already in `text`, so repeating tags/keywords/sources as
    # JSON doubled the cost of every read (#2115). Scripts that need parsed
    # fields should call with `metadata_only=True` instead.
    from decafclaw.frontmatter import parse_frontmatter, split_frontmatter, to_json_safe

    _raw, body = split_frontmatter(content)
    lines = split_physical_lines(content)
    total = len(lines)
    base_data = {
        "path": page,
        "has_frontmatter": _raw is not None,
        "body_size": len(body),
        # Counted over the whole file so it agrees with the `Lines x-y of N`
        # slice header and numbered lines (#2115).
        "body_lines": total,
        "total_lines": total,
        "version": content_version(content),
    }

    if metadata_only:
        # ToolResult.data is json.dumps'd into a fenced block, and a
        # `date:` line parses to a datetime.date. Without this the whole
        # data block was dropped with a warning (fail-open in
        # tool_execution), silently costing the agent its structured view.
        frontmatter, _body = parse_frontmatter(content)
        data = to_json_safe(frontmatter)
        return ToolResult(
            text=f"Frontmatter for {page} ({total} lines):\n\n"
            + (f"```yaml\n{_raw}\n```" if _raw is not None else "(no frontmatter)"),
            display_short_text=page,
            data={**base_data, "frontmatter": data},
        )

    if headings_only:
        headings = _headings_with_lines(content)
        if not headings:
            return ToolResult(text=f"[error: no headings found in vault page '{page}']")
        width = len(str(total))
        listing = "\n".join(f"{str(h['line']).rjust(width)}| {'#' * h['level']} {h['text']}" for h in headings)
        return ToolResult(
            text=f"Headings in {page} ({len(headings)}, of {total} lines):\n{listing}",
            display_short_text=page,
            data={**base_data, "headings": headings},
        )

    if start_line is None and end_line is None:
        return ToolResult(text=content, display_short_text=page, data=base_data)

    start = max(1, start_line or 1)
    end = min(total, end_line or total)
    selected = lines[start - 1 : end]
    width = len(str(end))
    numbered = [f"{str(start + i).rjust(width)}| {line}" for i, line in enumerate(selected)]
    header = f"Lines {start}-{end} of {total}:\n"
    return ToolResult(
        text=header + "\n".join(numbered),
        display_short_text=page,
        data={**base_data, "range": [start, end]},
    )


async def tool_vault_write(
    ctx: "Context",
    page: str,
    content: str,
    frontmatter: dict | None = None,
    break_links: bool = False,
    sources: list[str] | None = None,
) -> str | ToolResult:
    """Create or overwrite a vault page.

    ``sources`` records provenance refs (#377) — journal dates, conversation
    ids, source URLs — in the page's frontmatter. The list is additive:
    refs merge into any ``sources:`` block the content already carries, and
    garden's drift-check pass reads them later. Omitted (or empty) means no
    provenance, byte-identical to a write without the argument.
    """
    log.info(f"[tool:vault_write] page={page}")
    page = sanitize_vault_page_name(page)
    path = await asyncio.to_thread(_safe_write_path, ctx.config, page)
    if path is None:
        return ToolResult(text=f"[error: invalid page name '{page}' — must be within vault directory]")
    if not content or not content.strip():
        return ToolResult(text=f"[error: refusing to write empty vault page '{page}']")
    if len(content) > MAX_VAULT_WRITE_CHARS:
        return _oversized_error(page, len(content))

    fold_fields = dict(frontmatter) if frontmatter else {}
    if sources:
        # merge_frontmatter treats `sources` as append-only, so folding here
        # unions these refs with any block already inline in `content`.
        fold_fields["sources"] = list(sources)
    if fold_fields:
        content = _fold_frontmatter(content, fold_fields)

    resolved_links: list[tuple[str, str]] = []
    if not break_links:
        # Resolve [[links]] before the write, so a guessed path is caught at
        # authoring time instead of landing and needing a later repair (#2079).
        # A close match is rewritten; anything unmatched without a close match
        # refuses the write. A [[link]] to the page being written resolves on
        # its own (the page will exist). The check is fail-open: if the page
        # index cannot be built, the write proceeds as it did before.
        try:
            unresolved, edits, resolved_links = await asyncio.to_thread(
                _link_fix_edits,
                ctx.config,
                content,
                extra_page=_page_rel(ctx.config, path),
            )
        except Exception as exc:
            log.debug("vault_write: pre-write link check failed for %r: %s", page, exc)
        else:
            if unresolved and not edits:
                return _unresolved_links_error(page, unresolved)
            if edits:
                content = _rewrite_links(content, edits)
                log.info("vault_write: resolved %d link(s) for %r", len(edits), page)

    outcome = _check_user_write_allowed(ctx, path)
    existed = await asyncio.to_thread(path.exists)  # capture before write so kind reflects pre-state
    gate_result = await _run_gate_or_confirm(
        ctx,
        [outcome],
        tool_name="vault_write",
        command=f"vault_write to '{page}'",
        preview=await asyncio.to_thread(_format_vault_write_preview, ctx.config, path, content, existed),
        non_interactive_error=(
            f"[error: vault_write to '{page}' outside agent folder "
            f"requires interactive confirmation; not available from this context]"
        ),
        denied_error=f"[error: vault_write to '{page}' was denied by user]",
    )
    if gate_result is not None:
        return gate_result

    previous = ""
    if existed:
        try:
            previous = await asyncio.to_thread(path.read_text, encoding="utf-8", newline="")
        except (OSError, UnicodeDecodeError) as exc:
            log.debug("vault_write: could not read previous %r: %s", page, exc)
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, content, encoding="utf-8", newline="")

    # Update semantic search index with composite text (frontmatter-enriched)
    source_type = _source_type_for_path(ctx.config, path)
    try:
        from decafclaw.embeddings import delete_entries, index_entry
        from decafclaw.frontmatter import build_composite_text, parse_frontmatter

        rel_path = str(path.resolve().relative_to(ctx.config.vault_root.resolve()))
        await asyncio.to_thread(delete_entries, ctx.config, rel_path, source_type=source_type)
        metadata, body = parse_frontmatter(content)
        embed_text = build_composite_text(metadata, body)
        await index_entry(ctx.config, rel_path, embed_text, source_type=source_type)
    except Exception as e:
        log.warning(f"Failed to index vault page '{page}': {e}")

    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_UPDATE if existed else KIND_CREATE,
        path=path,
    )
    result_text = f"Vault page '{page}' saved."
    result_data = {
        "path": page,
        "created": not existed,
        "bytes_written": len(content.encode("utf-8")),
        "version": content_version(content),
    }
    if resolved_links:
        result_text += (
            " Resolved links: " + ", ".join(f"[[{raw}]] -> [[{fixed}]]" for raw, fixed in resolved_links) + "."
        )
        result_data["resolved_links"] = [{"from": raw, "to": fixed} for raw, fixed in resolved_links]
    try:
        warnings = await asyncio.to_thread(
            detect_write_regressions,
            None if not existed else previous,
            content,
        )
    except Exception as exc:  # pragma: no cover — advisory only, never fail a write
        log.debug("vault_write: integrity check failed for %r: %s", page, exc)
        warnings = []
    if warnings:
        result_text = _append_warnings(result_text, warnings)
        result_data["advisories"] = warnings
    # Fresh page: report any links still unresolved after the rewrite pass.
    # The page is on disk, so a [[link]] to itself resolves and is not
    # reported. Broken links are now refused before the write unless
    # break_links=true, so this only fills data for that opt-out path.
    if break_links:
        try:
            unresolved = await asyncio.to_thread(
                _unresolved_link_targets,
                ctx.config,
                content,
                extra_page=_page_rel(ctx.config, path),
            )
        except Exception as exc:
            log.debug("vault_write: broken-link check failed for %r: %s", page, exc)
        else:
            if unresolved:
                result_text += "\nUnresolved links (break_links=true): " + ", ".join(f"[[{raw}]]" for raw in unresolved)
                result_data["unresolved_links"] = unresolved
    return ToolResult(text=result_text, data=result_data)


async def _gate_vault_mutation(
    ctx: "Context",
    path: Path,
    *,
    tool_name: str,
    page: str,
    preview: str,
) -> ToolResult | None:
    """Run the user-folder write gate for a page mutation (vault_edit family).

    Returns a ToolResult error when the write must not proceed, or None when
    the caller may write. Same three-tier decision as vault_write.
    """
    outcome = _check_user_write_allowed(ctx, path)
    return await _run_gate_or_confirm(
        ctx,
        [outcome],
        tool_name=tool_name,
        command=f"{tool_name} to '{page}'",
        preview=preview,
        non_interactive_error=(
            f"[error: {tool_name} to '{page}' outside agent folder "
            f"requires interactive confirmation; not available from this context]"
        ),
        denied_error=f"[error: {tool_name} to '{page}' was denied by user]",
    )


def _heading_count(text: str) -> int:
    """Count level-1 ATX headings in a page body (frontmatter excluded)."""
    from decafclaw.frontmatter import split_frontmatter

    _raw, body = split_frontmatter(text)
    return sum(1 for line in body.splitlines() if line.lstrip().startswith("# "))


def _frontmatter_fields(text: str) -> dict:
    """Parse a page's frontmatter, returning {} when absent or malformed."""
    from decafclaw.frontmatter import parse_frontmatter_block, split_frontmatter

    raw, _body = split_frontmatter(text)
    if raw is None:
        return {}
    metadata, error = parse_frontmatter_block(raw)
    if error:
        return {}
    return metadata if isinstance(metadata, dict) else {}


_AUDITED_FIELDS = ("summary", "tags", "keywords")


def detect_write_regressions(before: str | None, after: str) -> list[str]:
    """Report metadata lost by a write, and missing metadata on a new page.

    Deterministic and advisory: no LLM, no network, never raises. Returns a
    list of human-readable warnings; an empty list means nothing to report.

    `before` is the page content prior to the write, or None when the write
    created the page.

    Detects three things:
      - a field (`summary`/`tags`/`keywords`) present before and gone after
      - a level-1 heading present before and gone after
      - a newly created page with no frontmatter block at all
    """
    warnings: list[str] = []

    from decafclaw.frontmatter import split_frontmatter

    after_fields = _frontmatter_fields(after)

    if before is None:
        if split_frontmatter(after)[0] is None:
            warnings.append("new page has no frontmatter block; add tags/summary (vault_write does not generate them)")
        return warnings

    before_fields = _frontmatter_fields(before)
    dropped = [
        field
        for field in _AUDITED_FIELDS
        if before_fields.get(field) not in (None, "", []) and after_fields.get(field) in (None, "", [])
    ]
    if dropped:
        warnings.append("frontmatter lost by this write: " + ", ".join(dropped))

    if _heading_count(before) > 0 and _heading_count(after) == 0:
        warnings.append("page lost its level-1 heading (title line) in this write")

    return warnings


def _append_warnings(text: str, warnings: list[str]) -> str:
    if not warnings:
        return text
    return text + "\nAdvisory: " + "; ".join(warnings)


def _oversized_error(page: str, size: int) -> ToolResult:
    """Refuse a payload past ``MAX_VAULT_WRITE_CHARS`` without echoing it.

    The message names the limit and the size so the caller can split the
    write, and never repeats the payload into the conversation (#2079).
    """
    return ToolResult(
        text=(
            f"[error: content for '{page}' is {size:,} characters, over the "
            f"{MAX_VAULT_WRITE_CHARS:,}-character vault write limit. The page was not "
            "written. Split the content into smaller writes: vault_write the first "
            "section, then vault_append or vault_edit the rest.]"
        ),
        data={"path": page, "size_chars": size, "limit_chars": MAX_VAULT_WRITE_CHARS},
    )


def _rewrite_links(text: str, edits: list[tuple[int, int, str]]) -> str:
    """Apply validated ``[[link]]`` rewrites to ``text`` (end offsets intact)."""
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def _page_rel(config, path: Path) -> str:
    """Vault-relative POSIX path for ``path``, or "" when it is outside the vault."""
    try:
        return path.resolve().relative_to(_vault_root(config).resolve()).as_posix()
    except ValueError:
        return ""


def _unresolved_link_targets(config, text: str, extra_page: str = "") -> list[str]:
    """Raw ``[[link]]`` targets in ``text`` that resolve to no vault page.

    Deduplicated, in first-appearance order. ``extra_page`` (a vault-relative
    path) resolves as if it already existed, so a link to the page being
    written does not count as broken. Raises when the page lookup fails;
    callers decide whether that is fatal (#2079).
    """
    from decafclaw.backlinks import _build_page_lookup, _resolve_link_target

    vault = _vault_root(config).resolve()
    pages = sorted(vault.rglob("*.md"))
    if extra_page:
        pages.append(vault / extra_page)
    full_lower_map, stem_lower_map = _build_page_lookup(pages, vault)
    unresolved: list[str] = []
    for match in _WIKI_LINK_RE.finditer(text):
        raw = match.group(1)
        if _resolve_link_target(raw, full_lower_map, stem_lower_map) is None and raw not in unresolved:
            unresolved.append(raw)
    return unresolved


def _link_fix_edits(
    config,
    text: str,
    extra_page: str = "",
) -> tuple[list[str], list[tuple[int, int, str]], list[tuple[str, str]]]:
    """For each unresolved ``[[link]]``, a rewrite to the nearest real page.

    Returns ``(unresolved_targets, edits, resolved_pairs)``. ``edits`` rewrite
    the link (and its display alias and heading anchor, both preserved) to the
    agent naming convention: a bare stem inside ``agent/``, a vault-relative
    path otherwise. ``resolved_pairs`` pairs each original raw target with its
    replacement for the result message. Links with no close page get no edit —
    the caller reports them as genuinely unknown. Read-only.
    """
    from decafclaw.backlinks import _build_page_lookup, _resolve_link_target
    from decafclaw.util import find_fuzzy_matches

    vault = _vault_root(config).resolve()
    pages = sorted(vault.rglob("*.md"))
    if extra_page:
        pages.append(vault / extra_page)
    full_lower_map, stem_lower_map = _build_page_lookup(pages, vault)
    unresolved: list[str] = []
    edits: list[tuple[int, int, str]] = []
    resolved_pairs: list[tuple[str, str]] = []
    for match in _WIKI_LINK_RE.finditer(text):
        raw = match.group(1)
        if _resolve_link_target(raw, full_lower_map, stem_lower_map) is not None:
            continue
        if raw not in unresolved:
            unresolved.append(raw)
        target, _bar, suffix = raw.partition("|")
        target, _hash, anchor = target.partition("#")
        target = target.strip()
        if target.endswith(".md"):
            target = target[:-3]
        suggestion = find_fuzzy_matches(target, full_lower_map.keys(), n=1)
        if not suggestion:
            continue
        rel = full_lower_map[suggestion[0]]
        link_path = rel[:-3] if rel.endswith(".md") else rel
        if _is_in_agent_dir(config, vault / rel):
            link_path = Path(link_path).name
        replacement = link_path
        if anchor:
            replacement += "#" + anchor
        if _bar:
            replacement += "|" + suffix
        edits.append((match.start(1), match.end(1), replacement))
        resolved_pairs.append((raw, link_path))
    return unresolved, edits, resolved_pairs


def _fold_frontmatter(content: str, fields: dict) -> str:
    """Merge ``fields`` into the page's frontmatter, creating the block.

    ``fields`` win over any block already inline in ``content``; other keys
    are kept. Mirrors ``vault_update_frontmatter``'s merge, so a page can be
    created with metadata in one call (#2079).
    """
    from decafclaw.frontmatter import merge_frontmatter, parse_frontmatter, serialize_frontmatter

    metadata, body = parse_frontmatter(content)
    merged = merge_frontmatter(metadata, fields, overwrite=True)
    return serialize_frontmatter(merged, body)


def _unresolved_links_error(page: str, unresolved: list[str]) -> ToolResult:
    """Refuse a write whose ``[[links]]`` resolve to no page and none are close.

    Lists every unresolved link so the caller can create the missing pages,
    link existing ones, or pass ``break_links=true`` deliberately (#2079).
    """
    return ToolResult(
        text=(
            f"[error: vault page '{page}' was not written: unresolved links "
            + ", ".join(f"[[{raw}]]" for raw in unresolved)
            + ". These match no existing page. Create the missing page first, "
            "change the link to an existing page name (vault_search finds them), "
            "or pass break_links=true to write the link anyway.]"
        ),
        data={"path": page, "unresolved_links": unresolved},
    )


def _diff_result(
    page: str,
    summary: str,
    diff: str,
    before: str,
    after: str,
    *,
    version: str,
    data: dict | None = None,
    warnings: list[str] | None = None,
) -> ToolResult:
    """Build the shared edit-style result: summary, diff, version, diff widget."""
    text = f"{summary}\n\n{diff}" if diff else summary
    text += f"\n\nVersion: {version}"
    text = _append_warnings(text, warnings or [])
    oversized = (
        len(before) > MAX_DIFF_WIDGET_CHARS
        or len(after) > MAX_DIFF_WIDGET_CHARS
        or before.count("\n") > MAX_DIFF_WIDGET_LINES
        or after.count("\n") > MAX_DIFF_WIDGET_LINES
    )
    widget = (
        WidgetRequest(
            widget_type="diff_view",
            data={"before": before, "after": after, "filename": page, "view": "unified"},
            target="inline",
        )
        if diff and not oversized
        else None
    )
    payload = {"path": page, "version": version}
    if data:
        payload.update(data)
    return ToolResult(text=text, data=payload, widget=widget)


async def tool_vault_edit(
    ctx: "Context",
    page: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    expected_version: str | None = None,
) -> ToolResult:
    """Edit a vault page by replacing exact text matches."""
    log.info(f"[tool:vault_edit] page={page}")
    if old_text == new_text:
        return ToolResult(text="[error: old_text and new_text are identical; no changes were made]")
    path = await asyncio.to_thread(resolve_page, ctx.config, page)
    if path is None:
        return ToolResult(text=f"[error: vault page '{page}' not found]")

    try:
        # newline="" keeps the file's line endings (CRLF or LF) intact.
        content = await asyncio.to_thread(path.read_text, encoding="utf-8", newline="")
    except (OSError, UnicodeDecodeError) as e:
        return ToolResult(text=f"[error: could not read vault page '{page}': {e}]")

    version = content_version(content)
    if expected_version is not None and expected_version != version:
        return ToolResult(
            text=(
                f"[error: stale version for {page}: expected {expected_version}, but the page has "
                f"changed since the last read (current version: {version}). "
                "Re-read the page with vault_read and retry the edit with the version "
                "returned by the fresh read.]"
            )
        )

    normalized = content.replace("\r\n", "\n")
    old = old_text.replace("\r\n", "\n")
    try:
        new_content, diff = patch_exact_match(content, old_text, new_text, replace_all)
    except TextNotFound:
        hint = edit_not_found_hint(normalized, old)
        text = (
            f"[error: text not found in vault page '{page}'. "
            "Make sure old_text matches exactly, including whitespace and indentation."
        )
        if hint:
            text += f" {hint}"
        return ToolResult(text=text)
    except AmbiguousMatch as exc:
        return ToolResult(
            text=f"[error: found {exc.count} matches in vault page '{page}'. "
            "Use replace_all=true for bulk replacement, "
            "or provide more surrounding context to make old_text unique.]"
        )
    except PatchError as exc:
        return ToolResult(text=f"[error: {exc} in vault page '{page}']")

    count = normalized.count(old)
    new_normalized = new_content.replace("\r\n", "\n")
    gate_result = await _gate_vault_mutation(
        ctx,
        path,
        tool_name="vault_edit",
        page=page,
        preview=f"{page}\n\n{diff or '(no changes)'}",
    )
    if gate_result is not None:
        return gate_result

    await asyncio.to_thread(path.write_text, new_content, encoding="utf-8", newline="")
    await _reindex_page(ctx, path)
    await publish_vault_changed(ctx.event_bus, ctx.config, kind=KIND_UPDATE, path=path)
    return _diff_result(
        page,
        f"Edited vault page '{page}': replaced {count} occurrence(s)",
        diff,
        normalized,
        new_normalized,
        version=content_version(new_content),
        data={"replaced": count},
        warnings=await asyncio.to_thread(detect_write_regressions, content, new_content),
    )


async def tool_vault_append(ctx: "Context", page: str, content: str) -> ToolResult:
    """Append text to a vault page, creating it when it does not exist."""
    log.info(f"[tool:vault_append] page={page}")
    page = sanitize_vault_page_name(page)
    path = await asyncio.to_thread(resolve_page, ctx.config, page)
    created = path is None
    if path is None:
        path = await asyncio.to_thread(_safe_write_path, ctx.config, page)
        if path is None:
            return ToolResult(text=f"[error: invalid page name '{page}' — must be within vault directory]")

    if not content or not content.strip():
        return ToolResult(text=f"[error: refusing to append empty content to vault page '{page}']")
    if len(content) > MAX_VAULT_WRITE_CHARS:
        return _oversized_error(page, len(content))

    if created:
        existing = ""
        preview = f"{page} (new page, {len(content)} characters)\n\n{content}"
    else:
        try:
            existing = await asyncio.to_thread(path.read_text, encoding="utf-8", newline="")
        except (OSError, UnicodeDecodeError) as e:
            return ToolResult(text=f"[error: could not read vault page '{page}': {e}]")
        preview = f"{page} (append, {len(content)} characters)\n\n{content}"

    separator = ""
    if existing and not existing.endswith("\n"):
        separator = "\r\n" if "\r\n" in existing else "\n"
    new_content = existing + separator + content
    diff = unified_diff(existing, new_content, page) if existing else ""

    gate_result = await _gate_vault_mutation(
        ctx,
        path,
        tool_name="vault_append",
        page=page,
        preview=preview,
    )
    if gate_result is not None:
        return gate_result

    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, new_content, encoding="utf-8", newline="")
    await _reindex_page(ctx, path)
    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_CREATE if created else KIND_UPDATE,
        path=path,
    )
    summary = f"Appended {len(content)} characters to vault page '{page}'"
    return _diff_result(
        page,
        summary,
        diff,
        existing.replace("\r\n", "\n"),
        new_content.replace("\r\n", "\n"),
        version=content_version(new_content),
        data={"created": created, "bytes_appended": len(content.encode("utf-8"))},
        warnings=await asyncio.to_thread(
            detect_write_regressions,
            None if created else existing,
            new_content,
        ),
    )


async def tool_vault_replace_lines(
    ctx: "Context",
    page: str,
    start_line: int | None = None,
    end_line: int | None = None,
    content: str = "",
    before: str | None = None,
    after: str | None = None,
) -> ToolResult:
    """Replace the span between two literal anchors in a vault page.

    The preferred form anchors the span with ``before``/``after`` (the lines
    above and below). Numeric line numbers shift under the caller between a
    read and a write, so a stale boundary clipped a neighbour silently
    (#2079); anchors make an off-by-one impossible. The numeric range is
    still accepted for callers that read and write in the same step.
    """
    anchored = bool(before) or bool(after)
    log.info(
        f"[tool:vault_replace_lines] page={page} "
        + (f"anchors before={before!r} after={after!r}" if anchored else f"lines {start_line}-{end_line}")
    )
    if anchored:
        if start_line is not None or end_line is not None:
            return ToolResult(
                text=(
                    f"[error: use either anchors (before/after) or line numbers "
                    f"(start_line/end_line) in vault page '{page}', not both]"
                )
            )
    elif start_line is None or end_line is None:
        return ToolResult(
            text=(
                f"[error: vault_replace_lines on '{page}' needs anchors (before/after) or both start_line and end_line]"
            )
        )
    if len(content) > MAX_VAULT_WRITE_CHARS:
        return _oversized_error(page, len(content))

    path = await asyncio.to_thread(resolve_page, ctx.config, page)
    if path is None:
        return ToolResult(text=f"[error: vault page '{page}' not found]")

    try:
        existing = await asyncio.to_thread(path.read_text, encoding="utf-8", newline="")
    except (OSError, UnicodeDecodeError) as e:
        return ToolResult(text=f"[error: could not read vault page '{page}': {e}]")

    span: AnchoredSpan | None = None
    try:
        if anchored:
            new_content, diff, span = patch_anchored_span(existing, before, after, content)
        else:
            # Validation above guaranteed both line numbers.
            assert start_line is not None and end_line is not None
            new_content, diff = patch_line_range(existing, start_line, end_line, content)
    except AnchorNotFound as exc:
        if exc.field == "before":
            missing = before
        elif exc.field == "after":
            missing = after
        else:  # page order: before was found, after was not below it
            missing = after or before
        hint = edit_not_found_hint(existing.replace("\r\n", "\n"), missing or "")
        text = f"[error: {exc.field} anchor {missing!r} not found in vault page '{page}'. "
        text += "Use exact text from a fresh vault_read as the anchor line."
        if hint:
            text += f" {hint}"
        return ToolResult(text=text)
    except TextNotFound:
        return ToolResult(
            text=(
                f"[error: after anchor {after!r} was not found after before anchor {before!r} "
                f"in vault page '{page}'. Anchors must appear in page order.]"
            )
        )
    except InvalidLineRange as exc:
        return ToolResult(text=f"[error: {exc}]")

    gate_result = await _gate_vault_mutation(
        ctx,
        path,
        tool_name="vault_replace_lines",
        page=page,
        preview=f"{page}\n\n{diff or '(no changes)'}",
    )
    if gate_result is not None:
        return gate_result

    await asyncio.to_thread(path.write_text, new_content, encoding="utf-8", newline="")
    await _reindex_page(ctx, path)
    await publish_vault_changed(ctx.event_bus, ctx.config, kind=KIND_UPDATE, path=path)

    data: dict = {}
    echo = ""
    if span is not None:
        data = {"replaced_lines": len(split_physical_lines(span.text)), "lines": [span.line, span.end_line]}
        location = f"lines {span.line}-{span.end_line}"
        if content:
            summary = f"Replaced span, {location}, in vault page '{page}'"
            echo = span.description("Replaced")
        else:
            summary = f"Deleted span, {location}, from vault page '{page}'"
            echo = span.description("Removed")
    else:
        # Numeric form: the branches above validated both line numbers.
        assert start_line is not None and end_line is not None
        if not content:
            summary = f"Deleted lines {start_line}-{end_line} from vault page '{page}'"
        else:
            replacement_text = content if content.endswith("\n") else content + "\n"
            replacement_count = len(split_physical_lines(replacement_text, keepends=True))
            data = {"replaced_lines": end_line - start_line + 1}
            summary = f"Replaced lines {start_line}-{end_line} with {replacement_count} line(s) in vault page '{page}'"
    if echo:
        diff = f"{echo}\n\n{diff}" if diff else echo
    return _diff_result(
        page,
        summary,
        diff,
        existing.replace("\r\n", "\n"),
        new_content.replace("\r\n", "\n"),
        version=content_version(new_content),
        data=data,
        warnings=await asyncio.to_thread(detect_write_regressions, existing, new_content),
    )


def _deleted_link_match(raw: str, deleted_rel: str) -> bool:
    """True when raw [[link]] text targeted the deleted page."""
    target = raw.split("|")[0].split("#")[0].strip()
    if target.endswith(".md"):
        target = target[:-3]
    if not target:
        return False
    deleted_no_ext = deleted_rel[:-3] if deleted_rel.endswith(".md") else deleted_rel
    if target.lower() == deleted_no_ext.lower():
        return True
    return Path(target).stem.lower() == Path(deleted_rel).stem.lower()


def _inbound_referrers(config, rel_path: str) -> list[str]:
    """Pages that link to `rel_path`, from the persisted backlink index."""
    from decafclaw.backlinks import load_index

    try:
        return sorted(load_index(config).get(rel_path, []))
    except Exception as exc:  # fail-open
        log.debug("vault_delete: inbound lookup failed for %r: %s", rel_path, exc)
        return []


def _dangling_referrers_after_delete(config, deleted_rel: str, referrers: list[str]) -> list[str]:
    """Referrers whose links to the deleted page no longer resolve."""
    from decafclaw.backlinks import _build_page_lookup, _resolve_link_target

    vault = _vault_root(config).resolve()
    pages = sorted(vault.rglob("*.md"))
    full_lower_map, stem_lower_map = _build_page_lookup(pages, vault)
    dangling: list[str] = []
    for referrer in referrers:
        try:
            text = (vault / referrer).read_text(encoding="utf-8")
        except OSError as exc:
            log.debug("vault_delete: could not read referrer %r: %s", referrer, exc)
            continue
        for match in _WIKI_LINK_RE.finditer(text):
            raw = match.group(1)
            if _deleted_link_match(raw, deleted_rel) and (
                _resolve_link_target(raw, full_lower_map, stem_lower_map) is None
            ):
                dangling.append(referrer)
                break
    return sorted(set(dangling))


def _prune_empty_parents(path: Path, vault_resolved: Path) -> None:
    """Remove now-empty parent folders of ``path`` up to the vault root."""
    parent = path.parent
    while parent.resolve() != vault_resolved:
        try:
            parent.rmdir()  # only succeeds if empty
        except OSError:
            break
        parent = parent.parent


def _delete_page_file(path: Path, vault_resolved: Path) -> None:
    """Unlink ``path`` and prune now-empty parent folders up to the vault root."""
    path.unlink()
    _prune_empty_parents(path, vault_resolved)


async def tool_vault_delete(
    ctx: "Context",
    page: str,
    allow_broken_links: bool = False,
    dry_run: bool | None = None,
) -> ToolResult:
    """Delete a vault page with an inbound-link guard.

    Agent pages allow direct delete; user pages require confirmation per call
    (or grant/allowlist short-circuit). A page with inbound links is refused
    unless ``allow_broken_links`` is set; the allowed path reports the pages
    that now contain dangling links. In unattended contexts
    (``ctx.request_confirmation is None``), an unset ``dry_run`` defaults to
    reporting rather than deleting (#1717).
    """
    log.info(f"[tool:vault_delete] page={page} allow_broken_links={allow_broken_links} dry_run={dry_run}")
    path = await asyncio.to_thread(_safe_write_path, ctx.config, page)
    if path is None:
        return ToolResult(text=f"[error: invalid page name '{page}' — must be within vault directory]")
    if not await asyncio.to_thread(path.exists):
        return ToolResult(text=f"[error: vault page '{page}' not found]")

    vault_resolved = _vault_root(ctx.config).resolve()
    rel_path = str(path.resolve().relative_to(vault_resolved))
    referrers = await asyncio.to_thread(_inbound_referrers, ctx.config, rel_path)
    effective_dry_run = (ctx.request_confirmation is None) if dry_run is None else dry_run

    if effective_dry_run:
        if referrers and not allow_broken_links:
            preview = ", ".join(referrers[:10]) + ("…" if len(referrers) > 10 else "")
            return ToolResult(
                text=(
                    f"[dry run] Would delete '{page}', but {len(referrers)} page(s) link to it "
                    f"({preview}). Pass allow_broken_links=true to proceed and report the "
                    "dangling links."
                ),
                data={
                    "dry_run": True,
                    "would_delete": False,
                    "blocked": True,
                    "inbound_links": referrers,
                },
            )
        suffix = f" It is linked from {len(referrers)} page(s)." if referrers else ""
        return ToolResult(
            text=f"[dry run] Would delete '{page}'.{suffix}",
            data={"dry_run": True, "would_delete": True, "blocked": False, "inbound_links": referrers},
        )

    if referrers and not allow_broken_links:
        preview = ", ".join(referrers[:10]) + ("…" if len(referrers) > 10 else "")
        return ToolResult(
            text=(
                f"[error: refusing to delete '{page}': {len(referrers)} page(s) link to it "
                f"({preview}). Pass allow_broken_links=true to delete and report the "
                "dangling links.]"
            ),
            data={"inbound_links": referrers},
        )

    outcome = _check_user_write_allowed(ctx, path)
    gate_result = await _run_gate_or_confirm(
        ctx,
        [outcome],
        tool_name="vault_delete",
        command=f"vault_delete '{page}'",
        preview=await asyncio.to_thread(_format_vault_delete_preview, ctx.config, path),
        non_interactive_error=(
            f"[error: vault_delete of '{page}' outside agent folder "
            f"requires interactive confirmation; not available from this context]"
        ),
        denied_error=f"[error: vault_delete of '{page}' was denied by user]",
    )
    if gate_result is not None:
        return gate_result

    source_type = _source_type_for_path(ctx.config, path)

    # Unlink and prune empty parent directories up to (but not including) the
    # vault root on a worker thread.
    await asyncio.to_thread(_delete_page_file, path, vault_resolved)

    # Remove from embedding index
    try:
        from decafclaw.embeddings import delete_entries

        await asyncio.to_thread(delete_entries, ctx.config, rel_path, source_type=source_type)
    except Exception as e:
        log.warning(f"Failed to remove embeddings for '{page}': {e}")

    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_DELETE,
        path=path,
    )
    result_text = f"Vault page '{page}' deleted."
    result_data = {"path": page, "inbound_links": referrers}
    if referrers and allow_broken_links:
        dangling = await asyncio.to_thread(_dangling_referrers_after_delete, ctx.config, rel_path, referrers)
        result_data["dangling_pages"] = dangling
        if dangling:
            preview = ", ".join(dangling[:10]) + ("…" if len(dangling) > 10 else "")
            result_text += f" Warning: {len(dangling)} page(s) now contain dangling links: {preview}."
    return ToolResult(text=result_text, data=result_data)


async def tool_vault_rename(ctx: "Context", page: str, rename_to: str) -> ToolResult:
    """Rename or move a vault page. Agent pages allow direct rename; user pages
    require confirmation per call (or grant/allowlist short-circuit). A single
    confirmation covers both source and target paths."""
    log.info(f"[tool:vault_rename] {page} -> {rename_to}")
    rename_to = sanitize_vault_page_name(rename_to)
    old_path = await asyncio.to_thread(_safe_write_path, ctx.config, page)
    if old_path is None:
        return ToolResult(text=f"[error: invalid page name '{page}' — must be within vault directory]")
    new_path = await asyncio.to_thread(_safe_write_path, ctx.config, rename_to)
    if new_path is None:
        return ToolResult(text=f"[error: invalid target '{rename_to}' — must be within vault directory]")
    if not await asyncio.to_thread(old_path.exists):
        return ToolResult(text=f"[error: vault page '{page}' not found]")
    if await asyncio.to_thread(new_path.exists):
        return ToolResult(text=f"[error: target '{rename_to}' already exists]")

    # Combined gate: a single confirmation must cover BOTH paths.
    # If either path is non-interactive-error, the whole op fails.
    # If either needs confirmation (and neither errors), confirm once.
    old_outcome = _check_user_write_allowed(ctx, old_path)
    new_outcome = _check_user_write_allowed(ctx, new_path)
    gate_result = await _run_gate_or_confirm(
        ctx,
        [old_outcome, new_outcome],
        tool_name="vault_rename",
        command=f"vault_rename '{page}' -> '{rename_to}'",
        preview=await asyncio.to_thread(_format_vault_rename_preview, ctx.config, old_path, new_path),
        non_interactive_error=(
            f"[error: vault_rename '{page}' -> '{rename_to}' touches a path "
            f"outside the agent folder and requires interactive confirmation; "
            f"not available from this context]"
        ),
        denied_error=f"[error: vault_rename '{page}' -> '{rename_to}' was denied by user]",
    )
    if gate_result is not None:
        return gate_result

    vault_resolved = _vault_root(ctx.config).resolve()
    old_rel = str(old_path.resolve().relative_to(vault_resolved))
    old_source_type = _source_type_for_path(ctx.config, old_path)

    await asyncio.to_thread(new_path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(old_path.rename, new_path)
    # Clean up empty parent directories of the old path (up to vault root).
    await asyncio.to_thread(_prune_empty_parents, old_path, vault_resolved)

    # Re-index: drop the old entry and index the new one.
    try:
        from decafclaw.embeddings import delete_entries, index_entry
        from decafclaw.frontmatter import build_composite_text, parse_frontmatter

        await asyncio.to_thread(delete_entries, ctx.config, old_rel, source_type=old_source_type)
        new_rel = str(new_path.resolve().relative_to(vault_resolved))
        new_source_type = _source_type_for_path(ctx.config, new_path)
        new_content = await asyncio.to_thread(new_path.read_text)
        metadata, body = parse_frontmatter(new_content)
        embed_text = build_composite_text(metadata, body)
        await index_entry(ctx.config, new_rel, embed_text, source_type=new_source_type)
    except Exception as e:
        log.warning(f"Failed to re-index after rename '{page}' -> '{rename_to}': {e}")

    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_RENAME,
        path=new_path,
    )
    return ToolResult(text=f"Vault page '{page}' renamed to '{rename_to}'.")


async def tool_vault_grant_folder(ctx: "Context", folder: str, reason: str) -> ToolResult:
    """Request per-conversation trust for a vault folder.

    The folder is normalized via `normalize_folder` (leading `/` stripped,
    trailing `/` enforced, `..` rejected) so inputs are accepted on the same
    terms as `vault.user_writable_paths` config entries.

    After user approval, vault_write/delete/rename under the granted folder
    skip per-call confirmation for the rest of the conversation. The grant is
    persisted as a sidecar at workspace/conversations/{conv_id}/vault_grants.json.
    """
    log.info(f"[tool:vault_grant_folder] folder={folder!r}")

    # Path safety: empty / .. / vault-escape are rejected up front. Leading
    # `/` is stripped by normalize_folder for consistency with the allowlist
    # config (which also strips it), so /etc/passwd lands as etc/passwd/ and
    # is then evaluated by the vault-containment check below.
    if not isinstance(folder, str) or not folder.strip():
        return ToolResult(text="[error: folder is required]")
    if not isinstance(reason, str) or not reason.strip():
        return ToolResult(text="[error: reason is required]")

    normalized = normalize_folder(folder)
    if not normalized:
        return ToolResult(text=f"[error: invalid folder '{folder}']")

    vault = _vault_root(ctx.config).resolve()
    candidate = (vault / normalized.rstrip("/")).resolve()
    if not candidate.is_relative_to(vault):
        return ToolResult(text=f"[error: folder '{folder}' escapes the vault]")

    # Reject if folder is inside agent/ (no grant needed — direct write allowed).
    # `is_relative_to` returns True when the path equals itself, so it covers
    # both the equality and subtree cases.
    try:
        agent = _agent_dir(ctx.config).resolve()
        if candidate.is_relative_to(agent):
            return ToolResult(text=f"[error: '{folder}' is inside the agent folder; no grant needed]")
    except (ValueError, OSError):
        pass

    # Validate context BEFORE prompting, so we never ask for a doomed grant.
    if ctx.request_confirmation is None:
        return ToolResult(
            text=("[error: vault_grant_folder requires interactive confirmation; not available from this context]")
        )
    if not ctx.conv_id:
        return ToolResult(text="[error: vault_grant_folder requires a conversation context]")

    rel = str(candidate.relative_to(vault)).replace("\\", "/")
    if not rel.endswith("/"):
        rel = rel + "/"

    msg = (
        f"Grant vault write/delete/rename trust for folder '{rel}' "
        f"for the rest of this conversation?\n\nReason: {reason}"
    )
    approval = await request_confirmation(
        ctx,
        tool_name="vault_grant_folder",
        command=f"trust folder '{rel}'",
        message=msg,
    )
    if not approval.get("approved"):
        return ToolResult(text=f"[error: folder grant for '{rel}' was denied by user]")

    if not add_grant(ctx.config, ctx.conv_id, rel):
        return ToolResult(text=f"[error: failed to persist folder grant for '{rel}']")
    return ToolResult(text=f"Folder '{rel}' trusted for this conversation.")


def _append_journal_entry(filepath: Path, entry: str) -> None:
    with open(filepath, "a", encoding="utf-8") as f:
        f.write(entry)


async def tool_vault_journal_append(ctx: "Context", tags: list[str], content: str) -> ToolResult:
    """Append a timestamped entry to today's journal file."""
    log.info(f"[tool:vault_journal_append] tags={tags}")
    now = datetime.now()
    journal_dir = ctx.config.vault_agent_journal_dir / str(now.year)
    await asyncio.to_thread(journal_dir.mkdir, parents=True, exist_ok=True)

    filepath = journal_dir / f"{now:%Y-%m-%d}.md"
    tag_str = ", ".join(tags) if tags else "untagged"
    # Inline #tags mirror the bullet for extract_tags/#318 (see tags.py); a
    # tag containing whitespace can't round-trip as a single inline token
    # (Obsidian-style #tags don't allow spaces), so it's skipped there and
    # only surfaces via the bullet.
    stripped_tags = [t.lstrip("#").strip() for t in tags]
    inline_tags = [t for t in stripped_tags if t and not any(ch.isspace() for ch in t)]
    inline_tag_line = " ".join(f"#{t}" for t in inline_tags)

    entry = f"\n## {now:%Y-%m-%d %H:%M}\n\n"
    channel_name = ctx.channel_name
    channel_id = ctx.channel_id
    thread_id = ctx.thread_id
    if channel_name or channel_id:
        entry += f"- **channel:** {channel_name} ({channel_id})\n"
    if thread_id:
        entry += f"- **thread:** {thread_id}\n"
    entry += f"- **tags:** {tag_str}\n"
    if inline_tag_line:
        entry += f"{inline_tag_line}\n"
    entry += f"\n{content}\n"

    await asyncio.to_thread(_append_journal_entry, filepath, entry)

    # Index for semantic search
    try:
        from decafclaw.embeddings import index_entry

        rel_path = str(filepath.resolve().relative_to(ctx.config.vault_root.resolve()))
        # Format the full entry for embedding (self-contained with date/metadata)
        entry_text = f"## {now:%Y-%m-%d %H:%M}\n\n"
        if channel_name or channel_id:
            entry_text += f"- **channel:** {channel_name} ({channel_id})\n"
        if thread_id:
            entry_text += f"- **thread:** {thread_id}\n"
        entry_text += f"- **tags:** {tag_str}\n"
        if inline_tag_line:
            entry_text += f"{inline_tag_line}\n"
        entry_text += f"\n{content}"
        await index_entry(ctx.config, rel_path, entry_text, source_type=VaultSourceType.JOURNAL)
    except Exception as e:
        log.warning(f"Failed to index journal entry: {e}")

    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_JOURNAL,
        path=filepath,
    )
    log.info(f"Saved journal entry tagged [{tag_str}]")
    vault_root = ctx.config.vault_root.resolve()
    rel = str(filepath.resolve().relative_to(vault_root))
    return ToolResult(
        text=f"Saved journal entry tagged [{tag_str}]",
        data={
            "path": rel,
            "tags": list(tags) if tags else [],
            "entry_size": len(entry.encode("utf-8")),
        },
    )


async def tool_vault_retract(
    ctx: "Context",
    claim: str = "",
    page: str = "",
    superseded_by: str = "",
    source_ref: str = "",
    reason: str = "",
    list: bool = False,
) -> ToolResult:
    """Record a claim-level retraction ("forget"), or review active retractions.

    Retractions are append-only JSONL records under ``agent/`` that dream
    consults so a retracted claim is never re-consolidated from historical
    journal/conversation hits. The append-only archives and user-owned notes
    are never mutated.
    """
    if list:
        records = await asyncio.to_thread(load_retractions, ctx.config)
        return ToolResult(text=format_retractions(records), data={"retractions": records})

    if not claim.strip():
        return ToolResult(
            text="[error: provide claim=<text> to retract a claim, or list=true to review active retractions]"
        )

    record = await asyncio.to_thread(
        record_retraction,
        ctx.config,
        claim,
        page=page,
        superseded_by=superseded_by,
        source_ref=source_ref,
        reason=reason,
    )
    log.info(f"[tool:vault_retract] claim={record['claim']!r}")
    vault_root = ctx.config.vault_root.resolve()
    try:
        rel = str(retractions_path(ctx.config).resolve().relative_to(vault_root))
    except ValueError:
        rel = RETRACTIONS_FILENAME
    return ToolResult(
        text=f"Recorded retraction: {record['claim']}",
        data={"path": rel, "retraction": record},
    )


def _filter_results_by_mtime(vault: Path, results: list[dict], cutoff: datetime) -> list[dict]:
    """Drop semantic results whose files are older than ``cutoff``."""
    filtered = []
    for r in results:
        fp = vault / r.get("file_path", "")
        if fp.exists():
            mtime = datetime.fromtimestamp(fp.stat().st_mtime, tz=timezone.utc)
            if mtime >= cutoff:
                filtered.append(r)
    return filtered


async def tool_vault_search(
    ctx: "Context",
    query: str = "",
    source_type: str = "",
    days: int = 0,
    folder: str = "",
    tags: list[str] | None = None,
    any_tag: bool = False,
) -> str | ToolResult:
    """Search the vault using semantic or substring matching, optionally
    filtered by tag.

    ``query`` defaults to ``""`` so the tags-only mode below is callable at
    all. It was a required positional until #669, which made the pure tag
    filter documented here raise ``TypeError`` — the schema advertised the
    mode via the ``tags`` description while simultaneously marking ``query``
    required, so a compliant tags-only call could not succeed.

    Tag filtering has two modes:
    - Empty ``query`` + non-empty ``tags``: pure tag filter, bypasses
      semantic/substring search entirely (`pages_with_tags`).
    - Non-empty ``query`` + non-empty ``tags``: run the normal search, then
      drop results whose extracted tags don't satisfy the filter.
    Empty/omitted ``tags`` leaves behavior unchanged (no filtering) — a
    non-empty `tags` list is required to enter either tag-filter mode, since
    `pages_with_tags(config, [])` would otherwise vacuously match everything.
    The one exception is a call that narrows on *nothing*: a blank ``query``
    with no ``tags``/``folder``/``source_type``/``days`` is refused outright and
    told to use `vault_list`, rather than returning the whole vault framed as
    search results (#673).
    """
    req_tags = {normalize_tag(t) for t in tags} if tags else set()
    log.info(
        f"[tool:vault_search] query={query!r} source_type={source_type} "
        f"days={days} folder={folder} tags={sorted(req_tags)} "
        f"any_tag={any_tag}"
    )

    vault = _vault_root(ctx.config)
    if not vault.is_dir():
        return ToolResult(text="Vault directory does not exist.", display_short_text="no vault")

    if folder:
        safe = await asyncio.to_thread(_safe_folder, ctx.config, folder)
        if safe is None:
            return ToolResult(text=f"[error: invalid folder path '{folder}']")

    # Nothing narrows the call: refuse rather than enumerate the vault (#673).
    # This has to sit ahead of the tags-only branch below, so an unconstrained
    # call never reaches any filter path. Deliberately carries no `data` —
    # `execute_single_tool` appends `json.dumps(result.data)` to the
    # model-visible tool message, so attaching the page list there would defeat
    # the point even with the text replaced.
    # `query.strip()`, not `query`: a query of " " is a substring of nearly
    # every markdown file, so a truthiness test here would let `query=" "`
    # return the whole vault — the exact defect this guard exists to stop, one
    # character away from the refused call.
    if not query.strip() and not req_tags and not folder and not source_type and days <= 0:
        return ToolResult(
            text=(
                "[error: vault_search needs at least one of `query`, `tags`, "
                "`folder`, `source_type` or `days`. A call with none of them is not a "
                "search — it would return every page in the vault. Use "
                "`vault_list` to enumerate pages, or retry with a query.]"
            ),
            display_short_text="no search criteria",
        )

    # `.strip()` here for the same reason as the guard above: a whitespace-only
    # query is no query, so `query=" "` + tags belongs in the pure tag filter
    # rather than falling through to a substring scan of the whole vault that
    # is then tag-filtered to the same answer, more expensively.
    if not query.strip() and req_tags:
        return await asyncio.to_thread(
            _tag_filter_search,
            ctx.config,
            req_tags,
            any_tag,
            source_type=source_type,
            folder=folder,
            days=days,
        )

    # Try semantic search first
    if ctx.config.embedding.search_strategy == "semantic":
        try:
            from decafclaw.embeddings import search_similar

            st = source_type if source_type else None
            results = await search_similar(ctx.config, query, top_k=10, source_type=st)

            # Apply days filter
            if days > 0:
                from datetime import timedelta

                cutoff = datetime.now(tz=timezone.utc) - timedelta(days=days)
                results = await asyncio.to_thread(_filter_results_by_mtime, vault, results, cutoff)

            # Apply folder filter
            if folder:
                results = [r for r in results if r.get("file_path", "").startswith(folder)]

            # Apply tag filter (post-search: drop non-matching results)
            if req_tags:
                results = [r for r in results if _semantic_result_matches_tags(ctx.config, r, req_tags, any_tag)]

            if results:
                lines = [f"Found {len(results)} result(s):\n"]
                for i, r in enumerate(results):
                    sim = f"{r['similarity']:.2f}"
                    src = r.get("source_type", "?")
                    lines.append(f"--- Result {i + 1} [{src}] (relevance: {sim}) ---\n{r['entry_text']}")
                text = "\n\n".join(lines)
                widget = _semantic_results_widget(query, results)
                # Structured shape for programmatic callers. Mirrors the
                # widget rows but with the full entry_text for scripts that
                # want to compute on snippets without re-fetching.
                data_results = [
                    {
                        "path": r.get("file_path", "").removesuffix(".md"),
                        "similarity": round(float(r.get("similarity", 0.0)), 3),
                        "source_type": r.get("source_type", ""),
                        "snippet": r.get("entry_text", ""),
                    }
                    for r in results
                ]
                return ToolResult(
                    text=text,
                    display_short_text=f"'{query}' — {len(results)} result(s)",
                    widget=widget,
                    data={
                        "query": query,
                        "mode": "semantic",
                        "results": data_results,
                    },
                )
            # Fall through to substring
            log.info("Semantic search returned no results, falling back to substring")
        except Exception as e:
            log.error(f"Semantic search failed, falling back to substring: {e}")

    # Substring search across vault
    return await asyncio.to_thread(
        _substring_search,
        ctx.config,
        query,
        days=days,
        folder=folder,
        req_tags=req_tags,
        any_tag=any_tag,
        source_type=source_type,
    )


def _list_vault_pages(
    config,
    folder: str,
    pattern: str,
    limit: int,
    offset: int,
    summary_only: bool,
) -> str | ToolResult:
    """Synchronous page walk behind ``vault_list`` (runs on a worker thread)."""
    if folder:
        safe = _safe_folder(config, folder)
        if safe is None:
            return ToolResult(text=f"[error: invalid folder path '{folder}']")
    vault = _vault_root(config)
    search_root = vault / folder if folder else vault

    if not search_root.is_dir():
        return "Vault directory does not exist."

    glob_pattern = f"*{pattern}*.md" if pattern else "*.md"
    matched: list[Path] = []

    for path in sorted(search_root.rglob(glob_pattern)):
        matched.append(path)

    total = len(matched)
    if total == 0:
        msg = "No pages found."
        if folder:
            msg += f" (folder: {folder})"
        if pattern:
            msg += f" (pattern: {pattern})"
        return msg

    if summary_only:
        counts: dict[str, int] = {}
        for path in matched:
            group = path.relative_to(vault).parent.as_posix()
            if group == ".":
                group = "(top level)"
            counts[group] = counts.get(group, 0) + 1
        lines = [f"- {name}: {count} page(s)" for name, count in sorted(counts.items())]
        return f"{total} page(s) matching:\n\n" + "\n".join(lines)

    pages = []
    for path in matched:
        rel = path.relative_to(vault)
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        display = str(rel.with_suffix(""))
        pages.append(f"- {display} (modified: {mtime})")

    if offset >= total:
        return (
            f"Offset {offset} is past the end of the {total} matching page(s); "
            "nothing to show. Retry with a smaller offset (e.g. offset=0)."
        )

    # Small / unpaginated results keep the original plain format.
    if offset == 0 and total <= limit:
        return f"{total} page(s):\n\n" + "\n".join(pages)

    end = min(offset + limit, total)
    shown = pages[offset:end]
    header = f"{total} page(s): showing {offset + 1}-{end} (offset={offset}, limit={limit}):\n\n"
    if end < total:
        hint = f"{total - end} more page(s) remain — next page: call again with offset={end}"
        if total > limit:
            hint += " (or use summary_only=true for a folder-grouped overview)"
        shown = [*shown, hint]
    return header + "\n".join(shown)


async def tool_vault_list(
    ctx: "Context",
    folder: str = "",
    pattern: str = "",
    limit: int = 50,
    offset: int = 0,
    summary_only: bool = False,
) -> str | ToolResult:
    """List vault pages, optionally filtered by folder and pattern.

    Results are paginated: at most ``limit`` pages per call (clamped to
    ``[1, MAX_VAULT_LIST_LIMIT]``), starting at ``offset``. ``summary_only``
    returns folder-grouped counts instead of page lines (#2288).
    """
    log.info(
        f"[tool:vault_list] folder={folder} pattern={pattern} limit={limit} offset={offset} summary_only={summary_only}"
    )
    if limit <= 0:
        return ToolResult(text="[error: limit must be a positive integer]")
    if offset < 0:
        return ToolResult(text="[error: offset must be non-negative]")
    limit = min(limit, MAX_VAULT_LIST_LIMIT)
    return await asyncio.to_thread(
        _list_vault_pages,
        ctx.config,
        folder,
        pattern,
        limit,
        offset,
        summary_only,
    )


def collect_recent_pages(config, cutoff_ts: float, folder: str = "", source_type: str = "") -> list[dict]:
    """Vault ``.md`` pages modified at/after ``cutoff_ts`` (epoch seconds).

    Returns ``[{path, mtime (float), source_type, size}]`` (unsorted; callers
    sort). Symlink-safe: a file whose resolved path escapes the vault root is
    skipped, so symlinked directories can't leak external files into the
    listing. Shared by ``vault_recent`` and the newsletter's change scan.
    """
    search_root = _safe_folder(config, folder)
    if search_root is None or not search_root.is_dir():
        return []
    vault = _vault_root(config)
    vault_resolved = vault.resolve()

    out: list[dict] = []
    for path in search_root.rglob("*.md"):
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(vault_resolved):
                continue
            stat = resolved.stat()
        except OSError:
            continue
        if stat.st_mtime < cutoff_ts:
            continue
        st = _source_type_for_path(config, path)
        if source_type and st != source_type:
            continue
        # Use the resolved pair consistently: when vault_root is a symlink and
        # `folder` is given, search_root (and thus `path`) is resolved while
        # `vault` is not, so `path.relative_to(vault)` would raise ValueError.
        out.append(
            {
                "path": resolved.relative_to(vault_resolved).as_posix(),
                "mtime": stat.st_mtime,
                "source_type": st,
                "size": stat.st_size,
            }
        )
    return out


async def tool_vault_recent(ctx: "Context", days: int = 7, folder: str = "", source_type: str = "") -> str | ToolResult:
    """List vault pages modified within the last `days`, newest first."""
    log.info(f"[tool:vault_recent] days={days} folder={folder} source_type={source_type}")
    if days <= 0:
        return ToolResult(text="[error: days must be a positive integer]")
    safe = await asyncio.to_thread(_safe_folder, ctx.config, folder)
    if safe is None:
        return ToolResult(text=f"[error: invalid folder path '{folder}']")
    if not await asyncio.to_thread(safe.is_dir):
        if folder:
            return ToolResult(text=f"[error: folder '{folder}' does not exist]")
        return "Vault directory does not exist."
    cutoff = (datetime.now(tz=timezone.utc) - timedelta(days=days)).timestamp()
    rows = await asyncio.to_thread(
        collect_recent_pages,
        ctx.config,
        cutoff,
        folder=folder,
        source_type=source_type,
    )
    rows.sort(key=lambda r: r["mtime"], reverse=True)

    scope = f" in '{folder}'" if folder else ""
    st_note = f" (source_type={source_type})" if source_type else ""
    if not rows:
        return f"No pages modified in the last {days} day(s){scope}{st_note}."

    limit = 100
    shown = rows[:limit]

    def _fmt(ts):
        return datetime.fromtimestamp(ts, tz=timezone.utc)

    lines = [
        f"- {r['path']} ({r['source_type']}, modified: {_fmt(r['mtime']).strftime('%Y-%m-%d %H:%M')})" for r in shown
    ]
    header = f"{len(rows)} page(s) modified in the last {days} day(s){scope}{st_note}"
    if len(rows) > limit:
        header += f" (showing {limit} most recent)"
    return ToolResult(
        text=header + ":\n\n" + "\n".join(lines),
        data={
            "days": days,
            "folder": folder,
            "source_type": source_type,
            "count": len(rows),
            "pages": [
                {
                    "path": r["path"],
                    "source_type": r["source_type"],
                    "modified": _fmt(r["mtime"]).isoformat(),
                }
                for r in shown
            ],
        },
    )


async def tool_vault_tags(ctx: "Context") -> ToolResult:
    """List all tags currently in use across the vault, with usage counts."""
    log.info("[tool:vault_tags]")
    tag_map = await asyncio.to_thread(collect_all_tags, ctx.config)
    if not tag_map:
        return ToolResult(text="No tags found in the vault.", data={"tags": []})

    # Sorted by count desc, tie-broken by (normalized) tag name asc so the
    # ordering is deterministic regardless of dict iteration order.
    ordered = sorted(tag_map.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    tags = [{"tag": info["display"], "count": info["count"]} for _, info in ordered]

    lines = [f"- {t['tag']} ({t['count']})" for t in tags]
    header = f"{len(tags)} tag(s) in use across the vault"
    return ToolResult(text=f"{header}:\n\n" + "\n".join(lines), data={"tags": tags})


_WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _vault_page_lookup(vault: Path):
    """Build the full/stem page lookup over every vault page (vault-wide walk)."""
    from decafclaw.backlinks import _build_page_lookup

    return _build_page_lookup(sorted(vault.rglob("*.md")), vault)


async def tool_vault_backlinks(ctx: "Context", page: str) -> str:
    """Find all vault pages that link to the given page via [[wiki-links]]."""
    log.info(f"[tool:vault_backlinks] page={page}")
    from decafclaw.backlinks import _resolve_link_target, load_index

    vault = _vault_root(ctx.config)
    if not vault.is_dir():
        return f"No backlinks to '{page}' (vault directory does not exist)."
    # resolve_page() returns a fully-resolved path, so `vault` must be
    # resolved too before relative_to() — otherwise a symlinked vault_root
    # component makes relative_to() raise (fail-open swallows it silently).
    vault = vault.resolve()

    resolved = await asyncio.to_thread(resolve_page, ctx.config, page)
    if resolved is None:
        return f"No pages link to '{page}'."
    target_rel = resolved.relative_to(vault).as_posix()

    linkers = (await asyncio.to_thread(load_index, ctx.config)).get(target_rel, [])
    if not linkers:
        return f"No pages link to '{page}'."

    # Persisted index tells us WHICH pages link here; re-read just those
    # pages (not the whole vault) to pull a one-line quote for context.
    full_lower_map, stem_lower_map = await asyncio.to_thread(_vault_page_lookup, vault)

    results = []
    for linker_rel in linkers:
        try:
            text = await asyncio.to_thread((vault / linker_rel).read_text, encoding="utf-8")
        except OSError as exc:
            log.debug("vault_backlinks: failed reading %s: %s", linker_rel, exc)
            continue
        context_line = ""
        for match in _WIKI_LINK_RE.finditer(text):
            if _resolve_link_target(match.group(1), full_lower_map, stem_lower_map) == target_rel:
                line_no = text[: match.start()].count("\n")
                lines = text.splitlines()
                context_line = lines[line_no].strip()[:200] if line_no < len(lines) else ""
                break
        rel_display = Path(linker_rel).with_suffix("")
        results.append(f"- **{rel_display}**: {context_line}")

    return f"{len(results)} page(s) link to '{page}':\n\n" + "\n".join(results)


async def _reindex_page(ctx: "Context", path: Path) -> None:
    """Reindex a single vault page in the embedding index (fail-open)."""
    try:
        from decafclaw.embeddings import delete_entries, index_entry
        from decafclaw.frontmatter import build_composite_text, parse_frontmatter

        rel = str(path.resolve().relative_to(ctx.config.vault_root.resolve()))
        source_type = _source_type_for_path(ctx.config, path)
        content = await asyncio.to_thread(path.read_text, encoding="utf-8")
        await asyncio.to_thread(delete_entries, ctx.config, rel, source_type=source_type)
        metadata, body = parse_frontmatter(content)
        embed_text = build_composite_text(metadata, body)
        await index_entry(ctx.config, rel, embed_text, source_type=source_type)
    except Exception as e:
        log.warning(f"Failed to reindex vault page '{path}': {e}")


async def tool_vault_update_frontmatter(
    ctx,
    page: str,
    fields: dict,
    overwrite: bool = False,
) -> ToolResult:
    """Merge frontmatter fields into a vault page (thin wrapper over
    `merge_frontmatter`).

    Interactive callers updating a user-owned page outside agent/ go through
    the same confirmation gate as `vault_write`. Non-interactive callers
    (scheduled dream/garden) can't prompt, so they proceed ungated — vault-
    wide reach for scheduled maintenance is this tool's intended purpose.
    """
    log.info(f"[tool:vault_update_frontmatter] page={page!r} overwrite={overwrite}")
    path = await asyncio.to_thread(resolve_page, ctx.config, page)
    if path is None:
        return ToolResult(text=f"[error: vault page '{page}' not found]")

    if ctx.request_confirmation is not None:
        outcome = _check_user_write_allowed(ctx, path)
        gate_result = await _run_gate_or_confirm(
            ctx,
            [outcome],
            tool_name="vault_update_frontmatter",
            command=f"vault_update_frontmatter on '{page}'",
            preview=await asyncio.to_thread(
                _format_vault_update_frontmatter_preview,
                ctx.config,
                path,
                fields,
            ),
            non_interactive_error=(
                f"[error: vault_update_frontmatter on '{page}' outside agent "
                f"folder requires interactive confirmation; not available "
                f"from this context]"
            ),
            denied_error=(f"[error: vault_update_frontmatter on '{page}' was denied by user]"),
        )
        if gate_result is not None:
            return gate_result

    from decafclaw.frontmatter import (
        build_composite_text,
        merge_frontmatter,
        parse_frontmatter,
        serialize_frontmatter,
    )

    content = await asyncio.to_thread(path.read_text, encoding="utf-8")
    metadata, body = parse_frontmatter(content)
    merged = merge_frontmatter(metadata, fields, overwrite)
    changed = sorted(field for field in fields if merged.get(field) != metadata.get(field))

    if not changed:
        return ToolResult(
            text=f"No frontmatter changes for '{page}'",
            data={"path": page, "changed": []},
        )

    # Only reindex when the embedded text actually changed. Fields such as
    # `importance` are not part of `build_composite_text`; reindexing for
    # them costs an embedding round trip and changes nothing (#1687).
    reindex_needed = build_composite_text(metadata, body) != build_composite_text(merged, body)
    await asyncio.to_thread(
        path.write_text,
        serialize_frontmatter(merged, body),
        encoding="utf-8",
    )
    if reindex_needed:
        await _reindex_page(ctx, path)
    await publish_vault_changed(
        ctx.event_bus,
        ctx.config,
        kind=KIND_UPDATE,
        path=path,
    )

    return ToolResult(
        text=f"Updated frontmatter for '{page}': {', '.join(changed)}",
        data={"path": page, "changed": changed},
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------

TOOLS = {
    "vault_read": tool_vault_read,
    "vault_write": tool_vault_write,
    "vault_delete": tool_vault_delete,
    "vault_rename": tool_vault_rename,
    "vault_grant_folder": tool_vault_grant_folder,
    "vault_journal_append": tool_vault_journal_append,
    "vault_retract": tool_vault_retract,
    "vault_search": tool_vault_search,
    "vault_list": tool_vault_list,
    "vault_recent": tool_vault_recent,
    "vault_tags": tool_vault_tags,
    "vault_backlinks": tool_vault_backlinks,
    "vault_edit": tool_vault_edit,
    "vault_append": tool_vault_append,
    "vault_replace_lines": tool_vault_replace_lines,
    "vault_update_frontmatter": tool_vault_update_frontmatter,
    **SNAPSHOT_TOOLS,
}

# Generated from the tool signatures by tools/schema_builder.py (step 9.7):
# parameter names, types, and the required list derive from each function's
# typed signature, so they cannot drift from the code that runs. The prose a
# signature cannot express — tool and per-parameter descriptions — is supplied
# explicitly, unchanged from the hand-written definitions.
TOOL_DEFINITIONS = [
    build_tool_definition(
        tool_vault_read,
        priority="critical",
        writes=False,
        description=(
            "Read a vault page (knowledge base) by name or path. ONLY for "
            "vault knowledge pages — NOT for workspace files, blog posts, "
            "code, or project files (use workspace_read for those). Returns "
            "the full page content, or a 1-based inclusive line range with "
            "start_line/end_line. Use metadata_only=true to inspect just the "
            "page's parsed frontmatter, or headings_only=true to list its "
            "headings with line numbers, without paying for the body. Each "
            "read returns a content version token; "
            "pass it as expected_version to vault_edit to reject edits "
            "against a stale read."
        ),
        param_descriptions={
            "page": ("Page name or path (e.g. 'Les Orchard', 'agent/pages/DecafClaw')"),
            "start_line": "First line to read (1-based, inclusive). Omit to start from the beginning.",
            "end_line": "Last line to read (1-based, inclusive). Omit to read to the end of the page.",
            "metadata_only": (
                "Return only the page's parsed frontmatter (as structured data) and skip the body. "
                "Use before scanning or sorting many pages by tags/summary."
            ),
            "headings_only": (
                "Return only the page's headings with their line numbers (frontmatter and fenced code "
                "excluded), then read a range with start_line/end_line. Cannot combine with metadata_only."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_write,
        priority="critical",
        timeout=None,
        writes=True,
        description=(
            "Create or overwrite a vault page (knowledge base). ONLY for "
            "vault knowledge pages — NOT for workspace files, blog posts, "
            "code, configs, or any file in a project directory. Use "
            "workspace_write for those. ALWAYS vault_read first if "
            "updating an existing page to preserve content you want to keep. "
            "Use [[Page Name]] syntax to link to other pages. Include a "
            "## Sources section. Pass `sources` to record provenance refs "
            "(journal dates, conversation ids, source URLs) in the page's "
            "frontmatter — the list appends to any refs the page already "
            "lists, and garden's drift-check pass reads them later. Pass "
            "`frontmatter` to create a page with "
            "metadata (summary, tags, keywords) in the same call. Every "
            "[[link]] must resolve to an existing page: the write is refused "
            "when a link matches no page (with near-miss suggestions), and a "
            "clearly misspelled link that has a close match is rewritten "
            "automatically. Pass break_links=true to write unresolved links "
            "deliberately. Content over 60,000 characters is refused; split "
            "it into a first write plus appends. Pages outside the agent "
            "folder (agent/pages/, agent/journal/) require user confirmation "
            "per call. For batch operations on user folders, request folder "
            "trust via vault_grant_folder first."
        ),
        param_descriptions={
            "page": (
                "Page path relative to vault root "
                "(e.g. 'agent/pages/Les Orchard'). "
                "Default to agent/pages/ for new pages."
            ),
            "content": "Full markdown content of the page",
            "frontmatter": (
                "Optional frontmatter fields to set on the page in the same "
                'call, e.g. {"summary": "...", "tags": ["a", "b"], '
                '"keywords": ["x"]}. These override matching fields in the '
                "content's own frontmatter block; a block is created if absent. "
                "`sources` is the exception: it appends (see the `sources` "
                "parameter)."
            ),
            "sources": (
                "Optional provenance refs for the page — journal dates "
                "('journal:YYYY-MM-DD'), conversation ids ('conv:<id>'), "
                "vault pages ('vault:[[Page]]'), or source URLs. Appended to "
                "any sources the page already lists, never replacing them. "
                "Leave empty when the page has no external provenance."
            ),
            "break_links": (
                "Write even when a [[link]] resolves to no page. Default false "
                "refuses the write so a guessed link path is caught at authoring "
                "time."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_delete,
        priority="normal",
        timeout=None,
        writes=True,
        description=(
            "DESTRUCTIVE — permanently delete a vault page and its embedding "
            "entries. Refuses when other pages link to it unless "
            "allow_broken_links=true, which reports the pages left with "
            "dangling links. In unattended contexts (no interactive "
            "confirmation available), dry_run defaults to true and only "
            "reports what would happen. Pages outside the agent folder "
            "(agent/pages/, agent/journal/) require user confirmation per "
            "call. For batch operations use vault_delete_plan from the garden "
            "skill. Prefer vault_write with updated content to retire or mark "
            "pages superseded; use delete only when the page is definitively "
            "wrong, duplicate, or no longer reachable."
        ),
        param_descriptions={
            "page": ("Page path relative to vault root (e.g. 'agent/pages/Stale Draft')."),
            "allow_broken_links": (
                "Delete even when other pages link here, and report which pages now contain dangling links."
            ),
            "dry_run": ("Report what would happen without deleting. Defaults to true in unattended contexts."),
        },
    ),
    build_tool_definition(
        tool_vault_rename,
        priority="low",
        timeout=None,
        writes=True,
        description=(
            "Rename or move a vault page. Updates the embedding index so "
            "search results stay consistent. Pages outside the agent folder "
            "(agent/pages/, agent/journal/) require user confirmation per "
            "call. For batch operations, request folder trust via "
            "vault_grant_folder first. Use this to reorganize or refine page "
            "names — prefer it over delete + rewrite when the content stays "
            "the same. Target must not already exist."
        ),
        param_descriptions={
            "page": ("Current page path relative to vault root (e.g. 'agent/pages/old-name')."),
            "rename_to": (
                "New page path relative to vault root "
                "(e.g. 'agent/pages/new-name', or "
                "'agent/pages/people/Alice' to move into a subfolder)."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_grant_folder,
        priority="low",
        timeout=None,
        writes=True,
        description=(
            "Request user trust for a vault folder for the rest of this "
            "conversation. Use this BEFORE a batch operation on user-owned "
            "folders (3+ writes/deletes/renames in the same area) to avoid "
            "per-page confirmations. After approval, vault_write, "
            "vault_delete, and vault_rename under the folder skip "
            "confirmation. For one-off operations, the regular tools handle "
            "confirmation per-call — don't call this for a single page."
        ),
        param_descriptions={
            "folder": ("Vault-relative folder path (e.g. 'creative/in-progress/fungal-world')."),
            "reason": (
                "Short user-facing reason. Shown in the confirmation "
                "message so the user knows why the grant is being "
                "requested."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_journal_append,
        priority="critical",
        writes=True,
        description=(
            "Save a journal entry — a timestamped observation, fact, or note. "
            "Entries are appended to today's journal file. Use this for anything "
            "worth recording: user preferences, facts, project details, decisions, "
            "conversation context. Rich tagging is critical for future retrieval."
        ),
        param_descriptions={
            "tags": (
                "Free-form tags to categorize this entry. Be GENEROUS — "
                "include specific terms, broader categories, synonyms, and "
                "related concepts. More tags = more searchable."
            ),
            "content": "The journal entry content",
        },
    ),
    build_tool_definition(
        tool_vault_retract,
        priority="normal",
        writes=True,
        description=(
            "Record that a previously consolidated claim, preference, or fact "
            "was withdrawn — the vault's 'forget' mechanism. Appends a durable, "
            "human-readable record to agent/retractions.jsonl; the "
            "append-only archives and user-owned notes are never touched. "
            "The dream consolidation pass consults active retractions and "
            "will not re-introduce a retracted claim from older journal or "
            "conversation hits. Use this when the user says 'forget X' or "
            "'I no longer prefer X', or when source material explicitly "
            "retracts a consolidated fact. Not for deleting a whole page "
            "(vault_delete) or finding content (vault_search). Pass "
            "list=true to review the active retractions instead of "
            "recording one. To suppress an entire page from retrieval, set "
            "its retracted: true frontmatter via vault_update_frontmatter."
        ),
        param_descriptions={
            "claim": (
                "The claim, preference, or fact being withdrawn (required "
                "unless list=true). Capture the substance of the claim, not "
                "a whole page."
            ),
            "page": (
                "Optional: the vault page the claim was consolidated into "
                "(recorded for reference; the page itself is not modified)."
            ),
            "superseded_by": (
                "Optional: the replacement page or statement that supersedes "
                "the retracted claim, when the fact was replaced rather than "
                "withdrawn."
            ),
            "source_ref": (
                "Optional: where the retraction came from (e.g. 'conv:<id>', 'journal:2026-12-20', or a URL)."
            ),
            "reason": "Optional: short human-readable reason for the retraction.",
            "list": (
                "Set true to list the active retraction records instead of "
                "recording a new one. Dream consults the list during Orient "
                "and Prune so retracted claims are not re-consolidated."
            ),
        },
    ),
    # No required params: `query` is optional so a tags-only call is possible
    # (#669). Marking it required contradicted the `tags` description's "empty
    # query + tags = pure tag filter". The signature defaults derive required=[].
    build_tool_definition(
        tool_vault_search,
        priority="critical",
        writes=False,
        description=(
            "Search the vault — your curated knowledge base of pages, journal "
            "entries, and user notes — using semantic or substring matching. "
            "**Use this for resolved knowledge: decisions, conclusions, design "
            "choices, project facts, and anything you previously wrote down.** "
            "Prefer this over conversation_search whenever the user is asking "
            "about a settled question, even when phrased as 'what did we decide' "
            "or 'we talked about' — decisions live as curated vault pages, not "
            "in raw chat history. ALWAYS try this BEFORE web search.\n\n"
            "Use natural language queries.\n\n"
            "**IMPORTANT:** When this tool returns results, you MUST use them. "
            "Do NOT ignore results or claim you have no information when results "
            "were returned. Try at least 3 query variations before giving up."
        ),
        param_descriptions={
            "query": (
                "Search text (natural language or keywords). "
                "Optional: omit it (or pass an empty string) "
                "together with `tags` to run a pure tag filter "
                "that skips search entirely. Do NOT omit it with "
                "no other filter — an empty query with no `tags`/"
                "`folder`/`source_type`/`days` is refused, because "
                "it would return every page in the vault rather "
                "than searching. Use `vault_list` when you want to "
                "enumerate pages."
            ),
            "source_type": (
                "Filter by source type: 'journal' (agent journal), "
                "'page' (agent pages), 'user' (user notes). "
                "Empty = all."
            ),
            "days": ("Limit to files modified in the last N days. Useful for recent context."),
            "folder": ("Limit search to a vault subfolder (e.g. 'agent/journal' or 'agent/pages')"),
            "tags": (
                "Filter to pages/entries carrying these tags "
                "(case-insensitive, leading '#' optional). "
                "Default AND: must have ALL listed tags — set "
                "any_tag=true for OR. Empty query + tags = pure "
                "tag filter (skips search); query + tags = "
                "search first, then drop non-matching results. "
                "Empty/omitted = no tag filter."
            ),
            "any_tag": (
                "With tags set, match ANY listed tag (OR) "
                "instead of requiring all (AND, the default). "
                "Ignored if tags is empty."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_list,
        priority="critical",
        writes=False,
        description=("List vault pages with last-modified dates. Optionally filter by folder and/or name pattern."),
        param_descriptions={
            "folder": ("Subfolder to list (e.g. 'agent/pages', 'agent/journal/2026'). Empty = entire vault."),
            "pattern": ("Optional filter pattern (e.g. 'project' to match pages with 'project' in the name)"),
            "limit": (
                "Maximum pages to return in one call (default 50, clamped to 1-200). "
                "Large vaults are paginated instead of dumped in full."
            ),
            "offset": (
                "Zero-based offset into the sorted match list, for paging through "
                "larger results (e.g. offset=50 for the second page of 50)."
            ),
            "summary_only": (
                "Return a folder-grouped summary (total matching pages plus "
                "per-subfolder counts) instead of page lines. Cheapest way to "
                "survey a large vault before paging or reading."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_recent,
        priority="normal",
        writes=False,
        description=(
            "List vault pages MODIFIED in the last N days (newest first), "
            "with each page's modified date and source_type. This is the "
            "'what changed / what's new / recent activity' tool — use it to "
            "review everything added or updated lately, whether from me or "
            "from ingestion. Unlike vault_search (which needs a content "
            "query and only returns matching pages) and vault_list (which "
            "lists a folder regardless of date), vault_recent is purely "
            "recency-based. Optionally scope by folder and/or source_type "
            "(e.g. source_type='user' for my own notes/journal)."
        ),
        param_descriptions={
            "days": ("Look back this many days (by modified time). Defaults to 7."),
            "folder": ("Optional subfolder to scope to (e.g. 'agent/pages', 'journals'). Empty = entire vault."),
            "source_type": (
                "Optional filter: 'page' (agent pages), 'journal' "
                "(agent journal), or 'user' (my own notes/journal "
                "outside agent/). Empty = all."
            ),
        },
    ),
    build_tool_definition(
        tool_vault_tags,
        priority="normal",
        writes=False,
        description=(
            "List all tags currently in use across the vault with usage "
            "counts, sorted by count descending. Use this to see what "
            "tags exist before filtering — e.g. 'what tags have I used' "
            "or 'list all my tags'. Unlike vault_search (which finds or "
            "filters content by tag/query), vault_tags takes no "
            "arguments and just enumerates the tag vocabulary itself."
        ),
    ),
    build_tool_definition(
        tool_vault_backlinks,
        priority="normal",
        writes=False,
        description=(
            "Find all vault pages that link to the given page via "
            "[[wiki-links]]. Useful for understanding how a topic "
            "connects to other knowledge."
        ),
        param_descriptions={
            "page": "Page name to find backlinks for",
        },
    ),
    build_tool_definition(
        tool_vault_edit,
        priority="critical",
        timeout=None,
        writes=True,
        description=(
            "The default tool for surgical edits to a vault page — "
            "single-line or multi-line. Replace an exact block of text with "
            "another without rewriting the whole page. Copy old_text from a "
            "fresh vault_read (or a prior edit's diff) so the match is exact; "
            "never reconstruct it from memory — matching is "
            "character-for-character, every space, tab, and newline. Fails "
            "if old_text is not found or matches more than once; set "
            "replace_all=true for bulk replacement. Pages outside the agent "
            "folder (agent/pages/, agent/journal/) require user confirmation "
            "per call. For edits by line number use vault_replace_lines; for "
            "a new page or full rewrite use vault_write."
        ),
        param_descriptions={
            "page": ("Page path relative to vault root or bare name (e.g. 'agent/pages/note', 'My Page')."),
            "old_text": (
                "Exact text currently in the page to replace, "
                "single-line or multi-line. Copy it from a fresh "
                "vault_read (or a previous edit's diff) so it matches "
                "the page character-for-character, including every "
                "space, tab, and newline."
            ),
            "new_text": "Text to replace old_text with",
            "replace_all": "Replace all occurrences instead of requiring a unique match (default: false)",
            "expected_version": "Content version from a fresh vault_read; when stale the edit is rejected and not written.",
        },
    ),
    build_tool_definition(
        tool_vault_append,
        priority="normal",
        timeout=None,
        writes=True,
        description=(
            "Append text to the end of a vault page without reading it first. "
            "Creates the page when it does not exist and adds a newline "
            "separator when the page doesn't end with one. Use for journal-like "
            "additions, running logs, or appending a section. Content over "
            "60,000 characters is refused. Pages outside the "
            "agent folder (agent/pages/, agent/journal/) require user "
            "confirmation per call."
        ),
        param_descriptions={
            "page": ("Page path relative to vault root or bare name (e.g. 'agent/pages/note', 'My Page')."),
            "content": "Text to append to the page",
        },
    ),
    build_tool_definition(
        tool_vault_replace_lines,
        priority="normal",
        timeout=None,
        writes=True,
        description=(
            "Replace the span between two literal anchor lines in a vault page. "
            "PREFER the anchor form: before is the exact line just above the "
            "span and after the exact line just below it (omit either at the "
            "start or end of the page). The span runs from the line after "
            "before to the line before after, so neither anchor nor the "
            "newline after it is touched — you cannot clip a neighbour. Pass "
            "empty content to delete the span. The result echoes the replaced "
            "lines with context. Use this instead of vault_edit when replacing "
            "a whole block by its boundaries, or when appending at a marker "
            "with before=<last line> and no after. Copy anchors from a fresh "
            "vault_read. The numeric start_line/end_line form still works for "
            "same-step reads but shifts if the page changed since the read. "
            "Content over 60,000 characters is refused. Pages outside the "
            "agent folder require user confirmation per call."
        ),
        param_descriptions={
            "page": ("Page path relative to vault root or bare name (e.g. 'agent/pages/note', 'My Page')."),
            "before": ("Exact text of the anchor line above the span. Omit to start at the beginning of the page."),
            "after": ("Exact text of the anchor line below the span. Omit to replace to the end of the page."),
            "start_line": (
                "Numeric form only: first line to replace (1-based, inclusive). Do not combine with before/after."
            ),
            "end_line": (
                "Numeric form only: last line to replace (1-based, inclusive). Do not combine with before/after."
            ),
            "content": ("Replacement text (empty string to delete the span)"),
        },
    ),
    build_tool_definition(
        tool_vault_update_frontmatter,
        priority="low",
        timeout=None,
        writes=True,
        description=(
            "Merge frontmatter fields (summary, importance, tags, keywords, "
            "etc.) into an existing vault page. By default only fills fields "
            "that are absent or empty — set overwrite=true to replace existing "
            "values. Reindexes the page afterward. Does not touch the page body."
        ),
        param_descriptions={
            "page": ("Page path relative to vault root or bare name (e.g. 'agent/pages/note', 'My Page')."),
            "fields": ('Frontmatter fields to merge, e.g. {"summary": "...", "importance": 0.7, "tags": ["a", "b"]}.'),
            "overwrite": (
                "If true, replace existing field values. If false (default), only fill absent or empty fields."
            ),
        },
    ),
    *SNAPSHOT_TOOL_DEFINITIONS,
]
