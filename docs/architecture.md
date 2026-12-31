# Wippen architecture

Wippen runs on the local machine. A user gives it a task, the model proposes tool calls, and Wippen decides whether they may run, returns the results to the model, and leaves a record that is enough to explain the run. For example, after the question "What is the average score in `scores.csv`?", it should be possible to find out afterwards which file the model read, what content it actually saw, and what answer it gave based on that.

This started as the stage 1 design (`1b538bf`, 2026-11-30). The package now supports interactive and one-shot tasks, file changes, shell commands and optional delegation over four protocols. The feature scope, the stages and the settled decisions are in the [project plan](plan.md). [How to run](../README.md#running-a-read-only-task) · [Core code walkthrough](core-walkthrough.md)

Statements marked "Rule" are constraints the implementation must follow. The author reviews and approves the core's message format and the event log fields. Their exact structure is in [Messages and event log](session-format.md); this document lists only the requirements they must meet.

## How the modules work together

One CLI process runs one Python core. A session can hold several user inputs. In this document, a turn is one model request and the tool batch it leads to, and the turn limit counts model requests. Stage 1 first gets the single-session loop in the middle of the diagram working end to end. Later tools and multiple agents share this core.

```mermaid
flowchart TD
    Eval["Evaluation script"] -->|starts process| CLI["Command line"]
    CLI -->|task, configuration, cancel signal| Loop["Session and agent loop"]
    Loop -->|prepares this turn's input| Context["Context management"]
    Context -->|gets enabled capabilities| Registry["Capability registry"]
    Loop -->|requests model| Adapter["Protocol adapter"]
    Adapter -->|configurable base URL| API["Model API or Tapedeck proxy"]
    Loop -->|complete tool calls| Exec["Tool execution layer"]
    Exec -->|looks up definition and implementation| Registry
    Exec -->|runs after checks| Tools["Built-in tools, MCP, child sessions"]
    Loop -->|appends in order| Log["One JSONL per session"]
    Log --> Views["Transcript, resume, fork, timing statistics"]
    Loop -->|final result and progress| CLI
```

| Boundary | Who is responsible | What it hands to the next layer |
|---|---|---|
| Command line → core | The CLI parses the task, the primary working directory, the model configuration and the budget, and turns Ctrl+C into a cancel signal. The stage 2 interactive interface reuses the same entry point | The input for one run. Non-interactive mode writes one final JSON to stdout. Progress and diagnostics go to stderr |
| Session → context management | The core tracks the current turn, the budget and the tool results to return. The CLI loads `AGENTS.md` from the primary directory. The core holds the unified conversation snapshot and the native continuation data, and the context policy checks the space and the compaction conditions | Ordered model input, stable tool definitions, and whether this turn may call tools |
| Core ↔ protocol adapter | The core decides whether to continue or stop. The adapter handles authentication, protocol encoding, streamed responses and native continuation data | Streamed text for display. The complete response provides the text, the ordered tool calls, the end state and usage, and the content the next request must send back unchanged |
| Core ↔ tool execution layer | The registry finds a capability and its parameter definition by name. The execution layer validates the actual arguments, the working directory and the permissions, dispatches tools and collects results | One result with a call ID for each call, which distinguishes success, denial and execution error. Expected tool errors can go to the model to correct |
| Session → event log | The session is the only writer of its own log. The adapter and the tool execution layer report what happened to the session. Concurrent tools respect this boundary too | Ordered facts. Transcripts and statistics are generated from the log, and replay can read the tool results recorded at the time |

## A task from input to finish

The one-shot CLI, REPL and child agents assemble sessions through [the shared opener](../wippen/core/session_open.py). It binds the model and registry to a new log or locks the exact log read during resume. A new session gets its ID before a file is created, so the CLI can validate its input and a child can register with its parent before the first record. The REPL keeps its client and MCP connections for the process and creates a fresh model session wrapper on each session switch. The loop takes the registry supplied by the caller. Read-file defaults and workspace rules live in the tools layer.

Take the four rows of scores in the repository as an example. Below is a design walkthrough. Computed from the sample, the expected average is **78.75**. [Sample data](../prototype/workspace/scores.csv)

1. The CLI passes the question and the working directory to the core. The session creates the log and records the task and the effective configuration. Context management reads the project instructions and provides the definition of `read_file` for this turn.
2. The core calls the selected adapter. Suppose the model asks to read `scores.csv`. The adapter collects the whole response and returns the call ID, the tool name, the arguments and the usage of this call. The core first records the model call, then judges whether there is still a chance to return the tool result to the model.
3. The execution layer validates the path and the access scope. Once validation passes, the session first records that the call started, and then the execution layer reads the file and returns the result. The session records completion and matches the text actually given to the model with the original call ID. The core decides to start the next turn, and the adapter encodes and sends the tool result.
4. The model returns the answer. The core records the second model call and the session's stop reason, and the CLI prints the result. The evaluation script can compute the average independently and verify from the log that the model really read the sample.

**File not found.** The execution layer returns the path and the cause of the error as the tool result. As long as budget and turns remain, the model can correct the path or tell the user the file is missing. The log keeps the first failure, so its cause can be found even if a later attempt succeeds.

**Tools that need approval.** Interactive sessions can ask the user. In a one-shot run a tool that still needs approval returns an error. `--yes` can approve ordinary requests. Explicit denials, hook vetoes and path restrictions still apply. See the [user guide](trying-wippen.md).

**Reaching the last turn.** The core decides to wrap up before it sends the request. It appends a summary prompt, keeps the existing tool definitions, and lets the adapter disable tools in that protocol's own way (all four adapters use the corresponding `none`). When a partial answer arrives normally, the session records `max_turns` and stores the model's own stop reason separately. On a refusal, truncated output or an interruption, it records what actually happened. With zero turns, the run ends immediately. [Loop rules](../AGENTS.md)

- In Anthropic Messages, the summary prompt is an appended `role: "system"` message, which study note 1 already tested. OpenAI Responses appends a developer input item, and Chat Completions appends a user message, keeping the existing system prefix.
- The cost of this turn needs to go into the timing and cost reports. According to Anthropic's caching documentation (read for study note 1 on 2026-11-30, not tested), switching `tool_choice` invalidates the prompt cache for the `messages` part, while the `system` and `tools` parts are unaffected. The OpenAI side will be checked when its adapter is written.

**Every tool call needs a result.** Each protocol requires a matching result in the next continuation for a tool call it will replay. In Anthropic it is a `tool_result` that follows immediately, in Responses a `function_call_output` with the same `call_id`, and in Chat Completions a tool message with `tool_call_id`. In Gemini Interactions a `function_result` includes both the `call_id` and function `name`. Rule: for every call that did not get a real result, the core must add an error result that states the reason before the next request. For a call that did not run, the reason can be a user cancel, an exhausted budget or a missing approval, written for example as "Cancelled by the user, not run". When resuming a session finds only a start record, the result reads "Result unknown, may have run". Added results are recorded in the event log just like real ones.

**Stream interruption or Ctrl+C.** Text fragments already received may be shown. Only tool calls from a complete response, paired and with complete arguments, may enter the execution layer. A model that sends nothing cannot hold up a cancel. The [provider transport](../wippen/providers/deadline.py) splits each wait for a response into short reads and looks for a stop between them, because a blocked read ends early neither for a stop from another thread nor for Ctrl+C on Windows. After a cancel, the core stops dispatching new calls, wraps up the current model stream and the tools already started, keeps the known results, and adds results for calls that did not run, as in the previous rule. Resume writes error results for started calls left without a result. It keeps the input and completed siblings and asks the user to check before repeating a call that may have run. When the budget runs out, the core likewise stops dispatching tools first, so it produces no results that the model will never see.

## Four protocols, one loop

| Adapter | Stage added | Use in Wippen |
|---|---|---|
| Anthropic Messages | 1 | Gets M1 working with `claude-haiku-5-5`. The adapter encodes the tool requests and results the core prepared, and sends assistant content blocks back unchanged |
| OpenAI Responses | 1 | Runs the same task with `gpt-6.2-sol`. Uses `call_id` to pair function calls with their outputs. Rule: it must always use stateless requests (see below) and save the output items needed for continuation, including the encrypted reasoning items returned |
| OpenAI Chat Completions | 2 | Supports generic compatible endpoints and connection presets for DeepSeek and Kimi. Drives tool continuation from completed streamed calls and actual usage |
| Gemini Interactions | 2 | Sends `store: false` on every call. The adapter assembles indexed stream steps, returns thought signatures and tool call IDs verbatim, and takes token usage from the terminal interaction. The event log is sufficient to resume. |

The Gemini adapter streams HTTP directly with the HTTP client already required by the provider SDKs. In a mock transport test, the Python 3.10-compatible Google SDK (2.33.0) sent two POSTs for one 503 when configured with zero retry attempts. Wippen records one generation attempt per model event. The adapter sends the initial tool list in a fixed order and uses the local conversation for each continuation. The documented token-count API accepts a different input shape, so Wippen leaves the preflight count unknown. Checked on 2026-12-01. [Interactions](https://aistudio.google.com/api-reference/interactions-api) · [Streaming](https://aistudio.google.com/docs/streaming) · [Token counting](https://aistudio.google.com/docs/tokens) · [SDK retry configuration](https://github.com/googleapis/python-genai/blob/v2.33.0/google/genai/_api_client.py)

**Responses always uses stateless requests.** Every request explicitly passes `store: false` and resends earlier output items unchanged and in order, without `previous_response_id`. There are three reasons:
- The migration guide says Responses are stored on the server by default. Unless this is turned off explicitly, there is state that is not in our log.
- Resume, fork and replay must work from Wippen's own event log alone. Tapedeck replay also cannot depend on state on OpenAI's servers.
- `previous_response_id` does not save money either. The migration guide states that earlier input is still billed in full.

Reasoning items returned for stateless requests carry `encrypted_content` by default and must be sent back together with the function call results. The documentation also warns that changing the history before a reasoning item may cause that reasoning to be dropped. This is the same rule as "append only, never modify". Protocol sources checked on 2026-11-30: [Anthropic preserved thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking) · [Responses reasoning](https://developers.openai.com/api/docs/guides/reasoning) · [Responses function calling](https://developers.openai.com/api/docs/guides/function-calling) · [Migrating to Responses](https://developers.openai.com/api/docs/guides/migrate-to-responses)

Stage 1 uses the two official Python SDKs. Imports and protocol conversion stay in each adapter's entry point, and each client's `max_retries` is set to 0. A failure leaves the model call's result in the log, and the retry policy is implemented in stage 4. If we later find that an SDK slows startup or hides protocol details we need, that adapter will switch to sending HTTP directly. See [#7](https://github.com/Sumire-no-kai/Wippen/issues/7).

### Core conversation and adapter encoding

In stage 2 the core holds the `Conversation`. The adapter encodes the snapshot into this turn's native request and, through `PreparedTurn`, binds the applicable counting, compaction and generation operations. The core commits the complete assistant message and the tool batch that ran. Skipped or interrupted calls stay in the log, and resume handles them by call ID.

A user message or tool result can carry ordered text, image and PDF blocks. The session archives final attachment bytes by digest before it records a reference. Text-only logs remain v1. The first media reference switches the session to v2. Resume verifies every reference, including those in closed or compacted inputs. A provider can explicitly reject a media part when first submitted. The loop may withdraw that input or replace the named part of a new tool result. The original event remains in the archive, and replay applies the same disposition without executing a tool again. [Attachment format and recovery](session-format.md#attachments-and-content-blocks)

All four adapters use the same core message format. Compaction produces a new active window with a native checkpoint. Stage 4 resume and fork use these messages and events. For the fields and real samples, see [Messages and event log](session-format.md). The format must meet these requirements:

1. **The core stores one provider-neutral conversation.** The core decides the next step from the message role, text, tool name, arguments and call ID alone, and reads no field specific to any one protocol.
2. **Protocol-specific material is stored unchanged.** The next request still needs protocol-specific content, such as Anthropic's signed thinking blocks and the encrypted reasoning items of Responses. The adapter attaches them as native data to the corresponding assistant message. The core only stores them, without parsing or modifying them, and hands them back to the original adapter for continuation.
3. **Encoding is deterministic.** Given the same conversation, the same adapter encodes the same request every time: the field order, the order of tool definitions and the position of the primary directory's instructions are fixed. Tests must pin this down: the start of request N+1 must be exactly request N plus its response.
4. **Every tool call has one result.** See "Every tool call needs a result" above.
5. **Switching protocols or model families mid-session is not supported.** Native data records the protocol it belongs to, and handing it to another adapter raises an error before the request is sent. According to OpenAI's documentation, earlier reasoning items are removed after a switch of model family. Anthropic's thinking blocks are also bound to the original conversation prefix. To switch, start a new session.

The model base URL can point to Tapedeck. The API key is used only to send requests. It is never written to the log and never enters the context.

### Deferred loading of MCP tool definitions

Loading a definition and invoking it are separate actions. The loader points to the
call and lists short sets of required argument names. When several distinct
definitions load together, the last load result explains how to issue separate
calls and wait for dependencies. A repeated load of an
available definition points to the call again without running a handler,
asking for permission or appending a second schema. It is not a failure, so it
does not count toward the stop after three identical failed calls.

Remote MCP discovery requires a matching origin admitted on the command line or in the current interactive session. Interactive grants are cleared on `/new` and `/resume`. The REPL sets the new or restored workspace roots before remote discovery. [The remote transport](../wippen/safety/remote_endpoint.py) checks each HTTP exchange against the approved origin. One private broker route and connection pool stay open for each server session. Each new socket receives a fresh numeric address check while the pool preserves origin certificate verification and can maintain a long-lived event stream. [The scope owner](../wippen/tools/mcp_tools.py) closes a remote server before discovering its replacement after a workspace change. Advertised tools keep their original schemas and dispatch only to a replacement with a matching definition.

The registry fixes the names, complete parameter schemas and permissions of MCP tools when the session starts. Adapters that support appending definitions put the complete built-in tools and `load_tool` in the initial `tools`. The catalog is sent with the description of `load_tool`, and each MCP tool has only its name and a one-line summary in the catalog. Other tools are declared in full at startup as usual.

The model first calls `load_tool` with an exact name from the catalog. The core takes the definition from the registry's snapshot and appends it only after all call results in the batch are paired. The same name is appended only once. An early call in the same batch still gets an error, because the model made that call before it saw the schema. When the model calls the MCP tool normally in the next turn, the registry still checks the arguments and the execution permission.

The following protocol behavior was checked against the official documentation on 2026-12-01. The first request chooses a strategy based on the endpoint and the exact model ID. The current support list starts from the models Wippen already uses. Proxy endpoints and other models use the path that declares everything in full at startup.

| Endpoint and model | How the request appends definitions |
|---|---|
| `claude-haiku-5-5` on native Anthropic Messages | Sends `inline-tools-2026-09-15` from the first request. Complete tool definitions go in the `tool_addition` of a `role: system` message, right after the complete `tool_result` user message. [Anthropic: adding tools mid-conversation](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages) |
| `gpt-6.2-sol` on native OpenAI Responses | Appends a developer `additional_tools` input item after all `function_call_output` items. Reusable instructions go in the first developer item of `input`, so they come before later input. [OpenAI: adding tools at a point in the input](https://developers.openai.com/api/docs/guides/tools-tool-search#add-tools-at-a-specific-point-in-the-input) · [GPT-6.2 usage guide](https://developers.openai.com/api/docs/guides/latest-model) |
| `kimi-k3.1-pro` and `kimi-k3` on Kimi Chat Completions | Appends a message that contains only `role: system` and `tools`, and resends it unchanged afterwards. Other models use the complete catalog. [Kimi dynamic loading](https://platform.kimi.ai/docs/guide/use-dynamic-tool-loading) |
| DeepSeek Chat Completions and generic Chat endpoints | Sends complete definitions in the first turn and keeps the list unchanged for the session. DeepSeek officially offers deferred loading only through its own other protocol entry points. [DeepSeek tool calls](https://api-docs.deepseek.com/guides/tool_calls/#deferred-tool-loading) |

In a normal continuation, the initial tool definitions and the input items already sent stay fixed. The core records the boundary from the tool batch to the appended definitions, and the adapter is responsible for the wire format. Anthropic keeps the `tool_changes` in the signed summary unchanged, and keeps the last tool batch that was not compacted together with its appended definitions. The standalone compaction endpoint of Responses loses the effect of declarations appended earlier, so the loaded definitions are appended again after the returned checkpoint window, and the initial tool list stays fixed. Offline tests can check the request prefix the SDK sends. The provider's actual cache hits and token savings need to be measured with the real API. [Anthropic Beta Messages](https://platform.claude.com/docs/en/api/beta/messages) · [Responses compaction](https://developers.openai.com/api/docs/guides/compaction)

### Two constraints on context

1. **Content already sent stays unchanged.**
   - The top-level system prompt, the tool list and earlier messages stay unchanged for the whole conversation. The primary directory's instructions and the tool definitions are built in a fixed order, so the prompt cache keeps hitting.
   - New reminders, permission changes and tool results are all appended at the end.
   - Shell and MCP text and shortened child answers can be archived in the session's private state. Wippen keeps a bounded preview and reports a saved output ID when it cuts the preview. The read-back tool only reads its own session's saved outputs. See [saved text output](session-format.md#saved-text-output).
2. **The full history stays in the event log.**
   - When clearing old results, compacting history, or switching to a model that cannot see old images, context management decides what to keep, and the adapter builds the following requests in the way the protocol's documentation describes for leaving the prefix unchanged.
   - The log records from which step a summary or a placeholder replaces the original text.
   - Before writing each kind of transformation, check the documentation and test whether the protocol supports it. If it does not, report the context overflow explicitly instead of silently changing the prefix.
   - Summaries should keep the task and the unfinished items. Anthropic places the latest batch of tool calls and their results unchanged after the signed summary, and old-result clearing may still remove that original text later. Responses uses the complete window the service returns, and the API decides how much original text is kept. The raw records of each batch can still be reviewed in the log. [Design principles](plan.md#design-principles)

The current code supports manually or automatically triggered compaction after a complete tool batch. Where the adapter admits a local replacement, preflight can mask a single batch of old recoverable text results before considering a summary. The event commits exact placeholders and estimated size changes before the next request. See [provider and replay boundaries](context-management.md#tool-output-masking). When the last turn can fit the input and the reserved output, it wraps up directly. An explicitly requested manual compaction is still subject to the hard input limit. The effective input count after Anthropic's server-side clearing of old results is used first in the threshold check, and later generations can carry both the signed summary and the clearing rules. After compaction, the core counts again, records usage and continuation data, and uses the remaining task budget to decide whether to continue. Cache reads and writes are taken directly from the usage the API returns. [Implementation and measurements](core-walkthrough.md#context-management)

### Personal rules and history lookup

The CLI loads personal rule files after workspace instructions. User
configuration holds the global file and the per-project file. The Git common
directory supplies the project identity across worktrees and subdirectories.
A `.git` file shares its Git directory's identity only when that directory
links back to it, as Git records for linked worktrees and submodules, because
the identity also selects the sessions past-session recall searches. A Git
directory that records no work tree, as `git init --separate-git-dir` makes,
gives the work tree its own directory identity. A missing target, or one
linked to another work tree, refuses startup.
The permission policy combines the active restriction items with configured
rules and gives deny precedence. New children get a snapshot of their parent's
active instructions and restrictions.

The REPL owns `/rules`. It publishes file edits atomically and appends a
`rules.changed` message. Conversation items live in that event stream.
Only a new instruction is checked against the caps. Rules already over them
load in full everywhere, with a warning whenever a session opens, because
the files hold only the user's own text.
Resume uses the recorded system prompt and last file digests, appends a notice
on a file change, and enforces the current file restrictions. Active
conversation instructions, file instructions added since the start and the
IDs of removed items join verified requirements and pinned user input in the
recorded compaction note, since the system prompt keeps the start's file
instructions. When the first input would be displaced, it
gets up to 1,024 estimated tokens of the 4,096-token pin budget.
[Session format](session-format.md)

The primary session's `recall` capability scans its own event log and
referenced text archives for literal, NFKC-normalized, case-folded text.
Past recall searches across projects by default and excludes tool output.
Cross-project queries use a private SQLite FTS5 index. Each folded
character becomes an ASCII hex token. A phrase of these tokens matches
literal substrings, including punctuation, spaces and one- or two-character
queries. BM25 ranks candidates. Recall checks each hit against the
original record in the revision checked for trust.

The first search automatically replaces a legacy trigram cache. After
taking the write lock it checks the schema again, then replaces the text,
session and retry tables together. A failed transaction preserves the old
tables. The new `character_revision` column makes older readers fall back
to scanning while still allowing deletion by session ID. A constraint
rejects an old writer that started reading before conversion. Refreshes
acquire the write lock only when they have changes to store. The first
pass may leave older logs for later queries. See the
[upgrade measurements](../bench/recall_upgrade.md). Project-only queries
and queries with a busy or unavailable index use the bounded scan.
A refresh is bounded by time and bytes. It leaves out a log with more
searchable text than a fixed cap, since the deadline cannot interrupt the
credential scrub of one record, and tries a log that ran out of time after
the others.
The writer records provenance before committing an untrusted result.
Recall results follow the ordinary tool-result replay path.

The CLI loads approved memory once after personal rules and records the
item IDs and rendered memory section alongside the exact system prompt.
New children inherit the recorded section and save it for their own resume.
Pending proposals live in a
private local queue. A serial primary-session capability can queue a
sanitized candidate, and `/memory` is the approval boundary. A resumed
session reuses the saved prefix, even after memory edits.

Interactive startup can offer one background dreaming request after
estimating spend. It selects unlocked, idle, trusted logs. The worker
holds source locks, owns its model client and event log, and commits the
candidates and a digest of each source's conversation in one transaction, so only new
input, replies or summaries make a session eligible again. Each redacted
excerpt is capped at 20,000 characters. The model call stays in its own
session. An exit with that call in flight offers a wait or an abandonment
with unknown usage. Archive and deletion markers
are outside the logs. The picker and both recall paths check the same
markers, and a reopened writer rechecks after acquiring its lock.
[Rules, recall and memory design](stage-4-memory.md)

### Tool recovery and model retries

Resume rebuilds an interrupted tool batch from the written results. If a
call started without a result, replay adds an error that preserves the
uncertainty. An MCP call that fails after the transport accepted its
request, by a timeout, a lost connection or another transport error, records
an equivalent warning and `outcome: "unknown"`. A read-only service lookup
can then establish an outcome by stable operation ID. The session keeps the
tool names and canonical arguments of such calls, rebuilt on resume from
those results and from interrupted batches. The registry sends an identical
call through the one-time human approval path, which no automatic grant can
satisfy, and refuses it when nobody can approve, so Wippen never repeats it
unattended. Offline ticket fixtures verify a single create across a timeout,
a disconnect and a process stop.

The tool scheduler tracks consecutive failures for each input. Automatic
refusals count as failures; a person's own denial and a nonzero shell exit
do not. A background child counts when it settles, as the outcome of its
launch call, before the next batch dispatches anything. Identical
neighboring invocations complete in order so a third failure can stop
further dispatch. Interactive mode asks inline whether to continue before
another model request. One-shot runs and child sessions stop
with their paired results and usage. The decision is durable in the log
before any skipped siblings.

Provider retries are separate from tool recovery. Generation, token counting
and compaction add at most one second or 25% of the base wait, whichever is
smaller. The base is the larger of the exponential delay and `Retry-After`.
Planned waits remain within the 120-second cap. The retry record tracks
elapsed time and indicates whether the wait was interrupted.
[Session format](session-format.md#v1-events)

## What a correction changes

The [instruction trace](messaging.md#which-instructions-still-apply) ties
an input revision to a durable journal record. Only delivered user text
can amend the request. A stable task sequence binds each correction to the
input that was running when it was accepted. The revision changes as those
corrections arrive. The child runner includes those amendments in new
delegations. Earlier writers observe a stop at their next cancellation
boundary. Reads, results and charges keep their original attribution.
See [background recovery](messaging.md#what-if-the-process-stops) and
the [offline checks](messaging.md#verification) for replay and accounting.

With a token or USD limit, the REPL distinguishes a [user task](messaging.md#when-does-a-task-get-a-new-budget)
from an individual loop run. The next automatic run receives the task's
remaining allowance before the inbox commits delivery. A session with
neither limit bypasses this calculation. The existing loop still owns
admission within a run, including child reservations. While joining a
writable child at a complete tool boundary, the owner can commit a correction
and signal outdated writers before waiting for their final charges.

## How the event log supports replay and evaluation

The [messaging record](messaging.md) explains why senders stage input separately
from the recipient's journal. The request boundary follows a complete tool batch.
A delivery commits text and receipt together before the model sees either.

Current logs use [versions 1 through 8](session-format.md#log-versions-and-resume). Each record uses at least the version required for its replay, including at session start. Messages are written to disk together with the protocol continuation data. Stage 1 `version: 0` logs are kept as historical records. For fields and samples, see [Messages and event log](session-format.md#v1-events). The format must meet these requirements:
- Each record identifies which session it belongs to, its position in the log, what happened and when. When it relates to a turn or a tool call, it can be matched to that turn and that call ID.
- The format will change later, so old logs must be able to identify their own version.
- Each session appends records from only one place, and the CLI can show progress while it runs.

The table below lists the questions the log must be able to answer, that is, which facts each kind of event must leave behind.

| What happened | Facts to keep |
|---|---|
| Session start, input appended | The task, the working directory, the protocol and model, the effective instructions and tool definitions, and later new input. Only the configuration needed to rebuild requests is recorded. Credentials and authentication headers are excluded |
| Turn start, model call end | The start time and the log position the input corresponds to. Each model call writes one result, with `stop_reason`, the complete native `usage`, the text, the tool requests, the native continuation data and the duration. On a retry, each attempt counts as a separate model call and matches one of the requests Tapedeck sees. The adapter keeps the protocol's raw state and details, and derives from them an end reason the core can interpret. Failures and cancellations also record a result, with missing usage marked unknown |
| Tool start, tool end, file change | The call ID, name, actual arguments, working directory, approval or denial, duration, error, and the result returned to the model. File changes that can be confirmed are recorded. Operations whose state is unknown keep a to-be-checked marker |
| Context compaction, session stop | On compaction, store the range the summary covers and the content used afterwards. On session stop, store the final stop reason, the last committed event and any usable answer. If the process crashes before the record is finished, the last complete event is the known boundary |

Tools that may change the workspace run only after their start record has been written successfully. If a log write fails, the core stops dispatching further tools and reports the error to the CLI. When a restart reads a half line or only a start record, it trusts only complete records and points the caller to where the work stopped. **Replay** reads the old results directly. **Resume** continues from the verified boundary. **Fork** opens a new session that references the parent session and a sequence number. Restoring changed files needs the workspace checkpoints of stage 4. Plain JSON transcripts are exported from the log, and Tapedeck's recordings stay on the network proxy side.

**How to measure the duration of a turn.** Record with a monotonic clock:
- the total duration of the turn, leaving out the approval wait described below;
- when the model request starts, when the client receives the first observable output, and when the stream ends. The output can come from text, reasoning or tool events. Also record when the first displayable text arrives. If the request received no output, the corresponding fields are left empty.
- tools: the interval during which tools run. When several files are read in parallel, take the union of the intervals;
- approval wait: the time spent waiting for the user to answer an approval prompt or an `ask_user` question. It is not one of the four parts: it is taken out of the tool interval and out of the total, recorded on its own, and shown after the four parts, as `waiting for you`, when there was any. The statistics then do not depend on how fast someone answers;
- context API: the cumulative client-side time of counting and recounting, with native compaction time counted separately;
- display: the time spent writing to the terminal while reading the stream is accumulated separately. Otherwise it would count as model time, and the harness's own overhead would be underestimated.

Model time uses client-side timing, which includes the network and adapter processing, minus terminal writes. In stage 1 the operations happen one after another, so the harness's own time equals the total time minus generation, tool and context API time, and the four parts add up to the total. Terminal writes count toward the harness. Cold start is measured separately. Usage is accumulated per model call and per native compaction event, and cost is calculated with the price for the corresponding model and date. When usage or a price is missing, the report must show the gap. The two real M1 runs each keep their log and the four timings, and Python's overhead is then evaluated as the plan describes. [M1 acceptance criteria and language choice](plan.md#stages-and-milestones)

### Input boundaries and file copies

The REPL archives the text it sends, the text the user typed and the count of explicitly staged media blocks. `input_draft` selects the editable draft after withdrawal, rewind or branching. References and custom commands go through normal expansion again when the draft is submitted.

The built-in file tools capture the first pre-image per path and input while holding the workspace writer. The file copy archive uses content-addressed bytes, private permissions and atomic publication. The writer syncs the pre-write record before replacement and records the resulting hash immediately afterwards. A child uses its own archive. Shell commands supply no complete file-change list. [File checkpoint code](../wippen/core/file_checkpoints.py) · [Storage and replay](session-format.md#file-copy-storage)

`/rewind` appends a replay boundary for the conversation and restores the window as of the selected input. Compaction and masking records in the retained prefix apply as usual. The file read records go back to that input too, and files first seen later become unread, so the stale-file check asks for a fresh read before an edit. File restore is independently selectable. Both commands preview a single file restore plan before confirmation. Only paths eligible in that preview are considered again at write time. The restore chooses the first confirmed pre-image and compares the current file to the last recorded write, then writes an inverse copy for undo. `/branch` publishes a new log and its referenced blobs in the private state directory, preserving the retained protocol payloads. Resuming the fork reconstructs its own conversation and draft. [Checkpoint decisions](stage-4-checkpoints.md)

## Interactive interface

[Running input and modal handoff](messaging.md#why-a-single-terminal-owner)
keep one terminal reader. The editor stages user text and the session worker
alone appends it to history. [Recovery](messaging.md#what-can-a-receipt-prove)
uses the journal to distinguish local delivery from provider acceptance.
The editor keeps unsent text separate from a rejected request and its media.

The stage 2 interactive interface is a line-by-line REPL (decided on 2026-12-01, see the [project plan](plan.md)). Output prints straight into the terminal's own scrollback, and only the input, the status line below it and, during a run, the unfinished line above it are redrawn. Starting `wippen` without a task enters an interactive session, which first shows the logo, the model, the working directory and the loaded instructions.

- **The display layer reads only events.** `TerminalDisplay` displays only from the events the event log writes (the `listeners` of `EventLog`) and from streamed text, and does not read the loop's internal state. To add another kind of display later, write another display layer that reads the same events.
- **One log per session.** Each message starts a run on the same conversation. `/new` closes the current log and starts a new session. The conditions the conversation must meet to continue are in [Messages and event log](session-format.md#how-an-interactive-session-continues).
- **Resuming a session.** `--continue` continues the most recent session in this directory, and `--resume` and `/resume` choose from a list. The conversation is rebuilt from the log, and writing continues in the original log. Resume checks the original directory, model, protocol, preset and recorded API origin. It restores the original request prefix, appending changed workspace instructions as a message. An incomplete log or an open session in another process prevents resume. The rules are in [Resuming a session](session-format.md#resuming-a-session).
- **Ctrl+C.** Pressing Ctrl+C during a run makes the loop record it as `cancelled`, and the session keeps waiting for the next message. Ctrl+C while typing clears the input, and Ctrl+D exits.
- **Prices and update checks never delay a start.** The models.dev prices and [the check for a newer version](../wippen/update_notice.py) use what the last request saved, and refresh it in a background thread for the next start. The main thread sets up TLS before the first of these threads starts, because on Windows the first use of OpenSSL can fail in two threads at once.
- **Colors.** Only standard ANSI colors are used, mapped by the [brand guide](brand/README.md). Yellow appears only on the middle key of the startup logo and on the `?` that awaits confirmation. Green and red mean only success and failure. Submitted input is bold. Secondary text, including the timings under a reply, uses bright black.
- **Character widths.** Unicode leaves the width of symbols such as `·` and `“` open, and the legacy Windows console with a Chinese font gives some of them two cells. [`console_width.py`](../wippen/repl/console_width.py) writes each such character once to a console buffer that is never shown, and prompt_toolkit then counts what the cursor moved. Other terminals keep one cell.
- **Replies.** `ReplyMarkdown` turns headings and `**bold**` into bold text and indents fenced code. Printed text cannot be redrawn, so an open marker is held back until its other half arrives, the line ends or 500 characters pass. Everything else prints as the model wrote it, and one empty line separates text from tool steps. The event log, one-shot output and output that is not a terminal keep the original text. While the running editor is open, it shows the line that is still being written, and only whole lines go to the scrollback.

Interactive sessions and one-off runs use the same set of tools: reading, searching, editing and writing files, running commands, a todo list, child sessions, skills and allowed MCP servers. They are built once when the process starts. These tools write events to the currently open session through `CurrentLog`. Calls with side effects ask before they run. `@` references in the input are expanded before sending. Each session owns its `/add-dir` grants. Starting a new session resets the active file scope to the startup folders. Resume restores saved folders from the event log. Custom commands are registered as slash commands with the same name. The wiring is in `wippen/repl/features.py`.

Other features plug in through the types in `wippen/repl/interaction.py` and do not use prompt_toolkit directly:

| Interface | Usage |
|---|---|
| `repl.add_command(Command(name, summary, run))` | Registers a slash command. `run(repl, args)` gets the session and the text after the command name. A duplicate name raises an error. Built in: `/compact`, `/exit`, `/help`, `/new`, `/rename`, `/resume`, `/tasks`, `/todo`, `/usage` |
| `repl.completion_sources.append(source)` | A completion source that implements `suggest(before_cursor) -> Iterable[Suggestion]`. `Suggestion(text, replace, display, meta)` replaces the `replace` characters before the cursor with `text`. `@` file completion plugs in here |
| `repl.approve(ApprovalRequest(call_id, tool, title, subject, effect)) -> Approval` | Asks before a tool with side effects runs. Returns `ALLOW_ONCE`, `ALLOW_SESSION` (no more asking for the same tool and the same `subject` in this session) or `DENY` (optionally with a reason from the user). When the user presses esc or Ctrl+C, it raises `KeyboardInterrupt`, and the turn is handled as an interruption. Interactive sessions connect it to the approval callback of the tool registry, and `--yes` skips asking. The registry records an optional denial reason in the approval event and includes it in the error result sent to the model |
| `repl.todos = source` | The todo list source, which returns a list of `TodoItem(text, status)`. The status line shows how many are done, and `/todo` lists them all |
| `repl.add_message(message)` | A command adds a message to the conversation. If there is no input yet, the message is queued before the first input |
| `repl.session_hooks.append(hook)` | Calls `hook(repl, restored)` after a session opens. `restored` is the resumed session or `None`. Used to keep in-process state (todos, added directories) in step with the current session |
| `ReplSettings.prepare_input` | Turns the input into the content actually sent, for example by expanding `@` references |

`/compact` compacts between two inputs (task 15). Which messages are kept unchanged after compaction, and what reminder is appended, is decided by `manual_compaction.plan_manual_compaction`, which the author writes. Until the author writes it, the command only says it is not supported yet and sends no request. `check_plan` rejects, before sending the request, cuts the protocol does not accept: at least one message must be summarized, and a tool call and its result cannot fall on opposite sides of the cut. The two providers' approaches, according to the documentation checked on 2026-12-01:

- Anthropic's on-demand compaction allows the summarized messages to end with a model answer. The signed summary goes at the very start of the next request, and the kept messages follow unchanged, with no messages inserted or skipped in between, so their thinking stays valid. [On-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) · [Keeping recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)
- The window that OpenAI's standalone compaction endpoint returns must be used unchanged as the start of the next request. The documentation only says new input can be appended after it, and does not say whether old messages that were not sent for compaction can follow it. So here the whole window is sent for compaction, the endpoint decides what is kept, the number of kept messages in the author's decision does not apply, and the reminder is still appended after the returned window. [Compaction guide](https://developers.openai.com/api/docs/guides/compaction)
- Chat Completions and stateless Gemini Interactions use the same-model handoff. The tool choice is disabled and the handoff request carries its own instructions.

Compaction usage counts toward the session's cumulative tokens, and the `trigger` of `context.compacted` is recorded as `user`.

The status line displays the session cost estimated from the current models.dev catalog, including known child and compaction charges. The ledger attributes each attempt to [one activity](session-format.md) and carries only the new segment of a resumed child into its parent. Pasting images waits for the attachment implementation.

## Where tools, safety and multiple agents plug in

The [permission evaluator](../wippen/safety/policy.py) receives the tool name, its declared effect and its canonical resource. The [registry](../wippen/core/tool_registry.py) rejects a boundary violation before prompting, then checks the original proposal again after approval. A changed directory grant, parent directory or target invalidates that approval. Restricted reads run on the session writer so prompts and result IDs stay ordered. Parent and child registries retain the same rules.

Each session tracks full-file hashes and missing paths observed by its file tools. The observation key uses the directory entry reached by lookup and shares ASCII spellings where the directory treats case as equivalent. The file handler compares the current state with its session's last observation while it holds the workspace write lease. A resumed session reconstructs its observations from its own event log.

[Workspace resolution](../wippen/tools/workspace.py) checks every owning root. Added directories are read-only by default. [File handlers](../wippen/tools/file_tools.py) open canonical parents with directory handles and check the regular file before use. After admission the shell tool uses the confined backend by default. User configuration can opt into host execution. `Workspace.shell_scope()` collects writable roots, read-only roots, protected Git and harness paths, and the original and resolved paths to credentials. The [launcher](../wippen/safety/offline_shell.py) translates that snapshot for the OS and owns private temporary storage for the call. On Linux the launcher binds live paths, pins writable ancestors of protected mounts and coordinates temporary mount targets across processes. On macOS it applies a Seatbelt profile. The linked checkout's reciprocal Git registration identifies its writable administrative directories. See the [slice 2 qualification record](stage-3-shell-qualification.md).

The [stage 3 sandbox and permission design](stage-3-sandbox-design.md) defines the approved execution boundary. On macOS and Linux the shell and local stdio MCP servers are confined by default, with a session broker checking network destinations and grant lifetimes. Native Windows runs approved commands in host PowerShell. The design links each implementation step to its acceptance tests.

Container-trusted mode is selected at one-shot startup by the command line or process environment after checking the runtime marker. The registry records automatic grants with a distinct actor and keeps deny, hook and tool-level boundaries. The shell runs with the container's own filesystem and network isolation. Child sessions inherit the mode. The Harbor adapter and pinned benchmark instructions live outside the installable package. [Trusted runtime selection](container-trusted.md) · [Harbor adapter](../bench/harbor/README.md)

[Managed network](../wippen/safety/managed_network.py) keeps live destination approvals with the interactive session. A command gets a distinct endpoint and a deadline. Seatbelt limits it to a loopback port with an invocation credential. On Linux, the confined bootstrap transfers a listener from its own network namespace to the trusted broker and closes the transfer channel before starting the command. Confinement is the default for approved shell commands. Only user configuration can opt into host execution. The command thread displays approvals and notices. The broker thread handles DNS and socket I/O. The invocation clock pauses the shell and broker deadlines while the user answers, and the batch counts that wait as approval time. Destination events attach to the command's call ID in the session log. The next command gets a new listener, the matching live session grants, and the exact preapproved endpoints from user settings or consented project lists. One-shot runs use preapproved endpoints and have no approval callback.

When a session starts, `ToolRegistry` sorts capabilities by name and saves their parameter schemas. Each adapter encodes this declaration for the model. The tool layer first validates the arguments, then checks approval for side effects, and finally runs the handler. Explicit authorization in non-interactive mode is passed with `--yes`, and the interactive entry point connects the same approval callback. The approval is logged before the handler runs, and expected failures return a result with the call ID. JSON Schema is validated with a pinned version of `jsonschema`. An empty reference registry allows local fragment references and keeps tool schemas from triggering external reads. Checked on 2026-12-01. [JSON Schema referencing configuration](https://python-jsonschema.readthedocs.io/en/stable/referencing/)

`tool_batches.plan_tool_groups` is the scheduling decision the author writes. Its input is the requested batch and the read-only flags that say which calls may run in a thread. Its output is contiguous, ordered groups of indices. Adjacent read-only calls that can run in parallel go into one group and run in parallel. Every other call forms its own group and becomes a barrier between the reads before and after it, so the order of "read, write, read" is kept. Until the grouping function is implemented, the executor falls back to one group per call, run one after another. The executor first verifies that each call appears exactly once, and that calls with side effects or calls that need a single thread form their own groups. The tool time of one group is the union of its intervals, and groups run one after another. Parallel worker threads return only results and execution intervals. The session thread merges the records and handles cancellation.

[Child execution](../wippen/tools/subagents.py) creates an independent client, history, registry and log for each child. Resumed histories that recorded `run_readonly_subagent` keep its read and search contract. `run_subagent` declares read or write access and can delegate again. Each child receives a snapshot of its parent's workspace and permission rules, and a write request needs a write-capable parent. Write access adds the built-in file writers and a confined offline shell. Child registries use the parent's filesystem scope and permission policy. The child shell requires confinement even when the primary shell uses its user-configured host opt-out. Remote MCP and outbound network capabilities stay with the primary session.

[The tree limits](../wippen/tools/child_limits.py) count active descendants across all depths and keep one workspace write lease across the primary session and children. The defaults are six active descendants, kept as the release default after the [slot measurement](stage-3-child-slots.md), and depth one, with the primary session at depth zero. Set `--child-depth 2` for grandchildren. Foreground write-capable children form serial barriers in each batch. Independent reads can still overlap. A repeated identical fresh foreground read in a contiguous sequence of child reads gets its own skipped result. Session follow-ups and background jobs remain independent. A continued writer receives its current tool list in the logged follow-up input, while the saved prefix and live registry remain separate. A launch that exceeds capacity returns immediately. The registry evaluates permissions and obtains approval before the actual file operation takes the lease. The primary shell holds that lease through launcher teardown. The session owning the terminal answers child prompts and records each operation's approval in the child's own log.

An optional `review: true` on `run_subagent` requires a fresh read-only child.
The first logged task asks it to check defaults, seek counterexamples and cite
evidence. It includes the current task's recorded text separately from the
parent brief and asks for requirements the brief omitted. The launch snapshots
that task and its corrections before any background worker starts.
Review and ordinary investigation are distinct for duplicate detection.
The parent still judges conflicting findings against the user's requirement.
No review starts automatically.

New sessions advertise background execution only with a finite positive child
deadline and offer write access only when the parent can delegate it. The
registry retains the full validator and live permission checks for existing
calls. New CLI children receive their workspace paths and access modes in
the logged system prompt. Continuations reuse the recorded prompt. An output
limit returns the child ID and a suggestion to check existing work and narrow
the next step. It never automatically repeats the operation.

`run_subagent` with `background: true` starts a fresh child and returns its ID at once. It requires a finite `--child-timeout`, and each background run takes a slot in the same tree limits. A finished run is recorded once in `subagent.linked` and reported to the parent as a completion notice. `send_message` sends data, never approval, to a live parent, direct child or sibling by exact session ID. `wait_agents` observes direct background children for up to 60 seconds, and `interrupt_agent` asks one of them to stop. [Session messaging](messaging.md) covers delivery, wakes and budgets. With `--teams`, the owner of a tracked task also gets `report_task`, the only way to deliver evidence to the [task ledger](stage-4-teams.md#reports).

`run_subagent` returns the child session ID. A follow-up passes this ID and a new task, verifies an existing `subagent.linked` record in the same parent's log, then reopens the finished child's own conversation under the current grants. The child uses only previously advertised handlers that remain available. The parent is charged only the follow-up's usage. The existing exclusive log lock protects concurrent follow-ups.

Each child reserves from its parent's token and cost budgets using the number of child calls in the batch, capped at the tree's slot limit. The budget settles after use. Parent-child linkage is registered before startup is written, and each parent aggregates the usage reported by its children. Cancellation reaches child model boundaries and pending approvals. A worker blocked in I/O keeps its slot until its client closes. An already running writer retains its lease until its operation and cleanup complete. These execution bounds persist while cancelled workers drain, including across a session switch in the same process. The file writers replace file content atomically. The write lease does not track the version last seen by a model.

| Stage | Which module it plugs into | Constraints to keep |
|---|---|---|
| 2 · Tools and input | File reading and writing, search, shell, todos, MCP (stdio / Streamable HTTP) and skills join the same capability registry. Names and purposes are discovered first, and definitions or instructions are loaded on demand. The CLI merges user-level and project-level configuration and handles slash commands, `@` references, images, PDFs and screenshots. Context management assembles the input based on the model's capabilities | Tools share one directory list marked with read and write scopes, and each additional directory can be set read-only. Additional directories provide only file access by default. Loading their instructions or skills must be enabled explicitly. With mixed reads and writes, consecutive read-only calls may run in parallel, a write waits for the earlier reads to finish, and later reads wait for the write to finish. Results are returned in the original request order |
| 2–3 · Subagents | The main session creates an independent child session through one tool call, with limits on its tool set, turns, budget, concurrency and nesting depth. The child session uses its own log and finally returns its result as a tool result | Read-only in stage 2. Stage 3 first completes permissions and the sandbox, then allows a single writer or writes to directories that do not overlap. Child permissions can only narrow, and approvals go back to the main session. If no one can approve, a failure is returned to the parent session |
| 3 · Execution safety | The execution layer handles pre and post hooks, allow / deny / ask, approval and audit in one place. File tools check the actual target path. Subprocesses run under macOS Seatbelt or Linux bubblewrap to enforce directory read and write scopes, a network allowlist and credential isolation | Permissions are decided on the final arguments before execution. External content such as web pages or email keeps a source marker after it enters the context, and the marker is kept through compaction, handoff to child sessions and receipt of child session results. After that, running tools that send data out needs manual approval, and approval can only come from the human user of the main session |
| 4 · State and collaboration | Resume, fork, error recovery and file checkpoints plug into the session and the log. Cross-session memory is loaded through context management. A team is run by a lead agent that assigns and collects work. Each member has a resumable session and a persistent mailbox, and a shared task list supports claiming with locks and dependencies | Each member writes its own log, and member failures notify the lead. Parallel writes are allowed only once the workspace supports isolation, checkpoints and rollback. Model request retries and redoing tools with side effects are handled separately |
| 5–6 · Evaluation and extension | The evaluator starts `wippen` as a separate process, reads the JSON and scores it independently. Tapedeck records, replays and injects faults through the base URL, and the plan covers all supported protocols. Browser tools, and then desktop tools, plug in through the same registration and execution boundaries | 20 tasks, 5 runs each. One comparison report uses either Haiku 5.5 or Sonnet 5.5 throughout. Record pass@1, pass^5, tokens, cost and behavior under faults, and keep separate fault configurations and random seeds |


Tool approval events preserve the policy decision source and the final actor. A matched rule contributes its action, effect and optional canonical resource. Shell audit failures distinguish startup, timeout and command failure, and a confined command whose output reported an OS permission error. A startup handshake identifies when the shell started under confinement. The audit fields stay local and grant no permissions on replay.

The tool registry can run a [pre-tool hook](../wippen/tools/hooks.py) after validation and policy admission and before an approval prompt or dispatch. A hook receives the call identity, the arguments as they will be dispatched after canonical resource binding, and the admitted path, if any. The offline shell launcher gives it an ordinary read scope and private temporary space with no workspace write grants and no broker endpoint. A zero exit lets the original call proceed to its own approval and resource recheck. A nonzero exit, a timeout or a launcher failure leaves one paired tool result. The same startup handshake as the offline shell records a launcher failure as a sandbox startup failure rather than a veto. The CLI supplies the same trusted definitions to parent and child registries. Log restoration never trusts project hooks.

Confined [stdio MCP](../wippen/tools/confined_stdio.py) shares the shell launcher. Its broker route lasts for the server connection, and the session thread services prompts during discovery and tool calls. An approval for one invocation and a refusal last for one tool call, or for discovery, and the relays such an approval admitted close when it ends. Connection records carry the call's ID. A failed startup shows a redacted tail of the server's stderr on the terminal only. Reopening a session or narrowing the workspace closes the transport, confirms process shutdown and discards that broker scope. Direct stdio remains available on native Windows and in explicitly selected host mode.

Provenance is a session marker set by an MCP result, a shell result with an admitted broker connection, or the result of a marked child. The event log carries the first transition across compaction, resume and child handoff, and resume infers it for older logs. Marking the session closes every open broker relay before another tool can dispatch, while MCP servers keep running. After that, a person approves each broker destination once per tool invocation, and each remote or unconfined MCP call. A long-lived MCP route closes the relays those answers opened when its call ends, so a pooled client cannot reuse them. Host shell commands need the same per-command approval because Wippen cannot confine their network access. Codex makes the same choice for a Windows command whose sandbox backend is off: it asks, and refuses when approvals are off ([exec policy at b787c57](https://github.com/openai/codex/blob/b787c57d574c8883788c3b72be7dc5850ad4352c/codex-rs/core/src/exec_policy.rs#L891-L903), checked 2026-12-06). A grant may still describe a private-address ceiling, but cannot settle the prompt.

The shell capability identifies the agreed [destructive command families](../wippen/safety/destructive_commands.py) before dispatch. The matcher splits compound commands, drops shell reserved words such as `then` and `do`, and looks inside `sh -c` scripts, trap actions, `xargs`, `find -exec` and PowerShell script blocks. A command that does not parse as a whole, such as one with a heredoc of prose, is checked line by line, because the shell runs the complete lines before a syntax error. A match flows through the same one-time human approval path as marked outbound tools. The prompt quotes the matched segment; the audit entry and the denial reason name only the family, without the command operands. Text matching can be bypassed, for example through a script file, a variable or `eval`. On macOS, Linux and WSL the shell sandbox is the boundary that holds whatever was approved. Native Windows has no shell sandbox, so there the match is the only check beyond the ordinary approval rules before a command runs with the user's permissions.

### Multiple working directories

A multi-directory session consists of the primary directory and the directories added in input order. Relative paths resolve from the primary directory, and files in additional directories can be referenced by absolute path. Tools first resolve symbolic links, then check that the target is still inside an allowed directory. The restrictions on environment files apply in all directories. At startup, `--load-dir-config` explicitly allows loading the `AGENTS.md`, `.wippen/config.json`, skills and commands of additional directories. When a directory is added mid-session, the command layer appends a conversation message and records an event. The tool list and the system prefix keep their original values.

### Built-in tools and session todos

The foreground `wait` tool pauses for 1 to 3600 seconds per request using a
monotonic deadline. It checks cancellation and returns early for pending messages,
for a background child that has finished, and for one that needs an approval. The
session collects results and asks for approvals between tool batches.
It does not run shell commands, verify an external outcome or extend a deadline.
Verification guidance asks the model to check observable requirements and
identify gaps without adding a compulsory turn.

The built-in file tools read and write through the same directory resolver. An edit looks for one occurrence after normalizing line endings and treating a leading byte order mark as optional in the supplied text. It preserves the file's existing mark and the bytes outside the match. Replacement lines use the matched line ending where available. Before replacing the file, it checks that the file has not changed since it was opened for the edit. A write first writes a temporary file next to the target and then replaces the target atomically. Search applies nested Git ignore rules per directory and limits the number of results returned. The Python standard library has no Git ignore semantics, so PathSpec 0.12.1 is pinned. The rules and the interface were compared against [gitignore(5)](https://git-scm.com/docs/gitignore) and [PathSpec](https://pypi.org/project/pathspec/0.12.1/) on 2026-12-01.

Shell commands start after the execution layer approves them, with a timeout and a limit on the returned output. The environment variables that hold model service API keys are not inherited by the child process. In stage 2 the shell still runs with the current user's system permissions. The todo list is stored in the current session, updated serially by the session writer and appended to the log. The command line's final JSON returns the list, and the interactive interface can read the same session state.

### Text references

The non-interactive entry point first expands custom commands, then handles `@` text references, and finally submits the initial user message. Short text comes with its path and content, line ranges count from 1, directories list one level only, and large text files are kept as paths. Image and PDF references share the attachment intake with explicitly supplied REPL paths. The REPL also accepts clipboard images and macOS screenshot selection. Intake checks size and format before a message is logged. Paths go through the same workspace boundary check. Interface completion can call `reference_candidates`, which reuses the Git ignore rules of search. The expanded text is the same as what `session.started.task` records, so replay can rebuild the input as it was.

### Run configuration and trusted sources

The CLI resolves the configuration once at startup, and the interactive and non-interactive entry points share the result. From lowest to highest priority: the built-in defaults, the user's `$XDG_CONFIG_HOME/wippen/config.json` (default `~/.config/wippen/config.json`), the configuration of explicitly enabled additional directories, the primary directory's `.wippen/config.json`, and the command line. Additional directories override in the order their arguments are passed. Each layer expresses its protocol choice with either `provider` or `preset`. MCP is merged by name, and for entries with the same name the definition and the source are replaced together. Project definitions are authorized with an explicit `--allow-project-mcp NAME`, and interactive approval at startup is wired up by the MCP client.

Project configuration files, and the extension directories they declare, must be inside the selected working directory once resolved. When a project provides the effective API base URL, the CLI shows its origin before it sends model requests. If the origin differs from the trusted origin, `--allow-project-base-url` must be passed explicitly, or `--base-url` can choose the address. The trust scope of a user-level URL follows the protocol or platform preset in the configuration. The user can also choose the protocol explicitly on the command line to use a user-level URL that does not specify one. Credentials come from the environment and the development repository's `.env`. `session.started` records the effective configuration and its sources. For endpoints it records only the origin, and for MCP only the start eligibility and the transport information. [Event fields](session-format.md#v1-events)

The configuration locations follow OpenCode's user directory and project JSON, and the override order follows Claude Code's user, project and command-line layers. The standard library's JSON is used, so configuration needs no parsing dependency. Sources checked on 2026-12-01. [OpenCode configuration](https://opencode.ai/docs/config/) · [Claude Code settings](https://code.claude.com/docs/en/settings) · [XDG Base Directory](https://specifications.freedesktop.org/basedir/latest/) · [Python tomllib](https://docs.python.org/3/library/tomllib.html)

Saved API keys come from `wippen setup` or `/settings`, which open a separate full-screen form so the key never enters chat input. The CLI uses an environment key first, then a key kept in memory for this process, then the OS store. It reads the store only when the endpoint has the provider's official origin and sends a saved key without following redirects. Settings return the chosen provider and model, and the next session applies them over the original command-line arguments. `keyring` 25.7.0 is pinned for the macOS Keychain and Linux Secret Service. The standard library has no access to either, and the macOS `security` tool would put the key on a command line. A command the model runs can still ask the store for the key, so the [stage 3 design](stage-3-sandbox-design.md#filesystem-and-process-boundaries) qualifies whether confinement stops that. [keyring 25.7.0](https://pypi.org/project/keyring/25.7.0/), checked 2026-12-03

### MCP sessions and tools

The Python SDK is pinned at `mcp==2.3.0`. The SDK handles stdio, Streamable HTTP, message framing and version negotiation. The client works to the public specification 2026-07-28 and the compatible version that was negotiated. Wippen runs discovery once before the core session's first model request and freezes the tool definitions as this session's capability list. The server name becomes part of the tool name. Names that do not fit the character or length constraints of the model interface get a stable suffix. Every MCP call goes through the side-effect approval from task 1. When one server fails, the other servers and the built-in tools remain available. Sources checked on 2026-12-01. [MCP specification](https://modelcontextprotocol.io/specification/2026-07-28) · [SDK 2.3.0](https://pypi.org/project/mcp/2.3.0/)

The CLI keeps a single writer for events. The SDK handles transports in a dedicated async runtime, while event appends and tool call approvals still happen in the main session. stdio uses the SDK's environment variable allowlist. Text results from server tools are truncated before they enter the model request. Images and other content blocks wait for the message format proposal to be confirmed. [Event fields](session-format.md#v1-events)

### Skills and custom slash commands

At session start, `SkillCatalog` reads the YAML `name` and `description` of every `SKILL.md` and generates a fixed `use_skill` tool declaration. When the model calls `use_skill`, the body enters the history as an ordinary tool result, and the system prompt and tool declarations stay stable. The body and the referenced files use the same character paging as `read_file`. After the body is delivered, the model can read resources in that skill's directory with `skill:<name>/<path>`. Extension discovery searches the user, the explicitly enabled additional directories and the main project, in that order. For items with the same name, the one discovered later wins. A directory given explicitly on the command line replaces the whole discovery list for that kind of extension. Project configuration and the directories it owns must still be inside their own working directories once resolved.

`CommandCatalog` discovers Markdown commands from `commands` directories in the same layers. The non-interactive entry point first expands a recognized `/name`, replaces `$ARGUMENTS` verbatim with the text after it, and then records and sends the expanded result as the first user task. The interactive entry point can use the same command table. Checked on 2026-12-01. [Agent Skills specification](https://agentskills.io/specification) · [Claude Code argument substitution](https://code.claude.com/docs/en/skills)

### Asking the user questions

The main registry includes [`ask_user`](../wippen/tools/ask_user.py) even in unattended runs, where it returns at once and the model continues on its own judgement. In an interactive session it delegates to the [question dialog](../wippen/repl/questions.py) on the active terminal and returns the answers as tool-result data. The dialog first discards text typed before it appeared, as the approval prompt does. Esc and Ctrl+C stop the turn as they do at an approval prompt: the call's interrupted result keeps the answers already submitted and lists the unanswered questions. The wait for answers is reported through the approval timing callback. Child registries do not offer the tool. An answer is data: it writes no approval event and cannot change live grants.

## Decisions from the 2026-12-01 architecture review

The author reviewed the architecture on 2026-12-01 in four areas: the event log and resume, the adapter boundary, state ownership, and limits and stop conditions. Facts came from a read-only pass over `master` at 69a12c7, and each question was compared with Codex (`openai/codex` 51957a2) and OpenCode (`anomalyco/opencode` 43a85e8). The decisions below define the target design. Items marked implemented are present in the code. Each is a task in the [stage 2 task list](stage-2-tasks.md), and when a task lands, the sections above are updated and its item here is marked done. The decision record in the [plan](plan.md#decision-record) quotes the author.

**Principles** (written into `AGENTS.md`): the event log is a session's only source of truth; the core is protocol-neutral; state belongs to a session unless it is costly to build and independent of any conversation; a run stops for exactly five reasons, with no hidden stop conditions.

**Event log and resume**
- *Read-before-edit is dropped* (task 23). The read state lived only in process memory: a resumed session in a new process could never edit, and the state leaked across `/new`. Neither Codex nor OpenCode keeps such state; both rely on matching the text being replaced, as `old_string` already must match exactly once.
- *A call with a start but no result* (a crash mid-tool) gets the error result “Interrupted: this call may or may not have run. Check before repeating it.”, written as an event on resume; the input is kept and the run does not continue by itself (task 22, implemented). Codex inserts "aborted" outputs; OpenCode marks the call failed.
- *Resume uses the recorded prefix* (task 22, implemented): the system prompt, tool list and request-shaping settings (prompt cache, server-side clearing, request options) come from the log, so the prefix stays byte-identical. A changed `AGENTS.md` is appended as a message, as Codex does; new skills or MCP tools are available after `/new`; a removed tool returns "unknown tool". Provider and model must still match. Per-run limits and compaction thresholds come from the current start.
- *Event rules* (task 22, implemented): every event states its replay effect in `session-format.md`; readers ignore unknown fields and unknown events with no replay effect; the version changes only when an older reader would rebuild a wrong conversation.
- *Billed usage of an interrupted message counts* toward token totals, so tokens and cost cover the same calls (task 22, implemented).

**Adapter boundary and context**

Adapters declare counting and native compaction in `PreparedTurn`. The session declares manual compaction, cut validation and deferred loading. Provider-specific projections, including the pre-edit token count, stay with the adapter. The writer receives pricing from the CLI, and replay preserves each charge already written to the log.

Context overflow is classified at the provider boundary. Anthropic identifies an oversized prompt by its 400 error and separately reports a context stop during generation. Responses checks the length error code on HTTP and streamed failures. Chat Completions accepts the length error code, while a bare `length` finish remains an output limit because it is ambiguous. Gemini validates explicit input-size diagnostics under its current error envelope. Its exact live overflow text still needs confirmation. Sources checked on 2026-12-02. [Anthropic context windows](https://platform.claude.com/docs/en/build-with-claude/context-windows#context-window-overflow-behavior) · [Responses count API](https://developers.openai.com/api/reference/go/resources/responses/subresources/input_tokens/methods/count) · [OpenAI error codes](https://developers.openai.com/api/docs/guides/agents-api/errors) · [DeepSeek Chat Completions reference](https://api-docs.deepseek.com/api/create-chat-completion/) · [Gemini Interactions reference](https://aistudio.google.com/api-reference/interactions-api) · [Gemini live validation envelope](https://github.com/Sumire-no-kai/Wippen/pull/68)
- *Capabilities are declared, not probed* (task 24): token counting, native and manual compaction, deferred tool loading and compaction cut rules move into the session interface; the model limits table leaves the core for the provider catalog; `before_edits` and the Anthropic stop reason `model_context_window_exceeded` leave the loop. Adapters map stop reasons onto a closed set, and an unknown value is an error showing the raw value. Codex's provider trait and OpenCode's protocol modules work this way.
- *Context fullness is estimated the same way for every protocol* (task 25): the last reported usage plus an estimate of what was added since, with the count endpoint used only near the limit. Codex and OpenCode both estimate rather than count.

The meter anchors to the reported input tokens of the last completed request. It estimates appended text as one token per three UTF-8 bytes, with small allowances for message framing and a flat media allowance. If a checkpoint changed or the old prefix has been withdrawn, it estimates the replacement window from scratch. The estimate starts using the counter, when available, within 10% of the usable input before the compaction threshold; missing counters reserve another 5% at admission. Estimation cannot predict the provider's exact tokenization or image and PDF costs.

Automatic compaction defaults to 90% of usable input after a fixed 1,024-token reserve, capped by a smaller explicit output limit. `--compact-at` supplies an absolute threshold, and `--compact-after-turn` is relative to the current user input. Another automatic compaction requires the window to grow by a tenth of the threshold from the previous compacted window. A summary that cannot get below the threshold, for example because the retained tool batch is large, then does not repeat on every turn, while a `--compact-at` far below the window still holds after the first compaction. Automatic, explicit and overflow compaction use the same writer. The overflow path makes one recovery attempt for a user input. If the new input still does not fit before the model accepted it, the reply records its withdrawal. Completed tool steps stay in the conversation.

Generation asks for the published output ceiling up to 256,000 tokens, with a 32,000-token fallback. The request leaves 1% window headroom, applies 15% safety margin to an estimated input, and respects the explicit output cap. A larger output allowance can increase the amount by which one in-flight request exceeds `--max-cost`. [Output fitting and margins, checked 2026-12-02](https://github.com/anomalyco/opencode/blob/43a85e8/packages/core/src/session/model-request.ts)

Generation, count and compaction retry explicit transient failures at most four times before receiving output. On the first attempt, a stream on any of the four protocols can also retry once after some output, if that output was only reasoning or calls to Wippen's own tools, finished or not. This covers a stream that ends early, a dropped connection, a read timeout and an explicit transient error. Visible text, a refusal and any other output rule it out. A token or USD limit rules out recovery after provisional output and after a failed stream already reported terminal usage. No function runs from the lost attempt, and a failed recovery ends the turn. An event type that Wippen does not know carries no output on its own and leaves the normal retry in place. A Retry-After above 120 seconds ends the operation immediately. Actual HTTP rejections before output count as zero. Failed attempts keep any terminal usage the provider already sent, even if the stream ends before the final marker. Otherwise their charges remain unknown. The retry event records the measured wait, whether the wait was interrupted, and, for counting and compaction, the operation.

A failed Responses terminal event with reported usage or output ends the
attempt through the normal metering path. Its tool calls are never replayed.

New CLI sessions ask for evidence under the requested conditions. When a changed,
nonempty todo list is fully complete, its tool result prompts a check for missing
or proxy evidence. Text handoffs ask to preserve measurements, conditions and
contradictions. These instructions add no completion gate or extra request.

For endpoints without native compaction, the same model writes a handoff from a bounded text projection while tool dispatch is disabled. The author's retention rule chooses the recent messages to keep. If the new window, with its summary, would still exceed the usable input, the oldest retained images are replaced with text placeholders, based on the context meter's flat media estimate. The handoff carries the objective, constraints, evidence, decisions and next step. Its structure draws on the upstream handoff templates checked on 2026-12-02. [Codex handoff template](https://github.com/openai/codex/blob/main/codex-rs/prompts/templates/compact/prompt.md) · [OpenCode compaction template](https://github.com/anomalyco/opencode/blob/dev/packages/core/src/session/compaction.ts)
- *Automatic compaction is on by default* at 90% of the usable input, checked before a new message and between tool steps (task 25). Codex uses 90%, OpenCode about 85%.
- *A summary fallback for protocols without native compaction* (task 25): the same model writes a handoff summary; messages are kept by the author's `/compact` rule; the author approved the prompt on 2026-12-02.
- *Overflow*: compact and retry once; if the input still does not fit, withdraw it with the mechanism from the attachment design (task 25).
- *One compaction implementation* serves automatic, manual and overflow compaction; the REPL only triggers it (task 25). `--compact-after-turn` counts turns within the current message.
- *Retries* (task 26): 429, 5xx, connection failures and timeouts are retried up to 4 times with exponential backoff, honouring `Retry-After`, before output. The single recovery after provisional output, described above, has its own stricter conditions. Each retry is an event. Adapters classify the errors, and the wait counts as model time.

**State ownership and structure**
- *Approvals remembered for a session* are logged and asked again after resume: the one exception to the source-of-truth rule, as in Codex. Lasting rules belong to stage 3.
- *One path opens every session* (task 27): one-shot runs, the REPL and child sessions share client, adapter, log and `session.started` construction, as in Codex and OpenCode.
- *Projects and folders* (task 28): a project is the start directory, with no project entity. Configuration can list fixed folders; folders from project configuration need consent the first time, as project MCP servers do. `/add-dir` folders belong to the current session, and `/resume` restores each session's own folders. `--resume <id>` works from any directory and runs in the session's own directory. Worktrees of one repository stay separate until stage 4.
- *Package layout* (task 21, **done** in #98): `core/`, `providers/`, `tools/`, `repl/`.

**Limits**
- *Child sessions* have no default turn, token or time limit; at most two run at once and a child cannot start another (task 29).

## What we borrowed from existing harnesses

Below are the design trade-offs proposed for Wippen after a comparison with official sources on 2026-11-30. Their effects are verified in the corresponding stages.

| Reference design | Wippen's adjustment | How to verify |
|---|---|---|
| Codex's shared core runs the loop between the model and the tools, and several model calls can together complete one user request | Wippen records user tasks, model calls and tool calls separately, and computes budget and timing per model call. When stage 2 adds the interactive interface, it keeps the same stop conditions | Have a task first read a file and then output the answer. Check that it produces two model call results and that the turn limit also counts two. [Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/) |
| Codex's non-interactive command can separate progress from the final answer, and also offers a JSONL event stream | Wippen's evaluation entry point only needs to parse one JSON on stdout. Detailed events are persisted to this session's JSONL, and streamed progress goes to stderr. This allows scoring a single command and also reconstructing the intermediate steps afterwards | Redirect stdout to a file and run once with a successful stream and once with the stream broken midway. Check that the result parses and that the session ID locates the log. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) |
| Claude Code fires hooks before tool execution, after success and after failure, and a pre-execution hook can modify the arguments | Wippen binds approval to **the arguments and target that are finally executed**. For example, if a hook rewrites a path, the directory and permissions are checked again against the new path, and the same call ID links the decision and the result | In stage 3, run a path rewrite in a temporary directory. Confirm that a call that leaves the authorized directory is denied and that the log explains why. [Claude Code hooks](https://code.claude.com/docs/en/hooks) |
| OpenCode's context compaction keeps recent conversation next to the summary and can choose the compaction method per model | Wippen keeps a call and its result together as one group and records in the log the range the summary covers. This way, reading an old log shows the file content that was sent to the model at the time, and further questions to the model can still find the result of the most recent call | Trigger compaction after reading a file. Check that calls and results are still paired in the request submitted for the next turn, and rebuild the input before compaction from the old log. [OpenCode compaction](https://opencode.ai/docs/compaction/) |

## Stage 1 acceptance of this design

First, put a task with a clear answer in a small code repository, for example "read this Python function and give a patch that fixes the boundary condition", and have an external script apply the patch on a temporary copy and run the tests. Select each of the two models in the plan through the CLI, with the same task, tools and budget. Each run must make it possible to find from the log what was called, what the tools returned, why the run stopped, how many tokens it used, and the four timings: generation, tools, context API and local harness. Fake adapters separately cover a missing file, the turn limit, a stream interruption and read/write ordering. Real models verify whether the second turn accepts the protocol continuation data. A task like this can also verify coding ability in stage 1, while the proper editing tools are still built in stage 2 as planned.

## Details still to confirm

The table records questions from the stage 1 draft. For the resulting choices see
[CLI output and limits](trying-wippen.md), the [session format](session-format.md)
and the [milestone decisions](plan.md#decision-record).

| When to decide | Question | First-draft suggestion and trade-offs |
|---|---|---|
| Before fixing the CLI and log format | Which fields should the final JSON give the evaluator, and which exit code means partial completion? Which log content is written to disk by default? | Suggestion: the result includes at least the session ID, the answer and the stop reason. The log keeps the full usage, the tool results sent to the model and the required native continuation items, stored by default in the current user's local state directory. Still to confirm: how long sensitive project content is kept, and the exit conventions for an exhausted budget, a refusal and a deliberate interruption |
| Before the first two-protocol acceptance | Should M1 use the read-only coding task above, with an external script that applies and verifies the patch? | Suggestion: the first round opens only reads inside the working directory, to test the core, the adapters and the log first. Use the models the plan names for the real acceptance, and when connecting, check through the model list that `gpt-6.2-sol` is available to this account |

Team ownership now uses [lead journal records](stage-4-teams.md). Separate writer worktrees remain deferred after the [isolation experiment](../bench/writer_isolation.md).

## Task ownership

The lead's [task ledger](stage-4-teams.md) shares the inbox replay path.
Only the session writer commits a transition. The wall clock is sampled on
the proposal, so replay never consults a later process's clock. Expiry prevents
acceptance until the lead renews the claim. It does not stop a child or
authorize a replacement.
The transition is synced before listeners can acknowledge it. Branches start
without ownership, while rewinding text leaves the ledger in place.

Only a tracked owner can call `report_task`. The lead records delivered
reports from its inbox and checks the owner's journal for failed or skipped
calls before accepting the work. When a protocol rejects a terminal batch,
the adapter passes the batch's call names and arguments to the loop for
audit. The loop saves only refused reports, outside the replayable reply.
Ordinary mail and final answers leave the task unchanged.
