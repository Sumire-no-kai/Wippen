# Wippen architecture

Wippen runs on the local machine. A user gives it a task, the model proposes tool calls, and Wippen decides whether they may run, returns the results to the model, and leaves a record that is enough to explain the run. For example, after the question "What is the average score in `scores.csv`?", it should be possible to find out afterwards which file the model read, what content it actually saw, and what answer it gave based on that.

This is the design draft from the start of stage 1, based on the plan of 2026-11-30 (`1b538bf`). The main `wippen` package already has read-only task entry points for four protocols. The feature scope, the stages and the settled decisions are in the [project plan](plan.md). [How to run](../README.md#running-a-read-only-task) · [Core code walkthrough](core-walkthrough.md)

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

The one-shot CLI, REPL and read-only children assemble sessions through [the shared opener](../wippen/core/session_open.py). It binds the model and registry to a new log or locks the exact log read during resume. A new session gets its ID before a file is created, so the CLI can validate its input and a child can register with its parent before the first record. The REPL keeps its client and MCP connections for the process and creates a fresh model session wrapper on each session switch. The loop takes the registry supplied by the caller. Read-file defaults and workspace rules live in the tools layer.

Take the four rows of scores in the repository as an example. Below is a design walkthrough. Computed from the sample, the expected average is **78.75**. [Sample data](../prototype/workspace/scores.csv)

1. The CLI passes the question and the working directory to the core. The session creates the log and records the task and the effective configuration. Context management reads the project instructions and provides the definition of `read_file` for this turn.
2. The core calls the selected adapter. Suppose the model asks to read `scores.csv`. The adapter collects the whole response and returns the call ID, the tool name, the arguments and the usage of this call. The core first records the model call, then judges whether there is still a chance to return the tool result to the model.
3. The execution layer validates the path and the access scope. Once validation passes, the session first records that the call started, and then the execution layer reads the file and returns the result. The session records completion and matches the text actually given to the model with the original call ID. The core decides to start the next turn, and the adapter encodes and sends the tool result.
4. The model returns the answer. The core records the second model call and the session's stop reason, and the CLI prints the result. The evaluation script can compute the average independently and verify from the log that the model really read the sample.

**File not found.** The execution layer returns the path and the cause of the error as the tool result. As long as budget and turns remain, the model can correct the path or tell the user the file is missing. The log keeps the first failure, so its cause can be found even if a later attempt succeeds.

**Tools that need approval.** The permission system arrives only in stage 3, and in non-interactive mode there is nobody to ask. Rule: in stage 1, non-interactive mode must deny tools with side effects by default (for example `run_python` in the prototype) and return "Not approved, not run" to the model as an error result. Such a tool must run only when the command line explicitly allows it (like the prototype's `--yes`). Interactive mode keeps the prototype's behavior of asking for each call.

**Reaching the last turn.** The core decides to wrap up before it sends the request. It appends a summary prompt, keeps the existing tool definitions, and lets the adapter disable tools in that protocol's own way (all four adapters use the corresponding `none`). When a partial answer arrives normally, the session records `max_turns` and stores the model's own stop reason separately. On a refusal, truncated output or an interruption, it records what actually happened. With zero turns, the run ends immediately. [Loop rules](../AGENTS.md)

- In Anthropic Messages, the summary prompt is an appended `role: "system"` message, which study note 1 already tested. OpenAI Responses appends a developer input item, and Chat Completions appends a user message, keeping the existing system prefix.
- The cost of this turn needs to go into the timing and cost reports. According to Anthropic's caching documentation (read for study note 1 on 2026-11-30, not tested), switching `tool_choice` invalidates the prompt cache for the `messages` part, while the `system` and `tools` parts are unaffected. The OpenAI side will be checked when its adapter is written.

**Every tool call needs a result.** Each protocol requires a matching result in the next continuation for a tool call it will replay. In Anthropic it is a `tool_result` that follows immediately, in Responses a `function_call_output` with the same `call_id`, and in Chat Completions a tool message with `tool_call_id`. In Gemini Interactions a `function_result` includes both the `call_id` and function `name`. Rule: for every call that did not get a real result, the core must add an error result that states the reason before the next request. For a call that did not run, the reason can be a user cancel, an exhausted budget or a missing approval, written for example as "Cancelled by the user, not run". When resuming a session finds only a start record, the result reads "Result unknown, may have run". Added results are recorded in the event log just like real ones.

**Stream interruption or Ctrl+C.** Text fragments already received may be shown. Only tool calls from a complete response, paired and with complete arguments, may enter the execution layer. After a cancel, the core stops dispatching new calls, wraps up the current model stream and the tools already started, keeps the known results, and adds results for calls that did not run, as in the previous rule. If a call with side effects left only a start record, its result is marked unknown, and resume first checks the workspace. When the budget runs out, the core likewise stops dispatching tools first, so it produces no results that the model will never see.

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
   - Large tool outputs are truncated before they are first sent, with a note on which part was omitted and how to read on. Truncation can happen only before sending. Once sent, the output can no longer be changed.
2. **The full history stays in the event log.**
   - When clearing old results, compacting history, or switching to a model that cannot see old images, context management decides what to keep, and the adapter builds the following requests in the way the protocol's documentation describes for leaving the prefix unchanged.
   - The log records from which step a summary or a placeholder replaces the original text.
   - Before writing each kind of transformation, check the documentation and test whether the protocol supports it. If it does not, report the context overflow explicitly instead of silently changing the prefix.
   - Summaries should keep the task and the unfinished items. Anthropic places the latest batch of tool calls and their results unchanged after the signed summary, and old-result clearing may still remove that original text later. Responses uses the complete window the service returns, and the API decides how much original text is kept. The raw records of each batch can still be reviewed in the log. [Design principles](plan.md#design-principles)

The current code supports manually or automatically triggered native compaction after a complete tool batch. When the last turn can fit the input and the reserved output, it wraps up directly. An explicitly requested manual compaction is still subject to the hard input limit. The effective input count after Anthropic's server-side clearing of old results is used first in the threshold check, and later generations can carry both the signed summary and the clearing rules. After compaction, the core counts again, records usage and continuation data, and uses the remaining task budget to decide whether to continue. Cache reads and writes are taken directly from the usage the API returns. [Implementation and measurements](core-walkthrough.md#context-management)

## How the event log supports replay and evaluation

Stage 2 logs use `version: 1`, and messages are written to disk together with the protocol continuation data. Stage 1 `version: 0` logs are kept as historical records. For fields and samples, see [Messages and event log](session-format.md#v1-events). The format must meet these requirements:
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
- approval wait: the time spent waiting for the user to answer an approval prompt. It is not one of the four parts: it is taken out of the tool interval and out of the total, recorded on its own, and shown after the four parts when there was any. The statistics then do not depend on how fast someone answers;
- context API: the cumulative client-side time of counting and recounting, with native compaction time counted separately;
- display: the time spent writing to the terminal while reading the stream is accumulated separately. Otherwise it would count as model time, and the harness's own overhead would be underestimated.

Model time uses client-side timing, which includes the network and adapter processing, minus terminal writes. In stage 1 the operations happen one after another, so the harness's own time equals the total time minus generation, tool and context API time, and the four parts add up to the total. Terminal writes count toward the harness. Cold start is measured separately. Usage is accumulated per model call and per native compaction event, and cost is calculated with the price for the corresponding model and date. When usage or a price is missing, the report must show the gap. The two real M1 runs each keep their log and the four timings, and Python's overhead is then evaluated as the plan describes. [M1 acceptance criteria and language choice](plan.md#stages-and-milestones)

## Interactive interface

The stage 2 interactive interface is a line-by-line REPL (decided on 2026-12-01, see the [project plan](plan.md)). Output prints straight into the terminal's own scrollback, and only the input line and the status line below it are redrawn. Starting `wippen` without a task enters an interactive session, which first shows the logo, the model, the working directory and the loaded instructions.

- **The display layer reads only events.** `TerminalDisplay` displays only from the events the event log writes (the `listeners` of `EventLog`) and from streamed text, and does not read the loop's internal state. To add another kind of display later, write another display layer that reads the same events.
- **One log per session.** Each message starts a run on the same conversation. `/new` closes the current log and starts a new session. The conditions the conversation must meet to continue are in [Messages and event log](session-format.md#how-an-interactive-session-continues).
- **Resuming a session.** `--continue` continues the most recent session in this directory, and `--resume` and `/resume` choose from a list. The conversation is rebuilt from the log, and writing continues in the original log. Resume is refused when the configuration differs, the log is incomplete or the session is open in another process. The rules are in [Resuming a session](session-format.md#resuming-a-session).
- **Ctrl+C.** Pressing Ctrl+C during a run makes the loop record it as `cancelled`, and the session keeps waiting for the next message. Ctrl+C while typing clears the input, and Ctrl+D exits.
- **Colors.** Only standard ANSI colors are used, mapped by the [brand guide](brand/README.md). Yellow appears only on the middle key of the startup logo and on the `?` that awaits confirmation. Green and red mean only success and failure. Secondary text uses bright black.

Interactive sessions and one-off runs use the same set of tools: reading, searching, editing and writing files, running commands, a todo list, read-only child sessions, skills and allowed MCP servers. They are built once when the process starts. These tools write events to the currently open session through `CurrentLog`. Calls with side effects ask before they run. `@` references in the input are expanded before sending. Directories added with `/add-dir` are announced to the new conversation after `/new` and `/resume`. Custom commands are registered as slash commands with the same name. The wiring is in `wippen/repl/features.py`.

Other features plug in through the types in `wippen/repl/interaction.py` and do not use prompt_toolkit directly:

| Interface | Usage |
|---|---|
| `repl.add_command(Command(name, summary, run))` | Registers a slash command. `run(repl, args)` gets the session and the text after the command name. A duplicate name raises an error. Built in: `/help`, `/new`, `/usage`, `/todo` |
| `repl.completion_sources.append(source)` | A completion source that implements `suggest(before_cursor) -> Iterable[Suggestion]`. `Suggestion(text, replace, display, meta)` replaces the `replace` characters before the cursor with `text`. `@` file completion plugs in here |
| `repl.approve(ApprovalRequest(call_id, tool, title, subject, effect)) -> Approval` | Asks before a tool with side effects runs. Returns `ALLOW_ONCE`, `ALLOW_SESSION` (no more asking for the same tool and the same `subject` in this session) or `DENY` (optionally with a reason from the user). When the user presses esc or Ctrl+C, it raises `KeyboardInterrupt`, and the turn is handled as an interruption. Interactive sessions connect it to the approval callback of the tool registry, and `--yes` skips asking. The registry records an optional denial reason in the approval event and includes it in the error result sent to the model |
| `repl.todos = source` | The todo list source, which returns a list of `TodoItem(text, status)`. The status line shows how many are done, and `/todo` lists them all |
| `repl.add_message(message)` | A command adds a message to the conversation. If there is no input yet, the message is queued before the first input |
| `repl.session_hooks.append(hook)` | Calls `hook(repl, restored)` after a session opens. `restored` is the resumed session or `None`. Used to keep in-process state (todos, added directories) in step with the current session |
| `ReplSettings.prepare_input` | Turns the input into the content actually sent, for example by expanding `@` references |

`/compact` compacts between two inputs (task 15). Which messages are kept unchanged after compaction, and what reminder is appended, is decided by `manual_compaction.plan_manual_compaction`, which the author writes. Until the author writes it, the command only says it is not supported yet and sends no request. `check_plan` rejects, before sending the request, cuts the protocol does not accept: at least one message must be summarized, and a tool call and its result cannot fall on opposite sides of the cut. The two providers' approaches, according to the documentation checked on 2026-12-01:

- Anthropic's on-demand compaction allows the summarized messages to end with a model answer. The signed summary goes at the very start of the next request, and the kept messages follow unchanged, with no messages inserted or skipped in between, so their thinking stays valid. [On-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) · [Keeping recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)
- The window that OpenAI's standalone compaction endpoint returns must be used unchanged as the start of the next request. The documentation only says new input can be appended after it, and does not say whether old messages that were not sent for compaction can follow it. So here the whole window is sent for compaction, the endpoint decides what is kept, the number of kept messages in the author's decision does not apply, and the reminder is still appended after the returned window. [Compaction guide](https://developers.openai.com/api/docs/guides/compaction)
- Chat Completions and stateless Gemini Interactions have no native compaction. `/compact` says directly that it is unavailable and does not delete history.

Compaction usage counts toward the session's cumulative tokens, and the `trigger` of `context.compacted` is recorded as `user`.

The status line displays the session cost derived from dated provider rates, including known child and compaction charges. Pasting images waits for the attachment implementation.

## Where tools, safety and multiple agents plug in

When a session starts, `ToolRegistry` sorts capabilities by name and saves their parameter schemas. Each adapter encodes this declaration for the model. The tool layer first validates the arguments, then checks approval for side effects, and finally runs the handler. Explicit authorization in non-interactive mode is passed with `--yes`, and the interactive entry point connects the same approval callback. The approval is logged before the handler runs, and expected failures return a result with the call ID. JSON Schema is validated with a pinned version of `jsonschema`. An empty reference registry allows local fragment references and keeps tool schemas from triggering external reads. Checked on 2026-12-01. [JSON Schema referencing configuration](https://python-jsonschema.readthedocs.io/en/stable/referencing/)

`tool_batches.plan_tool_groups` is the scheduling decision the author writes. Its input is the requested batch and the read-only flags that say which calls may run in a thread. Its output is contiguous, ordered groups of indices. Adjacent read-only calls that can run in parallel go into one group and run in parallel. Every other call forms its own group and becomes a barrier between the reads before and after it, so the order of "read, write, read" is kept. Until the grouping function is implemented, the executor falls back to one group per call, run one after another. The executor first verifies that each call appears exactly once, and that calls with side effects or calls that need a single thread form their own groups. The tool time of one group is the union of its intervals, and groups run one after another. Parallel worker threads return only results and execution intervals. The session thread merges the records and handles cancellation.

Read-only child sessions are created by `run_readonly_subagent`. Each child session creates its own model client, native history, event log, and file-reading and search handlers. The parent-child link is registered before the child log is created, and the parent session accumulates the child usage that has been reported. The temporary limits in stage 2 are 2 concurrent child sessions per parent session, and 4 turns, 10,000 tokens and 120 seconds per child session. Each child session first reserves from the parent's remaining budget and settles after use, so concurrent children in the same batch cannot claim the same budget twice. The usage of a single model request is still confirmed when its response arrives. Cancellation is passed to request preparation and to the streaming callbacks. A thread blocked in I/O has to wait for the next boundary where it can check, and the provider clients still have request timeouts. Until the author adds the scheduling function, child sessions are dispatched one at a time by default.

| Stage | Which module it plugs into | Constraints to keep |
|---|---|---|
| 2 · Tools and input | File reading and writing, search, shell, todos, MCP (stdio / Streamable HTTP) and skills join the same capability registry. Names and purposes are discovered first, and definitions or instructions are loaded on demand. The CLI merges user-level and project-level configuration and handles slash commands, `@` references, images, PDFs and screenshots. Context management assembles the input based on the model's capabilities | Tools share one directory list marked with read and write scopes, and each additional directory can be set read-only. Additional directories provide only file access by default. Loading their instructions or skills must be enabled explicitly. With mixed reads and writes, consecutive read-only calls may run in parallel, a write waits for the earlier reads to finish, and later reads wait for the write to finish. Results are returned in the original request order |
| 2–3 · Subagents | The main session creates an independent child session through one tool call, with limits on its tool set, turns, budget, concurrency and nesting depth. The child session uses its own log and finally returns its result as a tool result | Read-only in stage 2. Stage 3 first completes permissions and the sandbox, then allows a single writer or writes to directories that do not overlap. Child permissions can only narrow, and approvals go back to the main session. If no one can approve, a failure is returned to the parent session |
| 3 · Execution safety | The execution layer handles pre and post hooks, allow / deny / ask, approval and audit in one place. File tools check the actual target path. Subprocesses run under macOS Seatbelt or Linux bubblewrap to enforce directory read and write scopes, a network allowlist and credential isolation | Permissions are decided on the final arguments before execution. External content such as web pages or email keeps a source marker after it enters the context, and the marker is kept through compaction, handoff to child sessions and receipt of child session results. After that, running tools that send data out needs manual approval, and approval can only come from the human user of the main session |
| 4 · State and collaboration | Resume, fork, error recovery and file checkpoints plug into the session and the log. Cross-session memory is loaded through context management. A team is run by a lead agent that assigns and collects work. Each member has a resumable session and a persistent mailbox, and a shared task list supports claiming with locks and dependencies | Each member writes its own log, and member failures notify the lead. Parallel writes are allowed only once the workspace supports isolation, checkpoints and rollback. Model request retries and redoing tools with side effects are handled separately |
| 5–6 · Evaluation and extension | The evaluator starts `wippen` as a separate process, reads the JSON and scores it independently. Tapedeck records, replays and injects faults through the base URL, and the plan covers all supported protocols. Browser tools, and then desktop tools, plug in through the same registration and execution boundaries | 20 tasks, 5 runs each. One comparison report uses either Haiku 5.5 or Sonnet 5.5 throughout. Record pass@1, pass^5, tokens, cost and behavior under faults, and keep separate fault configurations and random seeds |

### Multiple working directories

A multi-directory session consists of the primary directory and the directories added in input order. Relative paths resolve from the primary directory, and files in additional directories can be referenced by absolute path. Tools first resolve symbolic links, then check that the target is still inside an allowed directory. The restrictions on environment files apply in all directories. At startup, `--load-dir-config` explicitly allows loading the `AGENTS.md`, `.wippen/config.json`, skills and commands of additional directories. When a directory is added mid-session, the command layer appends a conversation message and records an event. The tool list and the system prefix keep their original values.

### Built-in tools and session todos

The built-in file tools read and write through the same directory resolver. An exact edit requires that this session has read the current version of the file, and it checks for external changes before replacing. A write first writes a temporary file next to the target and then replaces the target atomically. Search applies nested Git ignore rules per directory and limits the number of results returned. The Python standard library has no Git ignore semantics, so PathSpec 0.12.1 is pinned. The rules and the interface were compared against [gitignore(5)](https://git-scm.com/docs/gitignore) and [PathSpec](https://pypi.org/project/pathspec/0.12.1/) on 2026-12-01.

Shell commands start after the execution layer approves them, with a timeout and a limit on the returned output. The environment variables that hold model service API keys are not inherited by the child process. In stage 2 the shell still runs with the current user's system permissions. The todo list is stored in the current session, updated serially by the session writer and appended to the log. The command line's final JSON returns the list, and the interactive interface can read the same session state.

### Text references

The non-interactive entry point first expands custom commands, then handles `@` text references, and finally submits the initial user message. Short text comes with its path and content, line ranges count from 1, directories list one level only, and large files and media are kept as paths. Paths go through the same workspace boundary check. Interface completion can call `reference_candidates`, which reuses the Git ignore rules of search. The expanded text is the same as what `session.started.task` records, so replay can rebuild the input as it was.

### Run configuration and trusted sources

The CLI resolves the configuration once at startup, and the interactive and non-interactive entry points share the result. From lowest to highest priority: the built-in defaults, the user's `$XDG_CONFIG_HOME/wippen/config.json` (default `~/.config/wippen/config.json`), the configuration of explicitly enabled additional directories, the primary directory's `.wippen/config.json`, and the command line. Additional directories override in the order their arguments are passed. Each layer expresses its protocol choice with either `provider` or `preset`. MCP is merged by name, and for entries with the same name the definition and the source are replaced together. Project definitions are authorized with an explicit `--allow-project-mcp NAME`, and interactive approval at startup is wired up by the MCP client.

Project configuration files, and the extension directories they declare, must be inside the selected working directory once resolved. When a project provides the effective API base URL, the CLI shows its origin before it sends model requests. If the origin differs from the trusted origin, `--allow-project-base-url` must be passed explicitly, or `--base-url` can choose the address. The trust scope of a user-level URL follows the protocol or platform preset in the configuration. The user can also choose the protocol explicitly on the command line to use a user-level URL that does not specify one. Credentials come from the environment and the development repository's `.env`. `session.started` records the effective configuration and its sources. For endpoints it records only the origin, and for MCP only the start eligibility and the transport information. [Event fields](session-format.md#v1-events)

The configuration locations follow OpenCode's user directory and project JSON, and the override order follows Claude Code's user, project and command-line layers. The standard library's JSON is used, so Python 3.10 needs no TOML parsing dependency. Sources checked on 2026-12-01. [OpenCode configuration](https://opencode.ai/docs/config/) · [Claude Code settings](https://code.claude.com/docs/en/settings) · [XDG Base Directory](https://specifications.freedesktop.org/basedir/latest/) · [Python tomllib](https://docs.python.org/3/library/tomllib.html)

### MCP sessions and tools

The Python SDK is pinned at `mcp==2.3.0`. The SDK handles stdio, Streamable HTTP, message framing and version negotiation. The client works to the public specification 2026-07-28 and the compatible version that was negotiated. Wippen runs discovery once before the core session's first model request and freezes the tool definitions as this session's capability list. The server name becomes part of the tool name. Names that do not fit the character or length constraints of the model interface get a stable suffix. Every MCP call goes through the side-effect approval from task 1. When one server fails, the other servers and the built-in tools remain available. Sources checked on 2026-12-01. [MCP specification](https://modelcontextprotocol.io/specification/2026-07-28) · [SDK 2.3.0](https://pypi.org/project/mcp/2.3.0/)

The CLI keeps a single writer for events. The SDK handles transports in a dedicated async runtime, while event appends and tool call approvals still happen in the main session. stdio uses the SDK's environment variable allowlist. Text results from server tools are truncated before they enter the model request. Images and other content blocks wait for the message format proposal to be confirmed. [Event fields](session-format.md#v1-events)

### Skills and custom slash commands

At session start, `SkillCatalog` reads the YAML `name` and `description` of every `SKILL.md` and generates a fixed `use_skill` tool declaration. When the model calls `use_skill`, the body enters the history as an ordinary tool result, and the system prompt and tool declarations stay stable. The body and the referenced files use the same character paging as `read_file`. After the body is delivered, the model can read resources in that skill's directory with `skill:<name>/<path>`. Extension discovery searches the user, the explicitly enabled additional directories and the main project, in that order. For items with the same name, the one discovered later wins. A directory given explicitly on the command line replaces the whole discovery list for that kind of extension. Project configuration and the directories it owns must still be inside their own working directories once resolved.

`CommandCatalog` discovers Markdown commands from `commands` directories in the same layers. The non-interactive entry point first expands a recognized `/name`, replaces `$ARGUMENTS` verbatim with the text after it, and then records and sends the expanded result as the first user task. The interactive entry point can use the same command table. Checked on 2026-12-01. [Agent Skills specification](https://agentskills.io/specification) · [Claude Code argument substitution](https://code.claude.com/docs/en/skills)

## Decisions from the 2026-12-01 architecture review

The author reviewed the architecture on 2026-12-01 in four areas: the event log and resume, the adapter boundary, state ownership, and limits and stop conditions. Facts came from a read-only pass over `master` at 69a12c7, and each question was compared with Codex (`openai/codex` 51957a2) and OpenCode (`anomalyco/opencode` 43a85e8). The decisions below are the target design; they are **not implemented yet**. Each is a task in the [stage 2 task list](stage-2-tasks.md), and when a task lands, the sections above are updated and its item here is marked done. The decision record in the [plan](plan.md#decision-record) quotes the author.

**Principles** (written into `AGENTS.md`): the event log is a session's only source of truth; the core is protocol-neutral; state belongs to a session unless it is costly to build and independent of any conversation; a run stops for exactly five reasons, with no hidden stop conditions.

**Event log and resume**
- *Read-before-edit is dropped* (task 23). The read state lived only in process memory: a resumed session in a new process could never edit, and the state leaked across `/new`. Neither Codex nor OpenCode keeps such state; both rely on matching the text being replaced, as `old_string` already must match exactly once.
- *A call with a start but no result* (a crash mid-tool) gets an error result "interrupted; it may have run, check before repeating", written as an event on resume; the input is kept and the run does not continue by itself (task 22). Codex inserts "aborted" outputs; OpenCode marks the call failed.
- *Resume uses the recorded prefix* (task 22): the system prompt, tool list and request-shaping settings (prompt cache, server-side clearing, request options) come from the log, so the prefix stays byte-identical. A changed `AGENTS.md` is appended as a message, as Codex does; new skills or MCP tools are available after `/new`; a removed tool returns "unknown tool". Provider and model must still match. Per-run limits and compaction thresholds come from the current start.
- *Event rules* (task 22): every event states its replay effect in `session-format.md`; readers ignore unknown fields and unknown events with no replay effect; the version changes only when an older reader would rebuild a wrong conversation.
- *Billed usage of an interrupted message counts* toward token totals, so tokens and cost cover the same calls (task 22).

**Adapter boundary and context**
- *Capabilities are declared, not probed* (task 24): token counting, native and manual compaction, deferred tool loading and compaction cut rules move into the session interface; the model limits table leaves the core for the provider catalog; `before_edits` and the Anthropic stop reason `model_context_window_exceeded` leave the loop. Adapters map stop reasons onto a closed set, and an unknown value is an error showing the raw value. Codex's provider trait and OpenCode's protocol modules work this way.
- *Context fullness is estimated the same way for every protocol* (task 25): the last reported usage plus an estimate of what was added since, with the count endpoint used only near the limit. Codex and OpenCode both estimate rather than count.
- *Automatic compaction is on by default* at 90% of the usable input, checked before a new message and between tool steps (task 25). Codex uses 90%, OpenCode about 85%.
- *A summary fallback for protocols without native compaction* (task 25): the same model writes a handoff summary; messages are kept by the author's `/compact` rule; the prompt is drafted for the author to approve.
- *Overflow*: compact and retry once; if the input still does not fit, withdraw it with the mechanism from the attachment design (task 25).
- *One compaction implementation* serves automatic, manual and overflow compaction; the REPL only triggers it (task 25). `--compact-after-turn` counts turns within the current message.
- *Retries* (task 26): 429, 5xx, connection failures and timeouts are retried up to 4 times with exponential backoff, honouring `Retry-After`, only before any output arrived; each retry is an event, adapters classify the errors, and the wait counts as model time.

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

| When to decide | Question | First-draft suggestion and trade-offs |
|---|---|---|
| Before fixing the CLI and log format | Which fields should the final JSON give the evaluator, and which exit code means partial completion? Which log content is written to disk by default? | Suggestion: the result includes at least the session ID, the answer and the stop reason. The log keeps the full usage, the tool results sent to the model and the required native continuation items, stored by default in the current user's local state directory. Still to confirm: how long sensitive project content is kept, and the exit conventions for an exhausted budget, a refusal and a deliberate interruption |
| Before the first two-protocol acceptance | Should M1 use the read-only coding task above, with an external script that applies and verifies the patch? | Suggestion: the first round opens only reads inside the working directory, to test the core, the adapters and the log first. Use the models the plan names for the real acceptance, and when connecting, check through the model list that `gpt-6.2-sol` is available to this account |

The compaction threshold and Python's overhead depend on measured data from stage 1. Platform presets, the approval rule format, team storage and write isolation keep the decision points of their own stages. [Decisions by stage](plan.md#stages-and-milestones)
