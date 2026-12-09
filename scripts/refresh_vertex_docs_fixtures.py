"""Refresh the committed Vertex docs fixture snapshots used by #2320 tests.

``tests/test_vertex_docs.py`` parses Google's official Markdown documentation
alternates (``.md.txt``) entirely offline, against snapshots committed at
``tests/fixtures/vertex_docs/``. CI must not depend on the network, so run
this when Google changes the docs layout or adds a model family worth pinning:

    uv run python scripts/refresh_vertex_docs_fixtures.py

Then re-run the parsing tests and review the diff — a page that stops parsing
means the layout changed and ``llm/vertex_docs.py`` needs a matching update.
"""

from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

MODEL_PAGE = "https://docs.cloud.google.com/gemini/platform/models/gemini/"
FIXTURES: dict[str, str] = {
    "thinking.md.txt": "https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking.md.txt",
    "4-hydrogen.md.txt": f"{MODEL_PAGE}4-hydrogen.md.txt",
    "3-8-flash.md.txt": f"{MODEL_PAGE}3-8-flash.md.txt",
    "2-5-flash.md.txt": f"{MODEL_PAGE}2-5-flash.md.txt",
    "4-argon.md.txt": f"{MODEL_PAGE}4-argon.md.txt",
}
OUT_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "vertex_docs"


def main() -> int:
    failed = False
    for name, url in FIXTURES.items():
        print(f"fetching {url}")
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                text = response.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001 - surface the reason, not a traceback
            print(f"error: could not fetch {name}: {exc}", file=sys.stderr)
            failed = True
            continue
        out_path = OUT_DIR / name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"wrote {out_path} ({out_path.stat().st_size} bytes)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
