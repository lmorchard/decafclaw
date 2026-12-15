"""Tests for session-scoped asynchronous inter-conversation messaging (#1114)."""

import asyncio

import pytest

from decafclaw.conversation_manager import ConversationManager, TurnFuture, TurnKind
from decafclaw.events import EventBus
from decafclaw.media import ToolResult
from decafclaw.session_messaging import deliver_session_message, is_child_conv_id, parent_conv_id_of
from decafclaw.tools.session_tools import tool_session_send


@pytest.fixture
def ctx(config):
    """ctx fixture with a ConversationManager attached (required for delivery)."""
    from decafclaw.context import Context

    bus = EventBus()
    context = Context(config=config, event_bus=bus)
    context.conv_id = "test-conv"
    context.channel_id = "test-channel"
    context.user_id = "testuser"
    context.manager = ConversationManager(config, bus)
    return context


class TestChildConvIdConventions:
    def test_child_conv_id_detected(self):
        assert is_child_conv_id("parent-abc--child-xyz", "parent-abc") is True
        assert is_child_conv_id("parent-abc--child-xyz", "parent-other") is False

    def test_standalone_conv_id_not_child(self):
        assert is_child_conv_id("standalone", "standalone") is False
        assert is_child_conv_id("standalone", "") is False

    def test_parent_conv_id_of_child(self):
        assert parent_conv_id_of("parent-abc--child-xyz") == "parent-abc"

    def test_parent_conv_id_of_standalone_is_none(self):
        assert parent_conv_id_of("standalone") is None
        assert parent_conv_id_of("") is None


class TestDeliverSessionMessage:
    @pytest.mark.asyncio
    async def test_deliver_enqueues_wake_turn_in_target(self, ctx, monkeypatch):
        """deliver_session_message enqueues a WAKE turn into the target conv."""
        captured = {}

        async def fake_enqueue(
            conv_id,
            *,
            kind,
            prompt,
            history=None,
            context_setup=None,
            user_id="",
            archive_text="",
            attachments=None,
            command_ctx=None,
            wiki_page=None,
            task_mode=None,
            metadata=None,
        ):
            captured["conv_id"] = conv_id
            captured["kind"] = kind
            captured["prompt"] = prompt
            captured["history"] = history
            captured["context_setup"] = context_setup
            captured["user_id"] = user_id
            captured["metadata"] = metadata
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(None)
            return fut

        monkeypatch.setattr(ctx.manager, "enqueue_turn", fake_enqueue)
        fut = await deliver_session_message(
            ctx.manager,
            "test-conv--child-abc123",
            "test-conv",
            "status update please",
            user_id="testuser",
        )

        assert fut is not None
        assert captured["conv_id"] == "test-conv--child-abc123"
        assert captured["kind"] is TurnKind.WAKE
        assert captured["prompt"] == "status update please"
        assert captured["history"] is None or captured["history"] == []
        assert captured["context_setup"] is None
        assert captured["user_id"] == "testuser"
        assert (captured["metadata"] or {}).get("source_conv_id") == "test-conv"
        assert (captured["metadata"] or {}).get("session_message") is True

    @pytest.mark.asyncio
    async def test_deliver_propagates_manager_errors(self, ctx, monkeypatch):
        """Delivery errors surface (fail-open policy is at the caller)."""

        async def fake_enqueue(*args, **kwargs):
            raise RuntimeError("bus overloaded")

        monkeypatch.setattr(ctx.manager, "enqueue_turn", fake_enqueue)
        with pytest.raises(RuntimeError):
            await deliver_session_message(ctx.manager, "test-conv", "test-conv", "hello")


class TestDeliverSessionMessageBusyPath:
    """Real-manager tests for the never-interrupts delivery guarantee.

    The busy path is load-bearing (#1114 success condition 3) and the
    unit tests above stub `enqueue_turn` entirely, so these run the real
    ConversationManager queue — with `turn_on_new_message="cancel"`,
    the adversarial setting under which a USER-kind delivery would
    cancel the in-flight turn.
    """

    @pytest.fixture
    def wake_config(self, config):
        config.agent.turn_on_new_message = "cancel"
        config.llm.streaming = False
        return config

    @pytest.mark.asyncio
    async def test_delivered_wake_queues_and_never_cancels_in_flight_turn(self, wake_config, monkeypatch):
        manager = ConversationManager(wake_config, EventBus())
        conv_id = "sess-conv"
        source_conv_id = f"{conv_id}--child-abc123"

        first_started = asyncio.Event()
        release_first = asyncio.Event()
        order = []

        async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
            if user_message == "first turn":
                order.append("first-start")
                first_started.set()
                await release_first.wait()
                order.append("first-end")
                return ToolResult(text="first done")
            order.append(f"wake:{user_message}")
            return ToolResult(text="wake done")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        first_future = await manager.enqueue_turn(conv_id, kind=TurnKind.USER, prompt="first turn", user_id="testuser")
        await asyncio.wait_for(first_started.wait(), 5.0)

        # Deliver while the target is mid-turn: must queue, not interrupt.
        fut = await deliver_session_message(manager, conv_id, source_conv_id, "peer status update", user_id="testuser")
        assert fut.queued is True
        assert not first_future.done()

        release_first.set()
        first_result = await asyncio.wait_for(first_future, 5.0)
        wake_result = await asyncio.wait_for(fut, 5.0)

        # The in-flight turn ran to completion (not cancelled), and the
        # delivered wake turn handled the message afterward.
        assert first_result is not None and first_result.text == "first done"
        assert wake_result is not None and wake_result.text == "wake done"
        assert order == ["first-start", "first-end", "wake:peer status update"]

    @pytest.mark.asyncio
    async def test_delivered_wake_runs_immediately_when_idle(self, wake_config, monkeypatch):
        """With no in-flight turn, the delivered wake starts a turn at once."""
        manager = ConversationManager(wake_config, EventBus())
        conv_id = "idle-conv"

        async def fake_run_agent_turn(ctx, user_message, history, **kwargs):
            return ToolResult(text="handled")

        monkeypatch.setattr("decafclaw.agent.run_agent_turn", fake_run_agent_turn)

        fut = await deliver_session_message(manager, conv_id, "other-conv", "ping", user_id="testuser")
        assert fut.queued is False
        result = await asyncio.wait_for(fut, 5.0)
        assert result is not None and result.text == "handled"


@pytest.fixture
def deliver_mock(monkeypatch):
    """Stub the delivery primitive; returns the captured-kwargs holder."""
    captured = {}

    async def fake_deliver(manager, target, source, text, *, user_id="", context_setup=None, metadata_extra=None):
        captured["manager"] = manager
        captured["target"] = target
        captured["source"] = source
        captured["text"] = text
        captured["user_id"] = user_id
        captured["metadata_extra"] = metadata_extra
        fut = TurnFuture()
        fut.set_result(None)
        fut.queued = False
        fut.rate_limited = False
        return fut

    monkeypatch.setattr("decafclaw.tools.session_tools.deliver_session_message", fake_deliver)
    return captured


class TestSessionSendTool:
    """The agent-facing producer: session-scoped validation + delivery."""

    @pytest.mark.asyncio
    async def test_child_sends_to_session_root(self, ctx, deliver_mock):
        ctx.conv_id = "test-conv--child-abc123"
        result = await tool_session_send(ctx, "test-conv", "progress: half done")

        assert "queued for delivery to test-conv" in result.text
        assert deliver_mock["target"] == "test-conv"
        assert deliver_mock["source"] == "test-conv--child-abc123"
        assert deliver_mock["manager"] is ctx.manager
        assert deliver_mock["user_id"] == "testuser"
        # Bare-prompt attribution so the handling agent can route a reply.
        assert "test-conv--child-abc123" in deliver_mock["text"]
        assert "progress: half done" in deliver_mock["text"]

    @pytest.mark.asyncio
    async def test_parent_sends_to_own_child(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, "test-conv--child-def456", "push update")

        assert "queued for delivery to test-conv--child-def456" in result.text
        assert deliver_mock["target"] == "test-conv--child-def456"
        assert deliver_mock["source"] == "test-conv"

    @pytest.mark.asyncio
    async def test_cross_session_send_refused(self, ctx, deliver_mock):
        ctx.conv_id = "unrelated-root"
        result = await tool_session_send(ctx, "test-conv", "hello?")

        assert result.text.startswith("[error:")
        assert "outside this session" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_self_send_refused(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, "test-conv", "note to self")

        assert result.text.startswith("[error:")
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_no_manager_returns_error(self, config, deliver_mock):
        from decafclaw.context import Context

        bare = Context(config=config, event_bus=EventBus())
        bare.conv_id = "test-conv"
        bare.user_id = "testuser"
        bare.manager = None
        result = await tool_session_send(bare, "test-conv--child-abc", "hi")

        assert result.text.startswith("[error:")
        assert "no manager" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_empty_text_refused(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, "test-conv", "   ")

        assert result.text.startswith("[error:")
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_rate_limited_delivery_reports_drop(self, ctx, monkeypatch):
        async def fake_deliver(manager, target, source, text, *, user_id="", context_setup=None, metadata_extra=None):
            fut = TurnFuture()
            fut.set_result(None)
            fut.queued = False
            fut.rate_limited = True
            return fut

        monkeypatch.setattr("decafclaw.tools.session_tools.deliver_session_message", fake_deliver)
        result = await tool_session_send(ctx, "test-conv--child-abc", "hello")

        assert result.text.startswith("[error:")
        assert "rate limiter" in result.text

    @pytest.mark.asyncio
    async def test_delivery_error_returns_error_result(self, ctx, monkeypatch):
        async def fake_deliver(*args, **kwargs):
            raise RuntimeError("bus overloaded")

        monkeypatch.setattr("decafclaw.tools.session_tools.deliver_session_message", fake_deliver)
        result = await tool_session_send(ctx, "test-conv--child-abc", "hello")

        assert result.text.startswith("[error:")
        assert "bus overloaded" in result.text


class TestSessionSendCrossSession:
    """Cross-session opt-in dispatch to any conversation owned by the user (#2177)."""

    @pytest.mark.asyncio
    async def test_cross_session_refused_without_opt_in(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        target = ConversationIndex(ctx.config).create("testuser", title="Promotion Dossier")
        ctx.conv_id = "unrelated-root"

        result = await tool_session_send(ctx, target.conv_id, "hello?")

        assert result.text.startswith("[error:")
        assert "outside this session" in result.text
        assert "cross_session=true" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_cross_session_opt_in_delivers_with_attribution(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        # Register the sender (with a title for attribution) and a target
        # conversation owned by the same user.
        index.get_or_create("source-session", "testuser", title="Morning Briefing")
        target = index.create("testuser", title="Promotion Dossier")
        ctx.conv_id = "source-session"

        result = await tool_session_send(ctx, target.conv_id, "Found a relevant spark for you.", cross_session=True)

        assert "queued for delivery to" in result.text
        assert deliver_mock["target"] == target.conv_id
        assert deliver_mock["source"] == "source-session"
        # Attribution: source session id and title in the delivered prompt.
        assert "Morning Briefing" in deliver_mock["text"]
        assert "source-session" in deliver_mock["text"]
        assert "Found a relevant spark for you." in deliver_mock["text"]
        # Loop guard (#2177) survives the react-by-default change (#2423):
        # a bare automatic acknowledgement is still forbidden, but the
        # prompt invites action instead of prohibiting reaction, and
        # BACKGROUND_WAKE_OK is reserved for messages that need nothing.
        prompt = deliver_mock["text"]
        assert "act on it" in prompt
        assert "do not send a bare automatic acknowledgement" in prompt.lower()
        assert "BACKGROUND_WAKE_OK" in prompt
        assert "No reply is expected" not in prompt
        assert deliver_mock["metadata_extra"] == {"cross_session": True, "source_title": "Morning Briefing"}
        assert result.data["cross_session"] is True
        assert result.data["mode"] == "wake"

    @pytest.mark.asyncio
    async def test_cross_session_unknown_target_refused(self, ctx, deliver_mock):
        ctx.conv_id = "unrelated-root"

        result = await tool_session_send(ctx, "no-such-conversation", "hello?", cross_session=True)

        assert result.text.startswith("[error:")
        assert "not a conversation owned by user" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_cross_session_other_users_conversation_refused(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        other = ConversationIndex(ctx.config).create("someone-else", title="Private Dossier")
        ctx.conv_id = "unrelated-root"

        result = await tool_session_send(ctx, other.conv_id, "hello?", cross_session=True)

        assert result.text.startswith("[error:")
        assert "not a conversation owned by user" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_cross_session_self_send_still_refused(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, "test-conv", "note to self", cross_session=True)

        assert result.text.startswith("[error:")
        assert deliver_mock == {}


class TestSessionSendHomeTarget:
    """`home`/`lobby` targets resolve to the user's canonical Home conversation (#2341).

    Mirrors ``tool_session_switch``: the alias resolves through
    ``ConversationIndex.get_or_create_home`` instead of requiring the literal
    ``web-<user>-home`` id or failing when Home has not been created yet.
    """

    @pytest.mark.asyncio
    async def test_home_alias_resolves_and_creates_missing_home(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        ctx.conv_id = "unrelated-root"
        index = ConversationIndex(ctx.config)
        assert index.get("web-testuser-home") is None  # Home not opened yet

        result = await tool_session_send(ctx, "home", "Need a decision on the router restart.", cross_session=True)

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "web-testuser-home"
        assert result.data["target_conv_id"] == "web-testuser-home"
        # Resolution lazily created the Home conversation in the index.
        assert index.get("web-testuser-home") is not None

    @pytest.mark.asyncio
    async def test_lobby_alias_still_accepted(self, ctx, deliver_mock):
        """Backwards compatibility: `lobby` keeps resolving to Home."""
        result = await tool_session_send(ctx, "lobby", "FYI only.", cross_session=True)

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "web-testuser-home"

    @pytest.mark.asyncio
    async def test_home_alias_is_case_and_whitespace_insensitive(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, " HOME ", "check", cross_session=True)

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "web-testuser-home"

    @pytest.mark.asyncio
    async def test_home_sender_resolving_to_self_is_refused(self, ctx, deliver_mock):
        """A sender that IS Home cannot decision-request itself via the alias."""
        from decafclaw.web.conversations import ConversationIndex

        ConversationIndex(ctx.config).get_or_create_home("testuser")
        ctx.conv_id = "web-testuser-home"

        result = await tool_session_send(ctx, "home", "note to self", cross_session=True)

        assert result.text.startswith("[error:")
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_note_mode_to_home_appends_without_wake(self, config, deliver_mock):
        """`mode='note'` to the Home alias appends to Home's transcript, no wake turn."""
        from decafclaw.archive import read_archive
        from decafclaw.context import Context

        bare = Context(config=config, event_bus=EventBus())
        bare.conv_id = "some-other-session"
        bare.user_id = "testuser"
        bare.manager = None  # note mode needs no manager

        result = await tool_session_send(bare, "home", "Passive status update.", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        assert deliver_mock == {}  # no wake turn enqueued

        rows = read_archive(config, "web-testuser-home")
        assert len(rows) == 1
        assert "Passive status update." in rows[0]["content"]
        assert result.data["target_conv_id"] == "web-testuser-home"
        assert result.data["mode"] == "note"


class TestSessionSendParentAlias:
    """A delegated child can name its parent as the send target (#2492).

    ``parent``/``root`` resolve to the already-computed session root, so a
    specialist child has a return channel to the conversation that delegated
    it without knowing or being told any conversation id.
    """

    @pytest.mark.asyncio
    async def test_child_parent_alias_resolves_to_parent_conv(self, ctx, deliver_mock):
        ctx.conv_id = "test-conv--child-abc123"
        result = await tool_session_send(ctx, "parent", "progress: half done")

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "test-conv"
        assert deliver_mock["source"] == "test-conv--child-abc123"
        assert result.data["target_conv_id"] == "test-conv"
        # Bare-prompt attribution so the parent can route a reply.
        assert "test-conv--child-abc123" in deliver_mock["text"]
        assert "progress: half done" in deliver_mock["text"]

    @pytest.mark.asyncio
    async def test_root_synonym_resolves_like_parent(self, ctx, deliver_mock):
        ctx.conv_id = "test-conv--child-abc123"
        result = await tool_session_send(ctx, "ROOT", "synonym check")

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "test-conv"

    @pytest.mark.asyncio
    async def test_alias_is_case_and_whitespace_insensitive(self, ctx, deliver_mock):
        ctx.conv_id = "test-conv--child-abc123"
        result = await tool_session_send(ctx, " Parent ", "spaced alias")

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "test-conv"

    @pytest.mark.asyncio
    async def test_grandchild_parent_alias_resolves_to_session_root(self, ctx, deliver_mock):
        """``parent_conv_id_of`` splits at the FIRST ``--child-`` marker, so a
        grandchild's "parent" is the top-level session owner — the documented
        meaning of the alias for nested children (#2492)."""
        ctx.conv_id = "test-conv--child-aaa111--child-bbb222"
        result = await tool_session_send(ctx, "parent", "report from the grandchild")

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "test-conv"
        assert result.data["target_conv_id"] == "test-conv"

    @pytest.mark.asyncio
    async def test_non_child_parent_alias_is_clear_error(self, ctx, deliver_mock):
        """A non-child naming 'parent' gets a clear error, never a
        self-target: its session root is itself."""
        ctx.conv_id = "standalone-conv"
        result = await tool_session_send(ctx, "parent", "who is my parent?")

        assert result.text.startswith("[error:")
        assert "parent" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_note_mode_to_parent_appends_without_wake(self, config, deliver_mock):
        """``mode='note'`` to the parent alias appends to the parent's
        transcript with no turn started (#2492 acceptance criterion)."""
        from decafclaw.archive import read_archive
        from decafclaw.context import Context

        bare = Context(config=config, event_bus=EventBus())
        bare.conv_id = "note-parent--child-n1"
        bare.user_id = "testuser"
        bare.manager = None  # note mode needs no manager

        result = await tool_session_send(bare, "parent", "Passive status.", mode="note")

        assert not result.text.startswith("[error:")
        assert deliver_mock == {}  # no wake turn enqueued

        rows = read_archive(config, "note-parent")
        assert len(rows) == 1
        assert "Passive status." in rows[0]["content"]
        assert result.data["target_conv_id"] == "note-parent"
        assert result.data["mode"] == "note"

    @pytest.mark.asyncio
    async def test_decision_request_to_parent_defaults_reply_to_child(self, ctx, deliver_mock):
        """``expects_decision=true`` from a child: the human's answer relays
        back to the child that asked (default reply_to is the sending
        conversation, which is the child)."""
        ctx.conv_id = "test-conv--child-abc123"
        result = await tool_session_send(ctx, "parent", "Retry or skip?", expects_decision=True)

        assert not result.text.startswith("[error:")
        assert deliver_mock["target"] == "test-conv"
        assert deliver_mock["metadata_extra"]["expects_decision"] is True
        assert deliver_mock["metadata_extra"]["reply_to"] == "test-conv--child-abc123"

    @pytest.mark.asyncio
    async def test_decision_request_reply_to_parent_alias_resolves(self, ctx, deliver_mock):
        ctx.conv_id = "sess-root--child-a"
        result = await tool_session_send(ctx, "sess-root--child-b", "Decide?", expects_decision=True, reply_to="parent")

        assert not result.text.startswith("[error:")
        assert deliver_mock["metadata_extra"]["reply_to"] == "sess-root"

    @pytest.mark.asyncio
    async def test_decision_request_reply_to_parent_from_non_child_refused(self, ctx, deliver_mock):
        ctx.conv_id = "standalone-conv"
        result = await tool_session_send(ctx, "test-conv", "Decide?", expects_decision=True, reply_to="parent")

        assert result.text.startswith("[error:")
        assert "reply_to" in result.text
        assert deliver_mock == {}


class TestSessionSendDecisionRequest:
    """Explicit attention/decision-request wakes (#2341).

    ``expects_decision=True`` distinguishes a human-decision request from
    the generic cross-session *no reply is expected* wrapper: the target
    presents the question to the user and relays the human's answer back to
    ``reply_to`` via ``session_send``. When the target has no live
    subscriber (nobody focused on it), a high-priority notification
    deep-links the target conversation.
    """

    @pytest.mark.asyncio
    async def test_decision_request_prompt_replaces_no_reply_guard(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        index.get_or_create("source-session", "testuser", title="Burndown Runner")
        ctx.conv_id = "source-session"

        result = await tool_session_send(
            ctx, "home", "Retry or skip the session that hit model 502?", cross_session=True, expects_decision=True
        )

        assert not result.text.startswith("[error:")
        prompt = deliver_mock["text"]
        assert "Retry or skip the session that hit model 502?" in prompt
        # Distinct from the generic cross-session wrapper: the prompt asks
        # for a human-relayed reply instead of forbidding any reply.
        assert "No reply is expected" not in prompt
        assert "do not send an automatic response" not in prompt
        # The relay instruction names the conversation to reply to.
        assert "source-session" in prompt
        assert "session_send" in prompt
        # Metadata carries the decision semantics for the delivered turn.
        assert deliver_mock["metadata_extra"]["expects_decision"] is True
        assert deliver_mock["metadata_extra"]["reply_to"] == "source-session"
        assert result.data["expects_decision"] is True

    @pytest.mark.asyncio
    async def test_decision_request_reply_to_home_alias_resolves(self, ctx, deliver_mock):
        result = await tool_session_send(
            ctx, "test-conv--child-abc", "Decide: patch now or tomorrow?", expects_decision=True, reply_to="home"
        )

        assert not result.text.startswith("[error:")
        assert deliver_mock["metadata_extra"]["reply_to"] == "web-testuser-home"
        assert "web-testuser-home" in deliver_mock["text"]

    @pytest.mark.asyncio
    async def test_decision_request_unknown_reply_to_refused(self, ctx, deliver_mock):
        result = await tool_session_send(
            ctx, "test-conv--child-abc", "Decide?", expects_decision=True, reply_to="no-such-conversation"
        )

        assert result.text.startswith("[error:")
        assert "reply_to" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_decision_request_other_users_conversation_reply_to_refused(self, ctx, deliver_mock):
        from decafclaw.web.conversations import ConversationIndex

        ConversationIndex(ctx.config).create("someone-else", title="Private Dossier")

        result = await tool_session_send(
            ctx, "test-conv--child-abc", "Decide?", expects_decision=True, reply_to="web-someone-else-deadbeef"
        )

        assert result.text.startswith("[error:")
        assert "reply_to" in result.text
        assert deliver_mock == {}

    @pytest.mark.asyncio
    async def test_decision_wake_notifies_when_target_unwatched(self, ctx, deliver_mock):
        """No live subscriber on the target => high-priority notification."""
        from decafclaw.notifications import read_inbox
        from decafclaw.web.conversations import ConversationIndex

        ConversationIndex(ctx.config).get_or_create_home("testuser")
        assert not ctx.manager.has_subscribers("web-testuser-home")

        result = await tool_session_send(
            ctx, "home", "May I restart the homelab router?", cross_session=True, expects_decision=True
        )

        assert not result.text.startswith("[error:")
        records, _ = read_inbox(ctx.config)
        decisions = [r for r in records if r.category == "decision"]
        assert len(decisions) == 1
        rec = decisions[0]
        assert rec.priority == "high"
        assert rec.conv_id == "web-testuser-home"
        assert rec.link == "conv://web-testuser-home"
        assert "router" in rec.title or "router" in rec.body

    @pytest.mark.asyncio
    async def test_decision_wake_does_not_notify_when_target_watched(self, ctx, deliver_mock):
        """A live subscriber on the target means the user is focused there."""
        from decafclaw.notifications import read_inbox
        from decafclaw.web.conversations import ConversationIndex

        ConversationIndex(ctx.config).get_or_create_home("testuser")
        ctx.manager.subscribe("web-testuser-home", lambda event: None)

        await tool_session_send(
            ctx, "home", "May I restart the homelab router?", cross_session=True, expects_decision=True
        )

        records, _ = read_inbox(ctx.config)
        assert [r for r in records if r.category == "decision"] == []

    @pytest.mark.asyncio
    async def test_decision_wake_notification_failure_does_not_fail_delivery(self, ctx, deliver_mock, monkeypatch):
        """The wake is already queued; a broken inbox must not error the send."""
        from decafclaw import notifications as notifications_mod

        async def boom(*args, **kwargs):
            raise RuntimeError("inbox down")

        monkeypatch.setattr(notifications_mod, "notify", boom)

        result = await tool_session_send(
            ctx, "home", "May I restart the router?", cross_session=True, expects_decision=True
        )

        assert not result.text.startswith("[error:")
        assert "queued for delivery" in result.text

    @pytest.mark.asyncio
    async def test_rate_limited_decision_wake_does_not_notify(self, ctx, monkeypatch):
        from unittest.mock import AsyncMock

        from decafclaw.conversation_manager import TurnFuture

        async def fake_deliver(*args, **kwargs):
            fut = TurnFuture()
            fut.set_result(None)
            fut.queued = False
            fut.rate_limited = True
            return fut

        monkeypatch.setattr("decafclaw.tools.session_tools.deliver_session_message", fake_deliver)
        notify_mock = AsyncMock()
        monkeypatch.setattr(ctx, "notify", notify_mock)

        result = await tool_session_send(ctx, "home", "Decide?", cross_session=True, expects_decision=True)

        assert result.text.startswith("[error:")
        notify_mock.assert_not_awaited()


class TestSessionSendNoteMode:
    """Passive 'note' delivery appends to the transcript without a wake turn (#2177)."""

    @pytest.mark.asyncio
    async def test_note_mode_appends_to_transcript_without_manager(self, config, deliver_mock):
        from decafclaw.archive import read_archive
        from decafclaw.context import Context
        from decafclaw.web.conversations import ConversationIndex

        bare = Context(config=config, event_bus=EventBus())
        bare.conv_id = "note-sender"
        bare.user_id = "testuser"
        bare.manager = None  # note mode needs no manager
        index = ConversationIndex(config)
        target = index.create("testuser", title="Spike Session")

        result = await tool_session_send(bare, target.conv_id, "A contextual spark.", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        assert "Session note appended" in result.text
        assert deliver_mock == {}  # no wake turn enqueued

        rows = read_archive(config, target.conv_id)
        assert len(rows) == 1
        assert rows[0]["role"] == "user"
        assert "A contextual spark." in rows[0]["content"]
        assert "note-sender" in rows[0]["content"]
        assert result.data["mode"] == "note"
        assert result.data["cross_session"] is True

    @pytest.mark.asyncio
    async def test_note_mode_cross_session_attributes_source(self, ctx, deliver_mock):
        from decafclaw.archive import read_archive
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Promotion Dossier")

        result = await tool_session_send(
            ctx,
            target.conv_id,
            "Dispatching this note over.",
            cross_session=True,
            mode="note",
        )

        assert not result.text.startswith("[error:")
        assert deliver_mock == {}
        assert result.data["cross_session"] is True

        rows = read_archive(ctx.config, target.conv_id)
        assert len(rows) == 1
        assert "test-conv" in rows[0]["content"]
        assert "Dispatching this note over." in rows[0]["content"]
        assert "out-of-band cross-session dispatch" in rows[0]["content"]

    @pytest.mark.asyncio
    async def test_note_mode_updates_live_history_for_cached_conversation(self, ctx, deliver_mock):
        """A note reaches a conversation whose history is already cached in-process (#2177 review).

        ``load_history`` serves the in-memory cache for conversations this
        process has already seen; an archive-only append would be invisible
        to their next turn.
        """
        from decafclaw.archive import read_archive
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Cached Session")
        # Populate the manager's live cache the way a conversation that has
        # already run in this process would.
        ctx.manager.set_initial_history(target.conv_id, [{"role": "user", "content": "prior turn"}])
        assert ctx.manager.load_history(target.conv_id) == [{"role": "user", "content": "prior turn"}]

        result = await tool_session_send(ctx, target.conv_id, "note while cached", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        assert deliver_mock == {}  # no wake turn enqueued

        # The next turn's history (the manager cache) includes the note...
        history = ctx.manager.load_history(target.conv_id)
        assert len(history) == 2
        assert history[1]["role"] == "user"
        assert "note while cached" in history[1]["content"]
        # ...and so does the archive, for a future process.
        rows = read_archive(ctx.config, target.conv_id)
        assert len(rows) == 1
        assert "note while cached" in rows[0]["content"]

    @pytest.mark.asyncio
    async def test_note_mode_index_touch_runs_on_event_loop(self, ctx, deliver_mock, monkeypatch):
        """ConversationIndex.touch must stay on the event loop thread (#2177 review).

        Its non-atomic _load/_save read-modify-write is only safe when it
        runs synchronously on the event loop; a worker-thread touch can
        interleave with loop-thread index mutations and lose an update.
        """
        import threading

        from decafclaw.web.conversations import ConversationIndex

        loop_thread = threading.current_thread()
        touched = []

        def spy_touch(self, conv_id):
            touched.append(threading.current_thread())

        monkeypatch.setattr(ConversationIndex, "touch", spy_touch)
        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Touched Session")

        result = await tool_session_send(ctx, target.conv_id, "touch me", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        assert touched, "index touch was never called"
        assert all(t is loop_thread for t in touched)

    @pytest.mark.asyncio
    async def test_unknown_mode_refused(self, ctx, deliver_mock):
        result = await tool_session_send(ctx, "test-conv--child-abc", "hello", mode="shout")

        assert result.text.startswith("[error:")
        assert deliver_mock == {}


class TestSessionNoteObservableOutcomes:
    """What the note's *surfaces* observe, not just what was written (#2213).

    The #2177 tests asserted the archive row and the manager cache. Both are
    delivery-side, so a note could land perfectly and still be invisible to a
    client, indistinguishable from user speech, and counted as a real turn.
    These assert those three observable outcomes directly.
    """

    @pytest.mark.asyncio
    async def test_note_is_tagged_and_excluded_from_user_turn_count(self, ctx, deliver_mock):
        """A note must not advance auto-titling's user-turn cadence (#2213)."""
        from decafclaw.web.auto_titling import count_user_turns
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Cadence Session")

        before = count_user_turns(ctx.config, target.conv_id)
        await tool_session_send(ctx, target.conv_id, "a peer note", cross_session=True, mode="note")
        after = count_user_turns(ctx.config, target.conv_id)

        assert after == before, "session note was counted as a real user turn"

    @pytest.mark.asyncio
    async def test_note_row_carries_provenance_for_rendering(self, ctx, deliver_mock):
        """The archived row must be distinguishable from user speech (#2213)."""
        from decafclaw.archive import read_archive
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Provenance Session")

        await tool_session_send(ctx, target.conv_id, "attributed note", cross_session=True, mode="note")

        (row,) = read_archive(ctx.config, target.conv_id)
        assert row["source"] == "session_note"
        assert row["source_conv_id"] == "test-conv"
        assert row["cross_session"] is True

    @pytest.mark.asyncio
    async def test_note_publishes_live_event_to_target(self, ctx, deliver_mock):
        """An open client must see the note without a history reload (#2213)."""
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Live Session")

        seen: list[dict] = []

        async def subscriber(event: dict) -> None:
            seen.append(event)

        ctx.manager.subscribe(target.conv_id, subscriber)

        result = await tool_session_send(ctx, target.conv_id, "live note", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        assert deliver_mock == {}, "note mode must not enqueue a wake turn"
        (event,) = seen
        assert event["type"] == "session_note"
        assert event["conv_id"] == target.conv_id
        assert "live note" in event["content"]
        assert event["source_conv_id"] == "test-conv"
        assert event["cross_session"] is True

    @pytest.mark.asyncio
    async def test_note_delivery_survives_broken_event_bus(self, ctx, deliver_mock, monkeypatch):
        """A raising emitter must not turn a durable note into an error (#2213)."""
        from decafclaw.archive import read_archive
        from decafclaw.web.conversations import ConversationIndex

        index = ConversationIndex(ctx.config)
        target = index.create("testuser", title="Boom Session")

        async def boom(conv_id, event):
            raise RuntimeError("event bus down")

        monkeypatch.setattr(ctx.manager, "emit", boom)

        result = await tool_session_send(ctx, target.conv_id, "still saved", cross_session=True, mode="note")

        assert not result.text.startswith("[error:")
        rows = read_archive(ctx.config, target.conv_id)
        assert len(rows) == 1
        assert "still saved" in rows[0]["content"]


class TestSessionNoteProviderHygiene:
    """Session-note provenance is archive metadata, never provider input (#2213)."""

    def test_strip_archive_metadata_removes_note_provenance(self):
        from decafclaw.context_pipeline import _strip_archive_metadata

        msg = {
            "role": "user",
            "content": "a peer note",
            "source": "session_note",
            "source_conv_id": "conv-a",
            "source_title": "Sender",
            "cross_session": True,
        }

        assert _strip_archive_metadata(msg) == {"role": "user", "content": "a peer note"}

    def test_strip_archive_metadata_keeps_user_rows_untouched(self):
        """A real user row with no archive metadata passes through unchanged."""
        from decafclaw.context_pipeline import _strip_archive_metadata

        msg = {"role": "user", "content": "typed by a person"}

        assert _strip_archive_metadata(msg) is msg

    def test_strip_archive_metadata_removes_wake_attribution(self):
        """A wake turn's sender attribution is archive-only too (#2286).

        Without this the ``source: session_wake`` marker would ride a provider
        request on the assistant row; stricter endpoints reject unknown keys.
        """
        from decafclaw.context_pipeline import _strip_archive_metadata

        msg = {
            "role": "assistant",
            "content": "",
            "suppress_user_message": True,
            "source": "session_wake",
            "source_conv_id": "conv-a",
            "source_title": "Sender",
        }

        assert _strip_archive_metadata(msg) == {
            "role": "assistant",
            "content": "",
        }


class TestSyntheticClassification:
    def test_session_note_source_is_synthetic(self):
        from decafclaw.web.auto_titling import is_synthetic_user_message

        assert is_synthetic_user_message({"role": "user", "content": "x", "source": "session_note"})

    def test_legacy_note_prefix_is_synthetic(self):
        """Notes archived before the source stamp still must not count (#2213)."""
        from decafclaw.web.auto_titling import is_synthetic_user_message

        cross = "[Message from session 'Other' (`web-x`) — out-of-band cross-session dispatch.]\n\nhi"
        same = "[Session message from conversation `web-x` — passive note, no wake turn.]\n\nhi"

        assert is_synthetic_user_message({"role": "user", "content": cross})
        assert is_synthetic_user_message({"role": "user", "content": same})

    def test_real_user_message_still_counts(self):
        from decafclaw.web.auto_titling import is_synthetic_user_message

        assert not is_synthetic_user_message({"role": "user", "content": "What did we decide about the queue?"})


class TestSessionSendRegistration:
    def test_tool_registered(self):
        from decafclaw.tools import TOOL_DEFINITIONS, TOOLS

        assert "session_send" in TOOLS
        defs = {d["function"]["name"]: d for d in TOOL_DEFINITIONS}
        assert "session_send" in defs
        assert defs["session_send"].get("priority") == "normal"
