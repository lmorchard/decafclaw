"""send_ask — the door into the ask primitive (#2406).

``AskRegistry`` (#2405) could mint asks, render answer pages, and resolve
tokens, but nothing in ``src/`` created one: in a running daemon the registry
was empty and ``/actions/answer`` could only return ``unknown_token``. This
module is the asker. Three modes, one per resolution path:

* ``blocking`` — park on the ask's future until a human answers; the tool
  returns the answer. The ask's own deadline (per-call ``timeout_sec``, else
  ``agent.ask_timeout_sec``) bounds the wait; a timeout ends the ask
  terminally with a "no answer" outcome that is distinguishable from both a
  denial and an answer (#2408 decision record §2).
* ``notify`` — return immediately; when a human answers, queue a wake turn
  carrying the answer. For periodic jobs and babysitter sweeps.
* ``execute`` — return immediately; a human's press runs a named executor
  registered at startup (``register_ask_executor``). No LLM in the path.

Validation of question/options (non-empty question, >= 1 option, unique
values, ``MAX_OPTIONS``) is the registry's own; this module coerces the
wire shapes and lets ``AskRegistry.create`` raise. The invariant from #2405
holds here untouched: an answer is a decision a human pressed — nothing in
this module generates, infers, or defaults one.
"""

import asyncio
import logging
from typing import TYPE_CHECKING

from ..asks import get_ask_executor, get_ask_registry
from ..media import ToolResult, ToolStatus

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

# Pending notify listeners, kept alive by reference: asyncio only holds weak
# refs to tasks, and a listener dropped mid-wait would silently never wake.
_LISTENER_TASKS: set[asyncio.Task] = set()


def _normalize_options(options) -> list[dict] | None:
    """Coerce the wire shape into dicts ``AskRegistry.create`` accepts.

    Accepts bare strings (value = label) and ``{value, label?, style?,
    destructive?}`` dicts. Anything that is not a list returns None — the
    tool reports the error rather than guessing. An *empty* list is passed
    through, and an empty options list, duplicate values, and ``MAX_OPTIONS``
    are the registry's to refuse: it owns those rules.
    """
    if not isinstance(options, list):
        return None
    out: list[dict] = []
    for o in options:
        if isinstance(o, str):
            if not o.strip():
                return None
            out.append({"value": o})
        elif isinstance(o, dict) and str(o.get("value") or "").strip():
            entry: dict = {"value": str(o["value"])}
            for key in ("label", "style"):
                v = o.get(key)
                if isinstance(v, str) and v:
                    entry[key] = v
            if isinstance(o.get("destructive"), bool):
                entry["destructive"] = o["destructive"]
            out.append(entry)
        else:
            return None
    return out


def _effective_timeout(ctx: "Context", timeout_sec) -> float | None:
    """Per-call deadline wins; fall back to ``agent.ask_timeout_sec``.

    ``None`` or ``<= 0`` means "wait indefinitely", mirroring
    ``confirmation_timeout_sec`` semantics (#2408 §2).
    """
    if timeout_sec is None:
        timeout_sec = ctx.config.agent.ask_timeout_sec
    if timeout_sec is None or timeout_sec <= 0:
        return None
    return float(timeout_sec)


async def tool_send_ask(
    ctx: "Context",
    question: str,
    options: list,
    mode: str = "blocking",
    timeout_sec: float | None = None,
    executor: str = "",
) -> ToolResult:
    """Put a question with options in front of a human; return their answer.

    See the module docstring for the three modes.
    """
    mode = (mode or "blocking").strip().lower()
    log.info(
        "[tool:send_ask] mode=%s question=%r options=%s executor=%r",
        mode,
        question,
        len(options) if isinstance(options, list) else options,
        executor,
    )
    if mode not in ("blocking", "notify", "execute"):
        return ToolResult(text=f"[error: send_ask mode must be one of blocking, notify, execute (got {mode!r})]")

    normalized = _normalize_options(options)
    if normalized is None:
        return ToolResult(text="[error: send_ask options must be a list of option strings or {value, label} dicts]")

    executor = (executor or "").strip()
    if mode == "execute":
        if not executor:
            return ToolResult(
                text="[error: send_ask mode=execute requires the name of a registered "
                "ask executor (register_ask_executor)]"
            )
        if get_ask_executor(executor) is None:
            return ToolResult(
                text=f"[error: no ask executor named {executor!r} is registered; the answer could not be applied]"
            )
    if mode == "notify" and (ctx.manager is None or not (ctx.conv_id or ctx.channel_id)):
        # Fail closed *before* creating the ask: an ask nobody can wake would
        # be worse than an immediate, explained error.
        return ToolResult(
            text="[error: send_ask mode=notify needs a conversation to wake "
            "(a manager and conversation id); none is attached to this context]"
        )

    registry = get_ask_registry()
    try:
        ask = registry.create(
            question=question,
            options=normalized,
            conv_id=ctx.conv_id or ctx.channel_id,
            executor=executor if mode == "execute" else "",
        )
    except (ValueError, TypeError) as exc:
        # The registry's own validation: non-empty question, >= 1 option,
        # unique values, MAX_OPTIONS. Do not reimplement it here.
        return ToolResult(text=f"[error: {exc}]")

    # Surface the ask to the notification channels (#2407): interrupting
    # channels wait ``escalate_after_sec`` and cancel when the answer
    # lands; a live web UI surfaces it through the /api/asks read API.
    # Fail-open by construction: EventBus.publish never propagates a
    # subscriber's exception, and a delivery hiccup must not fail the ask.
    await ctx.publish("ask_created", ask_id=ask.ask_id, conv_id=ask.conv_id)

    if mode == "blocking":
        return await _block_for_answer(ctx, registry, ask, _effective_timeout(ctx, timeout_sec))
    if mode == "notify":
        return _start_notify_wake(ctx, registry, ask, _effective_timeout(ctx, timeout_sec))
    # execute: the HTTP resolver runs the named executor when (and only when)
    # a human presses an option; this call is done the moment the ask exists.
    log.info("Ask %s created in execute mode; executor %r applies the answer", ask.ask_id, executor)
    return ToolResult(
        text=f"[ask sent: {ask.question} (ask {ask.ask_id}) — the registered executor "
        f"{executor!r} will apply the answer when a human presses one]",
        display_short_text=f"ask sent: {len(ask.options)} option(s)",
        data={"ask_id": ask.ask_id, "mode": "execute", "executor": executor},
    )


async def _block_for_answer(ctx, registry, ask, timeout_sec) -> ToolResult:
    """Park on the ask's future until answered, timed out, or cancelled."""
    payload = await registry.await_answer(ask.ask_id, timeout_sec=timeout_sec)
    if payload is None:
        # Distinct from a denial: nobody engaged. The text marker is what
        # consumers read (derive_tool_status -> ToolStatus.TIMED_OUT), and it
        # moves neither breaker counter.
        deadline = f" after {timeout_sec:g}s" if timeout_sec else ""
        log.info("Ask %s timed out%s without an answer", ask.ask_id, deadline)
        return ToolResult(
            text=f"[no answer: '{ask.question}' (ask {ask.ask_id}) passed its deadline"
            f"{deadline} without a human answer. Silence is not consent and not a "
            "refusal: proceed on best judgment, or use notify mode to be woken "
            "if the answer arrives later]",
            display_short_text="ask timed out",
            status=ToolStatus.TIMED_OUT,
            data={"ask_id": ask.ask_id, "timed_out": True},
        )
    option = payload["option"]
    opt = ask.option(option)
    label = opt.label if opt else option
    log.info("Ask %s answered: %s", ask.ask_id, option)
    return ToolResult(
        text=f"User answered: {label}",
        display_short_text=f"answered: {label}",
        data={"ask_id": ask.ask_id, "option": option, "label": label},
    )


def _start_notify_wake(ctx, registry, ask, timeout_sec) -> ToolResult:
    """Queue a background listener that wakes the conversation with the answer.

    The caller has already verified a manager and conversation exist; this
    keeps the listener's captured values explicit rather than holding the
    forked ctx alive for the ask's whole (possibly indefinite) life.
    """
    manager = ctx.manager
    conv_id = ctx.conv_id or ctx.channel_id

    question = ask.question
    ask_id = ask.ask_id
    user_id = ctx.user_id
    channel_id = ctx.channel_id
    thread_id = ctx.thread_id
    transport = ctx.transport

    async def _wake_when_answered():
        from ..conversation_manager import TurnKind
        from ..scheduled_wakes import compose_wake_context_setup

        payload = await registry.await_answer(ask_id, timeout_sec=timeout_sec)
        if payload is None:
            # Timed out (or vanished): terminal, no wake. "Wake me when it's
            # answered" with a deadline is still no wake when the deadline
            # wins — the caller can re-ask.
            log.info("Ask %s ended without an answer; no wake turn queued", ask_id)
            return
        option = payload["option"]
        label = ask.option(option)
        label_text = label.label if label else option
        prompt = (
            f'An ask you sent was answered: for "{question}" the user selected '
            f"{label_text!r}. Continue the work that was waiting on this answer, "
            "or reply BACKGROUND_WAKE_OK to remain silent if nothing requires attention."
        )
        try:
            await manager.enqueue_turn(
                conv_id=conv_id,
                kind=TurnKind.WAKE,
                prompt=prompt,
                user_id=user_id,
                context_setup=compose_wake_context_setup(
                    manager,
                    conv_id,
                    channel_id=channel_id,
                    thread_id=thread_id,
                    transport=transport,
                ),
                metadata={"ask_id": ask_id, "ask_answer": option},
            )
        except Exception as exc:  # noqa: BLE001 — a wake failure must not crash the listener
            log.warning("Failed to queue wake turn for ask %s: %s", ask_id, exc)

    task = asyncio.create_task(_wake_when_answered())
    _LISTENER_TASKS.add(task)
    task.add_done_callback(_LISTENER_TASKS.discard)
    log.info("Ask %s created in notify mode; listener armed", ask_id)
    return ToolResult(
        text=f"[ask sent: {question} (ask {ask_id}) — this turn continues now, and a "
        "wake turn will carry the answer when a human presses one]",
        display_short_text=f"ask sent: {len(ask.options)} option(s)",
        data={"ask_id": ask_id, "mode": "notify"},
    )


ASK_TOOLS = {
    "send_ask": tool_send_ask,
}

ASK_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "low",
        "writes": False,
        # Unbounded on purpose: blocking mode parks on a human, and the ask's
        # own deadline (timeout_sec / agent.ask_timeout_sec) governs the wait.
        # The tool watchdog must not fire first (#2406).
        "timeout": None,
        "summary": "Send a question with options to a human and get their answer.",
        "function": {
            "name": "send_ask",
            "description": (
                "Put a question with a fixed list of options in front of a "
                "human and get their typed answer. Pick a mode: "
                "'blocking' parks this turn until the human answers (use when "
                "you cannot continue without the answer; pass timeout_sec so "
                "silence cannot wedge the turn — a timeout returns a distinct "
                "'no answer' outcome, not a refusal); "
                "'notify' returns immediately and queues a wake turn carrying "
                "the answer when the human answers (use from periodic jobs or "
                "background sweeps); "
                "'execute' returns immediately and runs a pre-registered named "
                "executor when the human answers, keeping an LLM out of the "
                "path (use for keystroke injection and babysitter flows). "
                "Only an answer a human pressed counts — never inferred, "
                "never defaulted. For a quick in-session question where the "
                "user is at the web UI, ask_user_multiple_choice is the "
                "lighter pause."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The question to put in front of the human. Concise and answerable by picking one of the options.",
                    },
                    "options": {
                        "type": "array",
                        "description": (
                            "The choices. Each entry is either a bare string "
                            "(used as both value and label) or a "
                            "{value, label?, style?, destructive?} object."
                        ),
                        "items": {
                            "anyOf": [
                                {"type": "string"},
                                {
                                    "type": "object",
                                    "properties": {
                                        "value": {"type": "string"},
                                        "label": {"type": "string"},
                                        "style": {
                                            "type": "string",
                                            "description": "'primary' or 'danger' to render the option emphatically.",
                                        },
                                        "destructive": {"type": "boolean"},
                                    },
                                    "required": ["value"],
                                },
                            ],
                        },
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["blocking", "notify", "execute"],
                        "description": (
                            "How the answer resolves: 'blocking' parks this turn "
                            "until answered; 'notify' wakes a new turn with the "
                            "answer later; 'execute' runs a registered executor "
                            "with the answer. Default 'blocking'."
                        ),
                    },
                    "timeout_sec": {
                        "type": "number",
                        "description": (
                            "Seconds to wait for an answer before giving up. "
                            "Defaults to agent.ask_timeout_sec (unset = wait "
                            "indefinitely). Background callers should pass a bound."
                        ),
                    },
                    "executor": {
                        "type": "string",
                        "description": (
                            "Required for mode='execute': the name of an executor "
                            "registered in the daemon that applies the answer."
                        ),
                    },
                },
                "required": ["question", "options"],
            },
        },
    },
]
