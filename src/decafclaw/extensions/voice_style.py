"""Voice reply style extension (#1284).

Injects spoken-reply guidance as an always-loaded ``system`` section in the
``HEAD`` slot when the conversation's ``reply_style`` preference is
``"voice"`` (set externally via the web ``set_reply_style`` WebSocket
message, restored onto ``ctx`` each turn). The guidance shapes what the
model emits for voice clients: concise 1–3 sentence replies, no
visual-only markdown ceremony, and a short spoken preamble before slow or
multi-step tool calls so silence is covered.

Modelled on ``vault_guide.py``: HEAD contributions are not archived, the
same prefix replays each turn (#1117), and the hook fails open — a raising
guidance path yields no contribution instead of breaking the turn. The
inherited ``INTERACTIVE_ONLY_MODES`` default keeps unattended / scheduled /
child / specialist turns clean.
"""

from __future__ import annotations

import logging
from typing import Any

from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.prompts import wrap_xml
from decafclaw.util import estimate_tokens

from . import BaseExtension, ContextContribution, ContextSlot, register_extension_type

log = logging.getLogger(__name__)

# Module constant on purpose: user-defined guidance profiles are out of
# scope (#1284), and the text must stay stable for prompt-cache prefixes.
GUIDANCE = (
    "This conversation is being spoken aloud by a voice client. "
    "Reply in 1-3 short, natural sentences by default. "
    "Do not use headings, tables, bullet lists, code fences, or diffs unless explicitly asked for. "
    'Before a slow or multi-step tool call, speak one short clause ("Let me check that...") '
    "so the user hears progress instead of silence. "
    "Use plain prose for anything spoken; no markdown formatting."
)


class VoiceStyleExtension(BaseExtension):
    """Inject voice-reply guidance as a HEAD system message for voice turns."""

    def __init__(self, options: dict[str, Any], config: Any):
        super().__init__(name="voice_style")
        self.options = options or {}
        self.config = config

    def enable(self, bus: EventBus) -> list[str]:
        self.disable(bus)
        self.subscription_ids = [bus.subscribe(TurnLifecycle.PRE_COMPOSE, self.pre_compose_hook)]
        return self.subscription_ids

    async def pre_compose_hook(self, ctx: Any, user_message: str = "", history: list | None = None):
        try:
            return self._contribute(ctx)
        except Exception:
            log.warning("Voice style injection failed", exc_info=True)
            return None

    def _contribute(self, ctx: Any):
        from decafclaw.context_types import SourceEntry

        if ctx.reply_style != "voice":
            return None
        if not self.is_enabled_for_turn(ctx):
            return None

        text = wrap_xml("voice_style", GUIDANCE)
        return ContextContribution(
            slot=ContextSlot.HEAD,
            messages=[{"role": "system", "content": text}],
            source_entry=SourceEntry(
                source="voice_style",
                tokens_estimated=estimate_tokens(text),
                items_included=1,
            ),
        )


register_extension_type("voice_style", VoiceStyleExtension, default_enabled=True)
