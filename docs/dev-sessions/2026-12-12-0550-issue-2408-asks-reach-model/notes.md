# #2408 — spike: consolidate ask_user_* and the ask primitive onto one reach model

Date: 2026-12-12
Scope: read-only investigation. This is the decision record the issue asks for;
no production code changed. Doc-only work, so dependency setup and the baseline
test run were skipped per CLAUDE.md; the declared gates (`make check`,
`make check-tests`) were run once before committing.

Inputs: #2408 (this spike), #2405 (ask primitive — merged, `2c76ccec`),
#2406 (`send_ask` tool — open), #2407 (channel delivery + escalation — open),
#2396 (`ToolStatus.DENIED` — merged).

## TL;DR — the five decisions

1. **Option C.** The ask primitive becomes the transport; the widget stays the
   web renderer. `ask_user_*` keeps its tool signature and `on_response`
   semantics but registers its pending question in `AskRegistry`, so escalation
   and delivery come for free. Shipped as three slices (§6); Option A is where
   C converges, not where it starts.
2. **`blocking` timeout.** One config knob, `agent.ask_timeout_sec`, default
   `None` (wait indefinitely — mirroring `confirmation_timeout_sec`), plus a
   per-call `timeout_sec` on `send_ask` that background callers are expected to
   set. A timeout ends the ask terminally with a distinct "no answer" outcome:
   text distinguishable from both a denial and an answer, and moving neither
   breaker counter. Escalation delays validate below the timeout, the way
   confirmations already do.
3. **Idempotency.** One convergence point: `AskRegistry.resolve()`. First answer
   wins regardless of path; any later answer from any path is a duplicate that
   replays the recorded outcome as success with no second side effect. Every
   resolving path cancels the armed escalation by `ask_id`.
4. **Re-escalation: not now.** One step — web UI first, then a channel push on
   a timer — exactly like confirmations. The scheduler's keyed arm/cancel API
   does not preclude a chain; add one from timeout telemetry if asks keep dying
   unanswered after the push.
5. **`ToolStatus.DENIED` stays one status.** "Answered 'no'" is an *answer*
   (SUCCESS, the decision injected as content). "Declined to answer" is a
   denial (DENIED, neither counter moves). The distinction consumers need rides
   in the result text, not the enum. Timeout is the third, distinct,
   non-failure outcome.

## 1. Option: C — ask primitive as transport, widget as renderer

What is true today (verified against this tree):

- `ask_user_multiple_choice` / `ask_user_text` (`src/decafclaw/tools/core.py:297,402`)
  return `ToolResult(widget=WidgetRequest(...), end_turn=True)`
  (`core.py:317-328, 422-433`). The loop promotes an input widget to
  `WidgetInputPause` and awaits it through the confirmation infra with
  `timeout=None` — "widget responses have no deadline" (`agent.py:322-326`).
  Resolution is the in-memory `on_response` callback map (`widget_input.py`),
  synchronous, in-process, tokenless.
- Reach is a live browser on the session. Mattermost skips rendering
  `widget_response` confirmations in both of its confirmation paths
  (`mattermost.py:639, 870`); the ntfy channel skips them too
  (`notification_channels/ntfy.py:303`). Those skips are the only widget
  references in `notification_channels/` — there is no delivery. The tool
  descriptions say so plainly: "Only works in the web UI" (`core.py:640, 698`).
- The ask primitive (`src/decafclaw/asks.py`, merged `2c76ccec`) has the
  machinery the widget path lacks: single-use tokens per option, first-answer-wins
  `resolve()`, non-consuming `peek()`, opaque fingerprint, named executors,
  POST-only `/actions/answer` (`http_server.py:440`). But it has **no asker yet**:
  `AskRegistry.create()` has no caller in `src/`; only the HTTP resolver touches
  the registry. In a running daemon the registry is empty.

Why C:

- Les's escalation direction ("web UI first, then ntfy after a timer") rules
  out B. Escalation needs one record that knows how long it has been pending —
  that is `AskRegistry` + `EscalationScheduler`, and the widget path has no
  concept of either. B keeps two mechanisms with different reach, which is the
  exact shape the circuit-breaker bug took: two things that look like one, where
  a fix to one does not fix the other (#2395's latched breaker is the precedent).
- A is the right *destination* but the wrong *first step*. It changes the
  lifecycle of two heavily-used tools at once — synchronous in-process
  `on_response` becomes registry-routed — and moves both sides of the widget
  wire format, which the web UI consumes (`web/static/components/`). That is a
  migration, and the issue exists to avoid doing the migration blind, before
  `send_ask` lands.
- C is strictly additive: tool signatures unchanged, the web UI path unchanged,
  reach added rather than replaced, and every slice independently shippable
  (§6). It also converges to A without a second migration: once the widget is a
  pure renderer of an ask record, `on_response` can be retired in favor of
  executors as a later, separate decision.
- C's known cost — two resolution paths converging on one record — is paid in
  full by the idempotency rule in §3, which `AskRegistry.resolve()` already
  implements halfway (`asks.py:227-264`).

## 2. `blocking` timeout: bounded wait, distinct "no answer" outcome

Requirement (#2406): an ask nobody answers must not wedge a turn forever, and
the timeout must not be indistinguishable from a denial.

The codebase already has the precedent: `agent.confirmation_timeout_sec`
(`config_types.py:502-504`, `None`/`<= 0` waits indefinitely), and startup
validation already enforces the ordering that keeps escalation and timeout from
racing — `confirmation_escalate_after_sec` must be strictly below the timeout,
else config load fails, because "the timeout denies the request, so a push at
that point would alert on a refused command" (`config.py:1096-1141`). Asks copy
the pattern wholesale:

- **Knob.** New `agent.ask_timeout_sec: int | None = None`. Default `None`
  preserves today's semantics (interactive asks wait as long as they wait; the
  away-user wedge is fixed by delivery, #2407, not by a deadline). `send_ask`
  carries a per-call `timeout_sec` (#2406's signature), and background callers —
  the wideboi babysitter most of all — pass a bound. A project decision to flip
  the default later is a one-line config change; the invariants below hold
  either way.
- **Outcome.** On timeout the ask resolves terminally (status `timed_out`), the
  blocking future completes, and the tool returns a `ToolResult` whose leading
  text marker says "no answer" (e.g. `[no answer: ...]`). The turn resumes. The
  ask does not stay open for late answers: a late answer is a duplicate (§3),
  not a turn resurrection — "wake me when it's answered" is `notify` mode, not
  `blocking`.
- **Breaker accounting.** Same as DENIED: moves neither counter. An unanswered
  question is not a broken tool. `derive_tool_status` (`media.py:138`) is a pure
  function of the leading marker, so the distinct marker is the implementation
  point; whether a new `ToolStatus` member is added for telemetry clarity is
  additive and can be decided later. The invariants are the contract: not a
  failure, and text distinguishable from both denial and answer.
- **Ordering.** Where a timeout is set, every channel escalation delay must be
  strictly below it — a startup-validated error, same shape as
  `_validate_notification_delivery`. Otherwise ntfy pushes a question the agent
  has already given up on.
- **The model's three outcomes.** A decision (an answer), a refusal (declined),
  and silence (timeout) must be distinguishable. Timeout is not denial: a
  denial means a human engaged and said no; a timeout means nobody engaged, and
  the agent should proceed on best judgment rather than read the silence as a
  veto. The injected/returned text carries that difference.

The widget path awaits with `timeout=None` today (`agent.py:326`). Under C the
ask's deadline governs the pause regardless of which renderer delivered it;
with the default `None`, interactive behavior is unchanged.

## 3. Idempotency: first resolution wins, the transition owns the side effect

Rule: **every answer path calls `AskRegistry.resolve()` exactly once per human
decision; the first call wins; the unresolved → resolved transition owns the
single side effect.**

- All paths converge on `resolve(token, option)`: the widget submit (via the
  confirmation pause), the `/actions/answer` POST, and executor-mediated
  answers. `resolve` records once and replays thereafter (`asks.py:227-264`):
  the first call reports `resolved`; later calls from any path report
  `duplicate` carrying the recorded outcome and deliberately report success —
  a retrying phone told "failed" would try a third time.
- Atomicity is already structural: the daemon is single-threaded asyncio and
  `resolve` has no `await` between the prior-answer check and the assignment,
  so check-and-set cannot interleave. Two humans pressing simultaneously from
  different channels produce one resolution and one duplicate; both see success;
  the executor runs exactly once (pinned by #2405's tests).
- The side effect belongs to the transition, not to a path. For `blocking`,
  complete the future exactly once. For `execute`, run the named executor
  exactly once. For the widget path under C, invoke `on_response` exactly once
  no matter which path triggered the transition — an answer arriving via the
  ntfy page synthesizes the widget's payload (`{"selected": <option>}` for
  multiple-choice; the field keys for text input) so the model sees the same
  inject text it would have seen from the browser.
- Every resolving path calls `cancel_escalations(ask_id)` — the ask-keyed
  cancellation #2407 introduces, mirroring confirmations cancelling by
  `confirmation_id` (`conversation_manager.py:1408, 1537, 2434`). Cancellation
  is idempotent: a no-op once fired or already cancelled.
- Race arbitration stays inside the record: the timeout checks `ask.answer`
  before marking `timed_out`, so an answer that lands first makes the timeout a
  no-op. One record serializes everything — no second lock, no boolean flags.
- `peek()` does not consume (`asks.py:203-216`), so a *refused* answer (stale
  fingerprint, unknown option) does not burn the token; the human can answer
  the new question that gets rendered back at them.

## 4. Re-escalation: one step now, chain deferred to telemetry

Decision: asks escalate exactly like confirmations — surfaced to a live web UI
immediately; if unanswered after the channel's `escalate_after_sec`, the push
fires with a page link; any answer cancels by `ask_id`. That is the approval
flow Les described, and it is already built for confirmations: ntfy arms on
`confirmation_escalate_after_sec` (default 60s, `config_types.py:988`) and
cancels on response.

Why not a chain yet:

- **Predictability.** Asks should have the same shape as confirmations; "like
  approvals" is the least-surprise semantics for the one human who owns all of
  these notifications.
- **Fatigue.** A chain means more pushes, and over-escalation teaches the human
  to ignore the agent — the opposite of reach.
- **The real backstop is the timeout** (§2), not a louder channel. If nobody
  answers by the deadline, the ask ends with a distinct outcome; more pushes
  would add noise, not information.

A chain is not precluded, and that is the point of the decision rather than an
afterthought: `EscalationScheduler.arm(channel, key, delay_sec, payload)` /
`cancel(key)` is generic, persists across restarts, and is keyed by whatever
string the asker chooses (`notification_escalation.py:114-156, 232-274`). A
second step is one more arm keyed by `ask_id` — armed when the first fires, or
simply with a longer delay. Enable it from data: if timeout telemetry shows
asks dying unanswered *after* the push, add a chain step for `notify`-mode
(background) asks, where a longer tail is acceptable. Interactive asks are
bounded by their timeout anyway.

## 5. ToolStatus.DENIED: distinguish the outcomes, not the enum

Question: should DENIED distinguish *user declined to answer* from *user
answered "no"*? They are different outcomes — but the distinction does not
belong in the enum.

- **"Answered 'no'" is an answer.** The tool achieved its purpose — a human
  decision — so it classifies SUCCESS and injects the decision as content
  ("User selected: No"). The breaker reads a working tool; success resetting
  the partial-failure count is correct, because the tool is working. The model
  reads a decision it must honor, not retry.
- **"Declined to answer"** (widget dismissed, explicit refusal) is a denial:
  DENIED, moves neither counter — the guard working, not the tool breaking
  (#2395). The injected text says the human declined, so the model knows there
  is no decision: silence is not consent, and re-asking immediately is worse
  than proceeding on best judgment. (Today the widget has no decline path at
  all — `WidgetResponseHandler.on_deny` treats one as "unusual" and injects a
  placeholder, `widget_input.py:66-73`. Slice 3 adds the explicit decline and
  classifies it.)
- Splitting DENIED into two members would change no breaker decision — both
  non-answer outcomes are non-failures — and would add surface to every
  `derive_tool_status` consumer. Consumers that need the distinction already
  have channels for it: `result.status` for accounting, the result text for
  model guidance.
- Timeout is the third outcome (§2): also non-failure, but text-distinct. One
  enum member plus one non-failure marker carries the full decision / refusal /
  silence trichotomy.

## 6. Staging

- **Slice 1 — #2406, `send_ask`.** `blocking` / `notify` / `execute` over the
  existing registry, with `agent.ask_timeout_sec` + the ordering validation and
  the distinct "no answer" outcome. No change to `ask_user_*`. Proves the
  primitive has an asker and pins the timeout semantics.
- **Slice 2 — #2407, delivery.** `build_ask_payload` per channel, arm/cancel by
  `ask_id`, push carries one "Answer" button that opens the page (not inline
  options — #1795 proved inline `action=http` buttons break on the desktop web
  client). Asks get reach.
- **Slice 3 — consolidation.** `ask_user_*` register their pending question in
  `AskRegistry` alongside the existing widget pause; escalation and delivery
  come for free; the widget remains the web renderer and `on_response` remains
  the widget path's side effect; explicit decline classifies as DENIED (§5).
  Retiring `on_response` in favor of executors — the full Option A destination —
  is a later, separate decision once the registry path has proven out live.

Each slice is independently shippable and testable; none needs another slice's
code beyond the registry's contract.

## 7. Limits and follow-ups

- This record is a design decision, not live evidence. The slices' Verify lines
  must carry fleet verification in the manner #2405 and #2396 used; nothing
  here substitutes for answering an ask from a phone against a running daemon.
- Telemetry to add with slice 1: ask outcomes (answered / declined / timed out),
  time-to-answer, and which path answered (§4's chain question should be
  decided from that data).
- Whether `send_ask`'s per-call `timeout_sec` should also drive the escalation
  arm (instead of only channel config) is slice 1's design question; the
  ordering invariant must hold either way.
- The widget wire format (`web/static/components/`) is untouched under C. If a
  later slice retires `on_response`, both sides move together; that migration is
  out of scope here.