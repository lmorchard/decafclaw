#!/usr/bin/env python3
"""Post-deploy health-watch trigger helper (#2334).

A forward deploy in ``scripts/deploy_runner.py`` can declare this helper
as a ``post-start`` hook. It creates a dedicated watch conversation and
schedules a delayed wake turn — both owned by the running agent — by
POSTing the deploy facts (commit range + deploy timestamp) to the
authenticated local endpoint ``POST /api/ops/deploy-watch``:

    deploy_watch.py --prev-sha {{prev_sha}} --new-sha {{new_sha}} \
        --deployed-at {{deployed_at}} --delay 240

Like ``deploy_runner.py`` itself, this program runs **outside** the agent
process and MUST NOT import the ``decafclaw`` runtime package: a broken
deploy must not take the watch trigger down with it, and a watch-trigger
failure is recorded by the runner without rolling back an already-serving
daemon. Only the Python standard library is used.

Authentication: the endpoint accepts the web gateway's session token via
the ``decafclaw_session`` cookie. Resolution order: ``--token``, the
``DECAFCLAW_WEB_TOKEN`` environment variable, or the first token in the
agent's ``web_tokens.json`` (``<DATA_HOME>/<agent id>/web_tokens.json``,
overridable with ``--tokens-file``).

Exit codes: ``0`` the trigger was accepted; ``1`` the trigger failed
(missing token, refused, or unreachable). A non-zero exit is informational
for a post-start hook: the runner records it and keeps serving.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_WEB_URL = "http://127.0.0.1:18880"
DEFAULT_DELAY_SECONDS = 240
DEFAULT_TIMEOUT_SEC = 15.0
ENDPOINT_PATH = "/api/ops/deploy-watch"
TOKEN_ENV = "DECAFCLAW_WEB_TOKEN"
URL_ENV = "DECAFCLAW_WEB_URL"


class ScriptError(Exception):
    """The trigger could not be delivered; main() turns this into exit 1."""


def resolve_token(explicit: str = "", *, tokens_file: Path | None = None) -> str:
    """Resolve a web gateway token: explicit, then env, then the agent's token file."""
    token = (explicit or "").strip()
    if token:
        return token
    token = (os.environ.get(TOKEN_ENV) or "").strip()
    if token:
        return token
    path = tokens_file
    if path is None:
        data_home = Path(os.environ.get("DATA_HOME", "./data"))
        agent_id = os.environ.get("DECAFCLAW_AGENT_ID", "decafclaw")
        path = data_home / agent_id / "web_tokens.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScriptError(f"no token available: cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict) or not raw:
        raise ScriptError(f"no token available: {path} has no tokens")
    # json preserves insertion order; the first declared token is the stable pick.
    first = next(iter(raw))
    return str(first)


def build_payload(
    *,
    prev_sha: str,
    new_sha: str,
    deployed_at: str,
    delay_seconds: int,
    title: str,
) -> dict:
    """Build the endpoint request body carrying the deploy facts."""
    return {
        "prev_sha": prev_sha,
        "new_sha": new_sha,
        "deployed_at": deployed_at,
        "delay_seconds": delay_seconds,
        "title": title,
    }


def git_head_sha(repo: Path, *, run=subprocess.run) -> str:
    """Resolve HEAD of ``repo`` (the manual-invocation fallback for new_sha)."""
    result = run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ScriptError(f"git rev-parse HEAD failed in {repo}: {(result.stderr or '').strip()}")
    sha = (result.stdout or "").strip()
    if not sha:
        raise ScriptError(f"git rev-parse HEAD returned nothing in {repo}")
    return sha


def post_deploy_watch(
    url: str, token: str, payload: dict, *, timeout: float = DEFAULT_TIMEOUT_SEC, opener=urllib.request.urlopen
) -> dict:
    """POST the deploy facts to the watch endpoint; return the parsed response."""
    if not url.startswith(("http://", "https://")):
        url = f"http://{url}"
    request = urllib.request.Request(
        url.rstrip("/") + ENDPOINT_PATH,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Cookie": f"decafclaw_session={token}",
        },
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except OSError:
            pass
        raise ScriptError(f"endpoint refused the trigger (HTTP {exc.code}): {detail or exc.reason}") from exc
    except OSError as exc:
        raise ScriptError(f"cannot reach the watch endpoint at {url}: {exc}") from exc
    if not (200 <= int(status) < 300):
        raise ScriptError(f"endpoint returned HTTP {status}: {body[:300]!r}")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ScriptError(f"endpoint returned a non-JSON body: {exc}") from exc
    return parsed if isinstance(parsed, dict) else {"result": parsed}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create a post-deploy health-watch conversation + delayed wake turn (#2334)",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get(URL_ENV, DEFAULT_WEB_URL),
        help=f"agent web base URL (env {URL_ENV}, default {DEFAULT_WEB_URL})",
    )
    parser.add_argument(
        "--token",
        default="",
        help="web gateway session token (env DECAFCLAW_WEB_TOKEN, else the agent's web_tokens.json)",
    )
    parser.add_argument("--tokens-file", default="", help="path to web_tokens.json to read a token from")
    parser.add_argument("--prev-sha", default="", help="pre-deploy commit SHA (prev_sha..new_sha range)")
    parser.add_argument("--new-sha", default="", help="deployed commit SHA (default: git HEAD of --repo)")
    parser.add_argument("--repo", default=".", help="git repo to resolve HEAD when --new-sha is omitted")
    parser.add_argument("--deployed-at", default="", help="deploy timestamp, ISO-8601 (default: now)")
    parser.add_argument(
        "--delay",
        type=int,
        default=DEFAULT_DELAY_SECONDS,
        help=f"wake delay in seconds (default {DEFAULT_DELAY_SECONDS})",
    )
    parser.add_argument("--title", default="", help="conversation title (default: derived from the deployed commit)")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_SEC})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, opener=urllib.request.urlopen) -> int:
    args = _parse_args(argv)
    try:
        token = resolve_token(args.token, tokens_file=Path(args.tokens_file) if args.tokens_file else None)
    except ScriptError as exc:
        print(f"deploy_watch: {exc}", file=sys.stderr)
        return 1

    new_sha = args.new_sha.strip()
    if not new_sha:
        try:
            new_sha = git_head_sha(Path(args.repo))
        except ScriptError as exc:
            print(f"deploy_watch: {exc}", file=sys.stderr)
            return 1

    deployed_at = args.deployed_at.strip() or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    title = args.title.strip() or (
        f"Deploy watch {new_sha[:12]} {deployed_at}" if new_sha else f"Deploy watch {deployed_at}"
    )
    payload = build_payload(
        prev_sha=args.prev_sha.strip(),
        new_sha=new_sha,
        deployed_at=deployed_at,
        delay_seconds=args.delay,
        title=title,
    )

    try:
        result = post_deploy_watch(args.url, token, payload, timeout=args.timeout, opener=opener)
    except ScriptError as exc:
        print(f"deploy_watch: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
