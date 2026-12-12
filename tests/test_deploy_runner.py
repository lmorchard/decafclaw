"""Tests for the external deploy runner (#1647).

The runner is a standalone bootstrap script: it must not import the
``decafclaw`` runtime package, and its guard, timeout, backup, rollback, and
quarantine decisions must be testable without git, systemd, or a live server.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import pathlib
import re
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPT = REPO_ROOT / "scripts" / "deploy_runner.py"

_spec = importlib.util.spec_from_file_location("deploy_runner", _SCRIPT)
assert _spec and _spec.loader
dr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dr
_spec.loader.exec_module(dr)

CANDIDATE = "b" * 40
HEAD = "a" * 40


def _health(
    *,
    commit: str,
    status: str = "ok",
    servers=("alpha",),
    tools: int = 2,
    busy: bool = False,
    required=(),
    tools_by_server: dict[str, int] | None = None,
):
    """Build a ``/health`` payload.

    ``servers`` is the CONNECTED set. ``required`` is the configured
    ``required: true`` set, reported independently of connection the way
    production does (#2385) — so a test can show a required server that was
    already down before the deploy. ``tools_by_server`` overrides the per-server
    tool count when the aggregate is not the point.
    """
    overrides = tools_by_server or {}
    server_map = {
        name: {
            "status": "connected",
            "tools": overrides.get(name, tools),
            "retries": 0,
            "required": name in required,
        }
        for name in servers
    }
    return {
        "status": status,
        "commit": commit,
        "busy": {
            "known": True,
            "active": busy,
            "conversations": ["conv-1"] if busy else [],
        },
        "mcp_servers": {
            "configured": 2,
            "connected": len(servers),
            "connected_servers": list(servers),
            "required_servers": list(required),
            "tool_count": sum(overrides.get(name, tools) for name in servers),
            "servers": server_map,
        },
    }


class FakeWorld:
    def __init__(
        self,
        *,
        candidate: str = CANDIDATE,
        head: str = HEAD,
        ancestor: bool = True,
        health_script: list[dict | None] | None = None,
        fail_prefixes: list[list[str]] | None = None,
        git_outputs: dict[tuple[str, ...], str] | None = None,
    ):
        self.candidate = candidate
        self.head = head
        self.ancestor = ancestor
        self.health_script = health_script or []
        self.health_index = 0
        self.time = 0.0
        self.calls: list[list[str]] = []
        self.notifications: list[dict] = []
        self.fail_prefixes = fail_prefixes or []
        self.git_outputs = git_outputs or {}

    def run(self, cmd, cwd=None):
        self.calls.append(list(cmd))
        for prefix in self.fail_prefixes:
            if cmd[: len(prefix)] == prefix:
                return dr.CommandResult(1, "", f"{' '.join(prefix)} failed")
        if tuple(cmd) in self.git_outputs:
            return dr.CommandResult(0, self.git_outputs[tuple(cmd)])
        if cmd[:2] == ["git", "fetch"]:
            return dr.CommandResult(0)
        if cmd[:2] == ["git", "rev-parse"]:
            return dr.CommandResult(0, (self.head if cmd[2] == "HEAD" else self.candidate) + "\n")
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return dr.CommandResult(0 if self.ancestor else 1)
        return dr.CommandResult(0)

    def health(self):
        if not self.health_script:
            return None
        index = min(self.health_index, len(self.health_script) - 1)
        self.health_index += 1
        return self.health_script[index]

    def sleep(self, seconds):
        self.time += seconds

    def clock(self):
        return self.time

    def notify(self, **kwargs):
        self.notifications.append(kwargs)


def make_config(tmp_path, **overrides):
    values = {
        "repo_dir": tmp_path,
        "service": "decafclaw",
        "state_file": tmp_path / "state.json",
        "lock_file": tmp_path / "deploy.lock",
        "health_url": "http://example.invalid/health",
        "backup_cmd": ["true"],
        "max_attempts": 2,
        "idle_timeout": 1.0,
        "verify_timeout": 1.0,
        "poll_interval": 1.0,
    }
    values.update(overrides)
    return dr.RunnerConfig(**values)


def make_runner(tmp_path, world, **overrides):
    return dr.DeployRunner(
        make_config(tmp_path, **overrides),
        run=world.run,
        health=world.health,
        sleep=world.sleep,
        clock=world.clock,
        notify=world.notify,
    )


def _commands(world):
    return [" ".join(cmd) for cmd in world.calls]


# -- Guard -------------------------------------------------------------------


def test_guard_candidate_ahead_is_deployable(tmp_path):
    world = FakeWorld(ancestor=True)
    runner = make_runner(tmp_path, world)
    result = runner.guard(dr.DeployState(), CANDIDATE, HEAD)
    assert result.action == "deploy"


def test_guard_already_at_candidate(tmp_path):
    runner = make_runner(tmp_path, FakeWorld())
    result = runner.guard(dr.DeployState(), HEAD, HEAD)
    assert result.action == "already"


def test_guard_behind_candidate_is_refused(tmp_path):
    runner = make_runner(tmp_path, FakeWorld(ancestor=False))
    result = runner.guard(dr.DeployState(), CANDIDATE, HEAD)
    assert result.action == "refuse"
    assert "not ahead" in result.reason


def test_guard_quarantined_candidate_is_blocked(tmp_path):
    runner = make_runner(tmp_path, FakeWorld())
    state = dr.DeployState(quarantined={CANDIDATE: {"at": "now", "reason": "import error"}})
    result = runner.guard(state, CANDIDATE, HEAD)
    assert result.action == "blocked"
    assert "import error" in result.reason


def test_guard_attempt_limit_blocks(tmp_path):
    runner = make_runner(tmp_path, FakeWorld(), max_attempts=3)
    state = dr.DeployState(last_attempt={"sha": CANDIDATE, "at": "now", "attempts": 3})
    result = runner.guard(state, CANDIDATE, HEAD)
    assert result.action == "blocked"
    assert "failed 3 time(s)" in result.reason


def test_guard_manual_action_blocks_with_reason(tmp_path):
    git_outputs = {
        ("git", "log", f"{HEAD}..{CANDIDATE}", "--format=%(trailers:key=Deploy-Action,valueonly=true)"): "manual\n",
        (
            "git",
            "log",
            f"{HEAD}..{CANDIDATE}",
            "--format=%(trailers:key=Deploy-Note,valueonly=true)",
        ): "Run db migration\n",
    }
    world = FakeWorld(git_outputs=git_outputs)
    runner = make_runner(tmp_path, world)
    result = runner.guard(dr.DeployState(), CANDIDATE, HEAD)
    assert result.action == "blocked"
    assert result.manual_required is True
    assert "Run db migration" in result.reason


def test_guard_manual_action_allowed_with_ack_manual(tmp_path):
    git_outputs = {
        ("git", "log", f"{HEAD}..{CANDIDATE}", "--format=%(trailers:key=Deploy-Action,valueonly=true)"): "manual\n",
        (
            "git",
            "log",
            f"{HEAD}..{CANDIDATE}",
            "--format=%(trailers:key=Deploy-Note,valueonly=true)",
        ): "Run db migration\n",
    }
    world = FakeWorld(git_outputs=git_outputs)
    runner = make_runner(tmp_path, world, ack_manual=True)
    result = runner.guard(dr.DeployState(), CANDIDATE, HEAD)
    assert result.action == "deploy"
    assert result.manual_required is False


# -- End-to-end decisions ----------------------------------------------------


def test_success_updates_last_good(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK

    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE
    assert state.last_attempt is None
    commands = _commands(world)
    assert "systemctl --user stop decafclaw" in commands
    assert f"git merge --ff-only {CANDIDATE}" in commands
    assert "uv sync" in commands
    assert "systemctl --user start --no-block decafclaw" in commands
    assert world.notifications[-1]["title"] == "Deploy succeeded"


def test_pre_deploy_no_answer_refuses_before_stopping(tmp_path):
    world = FakeWorld(health_script=[None])
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_REFUSED

    commands = _commands(world)
    assert not any("systemctl --user stop" in command for command in commands)
    assert not any("git merge --ff-only" in command for command in commands)


def test_idle_timeout_refuses_before_stopping(tmp_path):
    world = FakeWorld(health_script=[_health(commit=HEAD, busy=True)])
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_REFUSED

    assert not any("systemctl --user stop" in command for command in _commands(world))


def test_backup_failure_aborts_before_stopping(tmp_path):
    world = FakeWorld(
        health_script=[_health(commit=HEAD)],
        fail_prefixes=[["backup.sh"]],
    )
    runner = make_runner(tmp_path, world, backup_cmd=["backup.sh"])

    assert runner.run() == dr.EXIT_REFUSED

    commands = _commands(world)
    assert "backup.sh" in commands
    assert not any("systemctl --user stop" in command for command in commands)


def test_post_deploy_no_answer_rolls_back(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),  # pre-deploy
            None,  # forward verify, first poll
            None,  # forward verify, deadline
            _health(commit=HEAD),  # rollback verify
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    commands = _commands(world)
    assert f"git reset --hard {HEAD}" in commands
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_attempt == {"sha": CANDIDATE, "at": state.last_attempt["at"], "attempts": 1}
    assert CANDIDATE not in state.quarantined
    assert world.notifications[-1]["priority"] == "high"


def test_mcp_regression_rolls_back(tmp_path):
    """A *required* server that was up in the baseline and is gone after the
    forward deploy is a real regression and must roll back."""
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD, servers=("alpha", "playwright"), tools=30, required=("playwright",)),
            _health(commit=CANDIDATE, servers=("alpha",), tools=30, required=("playwright",)),
            _health(commit=CANDIDATE, servers=("alpha",), tools=30, required=("playwright",)),
            _health(commit=HEAD, servers=("alpha", "playwright"), tools=30, required=("playwright",)),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    assert "required MCP servers no longer connected: playwright" in world.notifications[-1]["body"]


# -- MCP servers are external resources (#2385) ------------------------------


def test_unrequired_mcp_server_dropping_does_not_fail_deploy(tmp_path):
    """The 2026-12-09 case: `solidcraft` lives on a laptop reached over SSH and
    drops when that laptop sleeps. Losing it across the deploy restart says
    nothing about the released code, so an undeclared server must not gate."""
    world = FakeWorld(
        health_script=[
            # Baseline: solidcraft happened to be up when the deploy started.
            _health(commit=HEAD, servers=("autofile", "solidcraft"), required=("autofile",)),
            # After the restart solidcraft has not reconnected yet.
            _health(commit=CANDIDATE, servers=("autofile",), required=("autofile",)),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK

    commands = _commands(world)
    assert f"git reset --hard {HEAD}" not in commands
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE


def test_required_server_already_down_does_not_fail_deploy(tmp_path):
    """A required server that was already down before the deploy is not a *new*
    regression, and must not block the deploy that might fix it."""
    world = FakeWorld(
        health_script=[
            # autofile is required but was already failed when the deploy began.
            _health(commit=HEAD, servers=("alpha",), required=("alpha", "autofile")),
            _health(commit=CANDIDATE, servers=("alpha",), required=("alpha", "autofile")),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK


def test_unrequired_tool_count_drop_does_not_fail_deploy(tmp_path):
    """Tool-count parity is scoped to gated servers. An unrelated server coming
    back with fewer tools must not read as our regression."""
    world = FakeWorld(
        health_script=[
            _health(
                commit=HEAD,
                servers=("autofile", "solidcraft"),
                required=("autofile",),
                tools_by_server={"autofile": 11, "solidcraft": 14},
            ),
            _health(
                commit=CANDIDATE,
                servers=("autofile", "solidcraft"),
                required=("autofile",),
                tools_by_server={"autofile": 11, "solidcraft": 3},
            ),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK


def test_required_server_tool_count_drop_rolls_back(tmp_path):
    """A required server that reconnects with fewer tools *is* our regression."""
    world = FakeWorld(
        health_script=[
            _health(
                commit=HEAD,
                servers=("autofile",),
                required=("autofile",),
                tools_by_server={"autofile": 11},
            ),
            _health(
                commit=CANDIDATE,
                servers=("autofile",),
                required=("autofile",),
                tools_by_server={"autofile": 4},
            ),
            _health(
                commit=CANDIDATE,
                servers=("autofile",),
                required=("autofile",),
                tools_by_server={"autofile": 4},
            ),
            _health(
                commit=HEAD,
                servers=("autofile",),
                required=("autofile",),
                tools_by_server={"autofile": 11},
            ),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    assert "MCP tool count regressed: autofile (11 -> 4)" in world.notifications[-1]["body"]


def test_mcp_gate_fails_open_when_baseline_predates_required(tmp_path):
    """A daemon from before this change reports no ``required_servers``. Nothing
    has standing to gate, so the deploy must not roll back on a stale shape."""
    baseline = _health(commit=HEAD, servers=("alpha",))
    del baseline["mcp_servers"]["required_servers"]
    world = FakeWorld(
        health_script=[
            baseline,
            _health(commit=CANDIDATE, servers=()),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK


def test_rollback_passes_when_external_mcp_server_stays_down(tmp_path):
    """The second half of 2026-12-09: a deploy fails for its own reason, and a
    non-required server is *still* down when the rollback is verified. The
    rollback restored known-good code, so it must report success — not
    "deploy and rollback both failed"."""
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD, servers=("autofile", "solidcraft"), required=("autofile",)),
            # Forward verify fails on its own merits (health degraded).
            _health(commit=CANDIDATE, status="degraded", servers=("autofile",), required=("autofile",)),
            _health(commit=CANDIDATE, status="degraded", servers=("autofile",), required=("autofile",)),
            # Rollback verify: right commit, ok status, solidcraft still absent.
            _health(commit=HEAD, servers=("autofile",), required=("autofile",)),
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    assert world.notifications[-1]["title"] == "Deploy failed and rolled back"
    # The failed candidate must not have been recorded as the last good deploy.
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good != CANDIDATE


def test_repeated_failures_quarantine_the_sha(tmp_path):
    def failing_world():
        return FakeWorld(
            health_script=[
                _health(commit=HEAD),
                _health(commit=CANDIDATE, status="degraded"),
                _health(commit=CANDIDATE, status="degraded"),
                _health(commit=HEAD),
            ]
        )

    first = failing_world()
    assert make_runner(tmp_path, first).run() == dr.EXIT_ROLLED_BACK
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_attempt["attempts"] == 1
    assert CANDIDATE not in state.quarantined

    second = failing_world()
    assert make_runner(tmp_path, second).run() == dr.EXIT_ROLLED_BACK
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_attempt["attempts"] == 2
    assert CANDIDATE in state.quarantined

    third = failing_world()
    assert make_runner(tmp_path, third).run() == dr.EXIT_BLOCKED
    assert not any("systemctl --user stop" in command for command in _commands(third))


def test_rollback_failure_is_reported(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE, status="degraded"),
            _health(commit=CANDIDATE, status="degraded"),
            None,  # rollback verify never answers
            None,
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLBACK_FAILED

    assert world.notifications[-1]["title"] == "Deploy and rollback both failed"


def test_rollback_accepts_target_without_commit_field(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            None,
            None,
            {"status": "ok", "commit": None},
        ]
    )
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_ROLLED_BACK


# -- Lock and boundary -------------------------------------------------------


def test_lock_prevents_concurrent_run(tmp_path):
    lock_path = tmp_path / "deploy.lock"
    held = lock_path.open("a+")
    fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        world = FakeWorld(health_script=[_health(commit=HEAD)])
        runner = make_runner(tmp_path, world)
        assert runner.run() == dr.EXIT_BLOCKED
        assert world.calls == []
    finally:
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        held.close()


def test_runner_does_not_import_decafclaw():
    text = _SCRIPT.read_text(encoding="utf-8")
    import_line_re = re.compile(r"^\s*(?:import|from)\s+.*\bdecafclaw\b", re.MULTILINE)
    assert not import_line_re.search(text), "deploy_runner.py must not import the runtime package"


def test_state_round_trip(tmp_path):
    path = tmp_path / "state.json"
    state = dr.DeployState(
        last_good=HEAD,
        quarantined={CANDIDATE: {"at": "2026-01-01T00:00:00Z", "reason": "boom"}},
        last_attempt={"sha": CANDIDATE, "at": "2026-01-01T00:00:00Z", "attempts": 2},
    )
    state.save(path)
    loaded = dr.DeployState.load(path)
    assert loaded == state


@pytest.mark.parametrize("bad", ["not json", "[]", "null"])
def test_state_load_rejects_bad_input(tmp_path, bad):
    """A corrupt state file must fail safe, not silently reset quarantine."""
    path = tmp_path / "state.json"
    path.write_text(bad)
    with pytest.raises(dr.StateError):
        dr.DeployState.load(path)


# -- Poll policy (#1648) -----------------------------------------------------


def test_no_candidate_is_quiet(tmp_path):
    world = FakeWorld(candidate=HEAD)
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK

    assert not any("systemctl --user stop" in command for command in _commands(world))
    assert world.notifications == []


def test_corrupt_state_refuses_and_notifies(tmp_path):
    world = FakeWorld(health_script=[_health(commit=HEAD)])
    (tmp_path / "state.json").write_text("not json")
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_REFUSED

    assert not any("systemctl --user stop" in command for command in _commands(world))
    assert world.notifications[-1]["title"] == "Deploy state unreadable; refusing to deploy"
    assert world.notifications[-1]["priority"] == "high"


def test_defer_busy_skips_without_stopping(tmp_path):
    world = FakeWorld(health_script=[_health(commit=HEAD, busy=True)])
    runner = make_runner(tmp_path, world, defer_busy=True)

    assert runner.run() == dr.EXIT_OK

    assert not any("systemctl --user stop" in command for command in _commands(world))
    assert world.notifications == []
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.first_seen[CANDIDATE]


def test_deferral_cap_notifies_exactly_once(tmp_path):
    world = FakeWorld(health_script=[_health(commit=HEAD, busy=True)])
    runner = make_runner(tmp_path, world, defer_busy=True, deferral_cap_hours=6)

    assert runner.run() == dr.EXIT_OK
    state = dr.DeployState.load(tmp_path / "state.json")
    state.first_seen[CANDIDATE] = "2026-01-01T00:00:00Z"
    state.save(tmp_path / "state.json")

    assert runner.run() == dr.EXIT_OK
    assert len(world.notifications) == 1
    assert world.notifications[0]["title"] == "Deploy candidate is waiting"

    assert runner.run() == dr.EXIT_OK
    assert len(world.notifications) == 1


def test_deploy_attempt_clears_deferral_state(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),  # pre-deploy
            _health(commit=CANDIDATE),  # verify
        ]
    )
    (tmp_path / "state.json").write_text(json.dumps({"first_seen": {CANDIDATE: "2026-01-01T00:00:00Z"}}))
    runner = make_runner(tmp_path, world)

    assert runner.run() == dr.EXIT_OK

    state = dr.DeployState.load(tmp_path / "state.json")
    assert CANDIDATE not in state.first_seen
    assert CANDIDATE not in state.deferral_notified


def test_manual_action_notifies_once_and_blocks(tmp_path):
    changelog_content = (
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        "### ⚠️ Deployment Notes\n"
        "- Run db migration manually with `uv run scripts/migrate.py`\n\n"
        "### Added\n- New feature\n"
    )
    git_outputs = {
        ("git", "log", f"{HEAD}..{CANDIDATE}", "--format=%(trailers:key=Deploy-Action,valueonly=true)"): "manual\n",
        (
            "git",
            "log",
            f"{HEAD}..{CANDIDATE}",
            "--format=%(trailers:key=Deploy-Note,valueonly=true)",
        ): "Run db migration\n",
        ("git", "show", f"{CANDIDATE}:CHANGELOG.md"): changelog_content,
    }
    world = FakeWorld(git_outputs=git_outputs)
    runner = make_runner(tmp_path, world)

    # First run: blocked, sends high-priority notification with notes
    assert runner.run() == dr.EXIT_BLOCKED
    assert len(world.notifications) == 1
    notif = world.notifications[0]
    assert "Deploy blocked: manual action required" in notif["title"]
    assert notif["priority"] == "high"
    assert "Run db migration" in notif["body"]
    assert "- Run db migration manually with `uv run scripts/migrate.py`" in notif["body"]

    # Verify state saved
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.manual_notified[CANDIDATE]

    # Second run: blocked, does NOT send duplicate notification
    assert runner.run() == dr.EXIT_BLOCKED
    assert len(world.notifications) == 1


def test_manual_action_proceeds_with_ack_manual(tmp_path):
    git_outputs = {
        ("git", "log", f"{HEAD}..{CANDIDATE}", "--format=%(trailers:key=Deploy-Action,valueonly=true)"): "manual\n",
        (
            "git",
            "log",
            f"{HEAD}..{CANDIDATE}",
            "--format=%(trailers:key=Deploy-Note,valueonly=true)",
        ): "Run db migration\n",
    }
    world = FakeWorld(
        git_outputs=git_outputs,
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ],
    )
    runner = make_runner(tmp_path, world, ack_manual=True)

    assert runner.run() == dr.EXIT_OK
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE
    assert world.notifications[-1]["title"] == "Deploy succeeded"


# -- command watchdog -------------------------------------------------------


def test_command_watchdog_abandons_a_child_that_ignores_signals(monkeypatch, tmp_path):
    """The bound must work against a process that cannot be killed.

    This is the failure the watchdog exists for. A child wedged in a `hard` NFS
    mount sits in uninterruptible sleep: SIGTERM and even SIGKILL are deferred
    until the syscall returns. `subprocess.run(timeout=...)` would call kill()
    then wait(), and that wait() blocks forever -- presenting a bound that does
    not exist. Here the child traps SIGTERM and blocks; the runner must still
    return promptly with the timeout code.

    A plain `sleep` would not prove anything: it dies on SIGKILL, so even a naive
    implementation would appear to work.
    """
    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "1")

    script = tmp_path / "stubborn.py"
    script.write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: None)\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n"
    )

    started = time.monotonic()
    result = dr._run_command([sys.executable, str(script)])
    elapsed = time.monotonic() - started

    assert result.returncode == dr.COMMAND_TIMEOUT_EXIT
    assert "watchdog" in result.stderr
    # Comfortably below the child's own 120s sleep, and above the 1s bound.
    assert elapsed < 30, f"watchdog did not return promptly (took {elapsed:.1f}s)"


def test_command_watchdog_passes_through_a_normal_exit(monkeypatch):
    """A fast, successful command must be unaffected by the watchdog."""
    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "30")

    result = dr._run_command([sys.executable, "-c", "print('hello')"])

    assert result.returncode == 0
    assert result.stdout.strip() == "hello"


def test_command_watchdog_can_be_disabled(monkeypatch):
    """A zero or negative value means 'no watchdog', for an operator debugging."""
    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "0")
    assert dr._command_timeout() is None

    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "-5")
    assert dr._command_timeout() is None


def test_command_watchdog_ignores_garbage_and_keeps_the_default(monkeypatch):
    """A typo must not silently disable the bound."""
    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "fifteen")
    assert dr._command_timeout() == dr.DEFAULT_COMMAND_TIMEOUT_SEC


def test_default_command_watchdog_allows_a_full_backup():
    """16 GB at the measured ~25 MB/s is ~11 minutes; the default must clear it.

    A bound that kills real backups would turn healthy deploys into refusals,
    which is why this is asserted rather than left to whoever edits the number.
    """
    assert dr.DEFAULT_COMMAND_TIMEOUT_SEC >= 600


def test_backup_watchdog_refuses_instead_of_stopping_the_service(tmp_path):
    """A watchdog hit on the backup must be treated as a refusal, not a failure.

    The backup step runs before `systemctl stop`. If the backup directory is
    unreachable, deploying anyway would stop a healthy service with no recovery
    point, so the runner must bail out here.
    """

    class WatchdogWorld(FakeWorld):
        def run(self, cmd, cwd=None):
            self.calls.append(list(cmd))
            if cmd[:1] == ["backup.sh"]:
                return dr.CommandResult(dr.COMMAND_TIMEOUT_EXIT, "", "watchdog tripped")
            return super().run(cmd, cwd)

    world = WatchdogWorld(health_script=[_health(commit=HEAD)])
    runner = make_runner(tmp_path, world, backup_cmd=["backup.sh"])

    assert runner.run() == dr.EXIT_REFUSED

    commands = _commands(world)
    assert not any("systemctl --user stop" in command for command in commands)


# -- Deployment hooks (#1984) ------------------------------------------------


def write_manifest(tmp_path, data):
    path = tmp_path / "hooks.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


# -- load_hooks validation ---------------------------------------------------


def test_load_hooks_rejects_a_missing_file(tmp_path):
    with pytest.raises(dr.HookManifestError, match="not found"):
        dr.load_hooks(tmp_path / "nope.json")


def test_load_hooks_rejects_a_non_object(tmp_path):
    path = tmp_path / "hooks.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(dr.HookManifestError, match="not a JSON object"):
        dr.load_hooks(path)


def test_load_hooks_rejects_unknown_top_level_key(tmp_path):
    path = write_manifest(tmp_path, {"hooks": [{"when": "pre-start", "command": "x"}]})
    with pytest.raises(dr.HookManifestError, match="unknown top-level key"):
        dr.load_hooks(path)


def test_load_hooks_requires_a_command(tmp_path):
    path = write_manifest(tmp_path, {"pre_start": [{"when": "pre-start"}]})
    with pytest.raises(dr.HookManifestError, match="declares no command"):
        dr.load_hooks(path)


def test_load_hooks_requires_a_declared_when(tmp_path):
    path = write_manifest(tmp_path, {"pre_start": [{"command": "x"}]})
    with pytest.raises(dr.HookManifestError, match="declares no 'when' slot"):
        dr.load_hooks(path)


def test_load_hooks_rejects_a_wrong_slot_declaration(tmp_path):
    """A post-start hook listed under pre_start is rejected, not relocated."""
    path = write_manifest(
        tmp_path,
        {"pre_start": [{"when": "post-start", "command": "reindex"}]},
    )
    with pytest.raises(dr.HookManifestError, match="must sit in the slot matching its declared kind"):
        dr.load_hooks(path)


def test_load_hooks_preserves_order_and_defaults_name(tmp_path):
    path = write_manifest(
        tmp_path,
        {
            "pre_start": [
                {"when": "pre-start", "command": "first"},
                {"name": "second", "when": "pre-start", "command": "second"},
            ],
            "post_start": [{"name": "warm", "when": "post-start", "command": "warm-cache"}],
        },
    )
    pre_start, post_start = dr.load_hooks(path)
    # name defaults to the command when not declared.
    assert [hook.name for hook in pre_start] == ["first", "second"]
    assert [hook.command for hook in pre_start] == ["first", "second"]
    assert [hook.name for hook in post_start] == ["warm"]


# -- Pre-start hooks ---------------------------------------------------------


def test_pre_start_hook_success_updates_last_good(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    manifest = write_manifest(
        tmp_path,
        {"pre_start": [{"name": "migrate", "when": "pre-start", "command": "uv run scripts/migrate_vault_root.py"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE
    commands = _commands(world)
    # The hook ran between `uv sync` and the service start.
    assert "uv run scripts/migrate_vault_root.py" in commands
    assert commands.index("uv run scripts/migrate_vault_root.py") < commands.index(
        "systemctl --user start --no-block decafclaw"
    )


def test_pre_start_hook_failure_rolls_back_and_does_not_start(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),  # pre-deploy
            _health(commit=HEAD),  # rollback verify
        ],
        fail_prefixes=[["migrate.sh"]],
    )
    manifest = write_manifest(
        tmp_path,
        {"pre_start": [{"name": "migrate", "when": "pre-start", "command": "migrate.sh"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    commands = _commands(world)
    assert "migrate.sh" in commands
    # The candidate was never started; only the rollback restarts the service.
    assert commands.count("systemctl --user start --no-block decafclaw") == 1
    assert f"git reset --hard {HEAD}" in commands
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good != CANDIDATE
    assert world.notifications[-1]["priority"] == "high"


def test_pre_start_hooks_run_in_declared_order(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    manifest = write_manifest(
        tmp_path,
        {
            "pre_start": [
                {"name": "one", "when": "pre-start", "command": "hook-one"},
                {"name": "two", "when": "pre-start", "command": "hook-two"},
            ]
        },
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    commands = _commands(world)
    assert commands.index("hook-one") < commands.index("hook-two")


def test_first_failing_hook_stops_the_rest(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=HEAD),  # rollback verify
        ],
        fail_prefixes=[["hook-one"]],
    )
    manifest = write_manifest(
        tmp_path,
        {
            "pre_start": [
                {"name": "one", "when": "pre-start", "command": "hook-one"},
                {"name": "two", "when": "pre-start", "command": "hook-two"},
            ]
        },
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_ROLLED_BACK

    commands = _commands(world)
    assert "hook-one" in commands
    assert "hook-two" not in commands


# -- Post-start hooks --------------------------------------------------------


def test_post_start_hook_failure_does_not_roll_back(tmp_path):
    """The service is already healthy, so a post-start failure must not rollback."""
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ],
        fail_prefixes=[["reindex.sh"]],
    )
    manifest = write_manifest(
        tmp_path,
        {"post_start": [{"name": "reindex", "when": "post-start", "command": "reindex.sh"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    commands = _commands(world)
    # The service was started and left running; no rollback happened.
    assert "systemctl --user start --no-block decafclaw" in commands
    assert "reindex.sh" in commands
    assert not any("git reset --hard" in command for command in commands)
    state = dr.DeployState.load(tmp_path / "state.json")
    # last_good is not updated for this attempt.
    assert state.last_good == ""
    assert state.last_attempt is not None
    # The failure is reported.
    assert world.notifications[-1]["priority"] == "high"
    assert "post-start hook" in world.notifications[-1]["title"]


def test_post_start_hook_success_updates_last_good(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    manifest = write_manifest(
        tmp_path,
        {"post_start": [{"name": "reindex", "when": "post-start", "command": "reindex.sh"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE
    commands = _commands(world)
    # The post-start hook ran after the service was started and verified.
    assert commands.index("reindex.sh") > commands.index("systemctl --user start --no-block decafclaw")


# -- Manifest rejection before any deploy step -------------------------------


def test_wrong_slot_hook_is_rejected_before_any_deploy_step(tmp_path):
    world = FakeWorld(health_script=[_health(commit=HEAD)])
    manifest = write_manifest(
        tmp_path,
        {"pre_start": [{"name": "smoke", "when": "post-start", "command": "smoke.sh"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_USAGE

    # Nothing ran: no fetch, no stop, no start, no hook.
    assert world.calls == []
    assert not any("systemctl --user stop" in command for command in _commands(world))


# -- No hooks declared: behaviour unchanged ----------------------------------


def test_empty_hook_manifest_changes_nothing(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    manifest = write_manifest(tmp_path, {"pre_start": [], "post_start": []})
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good == CANDIDATE
    commands = _commands(world)
    assert "systemctl --user stop decafclaw" in commands
    assert f"git merge --ff-only {CANDIDATE}" in commands
    assert "uv sync" in commands
    assert "systemctl --user start --no-block decafclaw" in commands
    assert world.notifications[-1]["title"] == "Deploy succeeded"


# -- Watchdog applies to hooks ------------------------------------------------


def test_hook_outliving_watchdog_is_abandoned_with_124(monkeypatch, tmp_path):
    """A hook wedged past the watchdog is abandoned, not waited on.

    The hook must run through the same watchdog path as every other child
    command, so a process stuck in a hard NFS mount is abandoned with 124
    instead of holding the deploy lock forever.
    """
    monkeypatch.setenv("DECAFCLAW_DEPLOY_COMMAND_TIMEOUT", "1")

    script = tmp_path / "wedged.py"
    script.write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: None)\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n"
    )

    class WatchdogHookWorld(FakeWorld):
        def run(self, cmd, cwd=None):
            # The hook command runs through the real watchdog path.
            if any("wedged.py" in str(part) for part in cmd):
                return dr._run_command(cmd)
            return super().run(cmd, cwd)

    world = WatchdogHookWorld(
        health_script=[
            _health(commit=HEAD),  # pre-deploy
            _health(commit=HEAD),  # rollback verify
        ]
    )
    manifest = write_manifest(
        tmp_path,
        {"pre_start": [{"name": "wedged", "when": "pre-start", "command": f"{sys.executable} {script} wedge-marker"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    started = time.monotonic()
    result = runner.run()
    elapsed = time.monotonic() - started

    # The wedged hook was abandoned (124) and treated as a failure, so the
    # deploy rolled back instead of blocking on the child.
    assert result == dr.EXIT_ROLLED_BACK
    assert elapsed < 30, f"the wedged hook blocked the deploy (took {elapsed:.1f}s)"
    assert "(exit 124)" in world.notifications[-1]["body"]
    assert "watchdog" in world.notifications[-1]["body"]


def test_cli_exposes_hooks_manifest():
    args = dr._parse_args(["--hooks-manifest", "/etc/decafclaw/hooks.json"])
    assert args.hooks_manifest == "/etc/decafclaw/hooks.json"
    assert dr._parse_args([]).hooks_manifest is None


# -- Deploy-watch hook placeholders (#2334) --------------------------------------


def test_load_hooks_rejects_an_unknown_placeholder(tmp_path):
    path = write_manifest(
        tmp_path,
        {"post_start": [{"name": "watch", "when": "post-start", "command": "watch.sh --sha {{commit}}"}]},
    )
    with pytest.raises(dr.HookManifestError):
        dr.load_hooks(path)


def test_load_hooks_accepts_the_known_placeholders(tmp_path):
    path = write_manifest(
        tmp_path,
        {
            "post_start": [
                {
                    "name": "watch",
                    "when": "post-start",
                    "command": "deploy_watch.py --prev {{prev_sha}} --new {{new_sha}} --at {{deployed_at}}",
                }
            ]
        },
    )
    _pre, post = dr.load_hooks(path)
    assert len(post) == 1


def test_post_start_hook_placeholders_substitute_deploy_facts(tmp_path):
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ]
    )
    manifest = write_manifest(
        tmp_path,
        {
            "post_start": [
                {
                    "name": "watch",
                    "when": "post-start",
                    "command": "deploy_watch.py --prev {{prev_sha}} --new {{new_sha}} --at {{deployed_at}} --delay 240",
                }
            ]
        },
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    hook_cmds = [c for c in _commands(world) if c.startswith("deploy_watch.py")]
    assert len(hook_cmds) == 1
    hook_cmd = hook_cmds[0]
    # prev_sha is the pre-deploy last_good/HEAD; new_sha is the candidate.
    assert f"--prev {HEAD}" in hook_cmd
    assert f"--new {CANDIDATE}" in hook_cmd
    # deployed_at is an ISO timestamp, substituted rather than left literal.
    assert "{{" not in hook_cmd
    assert "--at 2" in hook_cmd


def test_deploy_watch_helper_failure_is_recorded_not_rolled_back(tmp_path):
    """A failing watch helper after a healthy start must not roll back."""
    world = FakeWorld(
        health_script=[
            _health(commit=HEAD),
            _health(commit=CANDIDATE),
        ],
        fail_prefixes=[["deploy_watch.py"]],
    )
    manifest = write_manifest(
        tmp_path,
        {"post_start": [{"name": "watch", "when": "post-start", "command": "deploy_watch.py --new {{new_sha}}"}]},
    )
    runner = make_runner(tmp_path, world, hooks_manifest=manifest)

    assert runner.run() == dr.EXIT_OK

    commands = _commands(world)
    assert not any(c.startswith("git reset --hard") for c in commands)
    assert world.notifications and world.notifications[-1]["priority"] == "high"
    state = dr.DeployState.load(tmp_path / "state.json")
    assert state.last_good != CANDIDATE
