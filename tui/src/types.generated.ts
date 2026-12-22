// DO NOT EDIT — regenerate via 'make gen-message-types'
// Source: src/decafclaw/web/message_types.json

export interface SrvAsideCreated {
  type: "aside_created";
  aside: Record<string, unknown>;
}

export interface SrvAsideResolved {
  type: "aside_resolved";
  id: string;
  status: string;
}

export interface SrvAsideSnoozed {
  type: "aside_snoozed";
  snooze_until: number;
}

export interface SrvBackgroundEvent {
  type: "background_event";
  conv_id: string;
  record: Record<string, unknown>;
}

export interface SrvCalendarChanged {
  type: "calendar_changed";
  conv_id: string;
  event_id?: string;
  action?: string;
}

export interface SrvCanvasUpdate {
  type: "canvas_update";
  conv_id: string;
  kind: string;
  active_tab: string | null;
  tab: Record<string, unknown> | null;
  closed_tab_id?: string;
  background?: boolean;
}

export interface SrvChunk {
  type: "chunk";
  conv_id: string;
  text?: string;
  thinking?: string;
}

export interface SrvCommandAck {
  type: "command_ack";
  conv_id: string;
  command: string;
  skill?: string;
}

export interface SrvCommandList {
  type: "command_list";
  commands: Array<Record<string, unknown>>;
}

export interface SrvCompactionDone {
  type: "compaction_done";
  conv_id: string;
  success: boolean;
  before_messages: number;
  after_messages: number;
  elapsed_sec?: number;
  estimated_tokens_before?: number;
  estimated_tokens_after?: number;
  history_tokens_before?: number;
  history_tokens_after?: number;
}

export interface SrvConfirmRequest {
  type: "confirm_request";
  conv_id: string;
  confirmation_id: string;
  action_type: string;
  tool: string;
  command: string;
  suggested_pattern: string;
  decline_reason?: string;
  message: string;
  approve_label: string;
  deny_label: string;
  tool_call_id: string;
  action_data: Record<string, unknown>;
  timeout?: number;
  timestamp?: string;
}

export interface SrvConfirmationResponse {
  type: "confirmation_response";
  conv_id: string;
  confirmation_id: string;
  approved: boolean;
  data?: Record<string, unknown>;
  timed_out?: boolean;
}

export interface SrvConvHistory {
  type: "conv_history";
  conv_id: string;
  messages: Array<Record<string, unknown>>;
  has_more: boolean;
  context_limit: number;
  read_only?: boolean;
  estimated_tokens?: number;
  context_usage?: number;
  active_model?: string;
  available_models?: string[];
  model_groups?: Array<Record<string, unknown>>;
  default_model?: string;
  thinking_level?: string;
  model_capabilities?: Record<string, unknown>;
  turn_active?: boolean;
  pending_confirmation?: Record<string, unknown>;
}

export interface SrvConvRenamed {
  type: "conv_renamed";
  conv_id: string;
  title: string;
  updated_at: string;
}

export interface SrvConvSelected {
  type: "conv_selected";
  conv_id: string;
  title?: string;
  read_only?: boolean;
  pending_confirmation?: Record<string, unknown>;
  folder?: string;
  section?: string;
}

export interface SrvConversationStatus {
  type: "conversation_status";
  conv_id: string;
  status: string;
}

export interface SrvConversationTruncated {
  type: "conversation_truncated";
  conv_id: string;
  notice?: string;
}

export interface SrvError {
  type: "error";
  message: string;
  conv_id?: string;
  kind?: string;
}

export interface SrvMessageComplete {
  type: "message_complete";
  conv_id: string;
  text: string;
  thinking?: string;
  role?: string;
  final?: boolean;
  usage?: Record<string, unknown>;
  context_usage?: number;
  context_limit?: number;
  provenance?: Record<string, unknown>;
  last_call?: Record<string, unknown>;
  citations?: Array<Record<string, unknown>>;
  suppress_user_message?: boolean;
  source?: string;
  source_conv_id?: string;
  source_title?: string;
}

export interface SrvModelChanged {
  type: "model_changed";
  conv_id: string;
  model: string;
  thinking_level?: string;
  model_capabilities?: Record<string, unknown>;
}

export interface SrvModelsAvailable {
  type: "models_available";
  available_models: string[];
  model_groups?: Array<Record<string, unknown>>;
  default_model: string;
  model_capabilities?: Record<string, unknown>;
}

export interface SrvNotificationCreated {
  type: "notification_created";
  record: Record<string, unknown>;
  unread_count: number;
}

export interface SrvNotificationRead {
  type: "notification_read";
  ids: string[];
  unread_count: number;
}

export interface SrvRecoveryDecision {
  type: "recovery_decision";
  conv_id: string;
  action: string;
  phase: string;
  committed_output: boolean;
  retry_exhausted: boolean;
}

export interface SrvReflectionResult {
  type: "reflection_result";
  conv_id: string;
  passed: boolean;
  critique: string;
  retry_number: number;
  raw_response: string;
  error: string;
}

export interface SrvReplyStyleChanged {
  type: "reply_style_changed";
  conv_id: string;
  reply_style: string;
}

export interface SrvSessionNote {
  type: "session_note";
  conv_id: string;
  content: string;
  source_conv_id: string;
  source_title: string;
  cross_session: boolean;
  timestamp: string;
}

export interface SrvShellApproval {
  type: "shell_approval";
  conv_id: string;
  command: string;
  risk: string;
  reason: string;
  approved: boolean;
}

export interface SrvStickyClear {
  type: "sticky_clear";
  conv_id: string;
}

export interface SrvStickySet {
  type: "sticky_set";
  conv_id: string;
  widget_type: string;
  data: Record<string, unknown>;
}

export interface SrvStreamState {
  type: "stream_state";
  conv_id: string;
  text: string;
  thinking: string;
}

export interface SrvSwitchConversation {
  type: "switch_conversation";
  conv_id: string;
  target_conv_id: string;
  title: string;
  reason: string;
}

export interface SrvThinkingLevelChanged {
  type: "thinking_level_changed";
  conv_id: string;
  thinking_level: string;
  model_capabilities?: Record<string, unknown>;
}

export interface SrvToolEnd {
  type: "tool_end";
  conv_id: string;
  tool: string;
  tool_call_id: string;
  result_text: string;
  display_short_text?: string;
  widget?: Record<string, unknown>;
  is_error?: boolean;
  timed_out?: boolean;
  timeout_sec?: number;
  details?: Record<string, unknown>;
  links?: Array<Record<string, unknown>>;
  media?: Array<Record<string, unknown>>;
}

export interface SrvToolStart {
  type: "tool_start";
  conv_id: string;
  tool: string;
  tool_call_id: string;
  command?: string;
}

export interface SrvToolStatus {
  type: "tool_status";
  conv_id: string;
  tool: string;
  tool_call_id: string;
  message: string;
}

export interface SrvTurnComplete {
  type: "turn_complete";
  conv_id: string;
  reason?: string;
}

export interface SrvTurnProvenance {
  type: "turn_provenance";
  conv_id: string;
  provenance: Record<string, unknown>;
}

export interface SrvTurnStart {
  type: "turn_start";
  conv_id: string;
}

export interface SrvUserMessage {
  type: "user_message";
  conv_id: string;
  text: string;
  attachments?: Array<Record<string, unknown>>;
}

export interface SrvVaultChanged {
  type: "vault_changed";
  path: string;
  kind: string;
}

export interface CliCancelTurn {
  type: "cancel_turn";
  conv_id: string;
}

export interface CliConfirmResponse {
  type: "confirm_response";
  conv_id: string;
  confirmation_id: string;
  approved: boolean;
  always: boolean;
  feedback?: string;
  data?: Record<string, unknown>;
}

export interface CliEditMessage {
  type: "edit_message";
  conv_id: string;
  message_timestamp: string;
  text: string;
}

export interface CliListCommands {
  type: "list_commands";
}

export interface CliLoadHistory {
  type: "load_history";
  conv_id: string;
  limit: number;
  before: string | null;
}

export interface CliSelectConv {
  type: "select_conv";
  conv_id: string;
}

export interface CliSend {
  type: "send";
  conv_id: string;
  text: string;
  attachments: Array<Record<string, unknown>>;
  steering?: boolean;
}

export interface CliSetEffort {
  type: "set_effort";
  conv_id: string;
  model: string;
}

export interface CliSetModel {
  type: "set_model";
  conv_id: string;
  model: string;
}

export interface CliSetReplyStyle {
  type: "set_reply_style";
  conv_id: string;
  reply_style: string;
}

export interface CliSetThinkingLevel {
  type: "set_thinking_level";
  conv_id: string;
  thinking_level: string;
}

export interface CliWidgetResponse {
  type: "widget_response";
  conv_id: string;
  confirmation_id: string;
  data: Record<string, unknown>;
}

export type ServerMessage =
  | SrvAsideCreated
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
  | SrvVaultChanged;

export type ClientMessage =
  | CliCancelTurn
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
  | CliWidgetResponse;
