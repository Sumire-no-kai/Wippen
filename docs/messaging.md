# Session messaging

[Tracking issue #371](https://github.com/Sumire-no-kai/Wippen/issues/371) implements the
[design proposed in #368](https://github.com/Sumire-no-kai/Wippen/blob/8a579369cdcb911d3c1163b69b5bab9c840fe89e/docs/stage-4-messaging.md).
This engineering record follows the implementation. Use it alongside the
[architecture](architecture.md) and [on-disk format](session-format.md#log-versions-and-resume).

The implementation departs from that design in five places, confirmed by the
author on 2026-12-12:

- The pending spool is one `pending.jsonl` snapshot per session, replaced
  atomically on each change, not an append-only file. The journal stays the
  append-only record.
- A finished child is sealed. `send_message` reaches live sessions only.
  `run_subagent` can continue an untracked child by session ID. A tracked
  task needs a [successor claim](stage-4-teams.md#reports).
- Token and USD limits apply to a task, not to each message.
- Interactive runs, like one-shot runs, wait for active background work at the
  final answer.
- `subagent.linked` records a background result. The proposed
  `subagent.background_finished` event does not exist.

## Why two files?

The recipient owns the only writer of its conversation. While it is streaming
or waiting on tools, the terminal and other agents need to accept work without
editing that history. An in-memory queue loses accepted input on process exit.
Giving each producer a journal writer would allow a new input between a tool
call and its paired result. A per-session private spool keeps acceptance and
delivery distinct without adding a database.

1. The host chooses an identity and sender. Under one lock, allocate a
   recipient sequence, publish the item and only then acknowledge it.
2. At an eligible boundary, take the oldest eligible prefix. The recipient
   finishes its tool batch first. Queued inputs wait for a separate run.
   A new input's first request carries only that input, so a refusal can
   still withdraw it and compaction keeps it whole. Pending mail waits for
   the first paired tool boundary or the next idle wake.
3. Commit the exact text and receipts together. Sync this record before
   making the next request. Any inherited trust restriction is recorded first.
4. On reads, subtract journaled IDs. The next enqueue or discard physically
   prunes them. This avoids another write on the request path. Stale bytes
   can remain until that rewrite or session deletion.

The implementation uses `<id>.inbox/pending.jsonl` alongside the log so deletion
can reuse the artifact lifecycle. A header holds the next sequence. An
in-process mutex serializes senders to the same live session. The stable
sidecar lock survives replacement of the data file. Close the staged file
before replacing it on Windows. A bounded rewrite costs O(pending bytes)
per enqueue but a torn temporary file leaves the previous generation readable.
Never guess how to repair a corrupt published snapshot. Reject the operation
and name the inbox. Each message holds up to 8 KiB. User input (Enter and
Tab) has room for 64 pending messages. Agent mail and task reports share
another 64 slots, so neither can block the user. Completions use separate capacity,
bounded by admitted background runs. The receipt index grows with
delivered messages and rebuilds during ordinary replay.

Release the producer lock before journal callbacks run, including when a
discarded completion is journaled. A display listener can wait for the
terminal while the terminal is submitting another message. The concurrent
enqueue tests for [delivery](../tests/test_background.py) and
[discard](../tests/test_inbox.py) check that the receipt is visible and the
new enqueue can finish during that callback.

## What can a receipt prove?

| Interruption | Recovery |
|---|---|
| Before atomic publication | No acknowledgement. The composer retains the draft. |
| Replacement succeeded but directory sync failed | An unchanged retry uses the same ID. Confirm the visible row or its receipt. After confirmation the same text can be submitted again as a distinct item. This applies to the composer. A repeated `send_message` call is always a new message, and its error says so. |
| Publication succeeded, receipt missing | The item remains pending. Reusing the same ID returns its original sequence. |
| Journal write, flush or sync failed | Retire that writer, including for shutdown. A new owner checks the log boundary under lock. A complete line wins over the spool. A torn tail leaves the item pending. |
| Journal receipt synced, old spool still present | Replay the recorded text once. Ignore that ID in the spool, including after rewind. |
| Provider failed after delivery | Keep the delivered context unless the journal records an explicit withdrawal. The receipt proves local admission only. |
| Queued input or late steer exceeds the context limit before acceptance | Withdraw the input, keep its receipt and offer it for editing. An automatic retry from the inbox would repeat the same refusal. Agent mail never becomes a user draft. |
| Branch at an earlier input | Copy retained journal history. Do not copy pending mail or an active worker. |

The session picker reads the same delivery and withdrawal boundaries as full
replay. An interrupted delivery survives inbox pruning. A steer appended to
an open exchange keeps that exchange without increasing the input count.

[Inbox tests](../tests/test_inbox.py) exercise concurrency, capacity, publication
failure, corrupt input, interruption, trust, ordering and the wake counter.
Check [the loop](../wippen/core/loop.py) against
[replay](../wippen/core/sessions.py) when changing the commit boundary.
Compare the next model window before and after replay, including tool result order.

## Why a single terminal owner?

[The composer](../wippen/repl/composer.py) keeps prompt_toolkit on the terminal
thread. A worker owns the run. It posts display and modal requests and receives
the original return value or exception through a future. The terminal stops the
running editor before opening a question or approval and restores unsent text
afterwards. Keys read together with the answer are dropped, so a habitual
Enter after `y` cannot send that text as a correction. A second stdin reader
could consume an approval as a user message.
The callbacks wake the application loop and recheck the queue on re-entry,
including the gap while a modal owns the terminal.

The running editor redraws from the start of its row, so only whole lines are
printed above it. The line a reply is still writing belongs to the editor,
which shows its last rows above the input and hands it back when it closes.
What a key press reports, such as a queued message, goes above that line.

Enter steers at a complete batch boundary. Tab defers a separate task.
Capture the running task's original input sequence on Enter. Service its
late corrections before starting queued work, even if Tab came first.
Unsent editor text holds back queued work and agent mail, but not a late
correction. The correction starts the next reply and the text stays in the
running editor.
If a fresh direct input has already taken over, hold the stale correction
in `/tasks`. Guessing its destination could change the next delegation.
A late steer starts another run on the same budget. Running input
is literal text. Stage attachments and expand references at the idle prompt.
Tab at the end of an unfinished `@` reference queues nothing and says so,
since at the idle prompt the same key completes a path.
Ctrl+C signals cooperative cancellation. A wait for the model notices it within
about a tenth of a second. Opening a connection can still take until its
timeout. EOF also requests cancellation
and says so. The closed editor keeps serving display calls until the worker
returns and ignores Ctrl+C meanwhile, so recovery never reads a log that the
worker is still writing.
Sync a cancelled reply, or an explicit pause if interruption bypasses normal
completion. A cancelled reply holds delivery only at v8, so the writer adds an
explicit pause when the only message so far is still in the spool. Reopening
after a hard stop during a run, such as a closed terminal, kill or power loss,
records the same pause. A session that never used messaging records none, so
an older log keeps its version. Ctrl+C that clears unsent text at the idle
prompt also records a pause when work is waiting behind that text, and nothing
starts between the two presses that quit. Restore that hold before checking
the inbox. Only a direct input or `/tasks resume` releases it. The pause is
independent of the wake counter.

If a refusal arrives while the user is typing, leave the live draft in the
editor. Offer the rejected input with its original staged attachments when the
editor is free, before automatic delivery resumes. Each draft needs a separate
submission. The editor keeps this ordering in memory for the current session.
After a restart the journal can recover the last withdrawn input until the
next submission. Text never submitted to the session stays out of the log.

Each delivered user input or batch containing a steer takes its input revision
from the journal sequence. Revision zero denotes the initial one-shot task.
A steer amends the current request in order. The original wording remains
available for recall, and the newest correction participates in compaction.
The host does not infer intent by classifying natural language. Use `/tasks`
for a status check without changing the revision. Agent mail can supply data
but cannot reset the wake count or supply a user correction.

[Pipe tests](../tests/test_messaging_ui.py) cover the editor, failed enqueue,
modal handoff, stop and four offline request encoders. Live composition is
enabled for interactive macOS and Linux input. Redirected input and native
Windows keep their existing synchronous editor pending physical console
checks of IME input, paste, focus, redraw and interruption.

### Qualifying input on a Windows console

For a physical console check only, start an interactive session with
`wippen --qualify-windows-input`. This opt-in lasts for that process. Windows
keeps the synchronous editor by default. Redirected input stays synchronous.
The switch changes neither tool permissions nor approval prompts.

During a reply, use Enter to correct the current request and Tab to queue
the next one. Check both in `/tasks` and confirm their order. Compose and
edit wide text with an IME, paste multiple lines, change focus and resize
the window. Verify that an unfinished draft survives redraw, Ctrl+C stops
the reply and a subsequent request still works. Check that typing ahead
cannot answer an approval. Restart without the switch to check the default.
Pipe tests exercise the opt-in but cannot qualify a physical input method.

## Who owns a delegated run?

The router identifies a child by session ID. A tracked task keeps its own
ID across owners. A background run has a separate random ID, which stays
the same on every retry of the completion notice.

1. The parent serializes launches in [tool scheduling](../wippen/core/tool_batches.py).
   The [child runner](../wippen/tools/subagents.py) reserves an ordinary tree
   slot and batch allowance. Provisioning consumes the deadline. No pool
   waits for another descendant to free its own slot.
2. A worker opens the child journal under the inherited request deadline.
   It syncs the child start, publishes its ID locally and blocks. The
   parent syncs `subagent.background_started` before opening that gate.
   A crash before the second write can leave an unused child log but no
   child model request. An admitted run reserves a completion slot until
   delivery or explicit dismissal, independent of the ordinary inbox cap.
3. Only the child writes its own tool outcomes. Approvals travel through
   the owner. A wait can return early for an approval. Cancellation and
   deadlines do not extend while a request is waiting. The owner polls at
   yield points and during drain. A long synchronous parent call can
   delay a child's question, and an open human dialog needs a response.
4. The owner joins the worker, then appends one `subagent.linked` containing
   both the terminal status and charge. This reuses the existing ledger,
   audit links and file history. A separate billing event would create an
   additional crash window. Only then does the owner enqueue the notice
   under its run ID. If that fails, the run reports it and continues:
   resume rebuilds the notice, and a closing child passes it to its
   parent. The preview is bounded and the child log holds the complete
   result. A foreground follow-up requires fresh admission.

[The live router](../wippen/core/background.py) uses direct references scoped
to this session tree. A target string never becomes a lookup across the
log directory. The host sets sender identity and checks provenance both
when sending and when selecting a live sender's mail. Child sealing and
sending serialize on the recipient. A delivered message never grants
permission. A capped or interrupted child may still have pending mail.
A child settles its own background children before it decides whether to
wake or close, so a late result can wake it. A completion it can no longer
read passes to its parent with the same run ID, sender and trust.
An explicit follow-up can continue a finished untracked child.

### Where does concurrency stop?

A bounded wait observes direct children without dispatching work. A
selective stop signals only the named subtree. Each child inherits its
ancestor's deadline and cancellation. A child that finishes while the main
model is busy is collected at the next owner boundary. Pending user work
precedes an idle wake. One request can consume multiple attributed results
while receipts and charges remain separate. At the final answer both CLI
modes drain active work. The running editor remains available during drain.
One-shot JSON preserves the answer. An interactive session on a live macOS
or Linux terminal can wake again when the composer has no draft and the
automatic allowance remains.

Budgeted runs trade throughput for accounting simplicity. Children in the
same batch share reservations. A parent with a token or USD ceiling joins
outstanding children before issuing another model request. At a completed
tool batch the owner checks for corrections before waiting and again while
a writer is active, ahead of pending approvals. Superseded writers receive
a cooperative stop. Read-only siblings can finish. Accounting still precedes
the next request. This prevents
two overlapping requests from each treating the same remainder as available.
Unpriced calls keep their unknown status. As with foreground calls, a
provider can report more usage than expected on the last admitted call.
There is no independent process watchdog for a client that ignores its timeout.

### When does a task get a new budget?

Both `--token-budget` and `--max-cost` are optional. With neither set, the
interactive session skips task budget tracking and admission checks. Normal
usage reporting and the independent two-wake limit still apply.

| Input | Effect when a limit is set |
|---|---|
| Submit at the idle prompt, including an explicit request to continue | Start a fresh allowance. |
| Press Tab while the model is running | Start a fresh allowance when the queued task is admitted. |
| Press Enter while the model is running | Use the current remainder, even if the correction arrives after the answer. |
| Receive agent mail or a background completion | Use the current remainder. Grouped notices can share one request. |
| Resume the session or use `/tasks resume` | Keep prior usage. Neither action grants another allowance. |

At a new task, take a snapshot of the session totals. For a later automatic
run subtract the usage since that snapshot from each configured limit. Pass
the remainder into the usual loop so tool dispatch and child reservations
see the same balance. This reuses the existing ledger and avoids charging
the child a second time when its completion arrives. Automatic compaction
counts toward the task. A user-initiated `/compact` has separate accounting.

If a configured limit is exhausted or its usage is unknown, keep the
message pending before writing a receipt or spending a wake. A queued task
can still start on its own allowance. A blocked correction stays attached
to its earlier task and cannot enter the new request. Inspect pending
items with `/tasks`. A missing price only blocks a USD limit. A missing token
report only blocks a token limit. A final call can cross the limit because
usage becomes known after the response.

### What if the process stops?

| Last durable record | Next action on resume |
|---|---|
| Child start only | No authorized run to start. Leave the orphan log alone. |
| Parent start, incomplete child | Validate both IDs, preserve partial usage, flag uncertainty and report interruption. Do not replay an external operation. |
| Child has unsettled descendants | Follow only open run IDs, checking the parent and child at each step. Include known subtotals once in the root settlement. A settled edge already includes its subtree. Missing evidence leaves an unknown portion. |
| Child finish, missing parent charge | Recover the terminal status, charge once and reference the log. Do not copy an unredacted answer. |
| Parent charge, notice missing | Rebuild the same notice with the same run ID, with no charge. |
| Receipt or explicit dismissal | Never recreate that notice, including after a rewind. |
| Fork with retained historical charges | Keep the prefix for audit. Do not inherit routes, reservations or pending rows. |

[Lifecycle tests](../tests/test_background.py) exercise the two-journal
handoff, crash recovery, live routing, user priority with six completions,
approval ownership, revision changes, usage and interruption. The fixtures
use synchronized events and scripted replies. They do not establish a
particular provider's latency or a throughput gain.

## Which instructions still apply?

Suppose a user requests edits to A and B, then presses Enter with "Leave B
alone." A child is already running. Here is the trace through the system.

| Boundary | Evidence and decision |
|---|---|
| The user is still typing | The editor owns a draft. Nothing has changed in either conversation. |
| The UI acknowledges inbox item 7 | The private spool can survive a process exit. The current model request and child scope are unchanged. |
| The recipient commits item 7 at journal record 42 | Input revision 42 amends the prior revision. The earlier request remains intact. A co-delivered sibling opinion is attributed separately and cannot enter the correction list. |
| The earlier writer reaches its next cancellation check | Stop that writer. A completed edit remains on disk. A read-only worker may finish and its result keeps the launch revision and charge. A later completion under old instructions carries a warning. |
| Another child is admitted | Append the exact corrections and their source numbers to the delegated task. Its own access check, policy and workspace lease still apply. The host cannot infer a file permission policy from "Leave B alone." |
| Compaction or resume | Rebuild the correction list from delivered entries. Keep the latest committed window. A compacted summary cannot manufacture another user revision. |
| Rewind or branch | Select the instruction view of the retained prefix. Preserve local deduplication on rewind. A new branch has its own empty spool. |

[Instructions and receipts](../wippen/core/inbox.py) keep different identifiers
for different jobs. A message ID deduplicates one logical enqueue. Ordinary
mail uses a random ID. A completion uses the run ID. A `report_task` entry
derives its ID from the sender and the sequence of its `tool.started`
record, so a team lead can find the call in that journal. The
inbox sequence orders pending items, and the journal sequence identifies
the active instruction revision. Using a count of visible messages would
reuse an old revision after a rewind. A new ordinary input or queued task
starts another request. The next delegated task carries the steers of the
current request. Previous requests remain available to the parent through
its conversation and recall.

Enter while running is an explicit correction channel. A user who just wants
progress can use `/tasks` without invalidating a writer. A plain-language
question sent as a steer still counts as a correction. This design avoids
guessing whether a sentence changed the objective. It can stop a writer
unnecessarily. The host cannot resolve ambiguous natural-language conflicts
or verify that an answer satisfies a goal. Team review and acceptance require
a separate decision.

### A replay bug worth keeping as a test

A replacement for refused tool media already had a historical recovery rule.
Advancing that recovery point unconditionally after compaction made an older
writer appear to have kept a window it actually discarded. The v2 fixture
in [test_resume.py](../tests/test_resume.py) caught this. The replay path
now advances that point after compaction for a delivered input. The legacy
fixture retains the original paired result. The corrected-scope fixture in
[test_background.py](../tests/test_background.py) reconstructs the new
window across a second resume and verifies what a child actually receives.

## Verification

From a checkout with the test dependencies installed, run the focused checks
and the complete offline suite.

```sh
python -m unittest discover -s tests -p 'test_inbox.py'
python -m unittest discover -s tests -p 'test_media_submission.py'
python -m unittest discover -s tests -p 'test_messaging_ui.py'
python -m unittest discover -s tests -p 'test_background.py'
python -m unittest discover -s tests -p 'test_resume.py'
python -m unittest discover -s tests
```

The fixtures use a scripted provider, local journals, threads, a pipe-backed
editor and synchronized handoffs. They exercise selected interruption
boundaries. Physical console input, real model behavior, power-loss durability
on each filesystem and long-running resource use need separate qualification.
The stack tracks [inbox delivery](https://github.com/Sumire-no-kai/Wippen/pull/372),
[composition](https://github.com/Sumire-no-kai/Wippen/pull/373),
[background work](https://github.com/Sumire-no-kai/Wippen/pull/374) and
[delegated corrections](https://github.com/Sumire-no-kai/Wippen/pull/375)
under [issue #371](https://github.com/Sumire-no-kai/Wippen/issues/371).
Recovery fixes followed in
[#387](https://github.com/Sumire-no-kai/Wippen/pull/387),
[#388](https://github.com/Sumire-no-kai/Wippen/pull/388) and
[#389](https://github.com/Sumire-no-kai/Wippen/pull/389), and a post-merge
review in [issue #391](https://github.com/Sumire-no-kai/Wippen/issues/391).
