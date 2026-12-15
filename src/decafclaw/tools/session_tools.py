"""Session-scoped messaging tools (#1114, #2177).

``session_send`` is the agent-facing producer for the session-messaging
primitive (``session_messaging.deliver_session_message``): a conversation
in a session — the parent or a delegated child — posts an asynchronous
message to the session root or a child of that root. Delivery is a WAKE
turn: it triggers a real handling turn in the target without
interrupting any in-flight turn.

Sends are session-scoped by default: the target must be the sender's
session root (``parent_conv_id_of`` of the sender) or a child of that
root (``is_child_conv_id``). Cross-session sends are refused unless the
caller opts in with ``cross_session=True`` (#2177), which allows
delivering a wake turn to any other conversation owned by the same user
(found via ``session_list`` / ``session_search``).

Two delivery modes: ``mode="wake"`` (default) queues a WAKE turn behind
any in-flight work, so the target reacts to the message; ``mode="note"``
— an explicit opt-in for FYI-only traffic — appends the message to the
target's transcript archive as a passive note, present on the next
resume without triggering a turn.

``home``/``lobby`` targets resolve to the user's canonical Home
conversation (``web-<user>-home``), lazily creating it — the same alias
handling :func:`tool_session_switch` applies (#2341). ``parent``/``root``
targets give a delegated child a named route back to the conversation that
delegated it, so a specialist can report without knowing any conv id
(#2492). ``expects_decision=True``
marks a wake as an attention/decision request: the target presents the
question to the user and relays the human's answer back to ``reply_to``,
and an unwatched target receives a high-priority ``conv://`` notification.
"""

import asyncio
import logging
from typing import TYPE_CHECKING

from ..events import emit_for_ctx
from ..media import ToolResult
from ..session_messaging import deliver_session_message, is_child_conv_id, parent_conv_id_of
from ..web.conversation_search import search_sessions
from ..web.conversations import is_home_conv_id

if TYPE_CHECKING:
    from decafclaw.context import Context

log = logging.getLogger(__name__)

#: Target aliases that resolve to the user's canonical Home conversation
#: (``web-<user>-home``), lazily creating it when missing (#2341). Kept as
#: backwards-compatible spellings: ``lobby`` is the historical name.
HOME_ALIASES = ("home", "lobby", "default")

#: Target aliases for a delegated child's return channel (#2492): they
#: resolve to the conversation that delegated this task, so a specialist
#: child can report back without knowing or being told any conversation id.
#: ``parent_conv_id_of`` splits at the FIRST ``--child-`` marker, so for a
#: grandchild "parent" is the top-level session owner (the session root),
#: matching the session-root semantics the scope guard already enforces.
PARENT_ALIASES = ("parent", "root")


def _resolve_conv_id(ctx: "Context") -> str:
    """Match the notes_tools fallback chain so the sender id is stable."""
    return ctx.conv_id or ctx.channel_id or ""


async def _emit_switch_event(
    ctx: "Context",
    sender_conv_id: str,
    target_conv_id: str,
    title: str,
    reason: str,
) -> None:
    event_payload = {
        "type": "switch_conversation",
        "conv_id": sender_conv_id,
        "target_conv_id": target_conv_id,
        "title": title,
        "reason": reason,
    }
    emit = emit_for_ctx(ctx)
    if emit:
        try:
            await emit(sender_conv_id, event_payload)
        except Exception as exc:
            log.warning("Failed to emit switch_conversation event: %s", exc)
    elif ctx.event_bus:
        try:
            context_id = getattr(ctx, "context_id", "")
            await ctx.event_bus.publish({**event_payload, "context_id": context_id})
        except Exception as exc:
            log.warning("Failed to publish switch_conversation to event bus: %s", exc)


def _sender_title(ctx: "Context", sender_conv_id: str) -> str:
    """Best-effort title for the sender conversation, for attribution."""
    from ..web.conversations import ConversationIndex

    try:
        meta = ConversationIndex(ctx.config).get(sender_conv_id)
    except Exception as exc:  # fail-open: attribution must not block delivery
        log.warning("Could not look up sender title for %s: %s", sender_conv_id, exc)
        return ""
    return meta.title if meta else ""


async def _emit_note_event(ctx: "Context", target_conv_id: str, message: dict) -> None:
    """Mirror a passive note into the target's live event stream (#2213).

    Note-mode delivery writes to the archive and the manager's history cache,
    neither of which an open client observes until it reloads. Publishing a
    ``session_note`` event lets a subscribed tab show the note immediately.

    Fail-open by design: the note is already durably stored, so a missing
    event bus or a raising subscriber must not turn delivery into an error.
    """
    payload = {
        "type": "session_note",
        "conv_id": target_conv_id,
        "content": message.get("content", ""),
        "source_conv_id": message.get("source_conv_id", ""),
        "source_title": message.get("source_title", ""),
        "cross_session": bool(message.get("cross_session", False)),
        "timestamp": message.get("timestamp", ""),
    }
    emit = emit_for_ctx(ctx)
    if emit:
        try:
            await emit(target_conv_id, payload)
            return
        except Exception as exc:
            log.warning("Failed to emit session_note event: %s", exc)
    if ctx.event_bus:
        try:
            await ctx.event_bus.publish({**payload, "context_id": getattr(ctx, "context_id", "")})
        except Exception as exc:
            log.warning("Failed to publish session_note to event bus: %s", exc)


async def _notify_decision_request(ctx: "Context", target_conv_id: str, source_label: str, text: str) -> None:
    """Push a high-priority notification when a decision wake lands somewhere unwatched.

    A decision request needs a human. When no client is subscribed to the
    target conversation (nobody is focused on it), the queued wake alone is
    invisible, so emit an immediate high-priority record deep-linking the
    target (``conv://<id>``). Fail-open: the wake is already durably queued,
    so a broken inbox must not turn the send into an error.
    """
    manager = ctx.manager
    if manager is not None and manager.has_subscribers(target_conv_id):
        return
    try:
        await ctx.notify(
            category="decision",
            title=f"Decision needed: {_preview_title(text)}",
            body=(
                f"{source_label} is waiting on a decision. Open the conversation "
                "to answer; your answer will be relayed back via session_send."
            ),
            priority="high",
            link=f"conv://{target_conv_id}",
            conv_id=target_conv_id,
            # Nobody is watching the target — that is why this fires — so the
            # record must bypass deferred delivery (#1664 semantics).
            attended=False,
        )
    except Exception as exc:
        log.warning("decision-request notification for %s failed: %s", target_conv_id, exc)


def _parent_alias_error(alias: str, sender_conv_id: str, *, target: bool) -> str:
    """Clear refusal text when a non-child names the ``parent``/``root`` alias (#2492)."""
    if target:
        return (
            f"[error: target '{alias}' is only available to a delegated child "
            f"conversation — this conversation ({sender_conv_id}) was not spawned "
            "by delegate_task and has no parent. Name a target conversation id "
            "(session_list / session_search), or 'home' for the canonical Home "
            "conversation.]"
        )
    return (
        f"[error: reply_to '{alias}' names 'parent', but this conversation "
        f"({sender_conv_id}) is not a delegated child and has no parent. Leave "
        "reply_to unset to relay the answer back to the sending conversation, "
        "or name a conversation owned by the user.]"
    )


def _resolve_send_aliases(
    config,
    target_conv_id: str,
    reply_to: str,
    expects_decision: bool,
    sender_conv_id: str,
    username: str,
) -> tuple[str, str, str]:
    """Resolve the send aliases that need no conversation id.

    ``home``/``lobby``/``default`` resolve to the user's canonical Home
    conversation, lazily creating it when it has never been opened
    (#2341) — the same handling :func:`tool_session_switch` applies.
    ``parent``/``root`` give a delegated child a named return channel to
    the conversation that delegated it (#2492): ``parent_conv_id_of``
    splits at the FIRST ``--child-`` marker, so for a grandchild "parent"
    is the top-level session owner. A non-child sender has no parent, so
    naming the alias is a clear refusal, never a self-target.

    Returns ``(target_conv_id, reply_target, error)``. ``reply_target``
    is resolved only when ``expects_decision`` (an empty value defaults
    to the sending conversation); a literal reply id must name a
    conversation owned by the same user. ``error`` carries refusal text
    when the sender names ``parent`` without being a delegated child
    ("" otherwise). Non-alias inputs pass through unchanged.
    """
    # Deferred import: matches the call sites' cycle-avoidance pattern.
    from ..web.conversations import ConversationIndex

    index = ConversationIndex(config)
    target = target_conv_id.strip()
    reply = reply_to.strip() if expects_decision else ""
    sender_parent = parent_conv_id_of(sender_conv_id)

    if target.lower() in HOME_ALIASES:
        target = index.get_or_create_home(username).conv_id
    elif target.lower() in PARENT_ALIASES:
        if sender_parent is None:
            return target, reply, _parent_alias_error(target.lower(), sender_conv_id, target=True)
        target = sender_parent

    if expects_decision:
        if reply.lower() in HOME_ALIASES:
            reply = index.get_or_create_home(username).conv_id
        elif reply.lower() in PARENT_ALIASES:
            if sender_parent is None:
                return target, reply, _parent_alias_error(reply.lower(), sender_conv_id, target=False)
            reply = sender_parent
        elif reply:
            reply_meta = index.get(reply)
            if reply_meta is None or reply_meta.user_id != username:
                return (
                    target,
                    reply,
                    (
                        f"[error: reply_to '{reply_to}' is not a conversation owned by "
                        f"user '{username}'. Use session_list or session_search to find "
                        "a valid target, or 'home' for the canonical Home conversation.]"
                    ),
                )
        if not reply:
            # Default relay target: back to the sending conversation (#2341).
            reply = sender_conv_id

    return target, reply, ""


async def tool_session_send(
    ctx: "Context",
    target_conv_id: str,
    text: str,
    cross_session: bool = False,
    mode: str = "wake",
    expects_decision: bool = False,
    reply_to: str = "",
) -> ToolResult:
    """Post an asynchronous message to the session root, a child, or (with
    ``cross_session=True``) any conversation owned by the same user."""
    sender_conv_id = _resolve_conv_id(ctx)
    if not sender_conv_id:
        return ToolResult(text="[error: session_send requires a conversation id; none on ctx]")
    if not target_conv_id or not text or not text.strip():
        return ToolResult(text="[error: session_send needs a non-empty target_conv_id and text]")
    if mode not in ("wake", "note"):
        return ToolResult(text=f"[error: session_send mode must be 'wake' or 'note', got '{mode}']")

    username = _resolve_username(ctx)

    # Alias resolution (#2341, #2492): `home`/`lobby` name the user's
    # canonical Home conversation; `parent`/`root` name the conversation
    # that delegated this task. A non-child naming `parent` is a clear
    # refusal here, never a self-target.
    target_conv_id, reply_target, alias_error = _resolve_send_aliases(
        ctx.config, target_conv_id, reply_to, expects_decision, sender_conv_id, username
    )
    if alias_error:
        return ToolResult(text=alias_error)

    if target_conv_id == sender_conv_id:
        return ToolResult(
            text=f"[error: session_send cannot target the sending conversation itself ({target_conv_id})]"
        )

    # Scope guard: the target must be the sender's session root or a child
    # of that root. Anything else is a cross-session send — refused unless
    # the caller opts in with cross_session=True (#1114: messaging stays
    # inside one parent+children session; #2177: explicit opt-in).
    session_root = parent_conv_id_of(sender_conv_id) or sender_conv_id
    in_session = target_conv_id == session_root or is_child_conv_id(target_conv_id, session_root)
    if not in_session:
        if not cross_session:
            return ToolResult(
                text=(
                    f"[error: refused — target conversation {target_conv_id} is outside this "
                    f"session (sender {sender_conv_id}; session root {session_root}). "
                    "session_send can only reach the session root or children of it; pass "
                    "cross_session=true to dispatch to another session owned by the user.]"
                )
            )
        # Cross-session opt-in: the target must be a real conversation
        # owned by the same user (the same population session_list and
        # session_search surface).
        from ..web.conversations import ConversationIndex

        target_meta = ConversationIndex(ctx.config).get(target_conv_id)
        if target_meta is None or target_meta.user_id != username:
            return ToolResult(
                text=(
                    f"[error: refused — cross-session target {target_conv_id} is not a "
                    f"conversation owned by user '{username}'. Use session_list or "
                    "session_search to find a valid target.]"
                )
            )

    source_title = _sender_title(ctx, sender_conv_id) if cross_session else ""
    source_label = (
        f"session '{source_title}' (`{sender_conv_id}`)" if source_title else f"conversation `{sender_conv_id}`"
    )

    if mode == "note":
        # Passive delivery: append the note to the target's transcript
        # archive so it is present on the next resume, without triggering
        # a wake turn (#2177). Archive writes are blocking file I/O.
        if cross_session:
            note = (
                f"[Message from {source_label} — out-of-band cross-session dispatch. "
                "No reply is expected; do not send an automatic response.]\n\n"
                f"{text}"
            )
        else:
            note = (
                f"[Session message from conversation `{sender_conv_id}` — passive note, "
                "no wake turn and no reply expected.]\n\n"
                f"{text}"
            )
        try:
            from ..archive import append_message, now_iso
            from ..web.conversations import ConversationIndex

            # `source` marks the row as runtime-injected rather than
            # user-authored (#2213). Without it the transcript renders a
            # peer's note as something the user typed, and
            # `auto_titling.count_user_turns` counts it as a real turn.
            message = {
                "role": "user",
                "content": note,
                "timestamp": now_iso(),
                "source": "session_note",
                "source_conv_id": sender_conv_id,
                "source_title": source_title,
                "cross_session": cross_session,
            }
            # Only the archive append is blocking file I/O; it runs off the
            # event loop. The index touch stays ON the loop: ConversationIndex's
            # non-atomic _load/_save read-modify-write is only safe when it
            # runs synchronously on the event loop (see web/conversations.py),
            # so a worker-thread touch could interleave with loop-thread index
            # mutations and lose an update.
            await asyncio.to_thread(append_message, ctx.config, target_conv_id, message)
            ConversationIndex(ctx.config).touch(target_conv_id)
            # A conversation already loaded in this process serves turns from
            # its cached in-memory history, so update that cache too or the
            # note would be invisible until the next process start.
            if ctx.manager is not None:
                await ctx.manager.append_note_to_history(target_conv_id, message)
            # An open tab on the target shows nothing without this: the
            # archive append and index touch are invisible until the client
            # reloads history, so a delivered note looks like silence
            # (#2213). Fail-open — a missing event bus must not lose the note.
            await _emit_note_event(ctx, target_conv_id, message)
        except Exception as exc:
            log.warning("session_send note from %s to %s failed: %s", sender_conv_id, target_conv_id, exc)
            return ToolResult(text=f"[error: appending session note failed: {exc}]")
        return ToolResult(
            text=(
                f"Session note appended to {target_conv_id}'s transcript (no wake turn; "
                "it will be present when the conversation next runs)."
            ),
            data={
                "target_conv_id": target_conv_id,
                "source_conv_id": sender_conv_id,
                "mode": "note",
                "cross_session": cross_session,
            },
        )

    manager = ctx.manager
    if manager is None:
        return ToolResult(text="[error: session_send requires a ConversationManager; no manager on ctx]")

    # The delivered turn runs from a bare prompt with no history, so the
    # handling agent needs the sender's identity to route a reply.
    if expects_decision:
        # Decision-request semantics (#2341): unlike the generic wrappers
        # below, this invites a reply — a human-relayed one. The target
        # presents the question to the user and relays the answer back to
        # the waiting session; that relay is expected, not a loop.
        prompt = (
            f"[Decision request from {source_label}]\n\n"
            f"{text}\n\n"
            "(This turn was triggered by an out-of-band decision request from "
            "another of the user's sessions, not a user message. Present this "
            "question to the user and ask for their decision. When the user "
            f"answers, relay the answer back by calling "
            f"`session_send(target_conv_id='{reply_target}', text=<the user's "
            "answer>)`. A human-answered relay like this is expected; do not "
            "send any other automatic response.)"
        )
    elif cross_session:
        # Loop guard (#2177): a cross-session message must not draw a bare
        # automatic acknowledgement, or two sessions can ping-pong wake
        # turns. It still earns a reacting turn (#2423): the target acts
        # when the message calls for it, and BACKGROUND_WAKE_OK is
        # reserved for messages that need nothing.
        prompt = (
            f"[Message from {source_label}]\n\n"
            f"{text}\n\n"
            "(This turn was triggered by an out-of-band cross-session message from "
            "another of the user's sessions, not a user message. React to the "
            "message: if it calls for action, act on it. Do not send a bare "
            "automatic acknowledgement — answer BACKGROUND_WAKE_OK only if the "
            "message needs nothing.)"
        )
    else:
        prompt = (
            f"[Session message from conversation `{sender_conv_id}`]\n\n"
            f"{text}\n\n"
            "(This turn was triggered by an asynchronous session message, not a "
            "user message. Reply via `session_send` to the sending conversation "
            "if one is needed, or answer BACKGROUND_WAKE_OK to end silently.)"
        )

    meta_extra: dict = {}
    if cross_session:
        meta_extra["cross_session"] = True
        meta_extra["source_title"] = source_title
    if expects_decision:
        meta_extra["expects_decision"] = True
        meta_extra["reply_to"] = reply_target

    try:
        future = await deliver_session_message(
            manager,
            target_conv_id,
            sender_conv_id,
            prompt,
            user_id=ctx.user_id,
            metadata_extra=meta_extra or None,
        )
    except Exception as exc:
        log.warning("session_send from %s to %s failed: %s", sender_conv_id, target_conv_id, exc)
        return ToolResult(text=f"[error: delivering session message failed: {exc}]")

    # Both flags are declared on the manager's TurnFuture (#1352); see
    # scheduled_wakes.py for the established read idiom.
    if future.sibling_dropped is True:
        # Sibling ping-pong guard (#2300): the target child already handled
        # too many sibling wakes in the window — two specialists replying to
        # each other would otherwise loop indefinitely.
        return ToolResult(
            text=(
                f"[error: session message to {target_conv_id} was dropped by the sibling "
                "ping-pong guard — that child has already handled too many sibling wake "
                "messages in the current window, so it looks like two children are "
                "replying to each other in a loop. Let the conversation finish, or "
                "coordinate through the session root instead.]"
            )
        )
    if future.rate_limited is True:
        return ToolResult(
            text=(
                f"[error: session message to {target_conv_id} was dropped by the wake rate "
                "limiter — too many wakes in the current window; retry later.]"
            )
        )
    if expects_decision:
        # The wake is durably queued; pushing the attention notification is
        # best-effort on top of it (#2341).
        await _notify_decision_request(ctx, target_conv_id, source_label, text)
    queued = future.queued is True
    detail = " (will run after the conversation's current turn)" if queued else ""
    return ToolResult(
        text=f"Session message queued for delivery to {target_conv_id}{detail}.",
        data={
            "target_conv_id": target_conv_id,
            "source_conv_id": sender_conv_id,
            "mode": "wake",
            "cross_session": cross_session,
            "expects_decision": expects_decision,
            "reply_to": reply_target if expects_decision else "",
            "queued": queued,
        },
    )


def _resolve_username(ctx: "Context") -> str:
    """Resolve the active human username for session lookups."""
    username = getattr(ctx, "username", None)
    if username:
        return str(username)
    if ctx.user_id:
        parts = ctx.user_id.split("-")
        if len(parts) >= 2 and parts[0] == "web":
            return parts[1]
        return ctx.user_id
    return "lmorchard"


async def tool_session_list(ctx: "Context", limit: int = 10, include_archived: bool = False) -> ToolResult:
    """List recent conversation sessions."""
    from ..web.conversations import ConversationIndex

    username = _resolve_username(ctx)
    index = ConversationIndex(ctx.config)
    convs = index.list_for_user(username, include_archived=include_archived)
    if not convs:
        return ToolResult(text="No conversation sessions found.", data={"sessions": []})

    limit = max(1, min(int(limit), 50))
    selected = convs[:limit]
    lines = [f"Found {len(selected)} recent session(s):"]
    results_data = []
    for c in selected:
        is_home = is_home_conv_id(c.conv_id)
        tags = []
        if is_home:
            tags.append("Home")
        if c.agent_profile:
            tags.append(f"specialist: {c.agent_profile}")
        if c.archived:
            tags.append("Archived")
        tag = f" [{' / '.join(tags)}]" if tags else ""
        lines.append(f"- `{c.conv_id}`: **{c.title}**{tag} (updated {c.updated_at[:16].replace('T', ' ')})")
        results_data.append(
            {
                "conv_id": c.conv_id,
                "title": c.title,
                "updated_at": c.updated_at,
                "is_home": is_home,
                "archived": c.archived,
                "agent_profile": c.agent_profile,
            }
        )
    return ToolResult(text="\n".join(lines), data={"sessions": results_data})


async def tool_session_search(ctx: "Context", query: str, limit: int = 5, include_archived: bool = False) -> ToolResult:
    """Search conversation sessions by title and message content."""
    if not query or not query.strip():
        return ToolResult(text="[error: session_search requires a non-empty query]")

    username = _resolve_username(ctx)
    limit = max(1, min(int(limit), 20))
    # Archive reads are blocking file I/O; keep them off the event loop.
    hits = await asyncio.to_thread(
        search_sessions,
        ctx.config,
        username,
        query,
        limit=limit,
        include_archived=include_archived,
    )

    if not hits:
        return ToolResult(text=f"No sessions found matching '{query}'", data={"matches": []})

    lines = [f"Found {len(hits)} session(s) matching '{query}':"]
    results_data = []
    for hit in hits:
        c = hit.meta
        is_home = is_home_conv_id(c.conv_id)
        tags = []
        if is_home:
            tags.append("Home")
        if c.archived:
            tags.append("Archived")
        tag = f" [{' / '.join(tags)}]" if tags else ""
        line = f"- `{c.conv_id}`: **{c.title}**{tag} (updated {c.updated_at[:16].replace('T', ' ')})"
        if hit.snippet and hit.matched_role:
            line += f' (matched {hit.matched_role} message: "{hit.snippet}")'
        lines.append(line)
        results_data.append(
            {
                "conv_id": c.conv_id,
                "title": c.title,
                "updated_at": c.updated_at,
                "is_home": is_home,
                "archived": c.archived,
                "matched_role": hit.matched_role,
                "snippet": hit.snippet,
            }
        )
    return ToolResult(text="\n".join(lines), data={"matches": results_data})


async def tool_session_switch(ctx: "Context", conv_id: str, reason: str = "") -> ToolResult:
    """Instruct the client (web UI, voice companion, mobile app) to switch to another conversation."""
    if not conv_id or not conv_id.strip():
        return ToolResult(text="[error: session_switch requires a non-empty conv_id]")

    from ..web.conversations import ConversationIndex

    username = _resolve_username(ctx)
    index = ConversationIndex(ctx.config)

    target_conv_id = conv_id.strip()
    if target_conv_id.lower() in HOME_ALIASES:
        home_conv = index.get_or_create_home(username)
        target_conv_id = home_conv.conv_id
        target_title = home_conv.title
    else:
        meta = index.get(target_conv_id)
        if meta is None:
            return ToolResult(text=f"[error: conversation '{target_conv_id}' not found in index]")
        target_title = meta.title

    sender_conv_id = _resolve_conv_id(ctx)
    if sender_conv_id:
        await _emit_switch_event(ctx, sender_conv_id, target_conv_id, target_title, reason)

    msg = f"Switching client to session '{target_title}' (`{target_conv_id}`)."
    if reason:
        msg += f" Reason: {reason}"
    return ToolResult(
        text=msg,
        data={
            "target_conv_id": target_conv_id,
            "title": target_title,
            "reason": reason,
        },
    )


async def tool_session_home(ctx: "Context", reason: str = "") -> ToolResult:
    """Switch the client to the canonical Home conversation."""
    return await tool_session_switch(ctx, "home", reason=reason or "Returning to Home")


async def tool_session_create(
    ctx: "Context",
    title: str = "",
    initial_topic: str = "",
    initial_prompt: str = "",
    switch: bool = True,
    background: bool = False,
    agent: str = "",
) -> ToolResult:
    """Create a new conversation session, optionally switching the client into it.

    When ``initial_prompt`` is set, the prompt is submitted as the first user
    turn of the new conversation (#2124), so the new session starts working
    on it right away instead of opening empty. This is not a fork: the new
    session starts with only the first user turn, no copied history.

    With ``switch=False`` (or the ``background=True`` alias) the session is
    created and persisted (and its kickoff turn queued) without emitting the
    client switch event, so the user's active conversation stays put (#2176).
    This lets the agent stage background sessions for later review or
    parallel work.

    When ``agent`` names a discovered specialist profile (``agents/<name>.md``
    with ``mode: session`` or ``all``), the new session boots as a standalone
    workbench pinned to that profile (#2301): the binding sidecar, pinned
    skills, and resolved model are persisted before the kickoff turn queues,
    so the specialist identity survives daemon restarts. ``subagent``-only
    profiles are rejected — use ``delegate_task(agent=...)`` for those. A
    profile's ``initialPrompt`` is prepended to (or defaults) the kickoff.
    """
    from ..web.conversations import ConversationIndex

    # Specialist workbench resolution (#2301): validate before creating
    # anything, so a rejected profile never leaves an orphan session.
    profile = None
    agent_name = agent.strip()
    if agent_name:
        from ..agents import load_agent_profile  # deferred: circular dep

        profile = load_agent_profile(ctx.config, agent_name)
        if profile is None:
            return ToolResult(
                text=(
                    f"[error: unknown agent profile '{agent_name}'; no agents/{agent_name}.md was "
                    "discovered. Use delegate_task's agent catalog to find delegation-eligible "
                    "profiles, or session_list to see existing sessions.]"
                )
            )
        if profile.mode == "subagent":
            return ToolResult(
                text=(
                    f"[error: agent profile '{profile.name}' is subagent-only (mode: subagent) and "
                    "cannot back a standalone session; use delegate_task(agent=...) to consult it.]"
                )
            )

    # Claude Code initialPrompt semantics: a profile's opening prompt is
    # prepended to (or defaults) the kickoff, so the specialist's setup
    # instructions always reach the new session before the user's task.
    kickoff_parts: list[str] = []
    if profile is not None and profile.initial_prompt.strip():
        kickoff_parts.append(profile.initial_prompt.strip())
    caller_kickoff = (initial_prompt or initial_topic).strip()
    if caller_kickoff:
        kickoff_parts.append(caller_kickoff)
    kickoff = "\n\n".join(kickoff_parts)

    username = _resolve_username(ctx)
    index = ConversationIndex(ctx.config)
    conv_title = title.strip() or initial_topic.strip() or "New session"
    # A caller kickoff prompt makes a good default title when none was given.
    if not title.strip() and caller_kickoff:
        conv_title = _preview_title(caller_kickoff) or conv_title
    elif conv_title == "New session" and profile is not None:
        # A workbench launched for a named specialist is best titled by it;
        # previewing the profile's boilerplate opening prompt would say less.
        conv_title = profile.name
    new_conv = index.create(username, title=conv_title, agent_profile=profile.name if profile else "")

    if profile is not None:
        # Persist the specialist identity BEFORE the kickoff turn queues, so
        # the first turn (and every later one) restores it from disk.
        _persist_specialist_binding(
            ctx.config,
            new_conv.conv_id,
            profile,
            active_model=ctx.active_model or "",
            manager=ctx.manager,
        )

    sender_conv_id = _resolve_conv_id(ctx)

    kickoff_error = ""
    queued = False
    if kickoff:
        manager = ctx.manager
        if manager is None:
            kickoff_error = "session_create requires a ConversationManager to submit initial_prompt"
        else:
            from ..conversation_manager import TurnKind

            def context_setup(turn_ctx) -> None:
                turn_ctx.channel_name = "web"
                turn_ctx.transport = "web"

            try:
                future = await manager.enqueue_turn(
                    new_conv.conv_id,
                    kind=TurnKind.USER,
                    prompt=kickoff,
                    user_id=ctx.user_id or username,
                    context_setup=context_setup,
                    metadata={"source_conv_id": sender_conv_id, "session_kickoff": True},
                )
                queued = future.queued is True
            except Exception as exc:
                log.warning("session_create kickoff turn failed for %s: %s", new_conv.conv_id, exc)
                kickoff_error = str(exc)

    switched = bool(switch and not background and sender_conv_id)
    if switched:
        await _emit_switch_event(
            ctx,
            sender_conv_id,
            new_conv.conv_id,
            new_conv.title,
            f"Created new session: {new_conv.title}",
        )

    data = {
        "target_conv_id": new_conv.conv_id,
        "title": new_conv.title,
        "initial_prompt": bool(kickoff),
        "switched": switched,
        "agent": profile.name if profile is not None else "",
    }
    where = (
        f"Created and switched client to new session '{new_conv.title}'"
        if switched
        else f"Created new session '{new_conv.title}' in the background without switching the client"
    )
    if kickoff_error:
        return ToolResult(
            text=f"{where} (`{new_conv.conv_id}`), but the initial prompt could not be submitted: {kickoff_error}",
            data=data,
        )
    if not kickoff:
        return ToolResult(
            text=f"{where} (`{new_conv.conv_id}`).",
            data=data,
        )
    detail = " (it will run after the conversation's current turn)" if queued else ""
    return ToolResult(
        text=(f"{where} (`{new_conv.conv_id}`). Queued the initial prompt as its first user turn{detail}."),
        data={**data, "queued": queued},
    )


def _preview_title(text: str, limit: int = 60) -> str:
    """First line of ``text`` cut to ``limit`` characters at a word break."""
    first_line = text.strip().splitlines()[0].strip() if text.strip() else ""
    if len(first_line) <= limit:
        return first_line
    cut = first_line[:limit]
    last_space = cut.rfind(" ")
    if last_space > limit // 2:
        cut = cut[:last_space]
    return cut + "..."


def _resolve_specialist_toolset(config, profile) -> set[str]:
    """The tool allowlist for a standalone specialist session (#2301).

    Mirrors :func:`delegate`'s specialist scoping: the profile's declared
    non-MCP ``tools`` list is resolved against core tools and the tools its
    pinned skills provide. A pinned skill supplies implementations only; it
    cannot add a name. MCP access comes solely from the profile's declared
    servers/wildcards, and ``disallowed-tools`` plus the default shell deny
    win over everything. A profile that declares no tools gets an empty set:
    a specialist must explicitly enable every tool.

    The caller's own ``tools.allowed`` is deliberately NOT intersected: a
    new top-level session belongs to the user, not to the conversation
    that minted it. Trust is enforced upstream — discovery strips
    capability-granting fields from workspace-tier profiles
    (``skills.grants_capability``), so a workspace profile can never
    pre-approve tools here.
    """
    from ..agents import resolve_profile_tool_names, specialist_denied_tools  # deferred: circular dep
    from ..mcp_client import get_registry  # deferred: matches tools/ convention
    from .delegate import _resolve_profile_mcp_names  # deferred: circular dep

    declared = resolve_profile_tool_names(config, profile)
    all_tools = set(declared)
    mcp_names = _resolve_profile_mcp_names(profile, get_registry())
    if mcp_names is not None:
        all_tools |= mcp_names
    return all_tools - specialist_denied_tools(profile)


def _resolve_specialist_model(config, profile, caller_model: str) -> str:
    """The profile's preferred model for a standalone session (#2301).

    Delegates to :func:`decafclaw.agents.resolve_profile_model`, shared with the
    delegate path so a stale ``model:`` pin warns in both places instead of
    inheriting the caller's model silently (#2489).
    """
    from ..agents import resolve_profile_model  # deferred: circular dep

    return resolve_profile_model(config, profile, caller_model)


def _persist_specialist_binding(config, conv_id: str, profile, *, active_model: str = "", manager=None) -> str:
    """Persist a standalone session's specialist identity before its first turn (#2301).

    Writes the same ``agent_profile.json`` sidecar :mod:`delegate` writes
    for children — with ``is_child=False`` — plus the pinned skills' state
    and (when resolved) the active-model flag/archive row. Every later
    turn that targets ``conv_id`` restores the identity through
    ``agent.py``'s ``_setup_turn_state``, so the workbench survives
    daemon restarts. Returns the resolved model name ("" when none).

    Takes the pieces of ``ctx`` it needs (``config``, the caller's active
    model, the manager) as arguments so non-tool callers — the web
    ``POST /api/conversations`` route (#2339) — can share the exact
    persistence path.
    """
    from ..agents import resolve_profile_skills, specialist_denied_tools  # deferred: circular dep
    from ..archive import append_message  # deferred: circular dep
    from ..persistence import AgentProfileBinding, write_agent_profile_binding, write_skills_state
    from .skill_tools import _compute_skill_hash  # deferred: circular dep

    allowed = _resolve_specialist_toolset(config, profile)
    denied = specialist_denied_tools(profile)
    model = _resolve_specialist_model(config, profile, active_model)

    write_agent_profile_binding(
        config,
        conv_id,
        AgentProfileBinding(
            agent_profile=profile.name,
            is_child=False,
            parent_conv_id="",
            allowed_tools=sorted(allowed),
            disallowed_tools=sorted(denied),
            model=model,
        ),
    )

    pinned = resolve_profile_skills(config, profile)
    if pinned:
        # Record the pinned skills' activation state so the sidecar merge
        # in `_setup_turn_state` keeps them active across restarts. Their
        # bodies ride in the specialist prompt, so `_apply_agent_profile_
        # binding` marks them `body_in_prompt` and the composer never
        # renders them twice.
        write_skills_state(config, conv_id, {s.name: _compute_skill_hash(s) for s in pinned})

    if manager is not None and model:
        # Teach the manager the model so streaming/UI resolve it from the
        # kickoff turn, and archive the model row the reload path scans.
        manager.set_flag(conv_id, "active_model", model)
        append_message(config, conv_id, {"role": "model", "content": model})

    return model


SESSION_TOOLS = {
    "session_send": tool_session_send,
    "session_list": tool_session_list,
    "session_search": tool_session_search,
    "session_switch": tool_session_switch,
    "session_home": tool_session_home,
    "session_create": tool_session_create,
}


SESSION_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Send a message to another conversation in this session tree, or cross-session.",
        "function": {
            "name": "session_send",
            "description": (
                "Send an asynchronous message to another conversation. By "
                "default the target must be inside the sender's session — "
                "the session root (parent) conversation or a child of it. "
                "Pass cross_session=true to deliver to ANY "
                "conversation owned by the user (find ids with "
                "session_list or session_search); the delivered message is "
                "attributed to the sending session. Cross-session sends are "
                "wake by default — the target reacts on a queued turn and "
                "acts when the message calls for it — and must not be "
                "auto-replied to. Pass 'home' (or 'lobby') as the target to "
                "deliver to the user's canonical Home conversation, creating "
                "it if needed. Pass 'parent' (or 'root') as the target from "
                "a delegated child to deliver to the conversation that "
                "delegated this task — for a nested child, 'parent' "
                "resolves to the top-level session owner. Delivered as a "
                "wake turn: it queues "
                "behind any in-flight turn in the target conversation and "
                "never interrupts it. This does NOT return the target's "
                "reply — a reply, if any, arrives later as a session "
                "message back to you. mode='note' is an explicit opt-in "
                "for FYI-only traffic: a passive "
                "dispatch appended to the target's transcript "
                "without triggering a wake turn. Use "
                "expects_decision=true for an attention request: the "
                "target presents the question to the user and relays the "
                "human's answer back to reply_to (default: this "
                "conversation) via session_send; an unwatched target also "
                "gets a high-priority notification. Use this for "
                "fire-and-forget progress reports or non-blocking requests "
                "while you keep working; use `delegate_task` instead when "
                "you need a sub-agent's result back synchronously."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_conv_id": {
                        "type": "string",
                        "description": (
                            "Conversation id of the recipient: the session "
                            "root, or a child of it (``{root}--child-...``). "
                            "With cross_session=true, any conversation id "
                            "owned by the user (see session_list / "
                            "session_search); other targets are refused. "
                            "'home' (or 'lobby') resolves to the user's "
                            "canonical Home conversation. 'parent' (or "
                            "'root') resolves to the conversation that "
                            "delegated this task — delegated children only."
                        ),
                    },
                    "text": {
                        "type": "string",
                        "description": "Message body delivered to the target conversation.",
                    },
                    "cross_session": {
                        "type": "boolean",
                        "description": (
                            "Set true to deliver to a conversation outside "
                            "this session tree (default false). The target "
                            "must be owned by the same user; the delivered "
                            "message is attributed to the sending session "
                            "and wakes the target into a reacting turn (a "
                            "bare automatic acknowledgement is not expected)."
                        ),
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["wake", "note"],
                        "description": (
                            "Delivery mode: 'wake' (default) queues a wake "
                            "turn so the target reacts to the message behind "
                            "its in-flight work; 'note' is an explicit opt-in "
                            "for FYI-only traffic: it appends the message "
                            "to the target's transcript as a passive note, "
                            "present when it next runs, with no wake turn."
                        ),
                    },
                    "expects_decision": {
                        "type": "boolean",
                        "description": (
                            "Mark this wake as an attention/decision request "
                            "(default false). The target presents the "
                            "question to the user and relays the human's "
                            "answer back to reply_to via session_send; if "
                            "no client is watching the target, a "
                            "high-priority notification deep-links it. "
                            "Only meaningful with mode='wake'."
                        ),
                    },
                    "reply_to": {
                        "type": "string",
                        "description": (
                            "Conversation id the target should relay the "
                            "user's answer back to (used with "
                            "expects_decision=true). Defaults to the "
                            "sending conversation. Accepts 'home'/'lobby' "
                            "for the canonical Home conversation and "
                            "'parent'/'root' for the sender's parent "
                            "(delegated children only)."
                        ),
                    },
                },
                "required": ["target_conv_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "List recent sessions with ids, titles, and update times.",
        "function": {
            "name": "session_list",
            "description": (
                "List recent conversation sessions for the active user, showing "
                "conversation IDs, titles, and last updated timestamps. Use this "
                "to see available sessions or find a session to switch into."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of sessions to return (default 10, max 50).",
                    },
                    "include_archived": {
                        "type": "boolean",
                        "description": "Whether to include archived sessions (default false).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": False,
        "summary": "Search past sessions by topic, keyword, or title.",
        "function": {
            "name": "session_search",
            "description": (
                "Search past conversation sessions by topic, keyword, or title. "
                "Searches session titles plus the user's and assistant's message "
                "text, and returns matching conversation IDs, titles, and a "
                "matched excerpt ranked by relevance and recency. Use this when "
                "the user asks to return to, resume, or check an earlier "
                "conversation or project."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": ("Keywords or search phrase matching session titles or message content."),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of matching sessions to return (default 5).",
                    },
                    "include_archived": {
                        "type": "boolean",
                        "description": "Whether to include archived sessions (default false).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Tell the client to switch to another conversation.",
        "function": {
            "name": "session_switch",
            "description": (
                "Instruct the connected client (voice companion, web UI, mobile app) "
                "to redirect its active conversation view to another conversation. "
                "Pass 'home' or 'lobby' to return to the canonical home conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "conv_id": {
                        "type": "string",
                        "description": "Target conversation ID to switch to, or 'home'/'lobby'.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Optional human-readable explanation of why the switch was made.",
                    },
                },
                "required": ["conv_id"],
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Tell the client to return to the Home conversation.",
        "function": {
            "name": "session_home",
            "description": (
                "Instruct the connected client (voice companion, web UI, mobile app) "
                "to return to the canonical global Home conversation — the "
                "user's interactive attention desk."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Optional reason for returning home.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "priority": "normal",
        "writes": True,
        "summary": "Create a new conversation session, optionally switching the client to it.",
        "function": {
            "name": "session_create",
            "description": (
                "Create a dedicated new conversation session and, by default, "
                "switch the client into it. Use when starting a new project, "
                "topic, or when the user asks for a fresh thread. Pass "
                "initial_prompt to start the new session with a kickoff prompt "
                'as its first user turn. Pass agent="<name>" to boot the new '
                "session as a standalone specialist workbench pinned to an "
                "agents/<name>.md profile (mode: session or all): the session "
                "runs with the profile's stripped prompt, pinned skills, "
                "narrowed toolset, and preferred model, and survives restarts. "
                "subagent-only profiles are rejected — use delegate_task for "
                "those. Pass switch=false to create the session "
                "in the background without moving the user's active view; it "
                "still appears in their session list for later review."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Title for the new conversation session.",
                    },
                    "initial_topic": {
                        "type": "string",
                        "description": "Optional topic or description for the session.",
                    },
                    "initial_prompt": {
                        "type": "string",
                        "description": (
                            "Optional kickoff prompt submitted as the new session's "
                            "first user turn. The new session starts with only this "
                            "prompt (no copied history, unlike a fork) and the agent "
                            "begins working on it immediately. Use this to hand a "
                            "side mission or a condensed task briefing to a fresh "
                            "session. With agent=, a profile's own opening prompt is "
                            "prepended to this text."
                        ),
                    },
                    "agent": {
                        "type": "string",
                        "description": (
                            "Optional specialist profile name (agents/<name>.md with "
                            "mode: session or all). The new session boots as a "
                            "standalone interactive workbench pinned to that profile: "
                            "stripped specialist prompt, pinned skills, narrowed "
                            "toolset, and the profile's preferred model — persisted "
                            "per conversation, so it survives restarts. Unlike "
                            "delegate_task, nothing is activated in your own session "
                            "and the new session keeps its interactive user-facing "
                            "tools. subagent-only profiles are rejected here."
                        ),
                    },
                    "switch": {
                        "type": "boolean",
                        "description": (
                            "Whether to redirect the client into the new session "
                            "(default true). Set false to create the session in the "
                            "background without moving the user's active view; the "
                            "session is still persisted, its initial_prompt is still "
                            "queued, and it appears in the session list."
                        ),
                    },
                    "background": {
                        "type": "boolean",
                        "description": (
                            "Alias for switch=false: create the session in the "
                            "background without switching the client (default false)."
                        ),
                    },
                },
            },
        },
    },
]
