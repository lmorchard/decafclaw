"""Config-gate stub for ambient connection embers (#2153).

Embers are driven by browser tab fingerprints arriving over HTTP
(``POST /api/browser/tab`` in :mod:`decafclaw.web.browser_routes`), not by
turn lifecycle events, so this extension subscribes to nothing. Registering
the type keeps ``config.extensions.ember_observer`` entries from warning as
unknown at startup and gives embers the same opt-in config surface as
``aside_observer``: no entry means embers stay dark. The matching logic
lives in :mod:`decafclaw.embers`; this class exists so the config entry is
a first-class, recognized extension.
"""

from typing import Any

from decafclaw.events import EventBus
from decafclaw.extensions import BaseExtension, register_extension_type


class EmberObserverExtension(BaseExtension):
    """Marker extension: the ``extensions.ember_observer`` config entry is the switch."""

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="ember_observer")
        self.options = options or {}
        self.config = config

    def enable(self, bus: EventBus) -> list[str]:
        # No lifecycle hooks: embers are fingerprint-driven, not turn-driven.
        return []


register_extension_type("ember_observer", EmberObserverExtension)
