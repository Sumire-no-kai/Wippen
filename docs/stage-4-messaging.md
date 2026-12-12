# Stage 4 messaging design

Proposed for step 5 of [Stage 4 research](stage-4-research.md#order-of-work).
The [decision record](plan.md#decision-record) fixes one file mailbox per
session, `steer` and `queue` delivery, an event before each delivery, background
children with completion notices, and tools for messaging, waiting and
interrupting. An idle parent can wake on a notice under a visible bound.
One-shot runs wait for their children. The choices below are proposals for
the remaining details.

## Evidence

The Codex and OpenCode links pin their default branches as checked on
2026-12-10. Claude Code's official documentation was checked on 2026-12-10.

| Harness | Evidence |
| --- | --- |
| Codex | **Source.** The local mailbox retains entries in a process-local map. Turn-local input drains before mailbox mail in the examined flow. The TUI binds Enter to submit and Tab to queue. [Mailbox](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/agent/control/mailbox.rs#L15-L32) · [Input ordering](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/session/input_queue.rs#L259-L283) · [Keys](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/tui/src/bottom_pane/chat_composer.rs#L902-L913) |
| Codex | **Source.** `send_message` selects queue-only delivery or wakes a worker in multi-agent V3. That wake mode excludes the root. A separate root wake feature defaults off. The experimental persistent message board uses SQLite. Durable process-restart storage for the ordinary live mailbox was **not found** in these paths. [Send](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/tools/handlers/multi_agents_v2/send_message.rs#L30-L47) · [Wake mode](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/agent/control/delivery.rs#L11-L24) · [Features](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/features/src/lib.rs#L1905-L1916) · [Board](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/message-board/src/local.rs#L1-L9) |
| OpenCode | **Source.** `steer` reaches the next model request and `queue` waits for the work to finish. The SQLite inbox stores an enqueue sequence. The `subagent` tool returns an ID while it runs and uses that ID for follow-ups. Synthetic input can wake the session. General child-to-sibling messaging was **not found** in the inspected subagent and inbox paths. [Delivery](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/schema/src/session-inbox.ts#L11-L15) · [Inbox](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/session/sql.ts#L130-L152) · [Tool](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/tool/plugin/subagent.ts#L17-L57) · [Wake](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/session/synthetic.ts#L23-L48) |
| Claude Code | **Documented.** Enter queues a message, and a queued message can reach Claude after its current tool calls. Background subagent results arrive as completion notifications. Documented support includes addressing agents by name or ID. A guarantee that a subagent completion starts a model turn on an idle parent was **not found** in the checked pages. [Interactive queue](https://code.claude.com/docs/en/interactive-mode#queue-messages-while-claude-works) · [Subagents](https://code.claude.com/docs/en/sub-agents) |
| Wippen | **Source.** The REPL reads a prompt, then calls the loop synchronously. The loop appends the completed tool batch before continuing. The child tree owns the depth, slots and write lease. **Inference.** A terminal input owner and that existing batch boundary are enough to add a mailbox without letting a second thread write the session log. [REPL](../wippen/repl/session.py) · [Loop](../wippen/core/loop.py) · [Child tree](../wippen/tools/child_limits.py) |

## Input and delivery

Keep one prompt_toolkit application on the terminal thread during a run.
The session owner runs the model and tools in a worker and sends display
updates and approval requests back to the terminal. The terminal sends a
mailbox submission or cancellation signal and never appends to the session
journal. Prompt and approval screens retain exclusive focus, including when
a child asks for approval while the main composer has a draft. Release the
editor and clear its draft only after the inbox acknowledges the enqueue.
Ctrl+C retains its stop action. The worker must be able to cancel the active
request or tool through its owning boundary and must keep any durable tool
results. A provider or child teardown must not take over terminal input.

| When | Enter | Tab |
| --- | --- | --- |
| Idle | Submit a normal input | Existing completion behavior |
| Running, with a draft and no active completion or modal | Submit `steer` for the next model request of this input | Submit `queue` for a new input after the current one closes |
| Approval or completion menu active | Apply the focused action | Apply the focused action |

Display the queued state and the intended delivery point. The session owner
seals an answer when it records the final model result. A steer accepted too
late to affect that answer becomes the next input, with a visible notice.
An unsent draft remains editable. A queued or converted input starts its own
run and limits. Cancel, reset and slash-command actions stay on the terminal
control path. Start with text in the running composer and keep attachment
staging in the idle composer.

Use prompt_toolkit's native Windows console input and output on both x64 and
Arm. Use application callbacks to wake the UI, without a POSIX stdin
descriptor or signal for typed input. On redirected input without an
interactive console, keep the existing one-shot or EOF behavior. Qualify
keys, Unicode paste, approval focus, redraw and interrupt on real Windows
consoles. A pipe-input model test alone covers the application state machine.

After a tool batch, finish persisting its results and append its paired
`ToolMessage` at the recorded `turn.finished` boundary. Then drain eligible
steers and agent mail, record delivery
and build the next request. If there were no tools, the next request
boundary still controls delivery. Within one recipient, use the durable
enqueue sequence across eligible user and agent messages. The `queue` class
becomes eligible only when the input closes. At an idle boundary, send the
earliest queued user input first and deliver any eligible agent mail at that
input's first request. Completion-driven work never bypasses queued user work.
Keep the provider's prior request prefix and all tool pairs intact. Admit
the ordered prefix that fits the next request with existing compaction and
output reserve. If the first item cannot fit, keep it pending and show the
reason so the user can shorten or discard it. Check each adapter's native
request shape across this boundary before enabling it.

## Inbox storage and ownership

Use an owner-only `inboxes/<session-id>.jsonl` spool next to the session logs,
including a custom log directory. A row holds a schema version, stable
message ID, recipient sequence, class (`steer`, `queue`, `mail` or
`completion`), authenticated sender ID, origin (user, agent or runtime),
provenance and text or a terminal result reference. The host assigns the IDs
and provenance. One producer ID and logical operation ID identify a retried
enqueue, so a repeated delivery returns the existing receipt.

Serialize enqueue, selection and pruning against a separate stable lock
file. Follow the existing session-lock primitives, using `flock` on macOS and
Linux and a Windows byte-range lock with sidecar handles closed before
replacement. Read and validate the recipient before appending. Flush the row
before acknowledging it. The receiver is its session's only journal writer.
It commits the whole selected delivery batch to its log before handing that
batch to the model. The spool is staging for undelivered mail. The journal
records the exact delivered inputs and their order.

After a durable delivery, prune delivered rows under the same stable lock
using atomic replacement. Keep a durable next-sequence counter through a
replacement. Compare pending message IDs against durable delivery receipts
on reopen. A crash before the delivery record keeps the item pending. A
crash after the record but before pruning replays the record once. Repair
only an incomplete final row under the lock, preserving complete rows.
Refuse a corrupt complete row and show which inbox needs
attention. A failed write returns an actionable error to the sender. Emit a
wake hint after enqueue, then have the owner recheck the spool on startup,
resume and before parking so a lost wake cannot strand durable mail.

## Background children and addressing

- `run_subagent(background=true)` reserves a tree slot and space for the
  eventual completion. Persist the child start and the parent-to-child link
  before starting the worker or returning the child session ID and
  `running` status. An unlinked start is an unlaunched child. The existing
  foreground behavior remains the default. The child owns its journal
  until it closes. Ordinary read, edit and network admission still applies.
- `send_message(target, text)` uses an exact session ID resolved against
  the runtime's authorized participants. Before teams, allow parent-to-child,
  child-to-parent and sibling-to-sibling in the same live tree. A named team
  can add its own verified roster. Arbitrary sessions, old branches and
  other workspaces are outside address resolution. Sending to an idle
  admitted child can wake it. `interrupt_agent(target)` is available to the
  child's parent and uses the existing cancellation boundary. A new
  follow-up is a separate admitted run.
- `wait_agents(targets, timeout)` is a bounded wait for authorized child
  statuses. Return IDs and observed states on timeout and honor parent
  cancellation. It neither starts model work nor refreshes timing limits.
  A runtime completion has a deterministic ID for the child run and reports
  terminal status, a short result or log reference, usage and known cost.
- A completion renders a notice and wakes an idle parent after pending
  user work. If the user is editing a draft or deciding an approval, show
  the notice and defer the automatic turn until the composer is idle.
  Count at most two consecutive mail-driven turns per recipient
  between explicit user inputs, including after a restart. At the cap, show
  pending mail and pause automatic work with the prompt still usable.
  Completion notices can still render. Free-form mail cannot grant tool
  approval. Approval remains a live, scoped action through the main session.
- Use existing child depth and concurrency settings, defaulting to depth
  two and six live descendants shared across the tree. A foreground child
  and a background child consume the same kind of slot. Require a finite,
  user-visible child deadline for background launch. Provisioning, waiting,
  messages and follow-ups within a run do not extend it. Apply the parent's
  remaining cost allowance and any narrower child limit across outstanding
  work. Reserve capacity before issuing overlapping calls, charge each
  completed child run once, and retain uncertain usage. Deny new spending
  when the configured allowance cannot be enforced.
- In one-shot mode, after the parent answers, drain the existing children
  through their deadlines and cleanup before printing the final JSON.
  Preserve the parent's answer and include child usage in the final journal
  and totals. An explicit parent cancellation cancels its active descendants
  and waits for bounded teardown. The final answer does not schedule another
  unattended model turn simply to read a late child result.

An agent message is rendered as attributed context next to, and distinct
from, the user's text. It cannot change permissions, approve an action or
reset the automatic-wake count. The sender's recorded untrusted state is
carried at enqueue. Recheck it at delivery when the sender is available and
apply a sticky untrusted mark if either observation is marked. Record the
provenance before the content is sent to the provider. A result or follow-up
from that recipient carries the same mark onward. Preserve the exact
recorded attribution and trust on replay.

## Resume and history

The [proposed journal events](session-format.md#proposed-messaging-events)
record delivery and background lifecycles. Resume reconstructs delivered
messages first, including those already journaled before a failed request.
It uses pending inbox rows only for a new delivery. Reconcile any background
run without a terminal parent record against its child journal. A durable
terminal child result yields one recovered completion. If the child was cut
off, mark it interrupted and expose the child ID and retained partial
results. A user-approved follow-up may continue it in a fresh run with
current permissions and limits. Resume never automatically reruns a tool or
brings back a worker that might have had external effects.

`/rewind` changes which inputs the model sees. Existing delivery receipts
continue to deduplicate, and a rewind does not submit delivered mail again or
restart a child. Undelivered items remain visible in that session's inbox.
`/branch` copies the retained conversation, including delivered entries
within the prefix, and opens a new inbox with no active children or live
grants. Compaction takes only the journaled window. Preserve the active user
steer and allow current-session `recall` to locate delivered text by sequence
and sender after compaction. Undelivered rows stay outside recall. Past
recall keeps its existing eligibility and source rules.

## Limits and test plan

Start with up to 8 KiB of UTF-8 text per item and 64 pending ordinary items
per recipient. Keep completion reservations separate, with capacity equal to the configured
live-child limit. Reserve before accepting a background launch. Keep that
reservation until its completion is delivered or teardown has been recorded.
Return a visible refusal if a cap is hit. Keep the sender's draft or its
failed tool result. Stage larger child results through the existing saved
output path. Limits here are starting proposals, with depth and live slots
inherited from the existing settings.

| M4 condition | Proposed check and evidence |
| --- | --- |
| Resume after interruption | Stop at each write boundary, including after enqueue, after journal delivery before pruning and after a child has finished but before the parent's notice. Record queue IDs, ordered tool pairs, next-request JSON, child terminal state and one receipt per logical message. Compare uninterrupted and resumed windows. Verify rewound and branched sessions separately. |
| No crash or endless retry under faults | Inject a full inbox, lock contention, a torn final record, a failed write, missed wake, deadline and repeated reciprocal mail. Record bounded wake counts, preserved drafts and the errors seen by the sender. Check Ctrl+C, in-flight approvals and late typing on macOS, Linux and native Windows. Exercise each protocol with scripted streams and request captures. |
| A failed member does not affect others or the overall task | Run sibling children against independent fixture work. Stop one while another finishes. Verify exact completion counts, continued sibling progress, final parent output and child usage. Mark one sender untrusted and assert that retries, replay and sibling mail preserve provenance without granting approval. |

Implementation and acceptance runs are pending.

## Decisions for the author

1. **Terminal ownership and key bindings.** Options are a second stdin
   reader or a single prompt_toolkit application with a session worker.
   Recommend one terminal owner, Enter to steer and Tab to queue while
   running. This follows the pinned Codex key mapping and keeps Windows
   input, redraw and authorization under the same application.
2. **Order and late input.** Options are priority by sender or FIFO among
   eligible rows. Recommend FIFO within each delivery boundary, queued
   user work ahead of a wake and a late steer becoming the next input.
   OpenCode separates delivery classes. One recipient sequence removes
   cross-thread timing from replay.
3. **File encoding and deduplication.** Options are a JSON snapshot or a
   JSONL spool with journal receipts. Recommend the spool and stable
   sidecar lock. Wippen can reuse its append and torn-tail semantics, and a
   pruning crash leaves a valid journal commit.
4. **Address scope.** Options are named aliases or exact session IDs
   resolved within the current tree or team. Recommend IDs first and
   routed approval only through the main session. Wippen already verifies
   child links on follow-up, and the same check bounds the mailing surface.
5. **Wake budget and child lifetime.** Options are one or two automatic
   turns between user inputs, with a user-specified deadline or an implicit
   timeout. Recommend two turns and an explicit finite deadline for new
   background work. This gives a completion room to be processed and
   exposes any stop or remaining wait to the user. Recheck the number
   after the scripted reciprocal-mail test.
6. **Interrupted children.** Options are automatic restart, as in the
   checked OpenCode path, or explicit continuation. Recommend explicit
   continuation with the old ID and durable results so an uncertain
   external side effect is not repeated.
   [OpenCode restart path](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/session/subagent-job.ts#L22-L41)
7. **Initial queue and payload sizes.** Options are an unbounded spool or
   bounded text and separate lifecycle reservations. Recommend 8 KiB and
   64 ordinary entries, with a reservation per background launch. Existing
   saved outputs handle larger results, and the cap protects the request
   boundary and prevents completion starvation.
