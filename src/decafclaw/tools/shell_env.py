"""Child-process environment policy for the shell and background tools (#2849).

A child that inherits DecafClaw's own ``VIRTUAL_ENV`` makes ``uv`` warn about a
"current Python environment" that is not the project's, and can resolve packages
or binaries from the daemon's venv instead of the project's. The child should
see the workspace's environment, not the daemon's.
"""

import os
import sys
from pathlib import Path


def runtime_venv_prefix() -> Path | None:
    """Return the interpreter's own virtualenv root, or None outside a venv.

    ``sys.prefix`` differs from ``sys.base_prefix`` exactly when the running
    interpreter lives in a virtualenv — which is how DecafClaw itself is
    deployed. That path is the one a child must not inherit.
    """
    prefix = Path(sys.prefix)
    if prefix == Path(sys.base_prefix):
        return None
    return prefix


def sanitize_runtime_env(env) -> dict[str, str]:
    """Strip DecafClaw's own virtualenv from an inherited environment.

    Removes ``VIRTUAL_ENV`` and ``PYTHONHOME`` when they point at the runtime
    venv, and the runtime venv's ``bin`` directory from ``PATH``. Anything that
    points elsewhere is left alone: a user may legitimately target another
    environment, and only the daemon's own venv is ours to hide.

    Callers that have their own explicit overrides must apply them AFTER this,
    so an explicit ``VIRTUAL_ENV`` still wins.
    """
    cleaned = dict(env)
    prefix = runtime_venv_prefix()
    if prefix is None:
        return cleaned

    for key in ("VIRTUAL_ENV", "PYTHONHOME"):
        raw = cleaned.get(key)
        if not raw:
            continue
        try:
            same = Path(raw).resolve() == prefix.resolve()
        except OSError:
            same = False
        if same:
            cleaned.pop(key, None)

    path = cleaned.get("PATH")
    if path:
        venv_bin = prefix / "bin"
        kept = []
        for entry in path.split(os.pathsep):
            if not entry:
                continue
            try:
                if Path(entry).resolve() == venv_bin.resolve():
                    continue
            except OSError:
                pass
            kept.append(entry)
        cleaned["PATH"] = os.pathsep.join(kept)

    return cleaned


def shell_child_env(workspace) -> dict[str, str]:
    """Build the environment for a spawned shell command.

    Sanitized inherited variables plus the explicit workspace path, so skill
    scripts place state where the runtime expects it instead of guessing from
    ``$0``.
    """
    env = sanitize_runtime_env(os.environ)
    if workspace is not None:
        env["DECAFCLAW_WORKSPACE"] = str(workspace)
    return env
