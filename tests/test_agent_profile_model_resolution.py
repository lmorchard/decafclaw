"""Profile model preference resolution and stale-pin diagnostics (#2489).

Both the delegation path (``tools/delegate._resolve_child_model``) and the
standalone workbench path (``tools/session_tools._resolve_specialist_model``)
resolve a profile's ordered ``model`` preferences against
``config.model_configs``. Historically each carried its own copy of the same
loop and neither said anything when the list matched nothing — so a bundled
profile pinning an instance-specific key silently inherited the caller's
model, and the "specialists run cheap on local models" premise was quietly
false.

These tests pin the shared resolver's contract:

- an explicit ``model=`` still wins;
- ``inherit`` selects the caller's model;
- the first configured preference wins;
- a preference list that matches nothing **still falls back** to the caller's
  model (never hard-fails a child) but **logs one warning** naming the profile
  and the candidates it tried;
- no warning fires when there were no preferences, or when one resolved.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from decafclaw.agents import AgentProfile, resolve_profile_model
from decafclaw.config_types import ModelConfig


def _profile(name: str = "worker", model=None) -> AgentProfile:
    return AgentProfile(
        name=name,
        description="test profile",
        location=Path("/tmp") / f"{name}.md",
        body="body",
        model=model if model is not None else "",
    )


@pytest.fixture
def model_configs(config):
    config.model_configs = {
        "fast-local": ModelConfig(provider="p", model="m"),
        "vertex-gemini-flash": ModelConfig(provider="v", model="g"),
    }
    return config


def test_explicit_model_wins_over_preferences(model_configs):
    resolved = resolve_profile_model(
        model_configs,
        _profile(model=["fast-local"]),
        caller_model="caller-model",
        explicit="explicit-model",
    )

    assert resolved == "explicit-model"


def test_inherit_selects_caller_model(model_configs):
    resolved = resolve_profile_model(
        model_configs,
        _profile(model="inherit"),
        caller_model="caller-model",
    )

    assert resolved == "caller-model"


def test_first_configured_preference_wins(model_configs):
    resolved = resolve_profile_model(
        model_configs,
        _profile(model=["not-configured", "vertex-gemini-flash", "fast-local"]),
        caller_model="caller-model",
    )

    assert resolved == "vertex-gemini-flash"


def test_no_preferences_is_silent(model_configs, caplog):
    """A profile that declares no model is a normal case, not a diagnostic."""
    with caplog.at_level(logging.WARNING):
        resolved = resolve_profile_model(
            model_configs,
            _profile(model=[]),
            caller_model="caller-model",
        )

    assert resolved == "caller-model"
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_resolved_preference_is_silent(model_configs, caplog):
    with caplog.at_level(logging.WARNING):
        resolve_profile_model(
            model_configs,
            _profile(model=["fast-local"]),
            caller_model="caller-model",
        )

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_stale_preferences_warn_and_still_fall_back(model_configs, caplog):
    """A stale pin must not hard-fail the child, but must not be invisible either."""
    with caplog.at_level(logging.WARNING):
        resolved = resolve_profile_model(
            model_configs,
            _profile(name="decafclaw-dev", model=["qwen4-35b-a3b-256k", "gemini-flash"]),
            caller_model="caller-model",
        )

    assert resolved == "caller-model"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    # Names the profile so a fleet with many profiles can be triaged.
    assert "decafclaw-dev" in message
    # Names every candidate it tried, so the fix is a copy-paste of real keys.
    assert "qwen4-35b-a3b-256k" in message
    assert "gemini-flash" in message
    # Points at the configured keys that *would* have matched, at least by count.
    assert "fast-local" in message or "vertex-gemini-flash" in message


def test_no_profile_is_silent(model_configs, caplog):
    """A generic child (no profile) has nothing to diagnose."""
    with caplog.at_level(logging.WARNING):
        resolved = resolve_profile_model(
            model_configs,
            None,
            caller_model="caller-model",
        )

    assert resolved == "caller-model"
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
