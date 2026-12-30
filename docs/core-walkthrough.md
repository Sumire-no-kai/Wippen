# Wippen core code walkthrough

Take "compute the average score in `scores.csv`" as an example. In the first turn, the model requests `read_file`. Wippen validates the arguments, reads the file and matches the result to the call ID. In the second turn, the model sees the file content and gives **78.75**. Wippen checks each turn against the available window. For an ordinary short conversation the local estimate can be enough. What follows explains the actual behavior of the current `wippen` package and records the context transformation and caching experiments. [Sample file](../prototype/workspace/scores.csv) · [Current architecture](architecture.md)

## Agent loop

```mermaid
flowchart LR
    CLI["CLI picks model and working directory"] --> Entry["Core starts a turn"]
    Entry --> Prepare["Adapter builds request"]
    Prepare --> Count["Estimate, mask or count as needed"]
    Count -->|fits, or provider manages the window| Send["Stream model call"]
    Count -->|compaction needed| Compact["Compact and recheck"]
    Compact --> Count
    Count -->|cannot fit or check failed| Stop["Log and finish"]
    Send -->|complete tool calls and can continue| Tool["Validate and run tools"]
    Tool -->|results match call IDs| Entry
    Send -->|answer or stop condition| Stop
```

### Who holds the state

| Location | What it holds | Who uses it |
|---|---|---|
| CLI | The user task, the working directory, the selected model, the budget and the log directory | The CLI passes the configuration to the core and the adapter at the start |
| `loop.run` | The turns, the cumulative usage, the latest usable answer and the unified current conversation | The core uses these to decide whether to call the model, dispatch tools or finish |
| Adapter | Stable system instructions, the model configuration and the protocol encoding rules | Used to build the next request that can continue the conversation |
| `EventLog` | The session ID, increasing sequence numbers and the records of this run | Used afterwards to inspect tool results, usage, stop reasons and timings |

`ToolCall` carries the call ID, the tool name and the arguments as requested. `ToolResult` carries the same ID, the result text and an error flag. `ModelReply` carries the user-visible content, a stop reason the loop can interpret, the provider's raw status and the full usage, and also the original protocol's continuation content for the log. `RunResult` is the answer, the stop reason and the cumulative tokens that the CLI outputs at the end. For example, on the last turn the provider may return `end_turn`, but Wippen records its own wrap-up reason as `max_turns`, and the log keeps both. [Loop implementation](../wippen/core/loop.py)

### From the command line to the loop

| Function | Input, output and key decisions |
|---|---|
| `cli.main` | Receives the command-line arguments. First checks the mode and the argument ranges, then loads the checkout's `.env` for an editable install, with existing environment variables taking precedence. A wheel uses the process environment. Fake mode outputs a fixed answer directly. Real mode goes to `_run_provider`. |
| `cli._run_provider` | Selects the provider and workspace. In one-shot mode it uses `core.session_open.open_session` to open or resume the log and prepare the session before calling the loop. |
| `cli._run_provider.display` | Receives a piece of model text and writes it straight to stderr. It also tells the outer function whether this run actually showed any text, so that it can add a newline at the end. |
| `cli._resolve_limits` | Finds the window configuration by model ID. A known model's window may be made smaller, and the model keeps its input and output limits. A custom model declares its window through arguments. |
| `_fake_adapter.complete` | Receives the task argument and returns fixed text. This entry point verifies that the package, the CLI and the JSON output can run offline. |
| `loop.ModelSession.prepare` | The protocol interface the core depends on. Its input is a read-only conversation snapshot and this turn's tool permission. Its output is a `PreparedTurn` bound to the applicable operations. |
| `loop.run` | In each turn, first checks the context, then times the model and the tools. After a complete model response arrives, it first records `model.finished`, and runs tools only when tools are available, the cumulative budget is not exhausted and there is a next turn. Returns `RunResult`. |
| `loop.run.mark_output` | Records the time once when the first observable output arrives. Tool calls or reasoning output may also come before the text. |
| `loop.run.show` | Handles non-empty text fragments, records when the first text arrives, and accumulates the time actually spent writing to the terminal. |
| `loop._prepare_turn` | Estimates input, can mask older results and requests a provider count when supported near the threshold or on a forced check. Rechecks the window after compaction. Records `context.checked` and `context.compacted`, and hands the compaction usage to the loop to accumulate. |
| `loop._checked_count` | Verifies that the input count the provider returns is a non-negative integer before allowing it in the window decision. |
| `loop._record_timing` | Records the whole-turn time, the model time, the tool time and the remaining harness time. Adds `count_ns` (including recounts) and `compact_ns` into `context_ns`. The local `harness_ns` excludes generation, tools and the context API. Terminal writes still count as local. |
| `core.tool_registry.ToolRegistry.execute` | Finds the tool, validates the arguments, records the side-effect approval, and after running returns a `ToolResult` with the call ID. |
| `tools.file_tools.read_file_tool` | Binds the read handler to the working directory. An `offset` that is omitted or `null` reads from the start of the file. |
| `tool_batches.record_skipped` | Writes a result for each tool request that was received but not run, keeping the call ID and the reason. |
| `tool_batches.execute_tool_batch` | Verifies the scheduling groups and runs them in order. Tool time is the union of the execution intervals. The session thread writes the log and collects the results on cancellation. |

[CLI implementation](../wippen/cli.py) · [Loop implementation](../wippen/core/loop.py) · [Fake adapter](../wippen/providers/_fake_adapter.py)

### How the four protocols connect

In Anthropic Messages, a call is a `tool_use`, the result goes in the user message that immediately follows it, and the matching field is `tool_use_id`. In OpenAI Responses, the call and the result each take one item in the input array, and the matching field is `call_id`. In Chat Completions, the result is a tool message with `tool_call_id`. In Gemini, a `function_result` matches the original call by ID and function name. The core reads generic calls and results. The adapter sends back, in its protocol's form, the thinking or reasoning items stored on the messages.

| Function | Input, output and key decisions |
|---|---|
| `anthropic_messages.AnthropicSession.__init__` | Stores the client, the model, the fixed system instructions and the output limit. |
| `anthropic_messages.AnthropicSession.prepare` | Encodes user messages, native assistant blocks and the whole batch of `tool_result` from the core snapshot. On the last turn it also appends a system wrap-up prompt and disables tools with `tool_choice`. Counting and sending are both bound to these fields. |
| `anthropic_messages.AnthropicSession._prepared` | Binds counting, sending and compaction to the same ordered Messages request. |
| `anthropic_messages.AnthropicSession._messages_api` | Chooses the standard or the beta Messages resource, depending on whether this turn carries a beta header. |
| `anthropic_messages.AnthropicSession._count_input` | Asks the API for an input count. When old-result clearing is on, it also keeps the original count the service returns, and uses the effective count for admission. |
| `anthropic_messages.AnthropicSession._compact` | After a finished batch, summarizes only the earlier prefix, then puts back the signed summary followed by the unmodified last pair of call and result. Server-side clearing can still be turned on after the continuation. The summary uses this turn's output limit, usage is accumulated over `usage.iterations`, and usage already reported is kept even on failure. |
| `anthropic_messages.AnthropicSession._send` | Reads events until `message_stop` and collects argument fragments by content block index. A tool turn accepts only complete arguments that parse, and validates the call IDs. Keeps the raw assistant blocks, including signed thinking, and accumulates input, output, and cache read and write tokens. |
| `anthropic_messages._encode_messages` | Encodes the signed summary, native assistant blocks and ordinary input, and keeps the order and content of native items. |
| `anthropic_messages._usage_tokens` | Sums ordinary input, cache reads and writes, and output for one Anthropic usage record. |
| `openai_responses.ResponsesSession.__init__` | Stores the client, the model and the stable configuration. |
| `openai_responses.ResponsesSession.prepare` | Generates the native input array from the core snapshot. A failed tool outputs JSON text with an error flag. On the last turn it appends a developer wrap-up prompt. |
| `openai_responses.ResponsesSession._prepared` | Binds counting, sending and compaction to the same Responses input array. |
| `openai_responses.ResponsesSession._count_input` | Sends the same input, instructions, tools, reasoning settings and tool choice to the Responses counting endpoint. The request uses `truncation="disabled"` explicitly. |
| `openai_responses.ResponsesSession._compact` | Calls the standalone compaction endpoint and adopts the returned window in full from the native JSON. This way the kept user input items are not converted by the SDK's output types. Checks that the window contains an encrypted compaction item, then appends this turn's control message. |
| `openai_responses.ResponsesSession._send` | Makes a streaming call with `store: false` and waits for a terminal event. Normalizes the protocol status into a result the loop can use. Within `response.completed` it also checks the status and IDs of function items. Only complete, valid returned items enter the continuation history. The cumulative amount uses the API's `total_tokens`. |
| `openai_responses._encode_input` | Writes the checkpoint, the native assistant items and the new input the core provides, in order, into a stateless request. |
| `chat_completions.ChatCompletionsSession.prepare` | Builds system, user, assistant and tool messages from the core snapshot, with streaming requests and a separate usage record. |
| `chat_completions.ChatCompletionsSession._send` | Joins and validates argument fragments by call index, and keeps reading usage after the finish reason arrives. The core uses the known total usage to decide whether a tool turn has budget. |
| `chat_completions._CallFragments.add` / `.finish` | Verifies that IDs are stable and collects fragments. On finish it produces a generic call, and keeps the raw argument string for later requests to send. |
| `chat_completions._encode_messages` | Keeps the assistant's raw message and reasoning fields, and pairs results by `tool_call_id`. |
| `gemini_interactions.GeminiSession.prepare` | Replays signed Interactions steps and pairs each result with the call ID and function name. Every request uses `store: false`. |
| `gemini_interactions.GeminiSession._send` | Assembles indexed SSE steps and takes usage from the terminal interaction. A truncated argument cannot become a runnable call. |
| `messages.validate_tool_arguments` | All four adapters decode first, then check that the value is a JSON object that can be serialized. Anthropic, Responses and Gemini reject invalid arguments as a failed model call. Chat Completions keeps the call with `arguments: None`, replays the original string, and the registry returns a paired error result before approval or execution. |

When tools are disabled on the last turn, each protocol still sends the original tool definitions. Keeping the model stream separate from tool dispatch also matters. For example, if "I'll read the file first" has been shown and part of a call's arguments has arrived when the stream breaks, the adapter reports a failed model call, and the execution layer receives no runnable call. If a tool item in a complete OpenAI reply is still marked incomplete, the core also receives an error result with the native diagnostic data. [Anthropic adapter](../wippen/providers/anthropic_messages.py) · [OpenAI adapter](../wippen/providers/openai_responses.py)

### How the log explains the run

A normal tool turn goes `turn.started` → `context.checked` → `model.started` → `model.finished` → `tool.started` → `tool.finished` → `turn.finished`. When the context is over the limit, `context.checked` and the timings of this turn are still there, with a generation time of 0. This gives each of three cases its own evidence in the log: a single request that could not be sent, a request that was sent but cut off mid-stream, and a tool that failed while running.

| Function | Input, output and key decisions |
|---|---|
| `events.EventLog.__init__` | Receives the log directory and creates a random session ID and a separate file path for this run. |
| `events.EventLog.__enter__` | Creates the directory and creates the log file exclusively, sets the new file to be readable and writable only by the current user, and returns the log object. |
| `events.EventLog.__exit__` | Closes the file and releases the handle. Exceptions propagate to the caller as usual. |
| `events.EventLog.append` | Receives the event name and data, and adds the format version, the session ID, the sequence number and the UTC time. Each record is written as one line, and the sequence number increases after the flush. |

[Event log implementation](../wippen/core/events.py) · [v1 fields and samples](session-format.md)

## Context management

### The budgets within one task

1. **The window budget** limits one turn. Space is first reserved for model output, and the input limit is `min(window size - output reserve, model's separate input limit)`. For a model without a separate input limit, only the first term applies. Admission reserves at most 1,024 tokens, capped by the requested output and the window minus one. `fit_output` then sizes generation to the remaining room with a margin. In the original experiment the window was set to 512 and the output reserve to 500, so the input could use at most 12 tokens. The counting endpoints of both providers judged the sample to exceed this input limit, and the number of generation requests was 0.
2. **The cumulative token budget**, when one is set, limits what one task consumes across turns. There is none by default. It includes reported usage for delegated work, review and compaction. Once the budget is exceeded, no tools are dispatched for the next turn. A generation that has already been sent can still push the cumulative amount past the threshold.
3. **The character limit per file result** limits the text a tool puts into the context. A page currently holds at most 10,000 decoded characters, and the end-of-page hint is appended separately. Characters and the tokens of the two protocols each have their own unit of measure.

A provider count measures this turn's prepared protocol request. It includes the system instructions, the task, the earlier conversation, the tool definitions, the tool results just received, and the prompt that may be appended on the last turn. The `PreparedTurn` bound to this prepared request binds `send` and, when supported, `count_input`. An estimate can differ from a provider count.

| Function or object | Responsibility on the context path |
|---|---|
| `context.ContextLimits.allowed_input` | Does only budget arithmetic. Given the output reserve, it computes the input tokens allowed for this turn. It needs no knowledge of tools, history, the command line or the SDK. |
| `context.ContextPolicy.reason` | Checks for a manual trigger first. When the last turn fits, it can wrap up without automatic compaction. Other turns decide by the effective input and the threshold. At most one compaction request is sent per completed tool batch. |
| `context.PreparedTurn` | Stores the output reserve and binds the operations of the current request. Calling `count_input()` returns the provider's input count, `send(on_output, on_text)` starts generation, and `compact()` returns a new request ready to send. |
| `context.InputCount`, `context.CompactedTurn` | The former distinguishes the count the service actually made from the optional count before clearing. The latter hands the new request, the native continuation data, the stop reason and the usage of the compaction itself back to the core together. |
| `workspace._read_page` | Resolves the working directory and the target path, and checks the scope, environment file names and the file type. Reads one page plus one extra character to detect whether more content follows. |
| `workspace.read_text` | Returns one page with a bounded read, and appends a character offset when needed so that the tool can read on from it. |
| `workspace.read_instructions` | Reads the complete `AGENTS.md`. Raises a clear error when it exceeds the character limit, so that truncated rules and tool paging hints never get into the system instructions. |

The count responses and the generation usage of the two SDKs are recorded separately. Anthropic's documentation describes the up-front count as an estimate, and the raw `usage` that the generation response reports remains authoritative. The count request has its own network round trip, so `context_ns` is listed apart from local time, and generation timing starts when generation is actually requested. [Budget implementation](../wippen/core/context.py) · [File reading](../wippen/tools/workspace.py) · [Anthropic token counting](https://platform.claude.com/docs/en/build-with-claude/token-counting) · [OpenAI token counting](https://developers.openai.com/api/reference/resources/responses/subresources/input_tokens/methods/count)

### Measured compaction, clearing and caching

On 2026-11-30, Haiku 5.5 and GPT-6.2 Sol were called on the local machine through the non-interactive CLI. The table below comes from the version before the review fixes. At that time, compaction did not yet keep Anthropic's latest tool batch. The synthetic task first reads an entry file, then reads the tail marker at the path that file gives. It also requires keeping the output constraint given in the first turn. Each group is one run, and the warm-cache group repeated the previous group's input. Both sides answered with the marker `314159` and kept `ORCHID`. Durations are the sum of three turns, including counting and any compaction.

| Protocol and run | Turn 3 input tokens | Turn 3 cache read / write | Task cumulative tokens | Total duration |
|---|---:|---:|---:|---:|
| Anthropic first run | 13,570 | 11,400 / 2,168 | 34,665 | 4.510 s |
| Anthropic repeat run | 13,570 | 13,568 / 0 | 34,559 | 4.153 s |
| Anthropic old-result clearing | 11,610 | 9,370 / 2,238 | 32,860 | 5.399 s |
| Anthropic manual compaction | 9,694 | 0 / 9,692 | 44,570 | 6.233 s |
| OpenAI first run | 4,081 | 1,501 / 1,341 | 8,135 | 7.245 s |
| OpenAI repeat run | 4,081 | 2,842 / 0 | 8,135 | 4.672 s |
| OpenAI manual compaction | 1,419 | 0 / 0 | 9,574 | 9.614 s |

In the Anthropic clearing group, the count dropped from 13,570 to 11,610 within the same turn. The generation side also reported that it cleared one old tool result. OpenAI cleans up history with the native window that the protocol returns. Manual and automatic compaction were also each verified on both protocols with a single file read. The automatic group used a threshold of 850 input tokens, and confirmed that a `trigger=automatic` log entry actually appeared and that the continuation completed. The data reflects the behavior in these samples. On both providers, compaction made the next input smaller. Because only one turn was left this time, the task's cumulative usage was larger after compaction. Automatic compaction is now skipped when the last turn's input fits.

To reproduce the task structure in the table, have `first.txt` point to `tail.txt`, and put the marker at the top of the tail file. Add a few thousand characters of ordinary text to each file, and keep the workspace's fixed `AGENTS.md` long enough. Both groups run with `--max-turns 3`. Anthropic adds `--anthropic-prompt-cache`, the clearing group also adds `--clear-old-at 1000`, and the compaction group adds `--compact-after-turn 2`. Read the usage and the edits the service actually applied from `context.checked`, `context.compacted` and `model.finished`.

Protocol sources checked on 2026-11-30. [Anthropic on-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) · [Anthropic result clearing](https://platform.claude.com/docs/en/build-with-claude/context-editing) · [Anthropic caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) · [OpenAI compaction](https://developers.openai.com/api/docs/guides/compaction) · [OpenAI caching](https://developers.openai.com/api/docs/guides/prompt-caching)

On the same day the fixed version was rerun. Both providers completed compaction and continuation on the official APIs and reported the marker the task required, and the four timings added up to the whole turn. Anthropic first compacted the earlier history, then read the next file. The generation log after the continuation shows one old tool result cleared, which confirms that the signed summary and the clearing rules can be used in the same turn. In another run, the model was asked on the last turn to restate details from three files, and it reported that one item had been cleared along with older results. These results are still in the JSONL. To get the original text back, the model has to read it again while tool turns remain. How native compaction additionally keeps the latest batch is described in the official documentation. [Anthropic: keeping recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)

### Coding acceptance on both protocols

The same synthetic `scores.py` and `contract.txt` were used to test a fix task. The original function `fetch_score(name)` calls `score_source(name)` directly, and the user asks to change only the former and keep its signature. The contract is: retry a connection error at most once, raise the second error again, propagate other exceptions immediately, and keep returning `None` for missing values. `--compact-after-turn 1` compacts after the files are read, and then the model gives the fix.

Both providers generated the same code, which changes only `fetch_score`. Each output was checked in an isolated temporary directory, and the function signature and five behavior cases all passed. The event logs of the two sides had 15 entries each. Separately, with a local mock service, a real SIGINT was sent to the CLI when only part of the tool response had arrived. This gave exit code 130, JSON and JSONL that parse, and zero tool dispatches.

| Protocol | Generation | Tools | Old harness (incl. context) | Old context preparation |
|---|---:|---:|---:|---:|
| Anthropic Messages | 2,051.445 ms | 0.542 ms | 3,489.937 ms | 3,488.986 ms |
| OpenAI Responses | 3,666.759 ms | 0.688 ms | 4,954.462 ms | 4,953.157 ms |

The old version counted context preparation as harness time. Subtracting that column leaves about 0.951 ms and 1.305 ms. The old preparation time also included a little local work, so this difference only helps to understand the old accounting. New logs list context API time separately as `count_ns + compact_ns`, and the local harness covers preparation, recording and display. Startup is measured separately. On 2026-11-30, five processes of each kind were started on the local machine and the median was taken: CLI help 39.3 ms, importing the Anthropic SDK and creating a client 377.5 ms, importing the OpenAI SDK and creating a client 217.7 ms. Most of the time in these two samples came from generation and the context API, and the startup samples are below the roadmap's one-second threshold, so Wippen stays on Python for now. [Conditions for the language choice](plan.md#decision-record)

### How a large file is read to its second page

In the synthetic test file, the first 10,000 characters are filler text, and `Marker: 314159` sits at the end. In the first turn, the model reads from offset 0, and the result comes with `offset=10000`. In the second turn, the model calls the same tool with this offset and reads the marker. In the third turn, the model reports **314159**. Both protocols passed this path.

Character offsets were chosen to handle files with very long lines, or with lines that contain Chinese or emoji. A read skips the characters already decoded, so it continues exactly where the previous page ended. Reading one character ahead distinguishes "exactly one page, and that is the end" from "exactly one page, and a next page follows". The current implementation skips to the offset in chunks from the start of the file, so memory depends only on the page size. The further in it reads, the more it costs to walk over the earlier characters. If the file content changes during paging, the meaning of the offset changes too. [Paging and budget tests](../tests/test_context.py)

### Design trade-offs

The context check sits after the adapter builds the request and before the model generates. This way the count uses the system instructions, history and tool definitions that will really be sent. Each turn first reserves room for the answer, and stops with a recorded reason when over the limit. Large files are paged by characters, so the model can read on as far as it actually needs. Protocol-specific thinking blocks and encrypted reasoning items stay in the original protocol's history. The original counting path was exercised on the APIs of both providers with a small file, a large file that requires reading the second page, and an artificially reduced window.

Three points worth questioning:

- **When is an extra API round trip worthwhile?** Near the limit, a provider count can avoid acting on an inaccurate estimate. [The loop](../wippen/core/loop.py) skips that round trip when the estimate leaves sufficient headroom and no check is forced.
- **The budget check passed, so why can the cumulative amount still go over?** The window check decides whether one turn fits, while the cumulative budget is based on the usage actually returned. The current implementation enforces the cumulative threshold between calls, and tokens produced after sending cannot be taken back.
- **What happens as the history keeps growing?** Only completed tool batches go into compaction. Protocols that support clearing first reduce the old original text, and compaction is then decided by the effective input. Wippen keeps the original log and the native continuation data. After the input shrinks, the usage of the whole task still needs checking. In measurements, compaction once made a single turn shorter but the whole task's usage higher. [Context design](architecture.md#two-constraints-on-context)

## Mapping to the learning prototype

The prototype's `main`, `agent_loop` and `execute` correspond to today's `cli.main`, `loop.run` and `core.tool_batches.execute_tool_batch`. The argument checks of `require_str` moved into the execution layer, and the reading duties of `truncate` and `read_file` moved into `workspace.read_text`. The prototype's `run_tools` handles batch scheduling. In the main package, [`plan_tool_groups`](../wippen/core/tool_batches.py) lets neighbouring read-only calls run in parallel, runs every other call alone, and returns the results in the model's order. `run_python` is an experimental capability of the prototype. In stage 1 the main package exposed only `read_file` to the model. It now also has tools for editing files, running commands and delegating work. The learning prototype also shows how the code changed from a single Anthropic call to a protocol-neutral core. [Prototype source](../prototype/agent.py)
