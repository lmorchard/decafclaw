"""Environment for commands the runtime spawns on the user's behalf (#2849).

Everything the daemon launches through the shell tools inherits its own
process environment. That is usually what a user wants, but a virtualenv is
not: when DecafClaw runs from its own ``.venv``, ``VIRTUAL_ENV`` follows every
command into the workspace, and project tooling then believes the runtime's
environment is the active one. ``uv run`` in a workspace project warns on
every invocation that the active environment does not match the project's
``.venv``, and a command that trusts the active environment can import the
runtime's packages instead of the project's dependencies.

``PATH`` is deliberately left alone. It is how the command finds its
interpreter and its tools; dropping the runtime's ``bin`` would break skills
that shell out to ``python`` expecting the one they run under, and the
mismatch this module exists for is driven by ``VIRTUAL_ENV``, not ``PATH``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

#: Variables a virtualenv's activate script sets. ``VIRTUAL_ENV_PROMPT`` only
#: changes the shell prompt, but it is equally meaningless in a child that is
#: not running inside that virtualenv.
RUNTIME_VENV_VARS: tuple[str, ...] = ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")


def child_environ(
    overrides: Mapping[str, str] | None = None,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return a subprocess environment without the runtime's virtualenv markers.

    ``base`` defaults to ``os.environ``. ``overrides`` are applied last, so a
    caller that deliberately sets ``VIRTUAL_ENV`` to a workspace project's own
    environment keeps it; only an inherited value is dropped.
    """
    env = dict(os.environ if base is None else base)
    for name in RUNTIME_VENV_VARS:
        env.pop(name, None)
    if overrides:
        env.update(overrides)
    return env
