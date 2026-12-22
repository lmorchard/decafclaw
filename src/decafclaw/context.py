"""Runtime context — carries config, event bus, and request-scoped state."""

from __future__ import annotations

import asyncio
import copy
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

from .context_types import (
    INTERACTIVE_ONLY_MODES,
    UNATTENDED_TASK_MODES,
    ComposerMode,
    ComposerState,
    TaskMode,
    facility_enabled,
)
from .events import TurnLifecycle
from .llm import call_llm, call_llm_streaming

if TYPE_CHECKING:
    from .agents import AgentProfile


@dataclass
class TokenUsage:
    """Per-turn token counters."""

    total_prompt: int = 0
    total_completion: int = 0
    last_prompt: int = 0
    # Prompt tokens served from the provider's cache (#480). Subset of the
    # prompt totals — measurement only, no billing/behavior implication here.
    total_cached_prompt: int = 0
    last_cached_prompt: int = 0
    # First-vs-repeat call accounting (#2283). The first LLM call of a turn
    # pays the fixed-prefix "rent" (system prompt + tool schemas + HEAD-slot
    # contributions); repeat calls in a multi-step tool-calling turn resend
    # that prefix and mostly hit the provider's prompt cache. Splitting the
    # prompt totals by call position isolates the harness rent from the
    # growing conversation. `llm_calls_recorded` counts the calls folded in
    # so far; the first usage-carrying call is the "first" one.
    llm_calls_recorded: int = 0
    first_call_prompt: int = 0
    repeat_call_prompt: int = 0
    first_call_cached_prompt: int = 0
    repeat_call_cached_prompt: int = 0
    # Post-compaction estimate of the conversation history that survived
    # compaction (#1005). Set by compact_history() on success so the
    # context meter can drop below 100% after a compaction event. When
    # this is non-None, message_complete prefers it over last_prompt
    # (the pre-compaction prompt size that would otherwise report >100%).
    # Cleared as soon as a later LLM call records real usage (#1054) —
    # it is a one-shot fallback for turns with no successful call after
    # the compaction, not a standing override.
    last_compaction_estimate: int | None = None
    # Number of compactions performed during the current turn (#2206).
    compaction_count_this_turn: int = 0
    # Post-compaction estimate preserved across LLM usage updates for turn repetition gating (#2206).
    post_compaction_estimate: int | None = None
    # Flag indicating whether the most recent compaction in this turn brought tokens below threshold (#2206).
    last_compaction_brought_below_threshold: bool = False


@dataclass
class ReminderState:
    """Per-turn scratch for the scoped-reminder gate (#1127).

    Conversation-scoped match counts are seeded lazily from the
    `{conv_dir}/reminders.jsonl` ledger (see `reminders.py`) so budgets survive
    restarts; `injections_this_turn` is the per-turn cap and resets with the
    turn's context. Shared with tool-call forks (shallow copy keeps the same
    object), which is what lets concurrent calls debit one budget.
    """

    match_counts: dict[str, int] = field(default_factory=dict)
    seeded_rules: set[str] = field(default_factory=set)
    injections_this_turn: int = 0


@dataclass
class ToolState:
    """Tool-related state for the current conversation."""

    extra: dict[str, Any] = field(default_factory=dict)
    extra_definitions: list[dict[str, Any]] = field(default_factory=list)
    deferred_pool: list[dict[str, Any]] = field(default_factory=list)
    allowed: set[str] | None = None
    disallowed: set[str] | None = None
    # Read-only delegation (#87). ``shell`` is a single tool that can both read
    # and mutate, so it cannot be split by the ``writes`` flag without removing
    # `gh`/`git` access entirely. Read-only children therefore keep ``shell``
    # and this flag makes ``tool_shell`` refuse any command it cannot prove is
    # non-mutating. False everywhere except a read-only child turn.
    read_only: bool = False
    preapproved: set[str] = field(default_factory=set)
    preapproved_shell_patterns: list[str] = field(default_factory=list)
    llm_approved_shell_patterns: list[str] = field(default_factory=list)
    # Command fingerprints that already received their one aux-judge redirect
    # this turn (#1626). A fresh turn builds a fresh Context, so this resets
    # naturally; `fork_for_tool_call` shares the set object across concurrent
    # shell calls, which is what keeps the budget coherent. Never persisted.
    shell_redirect_fingerprints: set[str] = field(default_factory=set)
    # Scheduled-task overlay: addresses + `@domain.com` suffix patterns
    # that bypass confirmation for the `send_email` tool. Merged with
    # `config.email.allowed_recipients` at check time. Empty for
    # interactive runs.
    preapproved_email_recipients: list[str] = field(default_factory=list)
    current_call_id: str = ""
    # Monotonic time of the last tool_status this tool call published
    # (#1569). `fork_for_tool_call` gives each call its own ToolState, so the
    # generic progress heartbeat reads only its own call's progress.
    last_status_at: float = 0.0
    # Human-readable partial-progress note for a bulk tool call. The timeout
    # watchdog appends it to a timeout/interrupt result so a killed bulk write
    # reports what it already completed (#1687).
    progress_text: str = ""
    # Dynamic tool providers: skill_name → get_tools(ctx) callable.
    # Called each turn to refresh that skill's tools and definitions.
    dynamic_providers: dict[str, Any] = field(default_factory=dict)
    # Tracks which tool names each dynamic provider contributed last turn,
    # so stale entries can be removed when the provider returns fewer tools.
    dynamic_provider_names: dict[str, set[str]] = field(default_factory=dict)
    # The definitions each dynamic provider returned this turn, kept per
    # skill so prompt guidance can be attributed to its owner rather than to
    # whichever same-named definition happens to be active.
    dynamic_provider_definitions: dict[str, list[dict]] = field(default_factory=dict)
    # Names each activated skill contributed, so re-activating a skill whose
    # tools.py was edited can retract the previous generation before
    # registering the new one. Without it a renamed or deleted tool lingers in
    # `extra` forever, advertised to the LLM but backed by dead code from the
    # pre-edit module.
    #
    # Holds the union of the skill's `TOOLS` keys and its declared
    # `TOOL_DEFINITIONS` function names — the two need not agree, and
    # retracting by keys alone orphans a declaration that the next reload
    # duplicates, which providers reject at the provider call (#684).
    skill_tool_names: dict[str, set[str]] = field(default_factory=dict)
    # What each activated skill registered: skill_name -> (tools, definitions).
    # Retraction needs this because shadowing is legal — `execute_tool` checks
    # `extra` before the global registry, so a later-activated skill's tool of
    # the same name genuinely wins. Removing a shadowing name on reload would
    # otherwise take the still-active shadowed skill's version with it, and
    # nothing would remain to rebind from. Insertion order is activation order.
    skill_contributions: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = field(default_factory=dict)
    # Tool names suggested by keyword matching against raw user input.
    # The composer turns deferred matches into archived discovery hints;
    # this set never changes native schema classification (#1257).
    # See docs/tools/preemptive-tool-search.md.
    preempt_matches: set[str] = field(default_factory=set)
    # MCP tool definitions snapshotted for this turn (#1148). Populated at the
    # start of a turn (safe turn boundary) by ContextComposer so late-connecting
    # MCP servers register on the next turn rather than altering tools mid-turn.
    mcp_definitions: list[dict[str, Any]] | None = None
    mcp_frozen: bool = False
    # Tools whose circuit breaker has tripped (#325/#326): the model must not
    # receive their active schema. The composer omits them from the active
    # tool list, labels them ``[degraded: repeated errors]`` in the deferred
    # catalogue, and injects fallback guidance into the system prompt. The
    # trip/reset machinery is owned by #325; this set is the contract it
    # writes and the composer reads. Per-conversation state: a fresh Context
    # per conversation resets degraded status when the conversation restarts.
    tripped_tools: set[str] = field(default_factory=set)


@dataclass
class SkillState:
    """Skill activation state for the current conversation."""

    activated: dict[str, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    # Skill names whose bodies are already part of this turn's prompt — a
    # user-invoked inline command body, or a schedule's required-skills
    # <loaded_skills> block. The composer skips these in <activated_skills>
    # so the body is not sent twice (#1823). Per-turn: a fresh turn context
    # starts empty, and command/schedule setup fills it.
    body_in_prompt: set[str] = field(default_factory=set)
    # Skill names surfaced for this turn by pre-emptive keyword matching
    # against the raw user message only (#1049 — no history, no injected
    # context). Skills already in `activated` (including always-loaded) are
    # excluded. Populated once at turn start by ContextComposer; rendered as
    # an archived tail hint so the agent considers activate_skill
    # without needing a failed-tool round-trip.
    preempt_matches: set[str] = field(default_factory=set)
    # Track authorization errors / security denials (e.g. workspace skill denied on unattended turn)
    activation_denials: list[str] = field(default_factory=list)


class BoundLlmClient:
    """An LLM client bound to a specific config and model name."""

    def __init__(self, config: Any, model_name: str):
        self.config = config
        self.model_name = model_name

    async def __call__(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, **kwargs
    ) -> dict[str, Any]:
        return await call_llm(self.config, messages, tools=tools, model_name=self.model_name, **kwargs)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        streaming: bool = False,
        **kwargs,
    ) -> dict[str, Any]:
        if streaming:
            return await call_llm_streaming(self.config, messages, tools=tools, model_name=self.model_name, **kwargs)
        return await call_llm(self.config, messages, tools=tools, model_name=self.model_name, **kwargs)


class Context:
    """Forkable runtime context inspired by Go's context pattern."""

    def __init__(self, config, event_bus, context_id=None):
        self.config = config
        self.event_bus = event_bus
        self.context_id = context_id or uuid4().hex[:12]

        # Per-conversation identity (kept flat — most accessed fields)
        self.user_id: str = ""
        self.channel_id: str = ""
        self.channel_name: str = ""
        self.thread_id: str = ""
        self.conv_id: str = ""
        self.transport: str = ""

        # Grouped state
        self.tokens = TokenUsage()
        self.tools = ToolState()
        self.skills = SkillState()
        self.composer = ComposerState()

        # The turn's last LLM call performance (#2253): {ttft_ms,
        # completion_tps, model} from the most recent llm_end. Recorded by
        # _call_llm_with_events so the turn's final archived assistant row
        # can persist it for the web client's reload path. Provider-safe
        # replay drops it again (_strip_archive_metadata).
        self.last_llm_call: dict[str, Any] | None = None

        # Scoped reminders (#1127). `reminder_state` holds the budget
        # bookkeeping; `reminder_hits` is the per-turn inbox the dispatch gate
        # writes and the agent loop drains into ephemeral messages. Both live
        # on the ctx because the tool-call forks share them and neither is
        # archived: restore_history must never resurrect a reminder.
        self.reminder_state = ReminderState()
        self.reminder_hits: list[Any] = []

        # Structured heartbeat status (#553): the heartbeat_status tool records
        # {"status": "quiet"|"action_needed", "summary": ...} here during a
        # turn; the agent loop copies the record onto the final ToolResult.data
        # (tools/heartbeat_tools.heartbeat_result_data) so
        # sentinels.is_heartbeat_ok can read the structured verdict instead of
        # parsing text. A mutable dict so the shallow tool-call forks share it
        # with the turn's ctx — the same sharing reminder_hits relies on. Each
        # turn builds a fresh Context, so nothing leaks across turns.
        self.heartbeat_status: dict[str, str] = {}

        # Per-conversation compaction threshold overrides (#1099). The
        # absolute override (integer token budget) and the ratio override
        # (fraction of the model context window to compact at) are externally
        # driven — set per conversation via ConversationManager.set_flag /
        # PATCH /api/conversations — and restored onto the ctx by
        # ConversationManager._restore_per_conv_state through the
        # PersistedTurnState bindings. The agent loop resolves the effective
        # threshold via context_composer.effective_compaction_threshold; the
        # global default rides on config.compaction.threshold_ratio.
        self.compaction_threshold_override: int | None = None
        self.compaction_threshold_ratio_override: float | None = None

        # Per-conversation state (set via fork() overrides)
        self.history: list | None = None
        self.messages: list | None = None
        self.cancelled: asyncio.Event | None = None
        self.steer_event: asyncio.Event | None = None
        self.media_handler: Any = None
        self.on_stream_chunk: Any = None
        self.event_context_id: str = ""  # publish events under this ID instead of context_id
        self._current_iteration: int = 1
        self.is_child: bool = False
        self.parent_is_unattended: bool = False
        self.skip_reflection: bool = False
        # Active specialist profile for this turn (#2299). When set, the
        # composer switches to ComposerMode.SPECIALIST: profile body + pinned
        # skills only, interactive-only hooks off unless the profile's
        # `context` block opts in. Set per turn from discovery.
        self.agent_profile: AgentProfile | None = None
        # Specialist MCP grant for this turn (#2605). None = no specialist
        # profile is active (a general conversation: the <mcp_catalog> block
        # follows per-conversation suppression). A list — possibly empty —
        # when a delegated specialist child is active: the catalog is limited
        # to these declared servers, and an empty grant gets no catalog at
        # all. Set by delegate.py's setup closure because a CHILD_AGENT turn
        # never carries ctx.agent_profile (the child's prompt, including its
        # per-task addenda, rides on config.system_prompt).
        self.specialist_mcp_servers: list[str] | None = None
        self.skip_vault_retrieval: bool = False
        self.skip_memory_extension: bool = False
        self.skip_archive: bool = False
        # Ephemeral conversation flag (#2798): True when this turn runs on a
        # conversation that lives only in memory — no archive, no session
        # directory, no index entry. Set by ConversationManager._build_context
        # from the ephemeral registry; the tool layer reads it to refuse
        # persistent side effects (scheduling, calendar events, background
        # subagents), and the composer mirrors it onto ComposerState so the
        # turn's record carries it without re-reading the conversation.
        # Propagates to tool-call forks automatically (fork_for_tool_call
        # shallow-copies flat fields).
        self.ephemeral: bool = False
        # Explicit per-turn facility overrides (extension/feature name -> bool),
        # applied on top of turn mode and specialist profile policy (#2299).
        self.facility_overrides: dict[str, bool] = {}
        self.wiki_page: str | None = None  # open wiki page from web UI
        self.active_model: str = ""  # named model config from config.model_configs
        # Per-conversation thinking/reasoning level override (#2319). Set
        # externally (web/Mattermost handlers via ``set_flag``); the agent
        # loop passes it to the LLM call, overriding ``ModelConfig.
        # reasoning_effort``. None/empty = "Default" (config or provider
        # native default). Restored from PersistedTurnState each turn.
        self.thinking_level: str | None = None
        # Per-conversation reply style preference (#1284). Set externally
        # (WebSocket ``set_reply_style`` via ``set_flag``); "" / None =
        # default (no style shaping), "voice" = concise spoken replies with
        # verbal tool cover (the ``voice_style`` extension injects the
        # guidance). Restored from PersistedTurnState each turn.
        self.reply_style: str = ""
        # From TurnKind.task_mode_for() (conversation_manager.py): one of the
        # TaskMode members, or INTERACTIVE for an attended user/workflow turn.
        # The canonical partitions are derived from context_types'
        # TASK_MODE_TRAITS (#1355). `is_unattended` reads the UNATTENDED_TASK_MODES
        # partition as an authorization input, so it stays derived from the traits
        # rather than re-enumerated: a stale enumeration invites the misclassification
        # bug that `task_mode is not INTERACTIVE` would be (see #685).
        self.task_mode: TaskMode = TaskMode.INTERACTIVE
        # Turn metadata from ConversationManager.enqueue_turn, verbatim (#2286).
        # Per-turn routing data that the archiving step needs: session messaging
        # reads ``source_conv_id`` / ``source_title`` off it to attribute a
        # delivered peer message on the transcript row. Stays generic here —
        # the keys are the caller's payload, not a Context-level concept.
        self.turn_metadata: dict = {}
        self.request_confirmation: Any = None  # set by ConversationManager
        self.confirmation_active: asyncio.Event = asyncio.Event()
        self.manager: Any = None  # set by ConversationManager
        # ExtensionManager from runner startup; core extensions that expose a
        # direct service (compaction, #1490) are looked up through it.
        self.extension_manager: Any = None
        self.restart_coordinator: Any = None  # RestartCoordinator from runner startup (#1533)
        self.terminal_registry: Any = None  # AgentTerminalHandle, set by ConversationManager
        self._parent_ctx: Any = None
        self._interceptors: dict[TurnLifecycle, list[Callable]] = {}

    def key(self, fallback: str = "unknown") -> str:
        """Canonical conversation key.

        Single source of truth for the ``conv_id or channel_id`` chain: the
        thread ``conv_id`` when set, else the top-level ``channel_id``, else
        ``fallback`` for contexts that carry neither (some scheduled/unattended
        paths). Callers needing a different sentinel (e.g. the notes subsystem's
        ``"default"``) pass it via ``fallback`` rather than re-deriving the chain.
        """
        return self.conv_id or self.channel_id or fallback

    def facility_enabled(
        self,
        name: str,
        *,
        default_modes: frozenset[ComposerMode] = INTERACTIVE_ONLY_MODES,
        mode: ComposerMode | None = None,
    ) -> bool:
        """Return whether a turn facility (extension or composer feature) is active."""
        return facility_enabled(self, name, default_modes=default_modes, mode=mode)

    def _is_hook_enabled(self, hook: Callable) -> bool:
        """Return False when a hook's owning extension is gated off for this turn."""
        owner = getattr(hook, "__self__", None)
        check = getattr(owner, "is_enabled_for_turn", None)
        if callable(check):
            return bool(check(self))
        return True

    def add_interceptor(self, phase: TurnLifecycle, hook: Callable) -> None:
        """Register a hook for a lifecycle phase."""
        if phase not in self._interceptors:
            self._interceptors[phase] = []
        self._interceptors[phase].append(hook)

    def get_interceptors(self, phase: TurnLifecycle) -> list[Callable]:
        """Get active registered hooks for a lifecycle phase in registration order."""
        hooks = list(self._interceptors.get(phase, []))
        if self.event_bus and hasattr(self.event_bus, "get_lifecycle_hooks"):
            hooks.extend(self.event_bus.get_lifecycle_hooks(phase))
        return [hook for hook in hooks if self._is_hook_enabled(hook)]

    def llm(self) -> BoundLlmClient:
        """Return an LLM client configured with the primary model ID."""
        from .model_catalog import effective_active_model

        model_name = effective_active_model(self.config, self.active_model)
        return BoundLlmClient(self.config, model_name)

    def aux_llm(self) -> BoundLlmClient:
        """Return an LLM client configured with the auxiliary model ID, or fallback to primary."""
        from .model_catalog import effective_aux_model

        model_name = effective_aux_model(self.config, self.active_model)
        return BoundLlmClient(self.config, model_name)

    def aux_approval_llm(self) -> BoundLlmClient:
        """Return an LLM client for the shell auto-approval judge (#1213).

        Resolution: sidecar ``aux_approval_model`` pointer →
        ``config.shell.aux_approval_model`` → the legacy ``aux_llm`` chain
        (``auxiliary_model`` → active conversation model → default), so an
        install configured for a cheap aux judge keeps it until a user
        picks a dedicated model.
        """
        from .model_catalog import effective_aux_approval_model

        model_name = effective_aux_approval_model(self.config, self.active_model)
        return BoundLlmClient(self.config, model_name)

    @property
    def is_unattended(self) -> bool:
        """True when a confirmation prompt on this turn cannot reach a human.

        Reads the canonical ``UNATTENDED_TASK_MODES`` partition from context_types
        (#1355): turn kinds where a confirmation prompt is emitted only to subscribers
        of an ephemeral conv_id, so it would block for the confirmation timeout (or
        indefinitely) and is then synthesized into a denial. Deliberately NOT
        ``task_mode is not TaskMode.INTERACTIVE`` — child_agent inherits the parent's
        request_confirmation, so a child of an interactive turn does have someone who
        can answer.
        """
        return self.task_mode in UNATTENDED_TASK_MODES or self.parent_is_unattended

    @classmethod
    def for_task(
        cls,
        config,
        event_bus,
        *,
        user_id: str,
        conv_id: str,
        channel_id: str = "",
        channel_name: str = "",
        active_model: str = "",
        task_mode: TaskMode = TaskMode.INTERACTIVE,
        skip_reflection: bool = True,
        skip_vault_retrieval: bool = True,
        skip_archive: bool = False,
        allowed_tools: set | None = None,
        preapproved_tools: set | None = None,
        preapproved_shell_patterns: list[str] | None = None,
        preapproved_email_recipients: list[str] | None = None,
    ) -> "Context":
        """Create a context for a background task (unattended system task, scheduled task, etc.).

        Provides sensible defaults for non-interactive work: reflection and
        memory context are skipped by default.

        ``task_mode`` should be ``TaskMode.UNATTENDED`` or ``TaskMode.SCHEDULED``
        so that ``run_agent_turn`` can select the matching ``ComposerMode``.
        """
        ctx = cls(config=config, event_bus=event_bus)
        ctx.user_id = user_id
        ctx.conv_id = conv_id
        ctx.channel_id = channel_id
        ctx.channel_name = channel_name
        ctx.active_model = active_model
        ctx.task_mode = task_mode
        ctx.skip_reflection = skip_reflection
        ctx.skip_vault_retrieval = skip_vault_retrieval
        ctx.skip_archive = skip_archive
        if allowed_tools is not None:
            ctx.tools.allowed = allowed_tools
        if preapproved_tools is not None:
            ctx.tools.preapproved = preapproved_tools
        if preapproved_shell_patterns is not None:
            ctx.tools.preapproved_shell_patterns = preapproved_shell_patterns
        if preapproved_email_recipients is not None:
            ctx.tools.preapproved_email_recipients = preapproved_email_recipients
        return ctx

    def fork(self, **overrides) -> "Context":
        """Create a child context with a new ID, sharing the event bus.

        Each fork gets a fresh ComposerState by default, since forks may
        represent unrelated conversations (e.g. Mattermost request contexts
        forked from the long-lived app_ctx).  Callers that want to share
        composer state (same conversation, same turn) should pass
        ``composer=parent.composer`` explicitly.
        """
        config = overrides.pop("config", self.config)
        child = Context(
            config=config,
            event_bus=self.event_bus,
        )
        child.restart_coordinator = self.restart_coordinator
        child.extension_manager = self.extension_manager
        child.manager = self.manager
        child._interceptors = {k: list(v) for k, v in self._interceptors.items()}
        for key, value in overrides.items():
            setattr(child, key, value)
        return child

    def fork_for_tool_call(self, tool_call_id: str) -> "Context":
        """Create a lightweight context fork for a concurrent tool call.

        Shallow-copies the parent so every flat field propagates by default.
        New fields added to ``__init__`` are picked up automatically — no
        per-field copy list to maintain. Sub-objects with intentionally
        different state on the child are overridden explicitly below.

        Special handling:
        - ``tokens``: fresh instance (per-call counters, not accumulated)
        - ``tools``: new ToolState via ``dataclasses.replace`` with
          ``current_call_id`` overridden; inner containers stay shared
        - ``skills`` and ``composer``: shared with parent (shallow copy
          already preserves the reference; concurrent tool calls read
          but don't mutate)
        """
        child = copy.copy(self)
        child.tokens = TokenUsage()
        child.tools = replace(self.tools, current_call_id=tool_call_id)
        child._parent_ctx = self
        return child

    async def publish(self, event_type: str, **kwargs) -> None:
        """Convenience: publish an event with context_id auto-included.

        Automatically includes tool_call_id from tools.current_call_id
        when set, unless explicitly provided in kwargs.
        """
        ctx_id = self.event_context_id or self.context_id
        event = {"type": event_type, "context_id": ctx_id, **kwargs}
        if self.tools.current_call_id and "tool_call_id" not in kwargs:
            event["tool_call_id"] = self.tools.current_call_id
        if event_type == "tool_status":
            # A tool reported its own progress; the generic heartbeat stays
            # quiet for the next interval (#1569).
            self.tools.last_status_at = time.monotonic()
        await self.event_bus.publish(event)

    async def notify(self, **kwargs) -> None:
        """Convenience wrapper: append a notification carrying this ctx's correlation.

        Auto-populates ``conv_id`` from ``self.conv_id`` unless explicitly
        provided, and passes the event bus so channel adapters can fan out.
        See :func:`decafclaw.notifications.notify` for the full API.
        Producers without a ctx should call that function directly with
        an explicit ``event_bus`` argument.
        """
        from .notifications import notify

        kwargs.setdefault("conv_id", self.conv_id or None)
        # A human may be watching an attended turn; unattended turns have no
        # transcript watcher, so their records bypass deferred delivery (#1664).
        kwargs.setdefault("attended", not self.is_unattended)
        await notify(self.config, self.event_bus, **kwargs)
