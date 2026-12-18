"""Shared test fixtures."""

from pathlib import Path

import pytest

from decafclaw.config import Config
from decafclaw.config_types import AgentConfig, ReflectionConfig
from decafclaw.context import Context
from decafclaw.events import EventBus

# Shared Playwright browser machinery (shared Chromium process, request-recording
# server fixture, seed helpers) so browser scenario modules need not redefine it
# (#2514 extraction from the ratcheted tests/test_web_browser_scenarios.py).
pytest_plugins = ["tests.browser_support"]


@pytest.fixture(autouse=True)
def _reset_tool_circuit_breakers():
    """Isolate the per-tool circuit breaker registry (issue #325) between tests.

    ``decafclaw.circuit_breaker`` keeps failure counts in a module-level,
    conversation-keyed registry so they survive across turns of a live
    conversation. Tests share the ``ctx`` fixture's conversation key, so
    without this reset a failing/timing-out tool in one test could accumulate
    counts and trip the breaker inside an unrelated test. No-op for tests that
    never execute a tool.
    """
    from decafclaw.circuit_breaker import clear_breakers

    clear_breakers()
    yield
    clear_breakers()


@pytest.fixture
def tmp_data(tmp_path):
    """Provides a temporary data directory."""
    return tmp_path


@pytest.fixture
def config(tmp_data):
    """Provides a Config pointing at temporary directories."""
    return Config(
        agent=AgentConfig(
            data_home=str(tmp_data),
            id="test-agent",
            user_id="testuser",
        ),
        reflection=ReflectionConfig(enabled=False),
    )


@pytest.fixture
def ctx(config):
    """Provides a Context with config and event bus."""
    from decafclaw.extensions import (
        ensure_builtin_extension_types,
        get_default_enabled_extension_types,
        get_extension_type,
    )
    from decafclaw.skills import discover_skills

    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "test-conv"
    context.channel_id = "test-channel"
    context.user_id = "testuser"
    context.config.discovered_skills = discover_skills(config)
    # Mirror runtime seeding: default-enabled core extensions run on every
    # conversation. `load_config` seeds these entries in production; the test
    # Config is built directly, so register and enable the defaults here.
    from decafclaw.extensions import ExtensionManager

    ensure_builtin_extension_types()
    manager = ExtensionManager(bus, config)
    for name in get_default_enabled_extension_types():
        factory = get_extension_type(name)
        assert factory is not None
        manager.register(name, factory({}, config))
        manager.enable(name)
    context.extension_manager = manager
    return context


@pytest.fixture
def refl_ctx(ctx):
    """``ctx`` with the reflection extension explicitly mounted.

    #2580 retired reflection from the default-enabled seed set, so ``ctx``
    no longer mounts it. Tests that exercise the judge path opt in here,
    mirroring an ``extensions.reflection`` config entry; whether the judge
    runs per turn is still decided by ``reflection.enabled`` (the ``config``
    fixture leaves it disabled).
    """
    from decafclaw.extensions.reflection import ReflectionExtension

    ext = ReflectionExtension({}, ctx.config)
    ctx.extension_manager.register("reflection", ext)
    ctx.extension_manager.enable("reflection")
    return ctx


@pytest.fixture(autouse=True)
def mock_embed_text(monkeypatch, config):
    """Globally mock embed_text to prevent real network calls and return a dummy vector."""
    from unittest.mock import AsyncMock

    dimensions = getattr(getattr(config, "embedding", None), "dimensions", 768)
    dummy_vec = [0.0] * dimensions
    mock_embed = AsyncMock(return_value=dummy_vec)
    monkeypatch.setattr("decafclaw.embeddings.embed_text", mock_embed)
    monkeypatch.setattr("decafclaw.llm.embed_text", mock_embed)
    monkeypatch.setattr("decafclaw.memory_context.embed_text", mock_embed)
    return mock_embed
