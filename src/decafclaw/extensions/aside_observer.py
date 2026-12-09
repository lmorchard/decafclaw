"""Out-of-band aside observer extension (#2150, the "Reverse BTW" channel).

Mirroring :mod:`decafclaw.extensions.improvement_scout`, an
:class:`AsideObserverExtension` subscribes to ``ON_TURN_SETTLE`` and runs
unawaited and out-of-band *after* a turn completes. A settled turn is first
screened by cheap regex heuristics (a quoted concept, a metaphor, or a
brief ambiguity); only a turn that matches reaches the evaluator model,
which decides between ``{"skip": true}`` and a structured
``{"topic", "prompt"}`` aside.

When an aside clears the governors it is appended to ``workspace/asides.jsonl``
(see :mod:`decafclaw.asides`) and published on the event bus as
``aside_created`` so the web UI can render its margin tray. The extension
never writes to the conversation: it does not append messages, mutate the
transcript, or touch the JSONL archive. Every failure path is logged and
swallowed so a broken evaluator cannot disturb a settled turn.

Strict governors (acceptance criterion 5): at most one aside per
``min_interval_seconds`` (default 30 minutes) and ``max_per_day`` per rolling
day (default 3), a manual snooze shared with the REST API, and suppression
while a high-tempo tool run is in flight (a settled transcript whose tool
messages exceed ``max_tool_messages`` is ignored).
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from decafclaw import asides, llm
from decafclaw.events import EventBus, TurnLifecycle
from decafclaw.extensions import BaseExtension, register_extension_type
from decafclaw.model_catalog import effective_default_model

log = logging.getLogger(__name__)

_DEFAULT_MIN_INTERVAL_SECONDS = 1800.0
_DEFAULT_MAX_PER_DAY = 3
_DEFAULT_MAX_TRANSCRIPT_CHARS = 12000
_DEFAULT_MAX_TOOL_MESSAGES = 8

# Cheap pre-screen: only these shapes reach the evaluator model, so the vast
# majority of turns cost zero LLM calls and zero asides.
_TRIGGER_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # A quoted or coined concept, e.g. "stochastic foraging".
    ("concept", re.compile(r"[\"“]([^\"”\n]{3,48})[\"”]")),
    # A metaphor linking the task to something else.
    ("metaphor", re.compile(r"\b(?:kind of like|sort of like|reminds me of|in the same way as)\b", re.IGNORECASE)),
    # A brief ambiguity the user did not expect to be stopped for.
    ("ambiguity", re.compile(r"\b(?:not sure|unclear|ambiguous|which one|either .{1,40} or)\b", re.IGNORECASE)),
)

_SYSTEM_PROMPT = """You are an out-of-band aside observer for DecafClaw, an AI agent runtime.
You inspect one settled conversation turn and decide whether the user deserves a brief,
non-intrusive observation ("an aside") after the fact. Good aside triggers:
- An idiosyncratic proper-name concept or recurring metaphor mentioned without a vault page
  (e.g. "stochastic foraging", "pen plotter on a CRT") that is worth capturing.
- An intriguing rhyme with a past project or idea that is tangential to the immediate task.
- A brief ambiguity that did not warrant stopping the turn, worth clarifying when the user
  has a moment.

Return ONLY one JSON object, with no prose and no markdown fence:
{
  "topic": "the short concept or question name",
  "prompt": "one or two sentences of the aside itself, addressed to the user"
}

If the turn has no high-leverage trigger (the vast majority of turns), return {"skip": true} instead.
Never invent urgency; an aside is a tap on the shoulder, not an interruption."""


class _Unparseable:
    """Marker type for unusable model output, distinct from a model decline."""


_UNPARSEABLE = _Unparseable()


@dataclass
class _Trigger:
    kind: str
    snippet: str


def _text_of(content: Any) -> str:
    """Flatten message content to text for heuristic and prompt use."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _snippet(text: str, limit: int = 200) -> str:
    compact = re.sub(r"\s+", " ", text.strip())
    return compact[:limit]


def _detect_trigger(transcript: list[dict[str, Any]]) -> _Trigger | None:
    """Return the first aside-shaped trigger in user or assistant text."""
    for message in transcript:
        if not isinstance(message, dict):
            continue
        if message.get("role") not in ("user", "assistant"):
            continue
        text = _text_of(message.get("content"))
        if not text:
            continue
        for kind, pattern in _TRIGGER_RES:
            match = pattern.search(text)
            if match:
                snippet = match.group(1) if match.groups() else match.group(0)
                return _Trigger(kind=kind, snippet=_snippet(snippet))
    return None


def _count_tool_messages(transcript: list[dict[str, Any]]) -> int:
    return sum(1 for m in transcript if isinstance(m, dict) and m.get("role") == "tool")


def _transcript_text(transcript: list[dict[str, Any]], max_chars: int) -> str:
    """Render the transcript tail as plain text within a character budget."""
    lines: list[str] = []
    for message in transcript:
        if not isinstance(message, dict):
            continue
        role = message.get("role") or "unknown"
        text = _text_of(message.get("content")).strip()
        if text:
            lines.append(f"{role}: {text}")
    rendered = "\n\n".join(lines)
    if max_chars > 0 and len(rendered) > max_chars:
        rendered = "…(earlier messages trimmed)…\n" + rendered[-max_chars:]
    return rendered


def _resolve_model(config: Any, model: str | None) -> str:
    if model:
        return model
    return effective_default_model(config) or ""


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def _parse_aside(content: str) -> dict[str, str] | None | _Unparseable:
    """Parse model output into an aside.

    ``None`` means a well-formed response declining with ``{"skip": true}``;
    ``_UNPARSEABLE`` means unusable output, which callers treat as a failure.
    """
    text = _strip_fences(content)
    if not text:
        return _UNPARSEABLE
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return _UNPARSEABLE
        try:
            payload = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return _UNPARSEABLE
    if not isinstance(payload, dict):
        return _UNPARSEABLE
    if payload.get("skip"):
        return None

    topic = payload.get("topic")
    prompt = payload.get("prompt")
    if not isinstance(topic, str) or not topic.strip():
        return _UNPARSEABLE
    if not isinstance(prompt, str) or not prompt.strip():
        return _UNPARSEABLE
    return {"topic": topic.strip(), "prompt": prompt.strip()}


async def evaluate_transcript(
    config: Any,
    transcript: list[dict[str, Any]],
    *,
    trigger: str,
    model: str | None = None,
    max_transcript_chars: int = _DEFAULT_MAX_TRANSCRIPT_CHARS,
) -> dict[str, str] | _Unparseable | None:
    """Ask the evaluator model whether this turn deserves an aside.

    Returns an ``{"topic", "prompt"}`` dict, ``None`` when the model
    completed and declined, or ``_UNPARSEABLE`` when no evaluation could be
    made (no model, empty transcript) or its output was unusable. Failures
    never raise; callers own the fail-open boundary.
    """
    model_name = _resolve_model(config, model)
    if not model_name:
        log.debug("Aside observer skipped: no model configured")
        return _UNPARSEABLE
    transcript_text = _transcript_text(transcript, max_transcript_chars)
    if not transcript_text:
        return _UNPARSEABLE
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Trigger: {trigger}\n\nSettled turn transcript:\n\n{transcript_text}",
        },
    ]
    response = await llm.call_llm(config, messages, model_name=model_name)
    if not isinstance(response, dict):
        return _UNPARSEABLE
    return _parse_aside(_text_of(response.get("content")))


class AsideObserverExtension(BaseExtension):
    """Observe settled turns and raise bounded, out-of-band asides (#2150)."""

    def __init__(self, options: dict[str, Any], config: Any, *, clock=time.time):
        super().__init__(name="aside_observer")
        self.options = options or {}
        self.config = config
        self.model = self.options.get("model") or None
        try:
            self.min_interval_seconds = float(self.options.get("min_interval_seconds", _DEFAULT_MIN_INTERVAL_SECONDS))
        except (TypeError, ValueError):
            self.min_interval_seconds = _DEFAULT_MIN_INTERVAL_SECONDS
        try:
            self.max_per_day = int(self.options.get("max_per_day", _DEFAULT_MAX_PER_DAY))
        except (TypeError, ValueError):
            self.max_per_day = _DEFAULT_MAX_PER_DAY
        try:
            self.max_transcript_chars = int(self.options.get("max_transcript_chars", _DEFAULT_MAX_TRANSCRIPT_CHARS))
        except (TypeError, ValueError):
            self.max_transcript_chars = _DEFAULT_MAX_TRANSCRIPT_CHARS
        try:
            self.max_tool_messages = int(self.options.get("max_tool_messages", _DEFAULT_MAX_TOOL_MESSAGES))
        except (TypeError, ValueError):
            self.max_tool_messages = _DEFAULT_MAX_TOOL_MESSAGES
        self._clock = clock
        self._event_bus: Any = None
        self.rate_gate = asides.RateGate(
            min_interval_seconds=self.min_interval_seconds,
            max_per_day=self.max_per_day,
            clock=clock,
            snooze_file=asides.snooze_path(config),
            emissions_file=asides.emissions_path(config),
        )

    def enable(self, bus: EventBus) -> list[str]:
        self.disable(bus)
        self._event_bus = bus
        self.subscription_ids = [bus.subscribe(TurnLifecycle.ON_TURN_SETTLE, self.on_turn_settle_hook)]
        return self.subscription_ids

    async def on_turn_settle_hook(self, ctx: Any, transcript: list[dict[str, Any]]) -> None:
        """Evaluate one settled turn; never raise into the turn dispatch."""
        try:
            await self._handle(ctx, transcript or [])
        except Exception as e:  # noqa: BLE001 - an observer must fail open
            log.warning("Aside observer failed to evaluate settled turn: %s", e)

    async def _handle(self, ctx: Any, transcript: list[dict[str, Any]]) -> None:
        from decafclaw.agents import is_specialist, specialist_hook_enabled

        if is_specialist(ctx) and not specialist_hook_enabled(ctx, "aside_observer"):
            return
        # Suppress during high-tempo tool runs: a settled transcript dominated
        # by tool chatter means an active build/test/git loop.
        if self.max_tool_messages >= 0 and _count_tool_messages(transcript) > self.max_tool_messages:
            log.debug("Aside observer suppressed during high-tempo tool run")
            return

        trigger = _detect_trigger(transcript)
        if trigger is None:
            return
        if not self.rate_gate.allowed():
            log.debug("Aside observer rate-limited (%s trigger)", trigger.kind)
            return

        outcome = await evaluate_transcript(
            self.config,
            transcript,
            trigger=trigger.kind,
            model=self.model,
            max_transcript_chars=self.max_transcript_chars,
        )
        if isinstance(outcome, _Unparseable):
            return
        if outcome is None:
            log.debug("Aside observer: evaluator declined %s trigger", trigger.kind)
            return

        aside = asides.new_aside(
            origin_conv_id=str(getattr(ctx, "conv_id", "") or ""),
            topic=outcome["topic"],
            prompt=outcome["prompt"],
        )
        asides.append_aside(self.config, aside)
        self.rate_gate.record_emit()
        log.debug("Aside observer raised %s (%s trigger)", aside["id"], trigger.kind)
        await asides.publish_aside_event(self._event_bus, "aside_created", aside=aside)


register_extension_type("aside_observer", AsideObserverExtension)
