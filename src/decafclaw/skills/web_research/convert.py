"""Content conversion for the web_research skill: HTML -> Markdown, PDF text, link harvesting.

All functions here are pure/synchronous; network access lives in ``fetch.py``.
"""

import logging
import re
from io import BytesIO
from urllib.parse import urldefrag, urljoin

from bs4 import BeautifulSoup
from pypdf import PdfReader

log = logging.getLogger(__name__)

# Markers that betray a JS-shell stub or bot interstitial rather than real
# content. Matched case-insensitively against the page's *visible* text.
_JS_SHELL_MARKERS = (
    "enable javascript",
    "javascript is required",
    "javascript required",
    "please enable js",
    "you need to enable javascript",
    "activating javascript",
    "checking your browser",
    "just a moment",
    "verify you are human",
    "are you a robot",
    "are you a human",
    "captcha",
    "attention required",
    "unusual traffic",
    "access denied",
    "cf-browser-verification",
    "ddos-guard",
    "press & hold",
    "bot detection",
    "this page requires js",
)

# Visible-text floor below which an HTML page counts as an empty JS shell.
_MIN_VISIBLE_CHARS = 60

# Tags that never contribute article content.
_NOISE_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "svg",
    "canvas",
    "template",
    "iframe",
    "button",
)

# Inline tags rendered with Markdown emphasis/links.
_INLINE_TAGS = {"a", "strong", "b", "em", "i", "code", "img", "span", "abbr", "small", "mark", "sup", "sub"}

# Block containers we recurse into.
_BLOCK_TAGS = {"div", "section", "article", "main", "body", "td", "th", "figure", "figcaption", "details", "summary"}

# Max chars of surrounding context kept per harvested link.
_LINK_CONTEXT_CHARS = 200

# Cap on harvested links carried in ToolResult.data (payload-size guard).
MAX_LINKS = 100


def is_pdf(body: bytes, content_type: str = "") -> bool:
    """Detect a PDF by content type or the ``%PDF`` magic bytes."""
    if content_type == "application/pdf":
        return True
    return body[:4] == b"%PDF"


def looks_like_js_shell(text: str) -> bool:
    """Return True when visible text indicates a JS shell / bot interstitial.

    Two signals: a known interstitial marker phrase, or near-zero visible text
    (an empty app shell). Callers pass *visible* text, never raw HTML, so
    marker words inside script/style blocks cannot false-positive.
    """
    stripped = text.strip()
    if len(stripped) < _MIN_VISIBLE_CHARS:
        return True
    lowered = stripped.lower()
    return any(marker in lowered for marker in _JS_SHELL_MARKERS)


def extract_visible_text(html: str) -> str:
    """Visible text of an HTML document, with script/style/noise removed."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(list(_NOISE_TAGS)):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def pdf_to_text(body: bytes) -> str:
    """Extract plain text from PDF bytes via pypdf.

    Per-page extraction errors are logged and skipped so one broken page
    cannot sink the whole document.
    """
    reader = PdfReader(BytesIO(body))
    pages: list[str] = []
    for i, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception as exc:
            log.warning("PDF page %d text extraction failed: %s", i, exc)
            continue
        if text:
            pages.append(text)
    return "\n\n".join(pages)


def _extract_title(soup: BeautifulSoup) -> str:
    title_tag = soup.find("title")
    if title_tag:
        title = title_tag.get_text(" ", strip=True)
        if title:
            return title
    h1 = soup.find("h1")
    if h1:
        return h1.get_text(" ", strip=True)
    return ""


def _attr_str(tag, name: str) -> str:
    """String view of a tag attribute.

    bs4 models some attributes as possibly list-valued; take the first entry
    so callers always get a plain string.
    """
    value = tag.get(name, "")
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "")


def _link_context(anchor) -> str:
    """Surrounding context for a link: the nearest block ancestor's text."""
    node = anchor
    for _ in range(6):
        node = node.parent
        if node is None:
            break
        if getattr(node, "name", None) in (
            "p",
            "li",
            "td",
            "th",
            "blockquote",
            "section",
            "article",
            "div",
            "h1",
            "h2",
            "h3",
            "h4",
        ):
            text = node.get_text(" ", strip=True)
            if text:
                return text[:_LINK_CONTEXT_CHARS] + ("…" if len(text) > _LINK_CONTEXT_CHARS else "")
    text = anchor.get_text(" ", strip=True)
    return text[:_LINK_CONTEXT_CHARS]


def extract_links(soup: BeautifulSoup, base_url: str = "") -> list[dict]:
    """Normalized outgoing links: ``{url, anchor_text, context}``.

    Relative hrefs resolve against ``base_url``; fragments, ``javascript:``,
    ``mailto:``, ``tel:`` and non-HTTP(S) schemes are dropped. Duplicates
    (by absolute URL) keep the first occurrence. Capped at :data:`MAX_LINKS`;
    callers detect truncation by comparing lengths.
    """
    links: list[dict] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = _attr_str(anchor, "href").strip()
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
            continue
        absolute = urljoin(base_url, href) if base_url else href
        absolute, _fragment = urldefrag(absolute)
        if not absolute.startswith(("http://", "https://")):
            continue
        if absolute in seen:
            continue
        seen.add(absolute)
        links.append(
            {
                "url": absolute,
                "anchor_text": anchor.get_text(" ", strip=True),
                "context": _link_context(anchor),
            }
        )
        if len(links) >= MAX_LINKS:
            break
    return links


def _select_main_content(soup: BeautifulSoup):
    """Pick the densest ``<article>``/``<main>`` candidate, else the body."""
    candidates = soup.find_all(["article", "main"])
    best = None
    best_len = -1
    for candidate in candidates:
        length = len(candidate.get_text(" ", strip=True))
        if length > best_len:
            best = candidate
            best_len = length
    if best is not None and best_len >= _MIN_VISIBLE_CHARS:
        return best
    body = soup.find("body")
    return body if body is not None else soup


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _inline_image(child, base_url: str) -> str:
    alt = _attr_str(child, "alt").strip()
    raw_src = _attr_str(child, "src")
    src = urljoin(base_url, raw_src) if base_url else raw_src
    return f"![{alt}]({src})" if src else ""


def _inline_link(child, base_url: str) -> str:
    href = _attr_str(child, "href").strip()
    text = _inline_text(child, base_url).strip()
    if href and not href.startswith(("javascript:", "#")):
        absolute = urljoin(base_url, href) if base_url else href
        return f"[{text or href}]({absolute})"
    return text


def _inline_strong(child, base_url: str) -> str:
    inner = _inline_text(child, base_url).strip()
    return f"**{inner}**" if inner else ""


def _inline_em(child, base_url: str) -> str:
    inner = _inline_text(child, base_url).strip()
    return f"*{inner}*" if inner else ""


def _inline_code(child, base_url: str) -> str:
    inner = child.get_text(strip=True)
    return f"`{inner}`" if inner else ""


def _inline_skip(child, base_url: str) -> str:
    return ""


def _inline_br(child, base_url: str) -> str:
    return "\n"


# Per-tag inline renderers; tags absent from this map recurse (containers).
_INLINE_HANDLERS = {
    "img": _inline_image,
    "a": _inline_link,
    "strong": _inline_strong,
    "b": _inline_strong,
    "em": _inline_em,
    "i": _inline_em,
    "code": _inline_code,
    "br": _inline_br,
    "script": _inline_skip,
    "style": _inline_skip,
    "noscript": _inline_skip,
}


def _inline_chunk(child, base_url: str) -> str:
    """Render one inline child node (text, tag, or container) as Markdown."""
    name = getattr(child, "name", None)
    if name is None:
        return _collapse_ws(str(child))
    handler = _INLINE_HANDLERS.get(name)
    if handler is not None:
        return handler(child, base_url)
    # Any other container: recurse so nested inline formatting survives.
    return _inline_text(child, base_url)


def _inline_text(node, base_url: str = "") -> str:
    """Render inline children (text, links, emphasis, code, images) as Markdown."""
    parts: list[str] = []
    for child in node.children:
        frag = _inline_chunk(child, base_url)
        # Drop leading whitespace before the first fragment, keep interior gaps.
        if frag.strip() or parts:
            parts.append(frag)
    return "".join(parts)


def _render_list(node, lines: list[str], base_url: str, indent: int = 0) -> None:
    ordered = node.name == "ol"
    index = 1
    for item in node.find_all("li", recursive=False):
        # Detach a nested list first so the item's own text renders without it.
        nested = item.find(["ul", "ol"], recursive=False)
        if nested is not None:
            nested.extract()
        text = re.sub(r"\s+", " ", _inline_text(item, base_url)).strip()
        marker = f"{index}." if ordered else "-"
        lines.append("  " * indent + f"{marker} {text}".rstrip())
        index += 1
        if nested is not None:
            _render_list(nested, lines, base_url, indent + 1)
    lines.append("")


def _render_table(node, lines: list[str]) -> None:
    rows = node.find_all("tr")
    if not rows:
        return
    rendered: list[list[str]] = []
    for row in rows:
        cells = row.find_all(["th", "td"])
        rendered.append([re.sub(r"\s+", " ", cell.get_text(" ", strip=True)) for cell in cells])
    if not rendered:
        return
    width = max(len(row) for row in rendered)
    for i, row in enumerate(rendered):
        padded = row + [""] * (width - len(row))
        lines.append("| " + " | ".join(padded) + " |")
        if i == 0:
            lines.append("|" + "|".join([" --- "] * width) + "|")
    lines.append("")


def _render_node(node, lines: list[str], base_url: str) -> None:
    name = getattr(node, "name", None)
    if name is None:
        text = re.sub(r"\s+", " ", str(node)).strip()
        if text:
            lines.append(text)
            lines.append("")
        return
    if name in (
        "script",
        "style",
        "noscript",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "svg",
        "iframe",
        "button",
        "template",
    ):
        return
    if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        level = int(name[1])
        text = re.sub(r"\s+", " ", _inline_text(node, base_url)).strip()
        if text:
            lines.append("#" * level + " " + text)
            lines.append("")
        return
    if name == "p":
        text = _inline_text(node, base_url).strip()
        if text:
            lines.append(text)
            lines.append("")
        return
    if name in ("ul", "ol"):
        _render_list(node, lines, base_url)
        return
    if name == "pre":
        code = node.find("code")
        text = (code or node).get_text()
        lines.append("```")
        lines.append(text.rstrip())
        lines.append("```")
        lines.append("")
        return
    if name == "blockquote":
        inner: list[str] = []
        _render_node_children(node, inner, base_url)
        quoted = "\n".join("> " + line for line in "\n".join(inner).splitlines())
        lines.append(quoted)
        lines.append("")
        return
    if name == "table":
        _render_table(node, lines)
        return
    if name == "hr":
        lines.append("---")
        lines.append("")
        return
    if name == "img":
        alt = _attr_str(node, "alt").strip()
        raw_src = _attr_str(node, "src")
        src = urljoin(base_url, raw_src) if base_url else raw_src
        if src:
            lines.append(f"![{alt}]({src})")
            lines.append("")
        return
    if name in _BLOCK_TAGS:
        _render_node_children(node, lines, base_url)
        return
    # Unknown inline-ish tag: emit its inline rendering.
    text = _inline_text(node, base_url).strip()
    if text:
        lines.append(text)
        lines.append("")


def _render_node_children(node, lines: list[str], base_url: str) -> None:
    for child in node.children:
        _render_node(child, lines, base_url)


def html_to_markdown(html: str, base_url: str = "") -> tuple[str, str, list[dict]]:
    """Convert an HTML document to clean Markdown.

    Returns ``(markdown, title, links)``. Main-content selection prefers the
    densest ``<article>``/``<main>`` over the whole body; noise tags
    (nav/header/footer/forms/scripts) are dropped. Links are harvested from
    the full document before noise removal so navigation links remain usable
    for multi-hop research.
    """
    soup = BeautifulSoup(html, "html.parser")
    title = _extract_title(soup)
    links = extract_links(soup, base_url)
    for tag in soup(list(_NOISE_TAGS)):
        tag.decompose()
    root = _select_main_content(soup)
    lines: list[str] = []
    _render_node_children(root, lines, base_url)
    markdown = "\n".join(lines)
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip() + "\n"
    return markdown, title, links
