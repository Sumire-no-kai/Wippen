# Stage 2 messages and event log

The core holds the current conversation. The adapter takes the same conversation snapshot, encodes one request for the turn, and binds token counting, compaction and generation to it. The event log appends a record of what has already happened. The interface, statistics and future resume logic can all use this record.

## Fields seen in the stage 1 scores.csv logs

This section checks one v0 run log from Anthropic Messages and one from OpenAI Responses. Both logs contain two model calls with one read of `scores.csv` between them. The table lists the fields and types actually observed and omits the literal values in the logs.

| v0 event and order | Data the core uses | Data the protocol needs to continue | Facts the v1 log keeps |
|---|---|---|---|
| 1 · `session.started` | User task, budget, working directory | Stable instructions, tool definitions, model and request options | Inputs and effective configuration of the session |
| 2, 7 · `turn.started` | Turn number, whether this turn may call tools | Tool choice for this turn, plus the final-turn prompt when needed | Turn and tool permission |
| 3 · `model.finished` | Call ID, name and arguments of `read_file` | Anthropic `tool_use` block, or Responses `function_call` item | Generic calls and native data inside one `message`; the outer record keeps the stop state and usage |
| 4, 5 · `tool.started` / `tool.finished` | File page text and error state, matched by call ID | The adapter generates the Messages `tool_result` or the Responses `function_call_output` | Actual arguments, status, execution time and result |
| 6, 9 · `turn.finished` | Turn duration, for diagnosis | — | Generation, tool, context API and local harness time, and time to first output |
| 8 · `model.finished` | Visible answer | Anthropic `thinking` and `text` blocks, or Responses `message` item | Visible answer, native items, stop state and usage |
| 10 · `session.finished` | Final answer, stop reason, known total tokens | — | Session result |

These two early samples have no separate counting record. Now each admission check writes `context.checked`, and `model.started` is written just before generation is actually requested. This separates "a turn has been queued in the loop", "a call to the model has been made" and "a usable result has been received".

## Core messages

| Type | Structure and purpose |
|---|---|
| `UserMessage` | `text` and `kind`. The initial task and later messages in an interactive session are `input`, the task reminder generated after compaction is `compaction_resume`, and the final-turn prompt on the last turn is `final_turn` |
| `AssistantMessage` | Visible `text`, zero or more `calls`, and `native` items in their original order. The core reads only the text and calls; the adapter checks `native.protocol` before continuing |
| `ToolMessage` | Collects a whole batch of `results` in call order. Each item has a call ID, text and an error flag |
| `Conversation` | The initial task, the ordered messages of the current window, and an optional protocol-native `checkpoint`. A successful compaction returns a new window; old events stay in the JSONL |

For example, when the user asks for the average score, the core only needs to see `ToolCall("call_read", "read_file", {"path": "scores.csv"})`. When the result goes back to a protocol, Anthropic uses `tool_use_id`, Responses uses `call_id` and Chat Completions uses `tool_call_id`. Signed thinking blocks, encrypted reasoning items and the `reasoning_content` returned by Chat Completions go back to the protocol that produced them. Using native data across protocols raises an error before the request is sent.

The Anthropic checkpoint contains a signed summary, and the current window still keeps the latest complete tool batch and the task reminder. The Responses checkpoint contains the whole input window returned by the API, and new messages are appended after it. Compaction and continued sending use the same adapter encoding path. After compaction, the harness recounts tokens and adds the native usage to the cumulative budget before the next generation.

## v1 events

The outer fields are `version: 1`, `session_id`, `sequence`, `event`, UTC `time` and `data`. The start and end of one turn's generation are matched by `session_id` and `turn`; tool events add `call_id`. All durations are in nanoseconds.

| Event | Data and meaning |
|---|---|
| `session.started` | `task`, working directory, protocol, platform preset, model, stable instructions, tools and budget. The initial `UserMessage` is restored from `task`. In an interactive session `task` is `null`, and `interactive: true` is recorded as well. `configuration` records the settings sources, the API origin, the extension directories, and each MCP server's name, source, transport and launch eligibility. `workspace_roots` records `path`, `load_config` and `read_only` for the main directory first, then for each additional directory in order |
| `user.message` | Only in interactive sessions: `turn` (the turn this message starts) and `text`. `text` is the content actually sent to the model, after `@` references and custom commands are expanded; when it differs from the input, `typed` is recorded as well. Each message starts one run |
| `workspace.directory_added` | After a directory is added successfully mid-session, records `root` and the `message` appended to the conversation. Log replay can restore the added path and the message the model was given at the time |
| `turn.started` | `turn`, `allow_tools`. Only marks entry into a turn |
| `context.checked` | Counting conditions, source, effective input size, output reserve and admission result. Chat Completions has no general pre-request count on compatible endpoints, so it records `status: "unavailable"` and `input_tokens: null`. The provider itself enforces the window limit |
| `context.compacted` | Trigger, turns covered by the summary, counts before and after, usage and duration. A successful response adds `window`, where `checkpoint` carries the protocol and native items and `messages` holds the remaining unified messages. Whether generation actually happened can be judged together with the later `model.started`. In an interactive session, the record that `/compact` writes has `trigger` set to `user` and also records `kept_messages`; it belongs to no run, so its `tokens` are not included in `reply.finished` |
| `model.started` | `turn`. Written before generation is requested, so the attempt can still be located if the process is interrupted |
| `model.finished` | The protocol's own `stop_reason`, the core's `normalized_stop_reason`, the raw `usage`, known tokens, duration and `message`. If the stream did not complete, `message` is `null` and the visible text already received is in `partial_text` |
| `tool.started` / `tool.finished` | ID, name, arguments; on finish, writes `completed`, `interrupted` or `skipped`, and records the result, the error and the time actually spent |
| `tool.loaded` | `turn`, and the `definitions` persisted in declaration order. Recorded only after every `tool.finished` of the same batch; on continuation, native tool declarations are appended from this position. `session.started.tools` keeps the native tool list of the first turn, and `tool_loading: "inline"` means deferred loading is enabled |
| `todo.updated` | The new list `items` accepted by the session todo tool. Each item has `text` and `status`. The log appends the full list each time, and an empty list means the list was cleared |
| `mcp.server` | Server name, transport and status. Connection events are `starting`, `ready` and `failed`; a failed request uses `request_failed`; shutdown uses `exited` or `exit_failed` |
| `tool.approval` | Written for a tool with side effects after it passes validation and before it runs. Contains `turn`, `call_id`, `approved` and `by`; the source is `--yes`, `user`, or `policy` for the default denial |
| `subagent.linked` | The parent session records `turn`, `call_id`, `child_session_id` and the reported `tokens` (`null` if unknown) |
| `turn.finished` | `total_ns = model_ns + tool_ns + context_ns + harness_ns`, where `context_ns = count_ns + compact_ns`. `approval_ns` is the time spent waiting for approval prompts. It is recorded on its own and is not part of `total_ns`, so the turn's wall-clock time is `total_ns + approval_ns`. Logs written before `approval_ns` existed count that wait inside `tool_ns` and `total_ns`. A `tool.finished` that waited for approval records the wait as `approval_ns`, and its `elapsed_ns` leaves it out |
| `reply.finished` | Only in interactive sessions: the answer, stop reason and tokens of the run when the run for one message ends. If an interruption falls outside what the loop handles, `answer` and `tokens` are `null` and the message does not enter the conversation |
| `session.finished` | Final answer, stop reason and known cumulative tokens. The CLI writes it at the end of the session: non-interactive mode has only one run; in an interactive session the stop reason is `exit` and the tokens are the total for the whole session |
| `session.resumed` | Only when a session is resumed: `after_sequence` (the last record read at resume) and the configuration in effect for this process, with the same fields as `session.started`. It is written at the end of the original log, so records may follow `session.finished` |

A `scores.csv` session that completes normally has two `model.started`, two `model.finished` and one pair of tool records. If the run is cancelled during the model stream, the current turn keeps the text already shown, an empty complete message and `cancelled`, and the turn's unfinished calls are not dispatched. If the run is cancelled during a tool batch, calls already started are written as `interrupted` and the rest as `skipped`.

`configuration` is an optional field added in v1. The API origin keeps only the scheme, host and port. The commands, arguments and full URLs in MCP definitions stay in the local configuration; `eligible` in the log means the configuration passed the launch approval gate. The effective model, budget and request options still use the existing fields.

`mcp.server` is an optional v1 event. Connection states are written after `session.started`, and `ready` also carries the negotiated protocol version and the number of tools discovered. On failure, only the classified `reason` is recorded. If a stdio server disconnects before the local side closes it, the event is `exit_failed` with reason `connection_closed`. Each MCP tool request still has its own tool approval and result events. MCP cleanup events are written after the model run ends and before `session.finished`.

v0 logs keep their original files and version number. The v0 fields `model.finished.data.text`, `calls` and `continuation` are merged into `message` in v1. The final JSON of the non-interactive command keeps its original interface. Readers of older logs choose fields by the record's version; the readers for session resume and forking are planned for stage 4.

A child session's `session.started` adds `parent_session_id`, `parent_turn` and `parent_call_id`. The parent session's cumulative tokens include the usage reported by child sessions. When usage is unknown or the call was interrupted, the unreported call is still kept in the child log.

Sessions with MCP deferred loading enabled append `tool.loaded`, and the log version stays v1. After compaction, the active window records the kept definitions in `context.compacted.data.window.restored_tools`. Responses resends these definitions; Anthropic continues from the signed summary, which is kept as is. A kept tool batch can carry `loaded_tools`, the definitions added only after all its results were returned.

### Estimated cost

Each `model.finished` and submitted `context.compacted` event carries a `cost` object. The estimate uses the provider, endpoint origin, exact model, date and reported usage. A response's optional `service_tier` is recorded separately from the native usage. A manual compaction that fails before its request goes out records `request_sent: false` and contributes no charge.

| Field | Meaning |
|---|---|
| `currency` | `USD` |
| `total_usd` | Decimal string when every billable call was priced, otherwise `null` |
| `known_usd` | Decimal string containing the subtotal for priced calls |
| `priced_calls`, `unpriced_calls` | Counts of priced calls and gaps, including an unfinished attempt or child whose final cost is unavailable |
| `status` | `complete`, `partial` (some charges known) or `unknown` (no charge could be priced) |

`subagent.linked.cost` records the child's contribution once. `session.finished.cost` and the one-shot final JSON report the cumulative estimate. Resume sums the individual events, including native compaction and linked children, and ignores session and reply summaries to prevent double counting. Earlier logs without cost fields can be priced only when their timestamp, origin, model and usage match verified rates. A started generation without a completion is a gap. The optional v1 event `context.compaction_started` records the turn and trigger immediately before a compaction request. An unmatched start contributes one unpriced call on resume. The price table and its official sources are in [the pricing module](../wippen/pricing.py).

## How an interactive session continues

In an interactive session, each message starts a run on the same `Conversation`, and turn numbers continue from the previous run, so `turn` never repeats within one log. `max_turns` and `token_budget` apply per message.

The next request must start with exactly the previous request plus its response, so before it continues, the conversation must meet two conditions:

- **The final-turn prompt stays in the conversation.** When the turn limit is reached, the adapter appends the final-turn prompt to the end of the request. After the response arrives, the core places this prompt before the response as `UserMessage(kind="final_turn")`, and each of the three adapters encodes it with the role it was sent with (`system` for Anthropic, `developer` for Responses, `user` for Chat Completions).
- **Every tool call has a result.** In a tool batch, an interrupted call is recorded as `Run cancelled during tool execution.` and a call that never got its turn as `Run cancelled before execution.`; a call not run because of the budget or the turn limit is recorded as `Tool skipped: <stop reason>.`. All of these go into the conversation as error results, so that the protocol accepts the next message.

## Resuming a session

`wippen --continue`, `wippen --resume` and `/resume` rebuild the conversation from the log and then keep writing to the same log. The rebuild restores the conversation step by step, at the points where the loop changes it (`wippen/sessions.py`):

- `user.message` appends an input; the `message` of `model.finished` appends the reply, and if `allow_tools` is false for that turn, the `final_turn` prompt is added first;
- the turn's `tool.finished` records form one batch of results in the original call order, which is added at `turn.finished` together with the definitions from `tool.loaded`;
- a successful `context.compacted` replaces the current window with the checkpoint, messages and restored tool definitions in `window`;
- when both `answer` and `tokens` of `reply.finished` are `null`, the conversation goes back to how it was before that message; the same applies when the log stops partway through a message;
- `workspace.directory_added` adds the message the model was given to the conversation; one recorded before the first input waits and starts the conversation together with the first input; its directory is added back to the workspace on resume;
- the last `todo.updated` is the todo list after resume;
- the `tokens` of a `context.compacted` whose `trigger` is `user` count towards the session total, because `/compact` belongs to no run.

Resume is allowed only when the working directory, protocol, platform preset, model, stable instructions, tool definitions and final-turn prompt all match the original session; otherwise the start of the next request would change. If the last line of the log is incomplete, the record sequence numbers have a gap, or a tool call has no result, resume is refused with the reason.

Each session log holds an exclusive lock (`flock`) while it is being written, so a session has only one writer at a time. A session that another process is writing does not appear in the list, and forcing a resume raises an error. On reopening, the file length is also checked, and resume is refused if it differs from the length at read time. Child sessions (whose `session.started` has `parent_session_id`) do not appear in the list.

## Chat Completions compatibility scope

The first presets are DeepSeek and Kimi. A preset provides the official base URL, a separate credential variable and the input capabilities of verified models. The caller explicitly gives a model ID that supports streaming tool calls, and the window size. Every tool continuation during a run must have the actual usage for that turn; if the service does not report the total, the harness records `usage_unavailable` and stops dispatching pending calls. Known tokens still count towards the task total. A compatible endpoint must support `tool_choice: "none"`, so that the last turn can still carry the original tool definitions. The public Z.ai Chat Completions documentation lists only `auto`, and does not say where `stream_options` and streaming usage appear, so this batch adds only the two presets that meet the current interface; GLM will be added once its documentation covers this. The two providers report usage in different places: DeepSeek puts `usage` on the last content chunk, the one with the finish reason, and sends no separate usage chunk; Kimi sends a separate usage chunk with empty `choices`. The adapter accepts both, and each has tests. Kimi's Chat Completions parameter reference explicitly lists `tool_choice: "none"`; a last turn with tool definitions still awaits verification with a real call. Protocol documentation checked on 2026-12-01. [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [DeepSeek thinking mode continuation](https://api-docs.deepseek.com/guides/thinking_mode/) · [Kimi Chat Completions](https://platform.kimi.ai/docs/api/chat) · [Z.ai Chat Completions](https://docs.z.ai/api-reference/llm/chat-completion)

Input capabilities are declared per exact model ID. Custom endpoints and unlisted models stay unknown, and the actual endpoint decides. The table below describes the input paths of the provider APIs; reading and uploading attachments is still left to the attachment task.

| Preset | Model | Images | PDF |
|---|---|---|---|
| DeepSeek | `deepseek-flash` | JPEG, PNG, GIF, WebP. At most 8192 pixels per side, or 4096 pixels when one request contains at least 15 images | Upload for parsing first, then reference it by `file_id` |
| DeepSeek | `deepseek-v4-pro` | Listed as a text-only model in the endpoint documentation | No model file input |
| Kimi | `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `kimi-k3` | Inline images are supported. The vision documentation recommends a resolution of at most 4096×2160 but does not list it as a hard limit | Use `file-extract` to get the extracted text, then send it as text with the request |

Checked on 2026-12-01. [DeepSeek model list](https://api-docs.deepseek.com/api/list-models/) · [DeepSeek vision](https://api-docs.deepseek.com/guides/vision/) · [DeepSeek document parsing](https://api-docs.deepseek.com/guides/document_parsing/) · [Kimi model list](https://platform.kimi.ai/docs/models) · [Kimi vision](https://platform.kimi.ai/docs/guide/use-kimi-vision-model) · [Kimi file extraction](https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa)

## Verification

On 2026-12-01, the same `scores.csv` task ran against the official Anthropic and OpenAI APIs, once with plain continuation and once with continuation after manual compaction on each API. All four runs called the file read tool, produced **78.75** under the `ORCHID` constraint, and wrote v1 logs. Both compaction runs recorded the checkpoint of their own protocol.

Chat Completions is tested with a mock HTTP transport for the OpenAI SDK, covering the full file-read path, chunked arguments, prefix and reasoning continuation, usage, cancellation, malformed input and platform configuration. In addition, the real non-interactive process was started against a local HTTP server. It completed the same `scores.csv` task, and both model calls and the tool result round trip were checked. Real calls to the DeepSeek and Kimi services still await verification once their credentials are configured.
