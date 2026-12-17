"""Keep scavenger tests away from the operator's real configuration state."""

import os

import pytest

from contrib.skills.scavenger import checkpoints as checkpoints_mod
from contrib.skills.scavenger import scavenger as sc


def _file_constants(module):
    """Return absolute ``*_FILE`` module constants that point at operator state."""
    return {
        name: value
        for name, value in vars(module).items()
        if name.endswith("_FILE") and isinstance(value, str) and os.path.isabs(value)
    }


def host_state_files():
    """Return the scavenger engine's operator-state file constants."""
    return _file_constants(sc)


@pytest.fixture(autouse=True)
def isolate_host_state(tmp_path, monkeypatch):
    for module, prefix in ((sc, ""), (checkpoints_mod, "checkpoints_")):
        for name in _file_constants(module):
            monkeypatch.setattr(module, name, str(tmp_path / f"{prefix}{name.lower()}.json"))
    return host_state_files()
