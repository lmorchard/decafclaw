"""A generic ask: put a question with options in front of a human, get a typed answer.

Generalized from the shell-approval flow (#1494). That mechanism already
mints single-use tokens, renders channel-specific buttons, and resolves a
decision back in the daemon -- none of which cares *what* the question was.
A confirmation is simply an ask with two options, where ``approved: bool`` is
``[yes, no]``.

Two things this adds that confirmations never needed:

1. **A caller-supplied fingerprint.** An ask describes a moment. The thing
   that asked knows how to normalize its own state into a stable hash
   (a pane's question text, a PR's head sha, a file's mtime); this module does
   not, and must not guess. The fingerprint is opaque here: it is stored,
   handed back to the resolver, and compared by whoever minted it.

2. **A sink.** An answer has to go somewhere. Rather than an LLM turn (slow,
   non-deterministic, and it would put a model in the path of a keystroke),
   the asker may name an executor that already exists in-process.

The invariant this module exists to make structural:

    An answer is a decision a human pressed. It is never generated,
    inferred, or defaulted.

There is deliberately no path by which anything but a token-bearing request
can mark an ask resolved.

Design notes on the three rules from the issue:

* **POST resolves; GET only reports.** ``consume`` is only reachable from a
  POST handler. A GET renders a confirmation page. Link-preview crawlers and
  chat unfurlers issue GETs, and a generic ask must not be answerable by a bot
  previewing a URL.
* **First answer wins.** ``resolve`` records once and replays thereafter, so a
  flaky network retrying reads as success -- because it did succeed.
* **Retention is housekeeping, not policy.** A cap exists only to bound
  memory. There is no user-facing expiry: an answer to a question whose state
  has moved on is refused as *stale* (fingerprint mismatch), which is a more
  honest message than "this link expired".
"""

from __future__ import annotations

import asyncio
import html
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from decafclaw.notification_escalation import cancel_escalations

# How long an ask stays resolvable. Purely to bound memory; see module docstring.
DEFAULT_RETENTION_SECONDS = 24 * 3600

# How many options an ask may carry. ntfy clients render about three inline
# actions; the answer page has no such limit but a very long list is a sign the
# caller is asking the wrong question.
MAX_OPTIONS = 16


@dataclass
class AskOption:
    """One choice in an ask."""

    value: str
    label: str = ""
    style: str = ""  # "primary" | "danger" | ""
    destructive: bool = False

    def __post_init__(self):
        if not self.value:
            raise ValueError("AskOption.value must be non-empty")
        if not self.label:
            # A missing label is a convenience default, not an error: the
            # value is already the thing that travels back.
            self.label = self.value


@dataclass
class AskAnswer:
    """A decision a human made."""

    option: str
    token: str
    at: float
    duplicated: bool = False


@dataclass
class Ask:
    """A question awaiting a human."""

    ask_id: str
    question: str
    options: list[AskOption]
    fingerprint: str
    conv_id: str = ""
    context: dict = field(default_factory=dict)
    executor: str = ""
    created: float = field(default_factory=time.time)
    # token -> option value. One token per option, so a link can carry the
    # choice without the page needing to be trustworthy.
    tokens: dict[str, str] = field(default_factory=dict)
    answer: AskAnswer | None = None
    # Set when the asker's deadline passed without an answer (#2406). A
    # timed-out ask is terminal: it is not an answer (an answer is a decision
    # a human pressed), and a late press reads as a duplicate rather than
    # resurrecting the wait.
    timed_out: bool = False

    @property
    def resolved(self) -> bool:
        return self.answer is not None

    @property
    def terminal(self) -> bool:
        """True once the ask can no longer be answered: answered or timed out."""
        return self.answer is not None or self.timed_out

    def option(self, value) -> AskOption | None:
        for opt in self.options:
            if opt.value == value:
                return opt
        return None

    def public(self) -> dict:
        """Serializable view for the read API / digest."""
        return {
            "ask_id": self.ask_id,
            "question": self.question,
            "options": [
                {"value": o.value, "label": o.label, "style": o.style, "destructive": o.destructive}
                for o in self.options
            ],
            "fingerprint": self.fingerprint,
            "conv_id": self.conv_id,
            "created": self.created,
            "resolved": self.resolved,
            "timed_out": self.timed_out,
            "answer": ({"option": self.answer.option, "at": self.answer.at} if self.answer else None),
        }


class AskRegistry:
    """Holds live asks and their tokens.

    In-process and deliberately small: an ask lives on the order of minutes,
    this daemon is the only writer, and a token is meaningless after a restart
    because the thing that asked is gone with it.
    """

    def __init__(self, retention_seconds=DEFAULT_RETENTION_SECONDS, server_secret=""):
        self._asks: dict[str, Ask] = {}
        self._by_token: dict[str, str] = {}  # token -> ask_id
        # ask_id -> futures parked by await_answer(). resolve() completes them
        # exactly once; timeout_ask() cancels them. See #2406.
        self._waiters: dict[str, list[asyncio.Future]] = {}
        self.retention_seconds = retention_seconds
        self.server_secret = server_secret

    # -- creation ---------------------------------------------------------

    def create(self, question, options, fingerprint="", conv_id="", context=None, executor=""):
        """Register an ask and mint one token per option."""
        if not (question or "").strip():
            raise ValueError("an ask needs a question")
        opts = [o if isinstance(o, AskOption) else AskOption(**o) for o in (options or [])]
        if not opts:
            raise ValueError("an ask needs at least one option")
        if len(opts) > MAX_OPTIONS:
            raise ValueError(f"an ask may carry at most {MAX_OPTIONS} options")
        values = [o.value for o in opts]
        if len(set(values)) != len(values):
            raise ValueError("option values must be unique")

        now = time.time()
        self._reap(now)
        ask = Ask(
            ask_id=self._new_id(now),
            question=question.strip(),
            options=opts,
            fingerprint=fingerprint or "",
            conv_id=conv_id or "",
            context=dict(context or {}),
            executor=executor or "",
            created=now,
        )
        for opt in opts:
            token = self._new_token()
            ask.tokens[token] = opt.value
            self._by_token[token] = ask.ask_id
        self._asks[ask.ask_id] = ask
        return ask

    def _new_id(self, now):
        return f"ask-{int(now)}-{secrets.token_hex(4)}"

    def _new_token(self):
        nonce = secrets.token_urlsafe(24)
        if self.server_secret:
            import hashlib

            return hashlib.sha256(f"{self.server_secret}:{nonce}".encode()).hexdigest()[:32]
        return nonce

    def _reap(self, now):
        cutoff = now - self.retention_seconds
        for ask_id in [a.ask_id for a in self._asks.values() if a.created < cutoff]:
            ask = self._asks.pop(ask_id)
            for token in ask.tokens:
                self._by_token.pop(token, None)
            for fut in self._waiters.pop(ask_id, []):
                if not fut.done():
                    fut.cancel()

    # -- lookup -----------------------------------------------------------

    def get(self, ask_id):
        return self._asks.get(ask_id)

    def peek(self, token):
        """Resolve a token to (ask, option_value) WITHOUT consuming it.

        A refused answer must not burn the human's attempt: if the state moved
        on, they need to be able to answer the *new* question, and consuming
        the original token would leave them with nothing to press.
        """
        ask_id = self._by_token.get(token)
        if not ask_id:
            return None, None
        ask = self._asks.get(ask_id)
        if ask is None:
            return None, None
        return ask, ask.tokens.get(token)

    def pending(self, conv_id=""):
        """Asks that can still be answered, newest first.

        Terminal asks (answered or timed out) are excluded: the digest list is
        for humans to act on, and a timed-out ask is over.
        """
        asks = [a for a in self._asks.values() if not a.terminal]
        if conv_id:
            asks = [a for a in asks if a.conv_id == conv_id]
        return sorted(asks, key=lambda a: a.created, reverse=True)

    def listing(self, conv_id=""):
        """Every ask still held, newest first — terminal asks included."""
        asks = list(self._asks.values())
        if conv_id:
            asks = [a for a in asks if a.conv_id == conv_id]
        return sorted(asks, key=lambda a: a.created, reverse=True)

    # -- resolution -------------------------------------------------------

    def resolve(self, token, option=None):
        """Record a human's answer. First answer wins.

        Returns a result dict:
          ``status``: "resolved" | "duplicate" | "unknown"
        plus the recorded answer when there is one.

        A duplicate deliberately reports success. It did succeed; reporting
        failure to a retrying phone is a lie that invites a third attempt.
        """
        ask, value = self.peek(token)
        if ask is None:
            return {"status": "unknown", "ask_id": None}

        # Bind the answer once: pyright cannot narrow `ask.answer` through the
        # `resolved` property, and a second read could in principle differ.
        prior = ask.answer
        if prior is not None:
            return {
                "status": "duplicate",
                "ask_id": ask.ask_id,
                "option": prior.option,
                "at": prior.at,
                "ask": ask,
            }
        if ask.timed_out:
            # The deadline passed; the asker moved on. Report success so a
            # retrying client stops pressing, but record nothing and run no
            # side effect — the wait is over, and a late answer must not
            # resurrect it.
            return {
                "status": "duplicate",
                "ask_id": ask.ask_id,
                "option": "",
                "at": 0.0,
                "timed_out": True,
                "ask": ask,
            }

        chosen = option if option is not None else value
        if chosen is None or ask.option(chosen) is None:
            return {"status": "unknown", "ask_id": ask.ask_id}

        ask.answer = AskAnswer(option=chosen, token=token, at=time.time())
        self._complete_waiters(
            ask.ask_id,
            {"option": chosen, "at": ask.answer.at, "ask": ask},
        )
        # Answering anywhere cancels an armed escalation for this ask
        # (#2407): the deferred push must not buzz after the question is
        # resolved. cancel_escalations is fail-open and a no-op when no
        # scheduler is registered (tests, embedded use).
        cancel_escalations(ask.ask_id)
        return {
            "status": "resolved",
            "ask_id": ask.ask_id,
            "option": chosen,
            "at": ask.answer.at,
            "ask": ask,
        }

    # -- waiting ------------------------------------------------------------

    def _complete_waiters(self, ask_id, payload):
        for fut in self._waiters.pop(ask_id, []):
            if not fut.done():
                fut.set_result(payload)

    async def await_answer(self, ask_id, timeout_sec=None):
        """Park until a human answers ``ask_id``; return the resolve payload.

        Returns ``None`` when the deadline passed with no answer (the ask is
        then terminal — see :meth:`timeout_ask`) or the ask vanished. Already
        resolved/timed-out asks answer immediately, so a caller that races the
        HTTP resolver cannot miss the outcome.
        """
        ask = self._asks.get(ask_id)
        if ask is None or ask.timed_out:
            return None
        if ask.answer is not None:
            return {"option": ask.answer.option, "at": ask.answer.at, "ask": ask}

        fut = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(ask_id, []).append(fut)
        try:
            if timeout_sec is not None and timeout_sec > 0:
                return await asyncio.wait_for(fut, timeout_sec)
            return await fut
        except asyncio.TimeoutError:
            self.timeout_ask(ask_id)
            return None
        finally:
            waiters = self._waiters.get(ask_id)
            if waiters is not None:
                try:
                    waiters.remove(fut)
                except ValueError:
                    pass
                if not waiters:
                    self._waiters.pop(ask_id, None)

    def timeout_ask(self, ask_id):
        """Close an ask terminally with no answer. Returns True if it was open.

        First resolution wins: if a human's answer landed first, this is a
        no-op and the recorded answer stands. A late press after a timeout is
        a duplicate (:meth:`resolve`), not a turn resurrection.
        """
        ask = self._asks.get(ask_id)
        if ask is None or ask.answer is not None or ask.timed_out:
            return False
        ask.timed_out = True
        # A timed-out ask must not buzz later (#2407): the asker has moved
        # on, so any armed escalation is cancelled with it.
        cancel_escalations(ask.ask_id)
        for fut in self._waiters.pop(ask_id, []):
            if not fut.done():
                fut.cancel()
        return True

    def __len__(self):
        return len(self._asks)


# --- rendering ------------------------------------------------------------

_PAGE_CSS = """
body { font-family: system-ui, -apple-system, sans-serif; padding: 1.25rem;
       max-width: 34rem; margin: 0 auto; color: #24292f; background: #f6f8fa;
       -webkit-text-size-adjust: 100%; }
.card { background: #fff; border: 1px solid #d0d7de; border-radius: 8px;
        padding: 1.25rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }
h1 { font-size: 1.1rem; margin: 0 0 0.5rem; line-height: 1.35; }
p.sub { color: #57606a; font-size: 0.85rem; margin: 0 0 1rem; }
form { margin: 0; }
button { display: block; width: 100%; box-sizing: border-box; margin: 0 0 0.6rem;
         padding: 0.85rem 1rem; font-size: 1rem; text-align: left;
         border-radius: 6px; border: 1px solid #d0d7de; background: #f6f8fa;
         color: #24292f; cursor: pointer; }
button.primary { background: #1f883d; border-color: #1a7f37; color: #fff; }
button.danger { background: #cf222e; border-color: #a40e26; color: #fff; }
button.submit { text-align: center; font-weight: 600; margin-top: 0.4rem; }
code { font-size: 0.8rem; color: #57606a; word-break: break-all; }
.warn { border-left: 3px solid #bf8700; padding-left: 0.75rem; color: #57606a;
        font-size: 0.85rem; margin: 0 0 1rem; }
"""


def _page(title, body_html, status=200):
    """Render a small mobile-first HTML page."""
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{_PAGE_CSS}</style></head>"
        f"<body>{body_html}</body></html>",
        status,
    )


def render_ask_page(ask, action_url, stale_detail=None):
    """A read-only page: shows the question and a POST form per option.

    Nothing here answers on its own. Every option is a submit button, so the
    answer travels as a POST and a link previewer (which only issues GET)
    cannot decide anything.
    """
    if stale_detail is not None:
        warn = (
            "<p class='warn'>This question has changed since the notification "
            "was sent, so your answer was not applied.</p>"
        )
        current_q = html.escape(stale_detail.get("question") or "")
        if current_q:
            body = (
                f"<div class='card'><h1>Question changed</h1>{warn}"
                f"<p class='sub'>Now asking:</p><h1>{current_q}</h1>"
                "<p class='sub'>Open the session to answer the current question.</p>"
                f"<p><code>{html.escape(ask.ask_id)}</code></p></div>"
            )
            return _page("Question changed", body, 409)

    buttons = []
    for opt in ask.options:
        token = _token_for(ask, opt.value)
        css = "primary" if opt.style == "primary" else ("danger" if (opt.style == "danger" or opt.destructive) else "")
        note = "<p class='sub'>This choice cannot be undone from here.</p>" if opt.destructive else ""
        buttons.append(
            f"<form method='POST' action='{html.escape(action_url)}'>"
            f"<input type='hidden' name='token' value='{html.escape(token)}'>"
            f"<button class='{css}' type='submit'>{html.escape(opt.label)}</button>"
            f"{note}</form>"
        )

    body = (
        "<div class='card'>"
        f"<h1>{html.escape(ask.question)}</h1>"
        f"<p class='sub'>Tap an answer to send it.</p>"
        + "".join(buttons)
        + f"<p><code>{html.escape(ask.ask_id)}</code></p>"
        "</div>"
    )
    return _page(ask.question, body)


def render_result_page(ask, option, duplicated=False, note=None):
    """The outcome page shown after a POST."""
    opt = ask.option(option)
    label = opt.label if opt else option
    if note is None:
        note = (
            "<p class='sub'>This answer had already been recorded; nothing changed.</p>"
            if duplicated
            else "<p class='sub'>Your answer has been recorded.</p>"
        )
    body = (
        "<div class='card'>"
        f"<h1>Answered: {html.escape(label)}</h1>"
        f"{note}"
        f"<p class='sub'>{html.escape(ask.question)}</p>"
        f"<p><code>{html.escape(ask.ask_id)}</code></p>"
        "</div>"
    )
    return _page(f"Answered: {html.escape(label)}", body)


def _token_for(ask, value):
    for token, val in ask.tokens.items():
        if val == value:
            return token
    return ""


# --- process-global registry ---------------------------------------------

_registry = AskRegistry()
# An executor is called as fn(ask, option) and may be sync or async.
_executors: dict[str, Any] = {}


def get_ask_registry():
    """The daemon's single ask registry.

    A module-level singleton for the same reason the confirm token registry is
    one: the asker (a tool, a scheduler, a skill) and the HTTP handler that
    resolves the answer are in different modules and must share it.
    """
    return _registry


def register_ask_executor(name, fn):
    """Register a function that applies an answer to something.

    Called as ``fn(ask, option)``. Kept as plain functions, not model turns:
    applying a decision a human already made must be deterministic and
    immediate. An executor that needs to do slow or dangerous work should
    schedule it rather than block the callback.

    Returns the previous registration, so a test can restore it.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("an ask executor needs a name")
    previous = _executors.get(name)
    _executors[name] = fn
    return previous


def get_ask_executor(name):
    return _executors.get((name or "").strip())


def clear_ask_executors():
    _executors.clear()
