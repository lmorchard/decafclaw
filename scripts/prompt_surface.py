#!/usr/bin/env python3
"""Render or check the committed prompt-surface snapshot (#2441).

``render`` (the default) rebuilds the stock system prompt + ``tools[]``
surface from a hermetic temp agent home — no user ``USER.md``/``CUSTOM.md``,
no MCP servers, no network — and rewrites ``tests/fixtures/prompt_surface/``.
Commit the resulting diff so prompt/schema drift is visible in review.

``check`` compares the rendered surface against the committed fixtures and
exits 1 on drift, naming the changed section/tool.

Usage::

    uv run python scripts/prompt_surface.py render
    uv run python scripts/prompt_surface.py check
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from decafclaw.testing import prompt_surface

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "prompt_surface"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Render or check the committed prompt-surface snapshot.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="render",
        choices=("render", "check"),
        help="render: rewrite the fixtures (default). check: compare and exit 1 on drift.",
    )
    args = parser.parse_args()

    surface = prompt_surface.build_stock_surface()

    if args.command == "render":
        prompt_surface.write_fixtures(FIXTURE_DIR, surface)
        estimate = surface.token_estimate
        print(f"Wrote {len(prompt_surface.FIXTURE_FILES)} fixtures to {FIXTURE_DIR}")
        print(f"  system prompt: {estimate['system_prompt_tokens']} tokens")
        print(
            f"  tools: {estimate['active_tool_count']} active / "
            f"{estimate['deferred_tool_count']} deferred, "
            f"{estimate['tool_definitions_tokens']} tokens"
        )
        print("Review the diff, then commit the fixtures.")
        return 0

    findings = prompt_surface.compare_surface(
        prompt_surface.load_committed(FIXTURE_DIR),
        prompt_surface.render_artifacts(surface),
    )
    if findings:
        for finding in findings:
            print(finding, file=sys.stderr)
        return 1
    print("Prompt surface matches the committed fixture.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
