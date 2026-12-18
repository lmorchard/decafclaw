"""Guards for the state.jsonl producer.

The channel exists so an observer can hold expectations about what the daemon
is doing *right now* instead of inferring it from side effects. These tests
exercise the failure paths, not the happy one: a producer that only works when
everything is fine is the same class of defect the watchdog kept suffering.

See docs/specs/state-jsonl.md.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from decafclaw import state


@pytest.fixture(autouse=True)
def scratch_state(tmp_path, monkeypatch):
    """Every test writes to a scratch file, never the operator's real state.

    Writing production state from a test is an evidenced mistake in this
    project — it happened twice with the watchdog's evidence directory.
    """
    path = tmp_path / "state.jsonl"
    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(path))
    monkeypatch.setattr(state, "_stopping_at", None)
    monkeypatch.setattr(state, "_process_started", None)
    return path


def read_records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_full_lifecycle_writes_a_parseable_sequence(scratch_state):
    """The five claims in order, each a complete JSON object on its own line —
    the contract the watchdog reads."""
    state.mark_process_start()
    state.announce("starting")
    state.announce_ready()
    state.announce("stopping", reason="SIGTERM")
    state.announce_exiting(stopping_at=state.stopping_at())
    state.announce("exited")

    records = read_records(scratch_state)
    assert [r["state"] for r in records] == ["starting", "ready", "stopping", "exiting", "exited"]
    for record in records:
        assert isinstance(record["t"], float)
        assert isinstance(record["pid"], int)


def test_ready_reports_startup_duration(scratch_state):
    """`startup_s` is the source of the startup deadline, so it must be a real
    measurement rather than a placeholder."""
    state.mark_process_start()
    state.announce("starting")
    time.sleep(0.05)
    state.announce_ready()

    ready = [r for r in read_records(scratch_state) if r["state"] == "ready"][0]
    assert ready["startup_s"] >= 0.04, "startup_s looks like a placeholder, not a measurement"


def test_ready_carries_extra_fields(scratch_state):
    """The ready announcement accepts keyword fields (#2656): the daemon reports
    its effective run mode without a second sidecar."""
    state.mark_process_start()
    state.announce_ready(run_mode="supervised")

    ready = [r for r in read_records(scratch_state) if r["state"] == "ready"][0]
    assert ready["run_mode"] == "supervised"
    assert ready["startup_s"] >= 0  # startup_s still present


def test_ready_without_process_start_still_carries_fields(scratch_state):
    """Even without a marked start, extra fields land in the ready record."""
    state.announce_ready(run_mode="manual")

    ready = [r for r in read_records(scratch_state) if r["state"] == "ready"][0]
    assert ready["run_mode"] == "manual"
    assert "startup_s" not in ready


def test_exiting_reports_stop_duration(scratch_state):
    """`stop_s` is what answers 'how long did draining take' — the number the
    stuck-handler incident lacked."""
    state.announce("stopping", reason="SIGTERM")
    time.sleep(0.05)
    stop_s = state.announce_exiting(stopping_at=state.stopping_at())

    assert stop_s is not None and stop_s >= 0.04
    exiting = [r for r in read_records(scratch_state) if r["state"] == "exiting"][0]
    assert exiting["stop_s"] == stop_s


def test_exiting_without_a_stopping_claim_still_announces(scratch_state):
    """Teardown can begin without a signal (crash, direct call). The claim must
    still be written, with `stop_s` null rather than absent."""
    state.announce_exiting(stopping_at=None)
    exiting = read_records(scratch_state)[0]
    assert exiting["state"] == "exiting"
    assert exiting["stop_s"] is None


def test_unwritable_path_does_not_raise(tmp_path, monkeypatch):
    """Fail-open, deliberately: a state file that cannot be written is worth a
    log line, not a failed startup or a crash mid-teardown.

    This is the property that keeps the channel from becoming a new outage
    source, so it is asserted rather than assumed.
    """
    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(tmp_path / "nope" / "state.jsonl"))

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(state.Path, "mkdir", boom)
    state.announce("starting")  # must not raise


def test_rotation_caps_the_file(scratch_state, monkeypatch):
    """The cap is 1 MB; on exceed the file rotates to `.1` rather than growing
    without bound."""
    monkeypatch.setattr(state, "MAX_BYTES", 200)
    for _ in range(20):
        state.announce("ready")

    assert scratch_state.exists(), "primary file must survive rotation"
    rotated = scratch_state.with_suffix(".jsonl.1")
    assert rotated.exists(), "rotation did not produce the .1 archive"


def test_default_path_honours_override(monkeypatch, tmp_path):
    monkeypatch.setenv("DECAFCLAW_STATE_FILE", str(tmp_path / "custom.jsonl"))
    assert state.default_path() == tmp_path / "custom.jsonl"


def test_default_path_uses_xdg_state_home(monkeypatch, tmp_path):
    monkeypatch.delenv("DECAFCLAW_STATE_FILE", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert state.default_path() == tmp_path / "decafclaw" / "state.jsonl"
