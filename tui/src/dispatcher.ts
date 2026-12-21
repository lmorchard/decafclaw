/**
 * Pure reducer mapping (state, ServerMessage) -> new state.
 *
 * Exhaustive switch with TS `never` guard on default — adding a new
 * ServerMessage variant in types.ts will surface here as a compile error
 * rather than silent drift. See spec.md "Promotion path" section.
 */

import type { ServerMessage } from "./types.generated.js";

export type TranscriptItem =
  | { kind: "user"; text: string }
  | { kind: "assistant"; text: string }
  | { kind: "system"; text: string };

// Spike simplification: tracks one active tool at a time. Phase 2 with
// concurrent tools would need this to become `Activity[]` or a Map.
export type Activity = {
  tool_call_id: string;
  name: string;
  status: string;
} | null;

export type Confirm = {
  confirmation_id: string;
  action_type: string;
  command: string;
  message: string;
  suggested_pattern: string;
} | null;

export interface State {
  conv_id: string | null;
  transcript: TranscriptItem[];
  draft: string;
  activity: Activity;
  confirm: Confirm;
  turnInFlight: boolean;
  model: string | null;
}

export const initialState: State = {
  conv_id: null,
  transcript: [],
  draft: "",
  activity: null,
  confirm: null,
  turnInFlight: false,
  model: null,
};

function assertNever(_x: never): void {
  // Exhaustiveness check — TS errors here if a new ServerMessage variant
  // is added without a matching case in `dispatch`.
}

function appendTranscript(s: State, item: TranscriptItem): State {
  return { ...s, transcript: [...s.transcript, item] };
}

function extractText(msg: Record<string, unknown> | null | undefined): string {
  if (!msg) return "";
  const t = msg["text"];
  return typeof t === "string" ? t : "";
}

export function dispatch(s: State, m: ServerMessage): State {
  switch (m.type) {
    case "chunk":
      return { ...s, draft: s.draft + (m.text || "") };

    case "message_complete": {
      // Cancel preserves the streamed draft: the server replaces text with
      // "[cancelled]" but the partial assistant response is still useful to
      // keep in the transcript. Emit two lines: the partial reply + a system
      // marker.
      if (m.text === "[cancelled]" && s.draft) {
        const withDraft = appendTranscript(s, { kind: "assistant", text: s.draft });
        const withMarker = appendTranscript(withDraft, { kind: "system", text: "[cancelled]" });
        return { ...withMarker, draft: "" };
      }
      const text = m.text || s.draft;
      const next = appendTranscript(s, { kind: "assistant", text });
      return { ...next, draft: "" };
    }

    case "user_message":
      return appendTranscript(s, { kind: "user", text: m.text });

    // A peer session's passive note (#2213): a user-role prompt to the model
    // that the user did not type. Surface it with an origin marker rather
    // than dropping it, so the TUI transcript stays honest about what
    // entered the conversation.
    case "session_note": {
      const from = m.source_title || m.source_conv_id || "another session";
      return appendTranscript(s, { kind: "system", text: `[note from ${from}] ${m.content}` });
    }

    case "turn_start":
      return { ...s, turnInFlight: true };

    case "turn_complete":
      return { ...s, turnInFlight: false };

    case "tool_start":
      return {
        ...s,
        activity: { tool_call_id: m.tool_call_id, name: m.tool, status: "" },
      };

    case "tool_status":
      if (s.activity && s.activity.tool_call_id === m.tool_call_id) {
        return { ...s, activity: { ...s.activity, status: m.message } };
      }
      return s;

    case "tool_end":
      if (s.activity && s.activity.tool_call_id === m.tool_call_id) {
        return { ...s, activity: null };
      }
      return s;

    case "confirm_request":
      return {
        ...s,
        confirm: {
          confirmation_id: m.confirmation_id,
          action_type: m.action_type,
          command: m.command,
          message: m.message,
          suggested_pattern: m.suggested_pattern,
        },
      };

    case "confirmation_response":
      // Server replay of a prior decision (e.g., loading history). Currently no-op for live UI.
      return s;

    case "conv_selected":
      return { ...s, conv_id: m.conv_id };

    case "conv_history": {
      const items: TranscriptItem[] = [];
      for (const raw of m.messages) {
        const role = (raw as { role?: string }).role;
        const text = extractText(raw as Record<string, unknown>);
        if (role === "user") items.push({ kind: "user", text });
        else if (role === "assistant") items.push({ kind: "assistant", text });
        // skip tool/system roles in the spike
      }
      // Preserves draft/activity/confirm/turnInFlight from prior state — history
      // is expected to arrive on connect, before any turn is in flight.
      return { ...s, model: m.active_model ?? s.model, transcript: [...items, ...s.transcript] };
    }

    case "conv_renamed":
      // #1072 — auto-titling refreshes the web UI's conversation listing;
      // the TUI shows a single conversation, so this is a no-op here.
      return s;

    // #1005 — a failed compaction leaves the conversation unchanged, so the old
    // unconditional "[compaction complete]" was misleading. Mirror the web UI:
    // mark failure distinctly and report the before/after counts on success.
    case "compaction_done": {
      const text = m.success === false
        ? "[compaction failed — no change]"
        : `[compaction complete] ${m.before_messages} → ${m.after_messages} messages`;
      return appendTranscript(s, { kind: "system", text });
    }

    case "model_changed":
      return appendTranscript(
        { ...s, model: m.model },
        { kind: "system", text: `[model: ${m.model}]` }
      );

    case "error":
      return appendTranscript(s, { kind: "system", text: `[error: ${m.message}]` });

    // Auto-approved shell commands are security-relevant, so the TUI surfaces
    // them the way the web UI does rather than dropping them silently. `risk`
    // is published as data.get("risk", ""), so an empty value is reachable and
    // must not leave a dangling "(risk: )".
    case "shell_approval": {
      const verdict = m.approved ? "ALLOWED" : "DECLINED";
      const risk = m.risk ? ` (risk: ${m.risk})` : "";
      return appendTranscript(s, {
        kind: "system",
        text: `[shell auto-approval: ${verdict}] ${m.command}${risk}`,
      });
    }

    // Bounded recovery policy outcome after a recoverable LLM failure (#1144).
    // Surfaced as a system line; `stop` marks the turn settling without a
    // further completion.
    case "recovery_decision": {
      const text = m.action === "stop" ? `[recovery stopped: ${m.phase}]` : `[recovery: ${m.action}]`;
      return appendTranscript(s, { kind: "system", text });
    }

    // Spike-deferred. Acknowledged in types.ts but not surfaced in UI.
    case "aside_created":
    case "aside_resolved":
    case "aside_snoozed":
      // #2150 — out-of-band asides are resolved in the web UI margin tray;
      // the TUI has no aside surface yet, so these are acknowledged no-ops.
      return s;
    case "background_event":
    case "calendar_changed":
    case "canvas_update":
    case "command_ack":
    case "conversation_status":
    case "models_available":
    case "notification_created":
    case "notification_read":
    case "reflection_result":
    case "command_list":
    case "sticky_clear":
    case "sticky_set":
    case "stream_state":
      // #1439 — web-only snapshot of the live streaming segment; the TUI
      // renders completed messages rather than a streaming buffer.
      return s;
    case "vault_changed":
      return s;
    case "turn_provenance":
      return s;
    case "thinking_level_changed":
      // #2319 — capability-aware thinking level is controlled from the web
      // UI; the TUI has no thinking-level surface yet, so this is an
      // acknowledged no-op.
      return s;
    case "switch_conversation":
      // #1609 — client redirection; the TUI does not switch conversations via wire event yet
      return s;

    case "conversation_truncated": {
      // In-place edit-and-resend (#2735): the server truncated the archive
      // back to before the edited user message. The wire contract says
      // clients clear the transcript and reload from it; the TUI has no
      // edit surface, so honor the clear (truncated turns must not linger)
      // and surface the notice as a system line. The revised turn's events
      // refill the transcript; pre-anchor history returns on the next
      // conv_history push (connect / conversation switch).
      const notice = m.notice ? ` ${m.notice}` : "";
      return appendTranscript(
        { ...s, transcript: [] },
        { kind: "system", text: `[edited in web UI — transcript cleared.]${notice}` }
      );
    }

    default: {
      // Forward-compat: surface unknown types as unchanged. The assertNever
      // call below is a compile-time exhaustiveness check; at runtime we
      // silently no-op so new wire types from the server don't crash the TUI.
      assertNever(m);
      return s;
    }
  }
}
