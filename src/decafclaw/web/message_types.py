"""DO NOT EDIT — regenerate via 'make gen-message-types'

Source: src/decafclaw/web/message_types.json
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict


class WSMessageType(StrEnum):
    """WebSocket wire message types."""

    ASIDE_CREATED = "aside_created"
    ASIDE_RESOLVED = "aside_resolved"
    ASIDE_SNOOZED = "aside_snoozed"
    BACKGROUND_EVENT = "background_event"
    CALENDAR_CHANGED = "calendar_changed"
    CANVAS_UPDATE = "canvas_update"
    CHUNK = "chunk"
    COMMAND_ACK = "command_ack"
    COMMAND_LIST = "command_list"
    COMPACTION_DONE = "compaction_done"
    CONFIRM_REQUEST = "confirm_request"
    CONFIRMATION_RESPONSE = "confirmation_response"
    CONV_HISTORY = "conv_history"
    CONV_RENAMED = "conv_renamed"
    CONV_SELECTED = "conv_selected"
    CONVERSATION_STATUS = "conversation_status"
    CONVERSATION_TRUNCATED = "conversation_truncated"
    ERROR = "error"
    MESSAGE_COMPLETE = "message_complete"
    MODEL_CHANGED = "model_changed"
    MODELS_AVAILABLE = "models_available"
    NOTIFICATION_CREATED = "notification_created"
    NOTIFICATION_READ = "notification_read"
    RECOVERY_DECISION = "recovery_decision"
    REFLECTION_RESULT = "reflection_result"
    REPLY_STYLE_CHANGED = "reply_style_changed"
    SESSION_NOTE = "session_note"
    SHELL_APPROVAL = "shell_approval"
    STICKY_CLEAR = "sticky_clear"
    STICKY_SET = "sticky_set"
    STREAM_STATE = "stream_state"
    SWITCH_CONVERSATION = "switch_conversation"
    THINKING_LEVEL_CHANGED = "thinking_level_changed"
    TOOL_END = "tool_end"
    TOOL_START = "tool_start"
    TOOL_STATUS = "tool_status"
    TURN_COMPLETE = "turn_complete"
    TURN_PROVENANCE = "turn_provenance"
    TURN_START = "turn_start"
    USER_MESSAGE = "user_message"
    VAULT_CHANGED = "vault_changed"
    CANCEL_TURN = "cancel_turn"
    CONFIRM_RESPONSE = "confirm_response"
    EDIT_MESSAGE = "edit_message"
    LIST_COMMANDS = "list_commands"
    LOAD_HISTORY = "load_history"
    SELECT_CONV = "select_conv"
    SEND = "send"
    SET_EFFORT = "set_effort"
    SET_MODEL = "set_model"
    SET_REPLY_STYLE = "set_reply_style"
    SET_THINKING_LEVEL = "set_thinking_level"
    WIDGET_RESPONSE = "widget_response"


KNOWN_MESSAGE_TYPES: frozenset[WSMessageType] = frozenset(WSMessageType)

S2C_MESSAGE_TYPES: frozenset[WSMessageType] = frozenset(
    {
        WSMessageType.ASIDE_CREATED,
        WSMessageType.ASIDE_RESOLVED,
        WSMessageType.ASIDE_SNOOZED,
        WSMessageType.BACKGROUND_EVENT,
        WSMessageType.CALENDAR_CHANGED,
        WSMessageType.CANVAS_UPDATE,
        WSMessageType.CHUNK,
        WSMessageType.COMMAND_ACK,
        WSMessageType.COMMAND_LIST,
        WSMessageType.COMPACTION_DONE,
        WSMessageType.CONFIRM_REQUEST,
        WSMessageType.CONFIRMATION_RESPONSE,
        WSMessageType.CONV_HISTORY,
        WSMessageType.CONV_RENAMED,
        WSMessageType.CONV_SELECTED,
        WSMessageType.CONVERSATION_STATUS,
        WSMessageType.CONVERSATION_TRUNCATED,
        WSMessageType.ERROR,
        WSMessageType.MESSAGE_COMPLETE,
        WSMessageType.MODEL_CHANGED,
        WSMessageType.MODELS_AVAILABLE,
        WSMessageType.NOTIFICATION_CREATED,
        WSMessageType.NOTIFICATION_READ,
        WSMessageType.RECOVERY_DECISION,
        WSMessageType.REFLECTION_RESULT,
        WSMessageType.REPLY_STYLE_CHANGED,
        WSMessageType.SESSION_NOTE,
        WSMessageType.SHELL_APPROVAL,
        WSMessageType.STICKY_CLEAR,
        WSMessageType.STICKY_SET,
        WSMessageType.STREAM_STATE,
        WSMessageType.SWITCH_CONVERSATION,
        WSMessageType.THINKING_LEVEL_CHANGED,
        WSMessageType.TOOL_END,
        WSMessageType.TOOL_START,
        WSMessageType.TOOL_STATUS,
        WSMessageType.TURN_COMPLETE,
        WSMessageType.TURN_PROVENANCE,
        WSMessageType.TURN_START,
        WSMessageType.USER_MESSAGE,
        WSMessageType.VAULT_CHANGED,
    }
)

C2S_MESSAGE_TYPES: frozenset[WSMessageType] = frozenset(
    {
        WSMessageType.CANCEL_TURN,
        WSMessageType.CONFIRM_RESPONSE,
        WSMessageType.EDIT_MESSAGE,
        WSMessageType.LIST_COMMANDS,
        WSMessageType.LOAD_HISTORY,
        WSMessageType.SELECT_CONV,
        WSMessageType.SEND,
        WSMessageType.SET_EFFORT,
        WSMessageType.SET_MODEL,
        WSMessageType.SET_REPLY_STYLE,
        WSMessageType.SET_THINKING_LEVEL,
        WSMessageType.WIDGET_RESPONSE,
    }
)

BIDIRECTIONAL_MESSAGE_TYPES: frozenset[WSMessageType] = frozenset()


# -- TypedDicts (one per wire message) --


class SrvAsideCreated(TypedDict):
    type: Literal[WSMessageType.ASIDE_CREATED]
    aside: dict[str, object]


class SrvAsideResolved(TypedDict):
    type: Literal[WSMessageType.ASIDE_RESOLVED]
    id: str
    status: str


class SrvAsideSnoozed(TypedDict):
    type: Literal[WSMessageType.ASIDE_SNOOZED]
    snooze_until: float


class SrvBackgroundEvent(TypedDict):
    type: Literal[WSMessageType.BACKGROUND_EVENT]
    conv_id: str
    record: dict[str, object]


class SrvCalendarChanged(TypedDict):
    type: Literal[WSMessageType.CALENDAR_CHANGED]
    conv_id: str
    event_id: NotRequired[str]
    action: NotRequired[str]


class SrvCanvasUpdate(TypedDict):
    type: Literal[WSMessageType.CANVAS_UPDATE]
    conv_id: str
    kind: str
    active_tab: str | None
    tab: dict[str, object] | None
    closed_tab_id: NotRequired[str]
    background: NotRequired[bool]


class SrvChunk(TypedDict):
    type: Literal[WSMessageType.CHUNK]
    conv_id: str
    text: NotRequired[str]
    thinking: NotRequired[str]


class SrvCommandAck(TypedDict):
    type: Literal[WSMessageType.COMMAND_ACK]
    conv_id: str
    command: str
    skill: NotRequired[str]


class SrvCommandList(TypedDict):
    type: Literal[WSMessageType.COMMAND_LIST]
    commands: list[dict[str, object]]


class SrvCompactionDone(TypedDict):
    type: Literal[WSMessageType.COMPACTION_DONE]
    conv_id: str
    success: bool
    before_messages: int
    after_messages: int
    elapsed_sec: NotRequired[int]
    estimated_tokens_before: NotRequired[int]
    estimated_tokens_after: NotRequired[int]
    history_tokens_before: NotRequired[int]
    history_tokens_after: NotRequired[int]


class SrvConfirmRequest(TypedDict):
    type: Literal[WSMessageType.CONFIRM_REQUEST]
    conv_id: str
    confirmation_id: str
    action_type: str
    tool: str
    command: str
    suggested_pattern: str
    decline_reason: NotRequired[str]
    message: str
    approve_label: str
    deny_label: str
    tool_call_id: str
    action_data: dict[str, object]
    timeout: NotRequired[int]
    timestamp: NotRequired[str]


class SrvConfirmationResponse(TypedDict):
    type: Literal[WSMessageType.CONFIRMATION_RESPONSE]
    conv_id: str
    confirmation_id: str
    approved: bool
    data: NotRequired[dict[str, object]]
    timed_out: NotRequired[bool]


class SrvConvHistory(TypedDict):
    type: Literal[WSMessageType.CONV_HISTORY]
    conv_id: str
    messages: list[dict[str, object]]
    has_more: bool
    context_limit: int
    read_only: NotRequired[bool]
    estimated_tokens: NotRequired[int]
    context_usage: NotRequired[int]
    active_model: NotRequired[str]
    available_models: NotRequired[list[str]]
    model_groups: NotRequired[list[dict[str, object]]]
    default_model: NotRequired[str]
    thinking_level: NotRequired[str]
    model_capabilities: NotRequired[dict[str, object]]
    turn_active: NotRequired[bool]
    pending_confirmation: NotRequired[dict[str, object]]


class SrvConvRenamed(TypedDict):
    type: Literal[WSMessageType.CONV_RENAMED]
    conv_id: str
    title: str
    updated_at: str


class SrvConvSelected(TypedDict):
    type: Literal[WSMessageType.CONV_SELECTED]
    conv_id: str
    title: NotRequired[str]
    read_only: NotRequired[bool]
    pending_confirmation: NotRequired[dict[str, object]]
    folder: NotRequired[str]
    section: NotRequired[str]


class SrvConversationStatus(TypedDict):
    type: Literal[WSMessageType.CONVERSATION_STATUS]
    conv_id: str
    status: str


class SrvConversationTruncated(TypedDict):
    type: Literal[WSMessageType.CONVERSATION_TRUNCATED]
    conv_id: str
    notice: NotRequired[str]


class SrvError(TypedDict):
    type: Literal[WSMessageType.ERROR]
    message: str
    conv_id: NotRequired[str]
    kind: NotRequired[str]


class SrvMessageComplete(TypedDict):
    type: Literal[WSMessageType.MESSAGE_COMPLETE]
    conv_id: str
    text: str
    thinking: NotRequired[str]
    role: NotRequired[str]
    final: NotRequired[bool]
    usage: NotRequired[dict[str, object]]
    context_usage: NotRequired[int]
    context_limit: NotRequired[int]
    provenance: NotRequired[dict[str, object]]
    last_call: NotRequired[dict[str, object]]
    citations: NotRequired[list[dict[str, object]]]
    suppress_user_message: NotRequired[bool]
    source: NotRequired[str]
    source_conv_id: NotRequired[str]
    source_title: NotRequired[str]


class SrvModelChanged(TypedDict):
    type: Literal[WSMessageType.MODEL_CHANGED]
    conv_id: str
    model: str
    thinking_level: NotRequired[str]
    model_capabilities: NotRequired[dict[str, object]]


class SrvModelsAvailable(TypedDict):
    type: Literal[WSMessageType.MODELS_AVAILABLE]
    available_models: list[str]
    model_groups: NotRequired[list[dict[str, object]]]
    default_model: str
    model_capabilities: NotRequired[dict[str, object]]


class SrvNotificationCreated(TypedDict):
    type: Literal[WSMessageType.NOTIFICATION_CREATED]
    record: dict[str, object]
    unread_count: int


class SrvNotificationRead(TypedDict):
    type: Literal[WSMessageType.NOTIFICATION_READ]
    ids: list[str]
    unread_count: int


class SrvRecoveryDecision(TypedDict):
    type: Literal[WSMessageType.RECOVERY_DECISION]
    conv_id: str
    action: str
    phase: str
    committed_output: bool
    retry_exhausted: bool


class SrvReflectionResult(TypedDict):
    type: Literal[WSMessageType.REFLECTION_RESULT]
    conv_id: str
    passed: bool
    critique: str
    retry_number: int
    raw_response: str
    error: str


class SrvReplyStyleChanged(TypedDict):
    type: Literal[WSMessageType.REPLY_STYLE_CHANGED]
    conv_id: str
    reply_style: str


class SrvSessionNote(TypedDict):
    type: Literal[WSMessageType.SESSION_NOTE]
    conv_id: str
    content: str
    source_conv_id: str
    source_title: str
    cross_session: bool
    timestamp: str


class SrvShellApproval(TypedDict):
    type: Literal[WSMessageType.SHELL_APPROVAL]
    conv_id: str
    command: str
    risk: str
    reason: str
    approved: bool


class SrvStickyClear(TypedDict):
    type: Literal[WSMessageType.STICKY_CLEAR]
    conv_id: str


class SrvStickySet(TypedDict):
    type: Literal[WSMessageType.STICKY_SET]
    conv_id: str
    widget_type: str
    data: dict[str, object]


class SrvStreamState(TypedDict):
    type: Literal[WSMessageType.STREAM_STATE]
    conv_id: str
    text: str
    thinking: str


class SrvSwitchConversation(TypedDict):
    type: Literal[WSMessageType.SWITCH_CONVERSATION]
    conv_id: str
    target_conv_id: str
    title: str
    reason: str


class SrvThinkingLevelChanged(TypedDict):
    type: Literal[WSMessageType.THINKING_LEVEL_CHANGED]
    conv_id: str
    thinking_level: str
    model_capabilities: NotRequired[dict[str, object]]


class SrvToolEnd(TypedDict):
    type: Literal[WSMessageType.TOOL_END]
    conv_id: str
    tool: str
    tool_call_id: str
    result_text: str
    display_short_text: NotRequired[str]
    widget: NotRequired[dict[str, object]]
    is_error: NotRequired[bool]
    timed_out: NotRequired[bool]
    timeout_sec: NotRequired[int]
    details: NotRequired[dict[str, object]]
    links: NotRequired[list[dict[str, object]]]
    media: NotRequired[list[dict[str, object]]]


class SrvToolStart(TypedDict):
    type: Literal[WSMessageType.TOOL_START]
    conv_id: str
    tool: str
    tool_call_id: str
    command: NotRequired[str]


class SrvToolStatus(TypedDict):
    type: Literal[WSMessageType.TOOL_STATUS]
    conv_id: str
    tool: str
    tool_call_id: str
    message: str


class SrvTurnComplete(TypedDict):
    type: Literal[WSMessageType.TURN_COMPLETE]
    conv_id: str
    reason: NotRequired[str]


class SrvTurnProvenance(TypedDict):
    type: Literal[WSMessageType.TURN_PROVENANCE]
    conv_id: str
    provenance: dict[str, object]


class SrvTurnStart(TypedDict):
    type: Literal[WSMessageType.TURN_START]
    conv_id: str


class SrvUserMessage(TypedDict):
    type: Literal[WSMessageType.USER_MESSAGE]
    conv_id: str
    text: str
    attachments: NotRequired[list[dict[str, object]]]


class SrvVaultChanged(TypedDict):
    type: Literal[WSMessageType.VAULT_CHANGED]
    path: str
    kind: str


class CliCancelTurn(TypedDict):
    type: Literal[WSMessageType.CANCEL_TURN]
    conv_id: str


class CliConfirmResponse(TypedDict):
    type: Literal[WSMessageType.CONFIRM_RESPONSE]
    conv_id: str
    confirmation_id: str
    approved: bool
    always: bool
    feedback: NotRequired[str]
    data: NotRequired[dict[str, object]]


class CliEditMessage(TypedDict):
    type: Literal[WSMessageType.EDIT_MESSAGE]
    conv_id: str
    message_timestamp: str
    text: str


class CliListCommands(TypedDict):
    type: Literal[WSMessageType.LIST_COMMANDS]


class CliLoadHistory(TypedDict):
    type: Literal[WSMessageType.LOAD_HISTORY]
    conv_id: str
    limit: int
    before: str | None


class CliSelectConv(TypedDict):
    type: Literal[WSMessageType.SELECT_CONV]
    conv_id: str


class CliSend(TypedDict):
    type: Literal[WSMessageType.SEND]
    conv_id: str
    text: str
    attachments: list[dict[str, object]]
    steering: NotRequired[bool]


class CliSetEffort(TypedDict):
    type: Literal[WSMessageType.SET_EFFORT]
    conv_id: str
    model: str


class CliSetModel(TypedDict):
    type: Literal[WSMessageType.SET_MODEL]
    conv_id: str
    model: str


class CliSetReplyStyle(TypedDict):
    type: Literal[WSMessageType.SET_REPLY_STYLE]
    conv_id: str
    reply_style: str


class CliSetThinkingLevel(TypedDict):
    type: Literal[WSMessageType.SET_THINKING_LEVEL]
    conv_id: str
    thinking_level: str


class CliWidgetResponse(TypedDict):
    type: Literal[WSMessageType.WIDGET_RESPONSE]
    conv_id: str
    confirmation_id: str
    data: dict[str, object]


# -- Discriminated unions --

ServerMessage = (
    SrvAsideCreated
    | SrvAsideResolved
    | SrvAsideSnoozed
    | SrvBackgroundEvent
    | SrvCalendarChanged
    | SrvCanvasUpdate
    | SrvChunk
    | SrvCommandAck
    | SrvCommandList
    | SrvCompactionDone
    | SrvConfirmRequest
    | SrvConfirmationResponse
    | SrvConvHistory
    | SrvConvRenamed
    | SrvConvSelected
    | SrvConversationStatus
    | SrvConversationTruncated
    | SrvError
    | SrvMessageComplete
    | SrvModelChanged
    | SrvModelsAvailable
    | SrvNotificationCreated
    | SrvNotificationRead
    | SrvRecoveryDecision
    | SrvReflectionResult
    | SrvReplyStyleChanged
    | SrvSessionNote
    | SrvShellApproval
    | SrvStickyClear
    | SrvStickySet
    | SrvStreamState
    | SrvSwitchConversation
    | SrvThinkingLevelChanged
    | SrvToolEnd
    | SrvToolStart
    | SrvToolStatus
    | SrvTurnComplete
    | SrvTurnProvenance
    | SrvTurnStart
    | SrvUserMessage
    | SrvVaultChanged
)

ClientMessage = (
    CliCancelTurn
    | CliConfirmResponse
    | CliEditMessage
    | CliListCommands
    | CliLoadHistory
    | CliSelectConv
    | CliSend
    | CliSetEffort
    | CliSetModel
    | CliSetReplyStyle
    | CliSetThinkingLevel
    | CliWidgetResponse
)


# -- Callable alias for ws_send and friends --

WSSendCallable = Callable[[ServerMessage], Awaitable[None]]
