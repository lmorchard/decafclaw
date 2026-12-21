import { describe, it, expect } from "vitest";
import { initialState, dispatch } from "./dispatcher.js";
import type { TranscriptItem } from "./dispatcher.js";
import type { ServerMessage } from "./types.generated.js";

const CONV = "conv-abc";

describe("dispatcher", () => {
  it("chunk appends to draft", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, { type: "chunk", conv_id: CONV, text: "hello " });
    const s2 = dispatch(s1, { type: "chunk", conv_id: CONV, text: "world" });
    expect(s2.draft).toBe("hello world");
  });

  it("message_complete finalizes draft into transcript", () => {
    const s0 = { ...initialState, conv_id: CONV, draft: "answer" };
    const s1 = dispatch(s0, {
      type: "message_complete",
      conv_id: CONV,
      text: "answer",
    });
    expect(s1.draft).toBe("");
    expect(s1.transcript).toEqual([{ kind: "assistant", text: "answer" }]);
  });

  it("message_complete with [cancelled] preserves streamed draft", () => {
    const s0 = { ...initialState, conv_id: CONV, draft: "partial reply..." };
    const s1 = dispatch(s0, {
      type: "message_complete",
      conv_id: CONV,
      text: "[cancelled]",
    });
    expect(s1.draft).toBe("");
    expect(s1.transcript).toEqual([
      { kind: "assistant", text: "partial reply..." },
      { kind: "system", text: "[cancelled]" },
    ]);
  });

  it("turn_start / turn_complete toggle turnInFlight", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, { type: "turn_start", conv_id: CONV });
    expect(s1.turnInFlight).toBe(true);
    const s2 = dispatch(s1, { type: "turn_complete", conv_id: CONV });
    expect(s2.turnInFlight).toBe(false);
  });

  it("tool_start sets activity; tool_status updates it; tool_end clears it", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "tool_start",
      conv_id: CONV,
      tool: "run_shell_command",
      tool_call_id: "tc1",
    });
    expect(s1.activity).toEqual({
      tool_call_id: "tc1",
      name: "run_shell_command",
      status: "",
    });
    const s2 = dispatch(s1, {
      type: "tool_status",
      conv_id: CONV,
      tool: "run_shell_command",
      tool_call_id: "tc1",
      message: "running",
    });
    expect(s2.activity?.status).toBe("running");
    const s3 = dispatch(s2, {
      type: "tool_end",
      conv_id: CONV,
      tool: "run_shell_command",
      tool_call_id: "tc1",
      result_text: "done",
    });
    expect(s3.activity).toBeNull();
  });

  it("confirm_request sets confirm", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "confirm_request",
      conv_id: CONV,
      confirmation_id: "req1",
      action_type: "run_shell_command",
      tool: "shell",
      command: "ls",
      suggested_pattern: "",
      message: "Run ls",
      approve_label: "",
      deny_label: "",
      tool_call_id: "",
      action_data: {},
    });
    expect(s1.confirm).toEqual({
      confirmation_id: "req1",
      action_type: "run_shell_command",
      command: "ls",
      message: "Run ls",
      suggested_pattern: "",
    });
  });

  it("user_message echo appends to transcript", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "user_message",
      conv_id: CONV,
      text: "hi",
    });
    expect(s1.transcript).toEqual([{ kind: "user", text: "hi" }]);
  });

  it("session_note surfaces with its origin instead of dropping it (#2213)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "session_note",
      conv_id: CONV,
      content: "peer findings",
      source_conv_id: "conv-a",
      source_title: "Other Session",
      cross_session: true,
      timestamp: "2026-12-05T05:51:35+00:00",
    });
    expect(s1.transcript).toEqual([
      { kind: "system", text: "[note from Other Session] peer findings" },
    ]);
  });

  it("session_note falls back to the sender conversation id (#2213)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "session_note",
      conv_id: CONV,
      content: "untitled peer",
      source_conv_id: "conv-a",
      source_title: "",
      cross_session: true,
      timestamp: "2026-12-05T05:51:35+00:00",
    });
    expect(s1.transcript).toEqual([
      { kind: "system", text: "[note from conv-a] untitled peer" },
    ]);
  });

  it("conv_selected stores conv_id", () => {
    const s0 = { ...initialState };
    const s1 = dispatch(s0, {
      type: "conv_selected",
      conv_id: CONV,
    });
    expect(s1.conv_id).toBe(CONV);
  });

  it("conv_renamed is a no-op for the single-conversation TUI (#1072)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "conv_renamed",
      conv_id: CONV,
      title: "Refined title",
      updated_at: "t1",
    });
    expect(s1).toBe(s0); // referential equality — no copy
  });

  it("thinking_level_changed is a no-op in the TUI (#2319 — thinking level is web-UI-controlled)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "thinking_level_changed",
      conv_id: CONV,
      thinking_level: "high",
    });
    expect(s1).toBe(s0); // referential equality — no copy
  });

  it("conversation_truncated clears the transcript and surfaces the notice (#2735)", () => {
    const prior: TranscriptItem[] = [
      { kind: "user", text: "old question" },
      { kind: "assistant", text: "old answer" },
    ];
    const s0 = { ...initialState, conv_id: CONV, transcript: prior };
    const s1 = dispatch(s0, {
      type: "conversation_truncated",
      conv_id: CONV,
      notice: "Earlier side effects remain on disk.",
    });
    // Truncated turns must not linger; the notice rides the system line.
    expect(s1.transcript).toEqual([
      {
        kind: "system",
        text: "[edited in web UI — transcript cleared.] Earlier side effects remain on disk.",
      },
    ]);
  });

  it("conversation_truncated without a notice still clears the transcript (#2735)", () => {
    const prior: TranscriptItem[] = [{ kind: "user", text: "old question" }];
    const s0 = { ...initialState, conv_id: CONV, transcript: prior };
    const s1 = dispatch(s0, { type: "conversation_truncated", conv_id: CONV });
    expect(s1.transcript).toEqual([
      { kind: "system", text: "[edited in web UI — transcript cleared.]" },
    ]);
  });

  it("compaction_done appends a system line with before/after counts (#1005)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "compaction_done",
      conv_id: CONV,
      success: true,
      before_messages: 42,
      after_messages: 10,
     });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[compaction complete] 42 → 10 messages",
     });
    });

  it("compaction_done marks a failed compaction distinctly (#1005)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "compaction_done",
      conv_id: CONV,
      success: false,
      before_messages: 42,
      after_messages: 42,
     });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[compaction failed — no change]",
     });
    });

  it("model_changed appends system line + updates model", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "model_changed",
      conv_id: CONV,
      model: "claude-haiku-4-5",
    });
    expect(s1.model).toBe("claude-haiku-4-5");
    expect(s1.transcript.at(-1)?.text).toContain("claude-haiku-4-5");
  });

  it("error appends system line", () => {
    const s0 = { ...initialState };
    const s1 = dispatch(s0, {
      type: "error",
      message: "boom",
    });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[error: boom]",
    });
  });

  it("shell_approval appends a system line when auto-approval is ALLOWED", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "shell_approval",
      conv_id: CONV,
      command: "ls -la",
      risk: "low",
      reason: "read-only listing",
      approved: true,
    });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[shell auto-approval: ALLOWED] ls -la (risk: low)",
    });
  });

  it("shell_approval says DECLINED when not approved", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "shell_approval",
      conv_id: CONV,
      command: "rm -rf /",
      risk: "high",
      reason: "destructive",
      approved: false,
    });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[shell auto-approval: DECLINED] rm -rf / (risk: high)",
    });
  });

  // The server publishes risk via data.get("risk", ""), so an empty string is
  // reachable and must not render a dangling "(risk: )".
  it("shell_approval omits the risk suffix when risk is empty", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "shell_approval",
      conv_id: CONV,
      command: "echo hi",
      risk: "",
      reason: "",
      approved: true,
    });
    expect(s1.transcript.at(-1)).toEqual({
      kind: "system",
      text: "[shell auto-approval: ALLOWED] echo hi",
    });
  });

  it("conv_history populates transcript with user + assistant messages in order", () => {
    const s0 = { ...initialState };
    const s1 = dispatch(s0, {
      type: "conv_history",
      conv_id: CONV,
      messages: [
        { role: "user", text: "hi" },
        { role: "assistant", text: "hello" },
      ],
      has_more: false,
      context_limit: 0,
    });
    expect(s1.transcript).toEqual([
      { kind: "user", text: "hi" },
      { kind: "assistant", text: "hello" },
    ]);
  });

  it("conv_history skips tool/system roles per spike intent", () => {
    const s0 = { ...initialState };
    const s1 = dispatch(s0, {
      type: "conv_history",
      conv_id: CONV,
      messages: [
        { role: "user", text: "first" },
        { role: "tool", text: "tool output" },
        { role: "system", text: "system note" },
        { role: "assistant", text: "second" },
      ],
      has_more: false,
      context_limit: 0,
    });
    expect(s1.transcript).toEqual([
      { kind: "user", text: "first" },
      { kind: "assistant", text: "second" },
    ]);
  });

  it("conv_history adopts active_model when present", () => {
    const s0 = { ...initialState };
    const s1 = dispatch(s0, {
      type: "conv_history",
      conv_id: CONV,
      messages: [],
      has_more: false,
      context_limit: 0,
      active_model: "claude-opus-4-7",
    });
    expect(s1.model).toBe("claude-opus-4-7");
  });

  it("aside events are no-ops in the TUI (#2150 — asides resolve in the web UI)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const s1 = dispatch(s0, {
      type: "aside_created",
      aside: { id: "a1", topic: "stochastic foraging" },
    });
    const s2 = dispatch(s1, { type: "aside_resolved", id: "a1", status: "dismissed" });
    const s3 = dispatch(s2, { type: "aside_snoozed", snooze_until: 1893456000 });
    expect(s1).toBe(s0); // referential equality — no copy
    expect(s2).toBe(s0);
    expect(s3).toBe(s0);
  });

  it("unknown type returns state unchanged (forward-compat)", () => {
    const s0 = { ...initialState, conv_id: CONV };
    const unknown = { type: "future_message", conv_id: CONV } as unknown as ServerMessage;
    const s1 = dispatch(s0, unknown);
    expect(s1).toBe(s0); // referential equality — no copy
  });
});
