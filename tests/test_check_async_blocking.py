"""Guards for the async-blocking gate (#2216, #2328).

An `async def` tool handler that calls a blocking function never yields, so the
asyncio loop stalls for the whole call: HTTP stops answering, heartbeat and
scheduler timers never fire, and SIGTERM goes unhandled until the service
manager SIGKILLs the process. That was #2216, where `scavenger_env_exec` called
`env_exec()` inline — a cross-module helper that bottomed out in
`subprocess.run()` over ssh. The daemon froze for up to 248s at a time.

#2328 widened the gate beyond skill tool modules: it scans the daemon's core,
extensions, web, and tools packages; treats filesystem walks, SQLite connects,
sync HTTP clients, and known heavy vault/telemetry helpers as blocking leaves;
and resolves imports across package modules. These tests protect the invariants
the gate exists for:

- It passes on the committed tree (so `make check` is green).
- It catches the real shape of #2216: a direct blocking call.
- It catches the shape a denylist would miss: the direct call is to a local
  helper in a *sibling module* that reaches the blocking leaf.
- It catches the leaves and cross-package imports that #2328 added.
- It does not false-positive on a docstring/comment mention, on synchronous
  functions (already off-loop), or on an offloaded `asyncio.to_thread` call,
  including a lambda or nested sync helper passed to the thread.
- It stays wired into `make check`, and CI runs `make check`.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = REPO_ROOT / "Makefile"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CHECK_SCRIPT = REPO_ROOT / "scripts" / "check_async_blocking.py"


def run_check(*paths: Path) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, str(CHECK_SCRIPT)] + [str(p) for p in paths]
    return subprocess.run(args, capture_output=True, text=True, timeout=120, cwd=REPO_ROOT)


def _write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_gate_passes_on_committed_tree():
    result = run_check()  # no args -> every daemon module under the scan roots
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_catches_direct_blocking_call(tmp_path: Path):
    """The plain shape: subprocess.run() called straight from an async def."""
    tools_py = _write(
        tmp_path / "tools.py",
        "import subprocess\n\nasync def tool(ctx):\n    return subprocess.run(['echo', 'hi'])\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "subprocess.run" in result.stderr
    assert "async def tool" in result.stderr


def test_gate_catches_cross_module_helper_like_2216(tmp_path: Path):
    """The shape that caused #2216 and that a denylist would miss.

    tools.py calls a local helper; the blocking leaf is one module away. This is
    the exact topology of scavenger_env_exec -> env_exec -> run_ssh -> subprocess.
    """
    _write(
        tmp_path / "scavenger.py",
        "import subprocess\n\ndef exec_real(command):\n    return subprocess.run(command)\n",
    )
    tools_py = _write(
        tmp_path / "tools.py",
        "from scavenger import exec_real\n"
        "\n"
        "async def scavenger_env_exec(ctx):\n"
        "    return exec_real(['make', 'test'])\n",
    )
    result = run_check(tools_py, tmp_path / "scavenger.py")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "exec_real" in result.stderr and "scavenger_env_exec" in result.stderr


def test_gate_resolves_cross_package_imports(tmp_path: Path):
    """#2328: a core module importing a helper from a package sibling is followed."""
    package = tmp_path / "pkg"
    package.mkdir()
    _write(package / "__init__.py", "")
    _write(
        package / "helpers.py",
        "from pathlib import Path\n\ndef walk_pages(root):\n    return sorted(root.rglob('*.md'))\n",
    )
    core_py = _write(
        package / "core.py",
        "from pkg.helpers import walk_pages\n\nasync def refresh(ctx, root):\n    return walk_pages(root)\n",
    )
    result = run_check(core_py, package / "helpers.py", package / "__init__.py")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "walk_pages" in result.stderr and "refresh" in result.stderr


@pytest.mark.parametrize(
    ("body", "leaf"),
    [
        ("import os\n\nasync def tool(root):\n    for _ in os.walk(root):\n        pass\n", "os.walk"),
        (
            "import sqlite3\n\nasync def tool(path):\n    return sqlite3.connect(path)\n",
            "sqlite3.connect",
        ),
        (
            "import httpx\n\nasync def tool(url):\n    return httpx.get(url)\n",
            "httpx.get",
        ),
        (
            "import httpx\n\nasync def tool(url):\n    return httpx.Client().get(url)\n",
            "httpx.Client",
        ),
        (
            "import httpx as hx\n\nasync def tool(url):\n    return hx.post(url)\n",
            "httpx.post",
        ),
        (
            "from os import walk\n\nasync def tool(root):\n    return list(walk(root))\n",
            "os.walk",
        ),
        (
            "from pathlib import Path\n\nasync def tool(root):\n    return sorted(root.rglob('*.md'))\n",
            "rglob",
        ),
        (
            "async def tool(config, page):\n    return resolve_page(config, page)\n",
            "resolve_page",
        ),
        (
            "async def tool(config, query):\n    return search_fts_sync(config, query)\n",
            "search_fts_sync",
        ),
    ],
)
def test_gate_catches_expanded_blocking_leaves(tmp_path: Path, body: str, leaf: str):
    """#2328 added filesystem, SQLite, sync HTTP, and known heavy helpers."""
    tools_py = _write(tmp_path / "core.py", body)
    result = run_check(tools_py)
    assert result.returncode == 1, result.stdout + result.stderr
    assert leaf in result.stderr
    assert "async def tool" in result.stderr


def test_gate_accepts_to_thread_offload(tmp_path: Path):
    """`await asyncio.to_thread(...)` is the fix — it must not be flagged."""
    tools_py = _write(
        tmp_path / "tools.py",
        "import asyncio\n"
        "import subprocess\n"
        "\n"
        "def run_it():\n"
        "    return subprocess.run(['echo', 'hi'])\n"
        "\n"
        "async def tool(ctx):\n"
        "    return await asyncio.to_thread(run_it)\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_accepts_to_thread_lambda(tmp_path: Path):
    """Work inside a lambda handed to `to_thread` is off the loop."""
    tools_py = _write(
        tmp_path / "tools.py",
        "import asyncio\n"
        "import subprocess\n"
        "\n"
        "async def tool(ctx):\n"
        "    return await asyncio.to_thread(lambda: subprocess.run(['echo', 'hi']))\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_accepts_to_thread_inner_helper(tmp_path: Path):
    """A nested sync helper passed to `to_thread` runs in the worker thread."""
    tools_py = _write(
        tmp_path / "tools.py",
        "import asyncio\n"
        "from pathlib import Path\n"
        "\n"
        "async def tool(ctx, root):\n"
        "    def read_pages():\n"
        "        return sorted(Path(root).rglob('*.md'))\n"
        "\n"
        "    return await asyncio.to_thread(read_pages)\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_ignores_sync_functions(tmp_path: Path):
    """A plain `def` handler is already run off-loop by the tool layer."""
    tools_py = _write(
        tmp_path / "tools.py",
        "import subprocess\n\ndef tool(ctx):\n    return subprocess.run(['echo', 'hi'])\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_ignores_docstring_mention(tmp_path: Path):
    """Mentioning subprocess in prose is not a call."""
    tools_py = _write(
        tmp_path / "tools.py",
        '"""Never call subprocess.run() directly from an async def."""\n'
        "\n"
        "# subprocess.run(...) here would block the loop\n"
        "async def tool(ctx):\n"
        "    return None\n",
    )
    result = run_check(tools_py)
    assert result.returncode == 0, result.stdout + result.stderr


def test_gate_flags_unparseable_module(tmp_path: Path):
    tools_py = _write(tmp_path / "tools.py", "def tool(:\n")
    result = run_check(tools_py)
    assert result.returncode == 1
    assert "cannot parse" in result.stderr


def test_makefile_wires_gate_into_check():
    """The gate must be a prerequisite of `check`, so CI (which runs
    `make check`) gates it."""
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^check:\s*(.*)$", line)
        if match:
            assert "check-async-blocking" in match.group(1), (
                "`check` no longer depends on check-async-blocking — the gate would run nowhere. Re-add it (see #2216)."
            )
            return
    raise AssertionError("no `check:` target found in the Makefile")


def test_ci_runs_make_check():
    """CI must invoke `make check` so the composed gate actually runs on PRs."""
    assert "make check" in CI_WORKFLOW.read_text(encoding="utf-8")
