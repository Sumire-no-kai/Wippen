# Stage 2 messages and event log

The core holds the current conversation. The adapter takes the same conversation snapshot, encodes one request for the turn, and binds token counting, compaction and generation to it. The event log appends a record of what has already happened. The interface, statistics and future resume logic can all use this record.

## Memory and session visibility

New sessions record any loaded approved memory IDs in
`session.started.data.memory_loaded` and the temporary flag in
`session.started.data.memory_temporary` when applicable. `memory_context`
records the exact loaded memory block separately so new children can inherit
their parent's saved selection without opening the memory store. On a b5
parent log the block can be read from its original system prompt when the
header is unambiguous. The recorded system prompt contains
the actual instructions that were sent. On resume, Wippen uses that prompt
and the original tool declarations verbatim. Older logs can omit the memory
fields. Editing or removing an approved item takes effect at a new start.

`memory.proposed` links a candidate ID to the source tool call's start
sequence. The approval queue and approved items live outside the log in the
user's memory database. Native model events retain their original arguments
for replay. Apply the same retention policy to those events as to other
private transcript data.

Dreaming uses a separate log with `session.started.data.memory_dream`, source
IDs and a preflight quote. Its `memory.dreamed` record contains the outcome,
source and candidate IDs, and recorded cost. Derived recall records can be
rebuilt from the source JSONL. Private archive and deletion markers live
beside the log directory entries and apply to the original session ID.
The archive command leaves the JSONL unchanged.

See the [memory design](stage-4-memory.md) and
[session lifecycle commands](trying-wippen.md#archive-or-delete-a-session).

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

The outer fields are [`version`](#log-versions-and-resume), `session_id`, `sequence`, `event`, UTC `time` and `data`. The start and end of one turn's generation are matched by `session_id` and `turn`; tool events add `call_id`. All durations are in nanoseconds.

| Event | Data and meaning | Replay effect |
|---|---|---|
| `session.started` | `task`, working directory, protocol, platform preset, model, stable instructions, tools and budget. The initial `UserMessage` is restored from `task`. In an interactive session `task` is `null`, and `interactive: true` is recorded as well. `configuration` records the settings sources, the API origin, the extension directories, and each MCP server's name, source, transport and launch eligibility. `configuration.workspace_dirs` lists configured folder paths and their sources. `configuration.shell_sandbox` records the startup shell choice. A branch start has `forked_from_session_id`, `forked_from_sequence` and `forked_input`. The last object records the selected input’s typed draft and explicitly staged media using the same fields as `user.message`. Optional `forked_unread_files` lists the source's tracked paths that have no read record at the cut, such as paths it read or wrote only after the cut. The branch treats them as unread, so the file tools require a fresh read before changing them. Optional `container_trusted` identifies the accepted runtime marker on a one-shot or inherited child start. This is audit data and conveys no authority on resume. Earlier logs used `configuration.offline_shell`. `configuration.network_allow`, when present, lists effective preapproved destinations for audit. Resume checks current settings and consent. A child records its optional deadline in `session_timeout_seconds`, its `child_depth` and whether it received file-write capability in `child_workspace_write`. `child_limits` records the configured tree bounds. Older records omit these fields. `workspace_instructions` records the initial workspace instructions. Optional `memory_loaded` lists the approved item IDs included in the saved `system` prompt. Resume reuses that prompt. Optional `memory_temporary: true` prevents cross-session memory on resume and on branches of this session. Optional `rules` maps `all` and `project` to the loaded item IDs (`ids`) and SHA-256 file digest (`digest`, null for a missing file). Resume compares the last recorded digests with the current stores and admits tools under the current restrictions. A rule-bearing start uses v6. An explicit generation effort is retained in `request_options.reasoning.effort`, `request_options.output_config.effort`, or `request_options.generation_config.thinking_level` according to the protocol. The OpenRouter benchmark route also records `request_options.thinking` and `request_options.context_management`. Replay passes the saved request options to the adapter. A child may also record inherited conversation items in `chat_rules`. `project_identity`, when present, is the resolved Git common directory or the start directory outside Git. Past-session lookup uses it to scope results. `workspace_roots` records `path`, `load_config` and `read_only` for the main directory first, then for each additional directory in order. `git_branch` records the branch checked out in the working directory, read from Git's `HEAD` file without running Git. It is absent when the directory is not on a branch, for example with a detached `HEAD` | Initialize the user task, stable request prefix and session state. In a branch restore the draft at the end of the copied prefix. Restore additional roots from `workspace_roots` before applying later `workspace.directory_added` records. |
| `user.message` | Only in interactive sessions: `turn` (the turn this message starts) and `text`. `text` is the content actually sent to the model, after `@` references and custom commands are expanded; `typed` records the original input. Historical events can omit it. Each message starts one run | Append an input and open its replay boundary. |
| `workspace.directory_added` | After a directory is added successfully mid-session, records `root` and the `message` appended to the conversation. Log replay can restore the added path and the message the model was given at the time | Append the recorded announcement unchanged. Restore the directory using the stricter of its recorded access and the current write grant. |
| `workspace.instructions_updated` (v3) | The latest AGENTS.md text is saved in `instructions`. An empty string records removal. | Append the change notice and remember which instructions were last applied. |
| `rules.changed` (v6) | The current file-scope snapshot in `rules`, the active file instruction items of each scope in `file_instructions`, the exact user message in `message`, and optionally the current conversation item list in `chat_rules`. Older records omit `file_instructions`. | Remember the digests, replace the conversation item list when supplied, and append the message at this boundary. Keep the recorded system prompt and preceding messages byte for byte. |
| `turn.started` | `turn`, `allow_tools`. Only marks entry into a turn | Set the turn number and final-turn policy. |
| `context.checked` | Counting conditions, source, effective input size, output reserve and admission result. `reserved_output_tokens` is the small allowance kept at admission; `max_output_tokens` is the output limit the request will ask for after fitting it to the input. The `source` is `estimate` for the local meter and `provider` for a preflight count. A request without a count endpoint uses the local estimate and reserves a safety margin. A media rejection while counting records `status: "error"`, elapsed time and a sanitized reason. The check alone changes no messages | Ignore for replay. |
| `context.compaction_started` | `turn`, `trigger` and `attempt`. Written before every native compaction or same-model handoff attempt. An unmatched start contributes an unknown charge on resume. | Open a possible billing attempt. |
| `context.compacted` | Trigger (`user`, `manual`, `automatic` or `overflow`), attempt, turns covered by the summary, counts before and after, usage and duration. The window can end with the unsent user input when older messages were compacted to make room. A successful response adds `window`, where `checkpoint` carries the protocol and native items and `messages` holds the remaining unified messages. Whether generation actually happened can be judged together with the later `model.started`. In an interactive session, the record that `/compact` writes has `trigger` set to `user` and also records `kept_messages`; it belongs to no run, so its `tokens` are not included in `reply.finished`. Includes optional `service_tier` and the per-call `cost` for submitted attempts. Responses compaction records `service_tier: "unknown"` when the provider supplies a non-null value that is not a string. That attempt remains unpriced. A failed attempt records `billing` as in `model.finished`. `input_tokens_after_source` says whether `input_tokens_after` is a provider count or a local estimate. A failed preflight emits no compaction call event. Readers still accept historical `request_sent: false` rows. | On success replace the active window and anchor the meter to `input_tokens_after` when present. Restore its charge and known usage. |
| `context.outputs_masked` (v5) | Before summary compaction, one batch of text-only replacements for `turn`. Each item of `masks` records zero-based `message_index` and `result_index`, the original `call_id`, and exact placeholder `text`. A result is replaced only when its saved output is present with the recorded size and digest. Counts include `messages_changed`, `input_tokens_before`, and `input_tokens_after` (local estimates). A mask does not call a model. The first record promotes the log to v5. | Apply each replacement to the indicated matching tool result, retaining its reference and other metadata. Observe the new size without changing the summary cooldown. A recovery point after a completed batch, including the one kept after a media replacement, includes the replacements. Older readers would reconstruct the wrong window. |
| `model.started` | `turn`, `attempt`, which starts at one for that turn, and `max_output_tokens`, the output limit of this request. Written before generation is requested, so the attempt can still be located if the process is interrupted | Open a possible billing attempt. |
| `context.retry` | `operation` (`token_count` or `compaction`), `turn`, next `attempt`, `error_class` and the elapsed `delay_seconds`. Written after the wait. `interrupted: true` records a partial wait that did not lead to another attempt. Older rows give the scheduled delay. | Ignore for replay. |
| `model.retry` | `turn`, the next `attempt`, classified `error_class` and elapsed `delay_seconds`. Written after the failed attempt is closed and the wait ends. `interrupted: true` records a partial wait. A run already cancelled before waiting stops without this record. Retry waits are included in the turn's model time. Older rows give the scheduled delay. | Ignore for replay. |
| `model.finished` | The attempt number, the protocol's own `stop_reason`, the core's `normalized_stop_reason`, the raw `usage`, known tokens, duration and `message`. If the stream did not complete, `message` is `null` and the visible text already received is in `partial_text`. Includes `input_tokens`, per-call `cost` and optional `service_tier`. A rejected reply has a null `message`. So does a complete reply the adapter cannot send back, such as a Responses reply with incomplete or invalid function calls; its visible text is in `partial_text`. `billing: "http_rejected"` records a zero-cost HTTP rejection before output. `billing: "unknown"` records an unpriced failure. | Append the complete reply and any preceding final-turn prompt. Restore charge and known usage. |
| `tool.started` | ID, name and arguments. | Remember the dispatched call ID for crash recovery. |
| `memory.proposed` | Optional candidate ID, proposed scope, source `tool.started` sequence, and `queued` or `duplicate` status. Candidate text lives in the private approval queue. | Audit only. Replay does not queue the proposal again. |
| `memory.dreamed` | The dreaming `status`, source session IDs, candidate IDs, `dropped_candidates` (the reply's invalid or surplus items, which were left out one by one) and the recorded cost. The status is `completed` (the reply was read and its candidates queued), `cancelled` (Wippen exited before the request was sent, so none was), `abandoned` (the user quit without waiting for the request, so its charge is unknown) or `error` (the request failed, the reply was not a final answer holding a JSON list, or a local write failed). The dream log starts with `memory_dream: true`, the quoted cost in `dream_quote`, and `dream_sources`. | Audit only. Dream logs record usage and do not open as conversations or enter recall. |
| `inbox.discarded` (v8) | Completion ID and sequence dismissed by the user. | Prevent reconciliation from recreating this notice. |
| `inbox.paused` (v8) | The interactive run was interrupted outside normal reply completion, or Ctrl+C cleared unsent text at the idle prompt while messages were waiting. Also written before a cancelled `reply.finished` in a log below v8 whose spool exists, and on reopening a log whose input was left open, such as after a closed terminal or a kill, when the session has used messaging. | Hold automatic delivery across resume, just as for a cancelled `reply.finished` at v8. A cancelled reply below v8, from a writer without an inbox, holds nothing. |
| `inbox.resumed` (v8) | The user requested `/tasks resume`. | Release the hold without resetting the wake count or usage. A direct user input also releases it. |
| `subagent.background_started` (v8) | Parent call, turn, child session, input revision, remaining deadline, write scope and unique background run ID. | Reserve a completion until delivery or dismissal. Recover unresolved runs from child journals without restarting tools. |
| `task.changed` | The lead syncs a proposal ID, task ID, expected revision, Unix time, action and details before acknowledging it. | The lead records a refused launch, writer audit holds and human reconciliation with proof here too. Replay applies the same ownership transition, preserving generations, deliveries, handoffs, late evidence, holds, human decisions and settlement. This side record leaves the conversation and tool results untouched, so it needs no version bump. A claim's details carry `input`, the user input it was made under, and the later user `messages` that the task did not have yet. Replay derives both for an older claim without `input`. It marks an older successor `incomplete`, because the log does not show which messages its brief held. A `deliver` record names the `message` that carried the report, and each message is recorded once. A report that never arrived has the evidence `unreadable`, with the reason, `text`, which holds the arguments of the call, and the `effects` that they list. A skipped call uses its owner, turn and call ID as the `message`. A batch rejected by the adapter uses the `refused_reports` identifiers below. `repeated` marks a report that changes nothing, so the revision stays the same. `superseded` marks one that never arrived and was followed by another report. A delivered steer joins the messages of every unsettled task that was assigned under its input, also between two owners, and marks accepted work stale without reopening it. A conversation rewind keeps the entire ledger, including uncertain effects. A branch ignores task events in the copied prefix. Reconcile any outstanding operation in the original session. |
| `inbox.delivered` (v8) | Recipient turn, ordered `inbox` entries, rendered text and `wake`. `wake` is true when a child that had finished its reply resumes for this mail. Each entry carries a host ID, recipient sequence, sender, kind, text and trust flag. The text of a `report` entry is JSON with the task `id`, `generation` and `evidence`. A steer also carries `target`, the journal sequence of the task it corrects (zero for a one-shot task). | Verify receipts, order and attribution, append the exact text after the paired batch and retain this boundary across an interruption. A `wake` delivery of agent notices consumes an automatic wake. |
| `conversation.rewound` (v7) | `input_sequence` points to an earlier user input. Append it after the user chooses to rewind the conversation, with or without file restoration. | Use the conversation, pending messages, last answer, context meter, draft, workspace instructions, rules, roots, todos and file read records at the selected input boundary. A path first read or written after it becomes unread, so the file tools require a fresh read before changing it. Retain cumulative usage, the turn sequence and the sticky untrusted marker. |
| `files.rewind_started` | `input_sequence` identifies the restoration target. The event's own sequence serves as the input sequence for the inverse copies and post-write digests. | No change to the model window. An undo uses the writes in this operation, even if the process stops partway through it. |
| `file.before_write` | `input_sequence`, canonical `path`, and `state`: `absent`, `copied` (with `sha256` and `size_bytes`), `too_large`, `unreadable` (a write-only file that `write_file` replaces without a copy), `session_limit`, or `archive_unavailable`. The event reaches disk before the first built-in write to the path for this input. An unsuccessful attempt can leave a copy without a matching write. A child session adds the optional `root_sequence` and `write_order` described below. | Index the pre-write state for file restoration. No change to the model window. |
| `file.written` | `input_sequence`, `path`, post-write `sha256` (null for a rewind that removes a created file), and `before_sequence` pointing to the copy record for that path. Logged immediately after a successful change and before the tool result. Subsequent writes at the same input reuse the first committed copy. A child session adds `root_sequence`, the last record of its root session's journal at that moment, and `write_order`, a count over all children of that root since its process started. Both are taken under the workspace write lease. | Advance the last agent-written hash and associate the copy with a completed write. A pre-write record without this confirmation alone does not establish that a write took place. File restoration orders a child's writes against the root's and other children's by `root_sequence`, then `write_order`. A child that ran in the foreground without these fields stands at its link. An older background child's write is only known to lie between the start and the link of the run directly under the root. The path is not restored if that leaves its first change after the chosen input or its last change in doubt. No change to the model window. |
| `tool.finished` | ID, status, result, error flag and execution time. An optional audit `failure` and `name` distinguish `policy_denied`, `user_denied`, `approval_unavailable`, `hook_denied`, `sandbox_startup_failed`, `command_timeout`, `command_failed` and `permission_denied`. `permission_denied` is a confined command that exited nonzero with an OS permission error in its output ("Operation not permitted", "Permission denied" or "Read-only file system" as whole phrases, in any case). It shows the likely sandbox refusal without naming a rule. Earlier writers recorded these commands as `command_failed`. These fields do not change the reconstructed tool result. An optional `outcome: "unknown"` marks an MCP call that may have taken effect without Wippen learning the result: it failed after its request was sent, or it was interrupted. A `recall` result uses the same tool call and result records. | Collect the result by call ID in the current batch. With `outcome: "unknown"`, add the call's tool name and canonical arguments to the session's unknown outcomes (see below). |
| `tool.repeat_failure` | `turn`, `call_id`, `name`, consecutive `failures` and the `decision` (`continue` or `stop`) made by the `source` (`user` or `unattended`). `error` names the exception type when the prompt failed; the decision is then `stop`. The record precedes the `skipped` results of the remaining calls in the batch, which a stop writes. When a settled background child reaches the limit, `call_id` and `name` are those of its launch call from an earlier turn, and a stop skips the whole next batch. | Use the original and skipped tool results already recorded in order. The decision stays in the journal and replay neither dispatches the calls nor opens the prompt again. |
| `input.tool_progress_retained` (v3) | `turn` identifies the last fully paired tool batch in an interrupted interactive input. | Restore the active window at that boundary, including any later completed compaction, and close the input with its known usage. A historical cancellation or resume without this marker keeps its original replay behavior. |
| `tool.batch_recovered` (v3) | `turn` and synthesized `results` for a batch left open by an interrupted process. Existing results stay in their original tool events. Replaying the event uses each stored result’s text and error flag. | Append the ordered tool results and close the interrupted input while retaining its usage. Each MCP call in the batch that started without a result has an unknown outcome. |
| `tool.result_replaced` (v2) | `turn`, `tool_sequence` pointing to the original `tool.finished`, and the complete corrected `result` with its call ID. Replace that result in the active batch in place. Preserve its siblings, call order and loaded tool definitions. The durable replacement is a recovery boundary even if the process stops before the retry | Replace the identified result and retain this completed batch across interruption. |
| `tool.loaded` | `turn`, and the `definitions` persisted in declaration order. Recorded only after every `tool.finished` of the same batch; on continuation, native tool declarations are appended from this position. `session.started.tools` keeps the native tool list of the first turn, and `tool_loading: "inline"` means deferred loading is enabled | Collect declarations for the batch. Messages encodes an unconsumed addition after the last contiguous new user input before the next assistant turn. The original batch and logged native messages stay unchanged. |
| `todo.updated` | The new list `items` accepted by the session todo tool. Each item has `text` and `status`. The log appends the full list each time, and an empty list means the list was cleared | Replace the restored todo list. |
| `mcp.server` | Server name, transport and status. Connection events are `starting`, `ready` and `failed`; a failed request uses `request_failed`; shutdown uses `exited` or `exit_failed` | Ignore for replay. |
| `network.connection` | Records a confined command's normalized `host`, numeric `port` and connection `outcome`, linked by `call_id`. Modern records include `by` (`preapproved`, `user`, `policy` or `broker`) and optional interactive grant `scope`. An allowed connection has one record: closing or resetting it later adds none, though expiry of its grant is still recorded as `expired`. Earlier writers could add `cancelled` or `upstream_failed` for that teardown. Records exclude URLs, proxy credentials, headers and payloads. | Ignore for replay. Live destination grants are requested again. |
| `tool.approval` | Records approval decisions for side-effecting tools and policy-restricted reads on the session writer. A call whose file, parent directory or working directory does not exist returns a tool error without this record. Contains `turn`, `call_id`, `approved` and `by`; the actor is `--yes`, `container_trusted`, `user`, or `policy` for an automatic admission or denial, or `hook` for a pre-tool veto. New records include the tool `name`, optional canonical `resource`, and `source` indicating the triggering admission decision (`hard_boundary`, `deny_rule`, `plan_mode`, `mandatory_human`, `ask_rule`, `allow_rule`, `mode_default`, `untrusted_context`, `destructive_command` or `unknown_outcome`), or `hook` when a pre-tool hook declined the call. `by` names who made the final decision. For a destructive command, `operation` names the matched command family without operands. An applicable `rule` gives its action, effect and optional resource. Interactive grants record `scope` as `once`, `session` or `remembered_session`. Older records, denials, policy decisions and `--yes` omit `scope`. `reason` is present when a user or the policy supplies a denial reason. `error` is present only when the approval prompt itself failed, by raising or by returning an invalid decision; the call is then denied by `policy`, and the error names only the exception or returned type | Ignore for replay. Session grants are requested again. |
| `hook.finished` | `turn`, `call_id`, `name`, `outcome` (`allowed` or `denied`), `elapsed_ns`, and an optional safe `failure` (`veto`, `timeout`, `process_failed`, `sandbox_startup_failed` or `sandbox_unavailable`). `sandbox_startup_failed` means the launcher failed before the hook ran. Never records the hook command, its stdin, which carries the tool arguments, or its output. | Ignore for replay. |
| `security.context_marked` (v4) | The first result that makes the context untrusted: its `call_id` and `source` (`mcp`, `shell_network`, `child`, `parent` or `recall`). Written once per session, before that call's `tool.finished`, or when a child starts from a marked parent. Promotes the log to v4 | Keep the session marked until it ends. A second marker or an unknown source raises `ResumeError`. A log without this record is marked from the first completed call that was an MCP call with no refused `tool.approval`, or that has an allowed `network.connection` with its `call_id`. |
| `subagent.linked` | The parent session records `turn`, `call_id`, `child_session_id` and the reported `tokens` (`null` if unknown). A background settlement adds `tokens_unknown: true` when part of the child's usage has no token report, such as an interrupted request or a child log that is missing on recovery. `tokens` then counts only the reported part. The `cost` object contains the child’s reported subtotal and any unknown charges. | Restore the child charge and known usage. Like `null` tokens, `tokens_unknown` leaves the current task's token balance unknown. |
| `turn.finished` | `total_ns = model_ns + tool_ns + context_ns + harness_ns`, where `context_ns = count_ns + compact_ns`. `approval_ns` is the time spent waiting for the user, at approval prompts and `ask_user` questions. It is recorded on its own and is not part of `total_ns`, so the turn's wall-clock time is `total_ns + approval_ns`. Logs written before `approval_ns` existed count that wait inside `tool_ns` and `total_ns`. A `tool.finished` that waited for the user records the wait as `approval_ns`, and its `elapsed_ns` leaves it out | Append the ordered results and loaded tool definitions of a complete batch. |
| `reply.finished` | Only in interactive sessions: the answer, stop reason and tokens of the run when the run for one message ends. If an interruption falls outside what the loop handles, `answer` and `tokens` are `null`. Replay the old rollback unless a historical tool-result replacement kept its batch. A rolled-back input still adds its known tokens to the total, as its calls add to the cost. In v2, `stop_reason: "input_refused"` and `input_disposition: "withdrawn"` identify the rejected `user.message` by `input_sequence`. Restore the prefix from before that input, retain its known token usage and offer its text as an editable draft | Close the input. Restore the known total for the reply. Apply a withdrawal or interruption when recorded. |
| `session.finished` | Final answer, stop reason and known cumulative tokens. The CLI writes it at the end of the session: non-interactive mode has only one run; in an interactive session the stop reason is `exit` and the tokens are the total for the whole session. A one-shot v2 withdrawal has the same stop reason, disposition and `input_sequence` pointing to `session.started`. Replay leaves no active task. The `cost` object summarizes the full session. | Close a one-shot input and restore its total, answer or withdrawal. An interactive exit is a summary. |
| `session.resumed` | Only when a session is resumed: `after_sequence` (the last record read at resume) and the configuration in effect for this process, with the same fields as `session.started`. The event is appended to the original log and may follow `session.finished`. | Close any prior unaudited input and carry forward known usage before reading new events. This can discard an abandoned interactive input or retain a completed tool batch across interruption. |
| `session.renamed` | `name`, the label given with `/rename`, with runs of whitespace collapsed to one space and at most 100 characters. Nothing is sent to the model | None for the conversation. The latest name labels the session in the resume list. |

A `scores.csv` session that completes normally has two `model.started`, two `model.finished` and one pair of tool records. If the run is cancelled during the model stream, the current turn keeps the text already shown, an empty complete message and `cancelled`, and the turn's unfinished calls are not dispatched. If the run is cancelled during a tool batch, calls already started are written as `interrupted` and the rest as `skipped`.

After three consecutive failures of the same call (tool name and canonical arguments) in one input, the run stops or asks. A failure is an error result from a call that ran or was rejected before it could run: an unknown tool, invalid arguments, a missing file, an error the tool raised or an MCP server reported, a command timeout or a launch failure. Automatic refusals count too: a permission rule, plan mode or a workspace boundary, a hook, or no one able to approve the call. A person's own denial does not count. A shell command that exits nonzero is an ordinary result, not a failure. Any result that is not a failure resets the count. A one-shot run then exits with status 1 and `stop_reason: "repeated_tool_failure"`. A child session stops with the same reason, also inside an interactive session, and returns it to its parent as a tool error. The partial answer, usage and paired tool results are retained. An interactive reply records the same reason when the user chooses Stop. Continue starts a fresh count within that input. A background child counts when it settles, as the outcome of its launch call: a failed or timed-out child is a failure, a completed one resets the count and a cancelled one does neither. The next tool batch counts these settlements before it dispatches anything. A successful launch and a successful `wait_agents` call leave the count unchanged.

When an adapter rejects a terminal batch or omits a call from a partial reply,
`model.finished` can carry `refused_reports`, the argument strings of all identifiable
`report_task` attempts in that batch, in order. The lead checks this list once
when the owner stops, including any complete calls also present in the partial
reply. The list adds no message to model history and never runs on replay.
Each entry is identified by the owner, the literal `refused`, the
`model.finished` record sequence and the zero-based index in this list, joined
by slashes. The Anthropic SDK stops at malformed JSON, so such a string lacks
the part from there on.

On an early stream end, a dropped connection, a read timeout or a transient stream error, `model.finished` may record `provisional_output: true`
when the adapter observed only reasoning and calls to Wippen's own tools and the loop accepted a
single recovery. The first signal retains its latency. A failed attempt keeps
its terminal usage report if one arrived before the failure. Otherwise billing
remains unknown. It has no replayable assistant message. Only a later terminal response
can supply a tool call. The optional marker is for audit only.

For stream errors, `model.finished` may carry an audit-only `stream_error`.
Its `phase` is `before_output`, `provisional`, `visible` or `other` (output
that cannot be replayed, such as a message item or a hosted tool call). `visible_text` records whether text was emitted.
`code` and `type` are allowlisted labels, `unknown` for unrecognized values
and null for absent fields. The Responses adapter includes `request_id` only
for an HTTP request ID matching `req_` followed by 32 hexadecimal digits.
The diagnostic excludes error messages, raw headers and response bodies.

On a provider transport exception, `model.finished` and any corresponding
`model.retry` can carry an optional `transport_cause`. Its `exception`
names the transport exception class, or the SDK class when the transport
class is unavailable. If the wrapped exceptions expose a recognized OS
or resolver code, `os_error` gives the platform's symbolic name, such as
`ECONNREFUSED` (or `WSAECONNREFUSED` on Windows) or `EAI_NONAME`.
For example, `{"exception":"ReadTimeout"}` identifies a read
timeout. The writer uses class names and numeric error codes only. The
field is audit data. A missing field is valid, and replay ignores it.

`protect_clear_tools` is an optional start and resume field for the existing service-side clearing option. Its presence selects a minimum clearing batch and protects the named tools and media-producing tools that the request declares. Old start records omit the field and keep the original service-side clearing rules.

`configuration` is an optional field added in v1. The API origin keeps only the scheme, host and port. The commands, arguments and full URLs in MCP definitions stay in the local configuration; `eligible` in the log means the configuration passed the launch approval gate. The effective model, budget and request options still use the existing fields.

`mcp.server` is an optional v1 event. Connection states are written after `session.started`, and `ready` also carries the negotiated protocol version and the number of tools discovered. On failure, only the classified `reason` is recorded. The stderr tail that a confined server's failed startup shows on the terminal is not. If a stdio server disconnects before the local side closes it, the event is `exit_failed` with reason `connection_closed`. Each MCP tool request still has its own tool approval and result events. MCP cleanup events are written before `session.finished`. Confined interactive stdio servers restart on a session switch or workspace scope change. Their broker events carry the `call_id` of the MCP tool call in progress, and `mcp:SERVER` during discovery or outside a call. Earlier writers used `mcp:SERVER` for all of them. An interactive grant `scope` of `once` on such a route covers one tool call, or discovery. Host-mode stdio servers can remain connected across session switches. A remote server reuses its approved route between exchanges. Connection events describe server sessions, so socket reuse and idle event streams do not produce additional records. A remote server is closed on a session switch or workspace scope change and discovered again only after destination admission. On resume, Wippen restores the saved roots before discovery. Interactive approval is requested again in the new session. If the destination was never approved, the first server event is `failed` with reason `destination_not_approved`, and no discovery request is made. When the REPL exits, the final active session records each server’s shutdown outcome before closing its log.

Resume claims the target log before discovering remote tools. If the log cannot be claimed, discovery and startup events belong only to the fresh session that opens in its place. Remote MCP JSON responses rejected before parsing can record `response_too_large` or `unsupported_response_encoding` as the `mcp.server` failure reason.

v0 logs keep their original files and version number. The v0 fields `model.finished.data.text`, `calls` and `continuation` are merged into `message` in v1. The final JSON of the non-interactive command keeps its original interface. Readers of older logs choose fields by the record's version; the readers for session resume and forking are planned for stage 4.

A child session's `session.started` adds `parent_session_id`, `parent_turn` and `parent_call_id`. Its `configuration.endpoint_origin` records the parent’s API origin for selecting the child’s rate. The parent session's cumulative tokens include the usage reported by child sessions. When usage is unknown or the call was interrupted, the unreported call is still kept in the child log.

Sessions with MCP deferred loading enabled append `tool.loaded`, and the log version stays v1. After compaction, the active window records the kept definitions in `context.compacted.data.window.restored_tools`. Responses and compatible inline Chat endpoints resend these definitions. Anthropic continues from the signed summary, which is kept as is. A kept tool batch can carry `loaded_tools`, the definitions added only after all its results were returned.

### Estimated cost

Each `model.finished` and submitted `context.compacted` event carries a `cost` object. The estimate uses the provider, official endpoint origin, exact model and reported usage with one process-stable models.dev catalog. A response's optional `service_tier` is recorded separately from the native usage. A manual compaction that fails before its request goes out records `request_sent: false` and contributes no charge.

| Field | Meaning |
|---|---|
| `currency` | `USD` |
| `total_usd` | Decimal string when every billable call was priced, otherwise `null` |
| `known_usd` | Decimal string containing the subtotal for priced calls |
| `priced_calls`, `unpriced_calls` | Counts of priced calls and gaps, including an unfinished attempt or child whose final cost is unavailable |
| `status` | `complete`, `partial` (some charges known) or `unknown` (no charge could be priced) |

The optional startup field `max_cost` is the USD limit for one task, as a decimal string. A task begins with a prompt sent at idle or an item queued with Tab; its corrections, agent mail and automatic replies share the same limit. A bounded task uses the difference between its current recorded cost and the cost when it started. On reaching the amount it ends with `cost_limit`; earlier tasks keep their charges in the session summary.

For an optional review, the child's existing `session.started.task` contains
the rendered request, brief and any corrections. The parent derives the original
text from `typed` or the queued entry. A custom command is typed as its name, so
its expanded `task` or `text` is used instead, as it is for older records
without `typed`.
Steering and automatic replies keep the same owner. The first 8,192 UTF-8 bytes
are retained up to a character boundary, with an explicit truncation marker.
Attachments are omitted and references in typed input are not expanded again.
This text grants no permissions. Replay uses the recorded child input unchanged.

The optional `cost.breakdown` on child links, session summaries, one-shot
results and Harbor's `wippen_cost` partitions charges by activity. Each
present entry has the same amount and count fields as the total. Omitted
categories have no calls. Compaction attempts belong to `compaction` even
inside a child. Interrupted or failed generation attempts, including starts
left open, belong to `failed`. Otherwise the optional `independent_review: true`
on a child start selects `review` for that run, other delegated calls use
`children`, and direct calls use `primary`. An ordinary follow-up starts a
new segment. Legacy links without a reconcilable breakdown use `children`.
A branch includes the retained prefix once. A crash can leave work outside
a parent's links. Harbor reads the linked logs themselves, including children
identified by the originating tool call. Original usage stays on each attempt.

`subagent.linked.cost` records the workload of one originating child call. A follow-up links the same `child_session_id` with a new `call_id` and only that follow-up's usage and cost. The child appends `session.resumed`, the new `user.message`, `reply.finished` and `session.finished` to its own log. `session.finished.cost` and the one-shot final JSON report the cumulative estimate. Resume sums the individual events, including native compaction and linked children, and ignores session and reply summaries to prevent double counting. Earlier logs without cost fields can use the selected catalog when their origin, model and metering are known. A generation or compaction start without a completion contributes one billing gap. Terminal views round to six decimal places. JSON and JSONL keep decimal amounts without terminal rounding.

The models.dev API and schema were checked on 2026-12-02. Wippen maps the Anthropic and Responses adapters to `anthropic` and `openai`, Gemini Interactions to `google`, and the official DeepSeek and Kimi Chat endpoints to `deepseek` and `moonshotai`. Compatible proxies, custom endpoints and unreported rates stay unpriced. The same catalog provides published context, input and output limits. [Catalog API](https://models.dev/api.json) · [Source and MIT license](https://github.com/anomalyco/models.dev) · [Schema](https://github.com/anomalyco/models.dev/blob/dev/packages/core/src/schema-v2.ts) · [Gemini usage fields](https://aistudio.google.com/api-reference/interactions-api)

Rates are USD per million tokens. The selected context tier is the largest advertised threshold strictly below total input, including cached input. Cache reads, writes and explicitly priced reasoning are charged once. The catalog does not represent DeepSeek's hourly rates, cache-write duration tiers or effective-dated Gemini price changes. Recorded costs stay unchanged across refreshes and resumes. A fresh cache or the packaged dated snapshot is used immediately. A stale cache is refreshed atomically in the background for the next invocation.

Known usage from an interrupted input is counted even when replay rolls back its messages. When a model completion carries `input_tokens`, the restored context meter can estimate continued growth from that input.

## How an interactive session continues

A child records tool decisions in its own log, including decisions answered in the primary session. For an interactive grant, `tool.approval.scope` identifies how the call was authorized. A fresh prompt records `once` for this call or `session` for this tool in the current workspace scope: the canonical path for `edit_file` and `write_file`, and the canonical arguments for other tools. Reusing a session grant records `remembered_session`. Older v1 records have no scope. Denials, policy decisions, `--yes`, and container-trusted grants omit this field.

In an interactive session, each message starts a run on the same `Conversation`.
Turn numbers continue across runs. `max_turns` applies to each run.
`token_budget` and `max_cost` apply across a [user task](messaging.md#when-does-a-task-get-a-new-budget).
All three limits default to `null`.

For a bounded interactive resume, capture session tokens and cost just before
the latest direct `user.message` or one with a `queue` entry. A `steer`, mail,
completion, `inbox.delivered` or `session.resumed` preserves this baseline.
Add usage from `context.compacted` with `trigger: "user"` to the baseline
to exclude manual compaction. Leave child settlements in the task delta,
including settlements recovered on startup. A missing usage report or an
unfinished call can leave the corresponding balance unknown. Reuse the
existing records and the limits selected for the current invocation.

The next request must start with exactly the previous request plus its response, so before it continues, the conversation must meet two conditions:

- **The final-turn prompt stays in the conversation.** When the turn limit is reached, the adapter appends the final-turn prompt to the end of the request. After the response arrives, the core places this prompt before the response as `UserMessage(kind="final_turn")`, and each adapter encodes it as it was sent (`system` for Anthropic, `developer` for Responses, `user` for Chat Completions and a `user_input` step for Gemini).
- **Every tool call has a result.** In a tool batch, an interrupted call is recorded as `Run cancelled during tool execution.` and a call that never got its turn as `Run cancelled before execution.`; a call not run because of the budget or the turn limit is recorded as `Tool skipped: <stop reason>.`. All of these go into the conversation as error results, so that the protocol accepts the next message.

A built-in file read, edit or write may include `file_version` on its `tool.finished` event. The object contains the canonical absolute `path` and `sha256`, a lowercase SHA-256 of the complete file even after a partial read. A read that finds the path absent returns an ordinary tool error and records `"sha256": null`. This observation allows a later write to create the file if it is still absent. Other tool errors leave the last observation intact. The fields stay out of provider tool results. Replay applies the latest observation for each path in that session, including operations that finished before an interruption. The path uses the filesystem spelling, with a shared spelling for ASCII case variants on an insensitive directory. Historical records without an observation keep the unread-file behavior.

The `ask_user` tool stores submitted answers as its ordinary paired text result. It writes no approval event and no grant. Time spent waiting for answers is recorded in the same `approval_ns` fields as approval prompts, so it stays out of tool execution time. Esc or Ctrl+C at a question stops the turn as at an approval prompt: the call's `tool.finished` records `status` `interrupted` with an error result that keeps the submitted answers and identifies the unanswered questions by their one-based positions and headers. A question left with no result at all, for example after a crash, is recovered with the same missing-result handling as any other pending tool call.

## Resuming a session

`wippen --continue`, `wippen --resume` and `/resume` rebuild the conversation from the log and then keep writing to the same log. The rebuild restores the conversation step by step, at the points where the loop changes it (`wippen/core/sessions.py`):

- `user.message` appends an input; the `message` of `model.finished` appends the reply, and if `allow_tools` is false for that turn, the `final_turn` prompt is added first;
- the turn's `tool.finished` records form one batch of results in the original call order, which is added at `turn.finished` together with the definitions from `tool.loaded`;
- `tool.result_replaced` applies the uniquely identified fallback to an unaccepted result. When a reply is interrupted, keep the conversation through the last recovered complete batch and include known usage recorded later in that reply;
- a terminal withdrawal marker excludes exactly the new user input from the next conversation. The original log record and referenced blobs remain available for verification. Resubmitting the typed draft uses normal expansion and slash command dispatch;
- a successful `context.compacted` replaces the current window with the checkpoint, messages and restored tool definitions in `window`;
- when both `answer` and `tokens` of `reply.finished` are `null`, the conversation goes back to how it was before that message unless a historical tool-result replacement retained a batch. An explicit v3 marker can retain newer tool progress and its known usage. Replaying historical rollback uses the same boundary at later `session.resumed` boundaries. Billing still counts the recorded calls;
- `workspace.directory_added` adds the message the model was given to the conversation; one recorded before the first input waits and starts the conversation together with the first input; its directory is added back to the workspace on resume;
- the last `todo.updated` is the todo list after resume;
- the `tokens` of a `context.compacted` whose `trigger` is `user` count towards the session total, because `/compact` belongs to no run.

Resume requires the original working directory, provider, preset and model. A recorded API origin must also match so the earlier conversation stays within the original service boundary. The original system and final-turn prompts, wire tool declarations and request-shaping options stay in effect. A new session sees newly installed tools. A handler that has since disappeared returns an unknown-tool error. New logs also record the deferred catalog as `deferred_tools`. Older logs use the names in the recorded loader description and the available schemas for those names.

When AGENTS.md changes, append its latest instructions once, after the saved history. Keep the original system prompt and preceding messages in their original order. Limits on turns and total tokens and the context policy come from the current invocation.

If a process stopped during a recorded tool batch, resume writes one `tool.batch_recovered` event. It keeps the input and the results already in the log. An unmatched start receives the error `Interrupted: this call may or may not have run. Check before repeating it.` Unresolved siblings get an error too, so the full batch can be replayed. No tool or provider request runs on resume itself. Known tokens still count if an interrupted input was rolled back. Without a one-shot summary, resume uses the complete events to recover the answer and known token count. Unknown events and additional fields are ignored. A malformed complete record or a gap in record numbers prevents resume. An unterminated final write is ignored during replay. A writer that claims the unchanged log removes it together with its first new record, usually `tool.batch_recovered`, `input.tool_progress_retained` or `session.resumed`, which records the removed length in `discarded_tail_bytes`. A writer that stops before appending leaves the bytes in place.

An MCP call that fails after its request was sent, by a timeout, a lost
connection or another transport error, is a paired `tool.finished` error
whose text says the outcome is unknown, with `outcome: "unknown"`. Replay
carries that error as written. A continuation can request a read-only
service lookup using the original operation ID when the service supports it.

Resume rebuilds the session's unknown outcomes from the log alone: results
with `outcome: "unknown"` and MCP calls that started in an interrupted
batch. Wippen keeps no MCP read-only annotations, so every MCP tool counts. A
later call with the same tool name and canonical arguments needs a person's
approval for that one invocation, whatever the mode, rule or `--yes`; with
nobody to approve, it is refused with a tool error and `source:
"unknown_outcome"` on its `tool.approval`. The set never changes the replayed
window or the next request. Logs written before the field record no unknown
outcome for a completed result.

Each session log holds an exclusive lock (`flock` on POSIX, `msvcrt.locking` on Windows) while it is being written, so a session has only one writer at a time. A session that another process is writing does not appear in the list, and forcing a resume raises an error. On reopening, the file length is also checked, and resume is refused if it differs from the length at read time. Child sessions (whose `session.started` has `parent_session_id`) do not appear in the list.

The list is read from the logs without replaying them. A row shows the latest `session.renamed` name, or else the first line of the first input. Its age is the time of the last record other than a rename. It also shows the number of inputs, the recorded cost, the `git_branch` of the latest `session.started` or `session.resumed`, and `interrupted` when that last process wrote no `session.finished`. In a branch, only records after the copied prefix count for `interrupted`. The cost includes the copied calls, as it does after resume. Calls in older logs that carry no `cost` field show as unknown in the list, though resume can still price them. Sessions in the same directory that need another provider, preset or model are shown dimmed with the route they started with, and they cannot be chosen. `--continue` and `--resume ID` select only sessions that match.

## Chat Completions compatibility scope

A complete function call with malformed JSON or invalid object arguments keeps its call ID and the original argument string in native history. Its unified arguments are `null` except for `report_task`, which keeps the string so the lead can check for uncertain effects. The tool registry rejects both forms with a paired validation error so the model can correct the call. An interrupted stream or a call without a usable identity still cannot be dispatched.

The first presets are DeepSeek and Kimi. A preset provides the official base URL, a separate credential variable and the input capabilities of verified models. The caller explicitly gives a model ID that supports streaming tool calls, and the window size. Every tool continuation during a run must have the actual usage for that turn; if the service does not report the total, the harness records `usage_unavailable` and stops dispatching pending calls. Known tokens still count towards the task total. A compatible endpoint must support `tool_choice: "none"`, so that the last turn can still carry the original tool definitions. The public Z.ai Chat Completions documentation lists only `auto`, and does not say where `stream_options` and streaming usage appear, so this batch adds only the two presets that meet the current interface; GLM will be added once its documentation covers this. The two providers report usage in different places: DeepSeek puts `usage` on the last content chunk, the one with the finish reason, and sends no separate usage chunk; Kimi sends a separate usage chunk with empty `choices`. The adapter accepts both, and each has tests. Kimi's Chat Completions parameter reference explicitly lists `tool_choice: "none"`; a last turn with tool definitions still awaits verification with a real call. Protocol documentation checked on 2026-12-01. [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [DeepSeek thinking mode continuation](https://api-docs.deepseek.com/guides/thinking_mode/) · [Kimi Chat Completions](https://platform.kimi.ai/docs/api/chat) · [Z.ai Chat Completions](https://docs.z.ai/api-reference/llm/chat-completion)

Input capabilities are declared per exact model ID. Custom endpoints and unlisted models stay unknown, and the actual endpoint decides. The table below describes the input paths of the provider APIs; reading and uploading attachments is still left to the attachment task.

| Preset | Model | Images | PDF |
|---|---|---|---|
| DeepSeek | `deepseek-flash` | JPEG, PNG, GIF, WebP. At most 8192 pixels per side, or 4096 pixels when one request contains at least 15 images | Upload for parsing first, then reference it by `file_id` |
| DeepSeek | `deepseek-v4-pro` | Listed as a text-only model in the endpoint documentation | No model file input |
| Kimi | `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `kimi-k3` | Inline images are supported. The vision documentation recommends a resolution of at most 4096×2160 but does not list it as a hard limit | Use `file-extract` to get the extracted text, then send it as text with the request |

Checked on 2026-12-01. [DeepSeek model list](https://api-docs.deepseek.com/api/list-models/) · [DeepSeek vision](https://api-docs.deepseek.com/guides/vision/) · [DeepSeek document parsing](https://api-docs.deepseek.com/guides/document_parsing/) · [Kimi model list](https://platform.kimi.ai/docs/models) · [Kimi vision](https://platform.kimi.ai/docs/guide/use-kimi-vision-model) · [Kimi file extraction](https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa)

## Gemini Interactions

`session.started.provider` and `message.native.protocol` use `gemini`. The adapter posts to the native Interactions endpoint with `store: false`. Every request includes the full ordered local history. The assistant's `native.items` contain the assembled output steps, including thought signatures, model output and function calls in their original order. Subsequent requests replay those steps verbatim and append each `function_result` with its `call_id` and the matching function `name` from the assistant message. This includes error and skipped results. Resume rebuilds this history from the same JSONL without a server-side interaction ID.

`model.finished` keeps the provider's terminal status and usage separately from the normalized stop reason. The final tool-disabled turn retains the tool declarations and sets the native tool choice to `none`. The protocol has no verified exact preflight token count or native compaction for this stateless request shape. Wippen records its local input estimate. When Gemini reports an explicitly oversized input, Wippen maps the error to `context_limit`. The exact wording of that live error still needs verification. The author observed a plain `invalid_request` code for a separate validation error. When the error code is a short identifier, `model.finished.error` includes it alongside the HTTP status or stream failure. Provider messages can echo request content, so they stay out of that diagnostic. Protocol checked on 2026-12-01. [Interactions reference](https://aistudio.google.com/api-reference/interactions-api) · [Streaming](https://aistudio.google.com/docs/streaming) · [Stateless thought steps](https://aistudio.google.com/docs/thinking#stateless-mode)

Gemini `model.finished` can include a `service_tier` string from the terminal interaction, kept separately from raw `usage`. Malformed tier values are omitted. An `incomplete` reply preserves reported usage and valid partial output. Any function step with truncated arguments is omitted and never dispatched. A provider-reported `cancelled` is recorded as a provider failure with its original status.

## Verification

On 2026-12-01, the same `scores.csv` task ran against the official Anthropic and OpenAI APIs, once with plain continuation and once with continuation after manual compaction on each API. All four runs called the file read tool, produced **78.75** under the `ORCHID` constraint, and wrote v1 logs. Both compaction runs recorded the checkpoint of their own protocol.

Chat Completions is tested with a mock HTTP transport for the OpenAI SDK, covering the full file-read path, chunked arguments, prefix and reasoning continuation, usage, cancellation, malformed input and platform configuration. In addition, the real non-interactive process was started against a local HTTP server. It completed the same `scores.csv` task, and both model calls and the tool result round trip were checked. Real calls to the DeepSeek and Kimi services still await verification once their credentials are configured.

## Attachments and content blocks

The attachment contract was approved in #21. All four adapters use the same core content blocks. The encodings are listed below. The writer stores media in a private sidecar and the reader validates both v1 and v2. Text-only sessions retain their original v1 representation.

### Log versions and resume

The following versions are minimums. Each record keeps the highest version required so far, including after compaction or resume. A simple text-only session can stay at `version: 1`. The **first committed record that references media** requires at least `version: 2`. For a non-interactive task with an initial attachment, that record is `session.started`. An interactive session can start on v1 and switch at a later `user.message` or `tool.finished`. The session ID and sequence continue across the transition. An attachment rejected before commit, or a tool result reduced entirely to text before commit, does not trigger the switch.

The first `tool.batch_recovered`, `workspace.instructions_updated` or `input.tool_progress_retained` record promotes the log to v3 because older readers would reconstruct a different conversation. Media alone requires no further promotion. New readers accept v1 through v8 and reopen at the version of the last record. A version downgrade, unknown version or missing required promotion raises `ResumeError`. The first `security.context_marked` record promotes the log to v4. It has a `call_id` and `source` (`mcp`, `shell_network`, `child`, `parent` or `recall`). A reader recreates the marked state at that boundary and keeps it for the rest of the session. Earlier versions would continue without applying its mandatory outbound checks. The first `context.outputs_masked` record promotes the log to v5, because an older reader would rebuild the window without the replacements. The first `rules.changed` promotes the log to v6. A session starting with recorded rule item IDs or conversation rules requires at least v6 so older readers cannot resume without enforcing restrictions. The first `conversation.rewound` and a branch’s `session.started` use v7 so older readers cannot continue with an abandoned window or miss a branch draft. Earlier readers check each record and fail at a version they cannot replay. [Session reader](../wippen/core/sessions.py)

The first `inbox.delivered`, `inbox.discarded`, `inbox.paused`, `inbox.resumed`, `subagent.background_started`,
`user.message` containing `inbox` or record containing `background_run_id` promotes to v8.
A delivered user correction takes its revision from the journal sequence,
separate from the inbox sequence. A steer carries a stable `target` equal to
the journal sequence of its direct or queued task (zero for one-shot input).
Accept earlier receipts without this field as historical evidence. Hold
untargeted pending steers for inspection. Reject mismatched targets on delivery.
Child starts with corrections record
`parent_input_revision` and the ordered `parent_steers` inbox sequences.
Rewind restores the instruction view alongside the model window. Delivery
receipts and settled charges remain outside that view.
A background `subagent.linked` settles that run exactly once. Its status, notice,
trust and charge are authoritative for receipt recovery. Forked history conveys
neither a live route nor authority to re-create the original notices.
A `user.message` containing `inbox` atomically starts a new input with its receipts. A trust marker
precedes delivery of marked text. Keep receipts independent of rewind. A
branch copies the retained text and starts with its own empty spool.
A new input made entirely of agent notices, or a child's `wake` delivery
made entirely of them, consumes an automatic wake. A direct input, or any
delivery that includes user input, resets the count. Other deliveries after
a paired batch leave it unchanged.

Before reopening the log or sending a model request, validate **every recorded attachment reference**, including those in interrupted inputs and history covered by compaction. Each must resolve to a regular file in the session's attachment store with the recorded byte length and SHA-256 digest. For an unknown block type, invalid path, missing file, or size or digest mismatch, raise `ResumeError` with the source event's sequence number. Once validation succeeds, rebuild the in-memory blocks from those bytes and apply the existing rules for unfinished inputs and compaction windows.

### In-memory blocks and JSON records

`UserMessage` and `ToolResult` can carry an immutable `tuple[TextBlock | ImageBlock | PdfBlock, ...]`. A text block holds `text: str`. A media block holds validated `data: bytes`, `media_type: str` and an optional display name. Read the source once when the attachment is added. Complete any resizing or conversion before committing the message, then derive `size_bytes` and SHA-256 from the final bytes. Adapters take the bytes from the conversation snapshot and encode them as base64 or a data URL as the protocol requires.

Write a block list only when it contains at least one image or PDF. Text-only content keeps its existing text-only encoding in each adapter. For mixed content, concatenate the text blocks in order with an empty separator, preserving whitespace. Media-only content has the text projection `""`. The blocks determine the recorded text. A mismatch on resume raises `ResumeError`. `Conversation.task` holds the initial text projection used for automatic compaction reminders. Manual `/compact` draws its optional reminder from user text in the active window. Neither reminder reattaches media.

Use explicit serializers for `message_record`, tool completion and compaction windows. Recursive `asdict` would copy raw bytes into the JSON record. A text block records `type: "text"` and `text`. A media block records `type` (`"image"` or `"pdf"`), `media_type`, `size_bytes`, a 64-character lowercase hexadecimal `sha256` and an optional `name`. The binary payload stays in memory and in the attachment store. Tool results retain their original call ID and `is_error`.

| Location | Block list | Text projection |
|---|---|---|
| First non-interactive task | `session.started.data.task_blocks` | `session.started.data.task` |
| Branch draft | `session.started.data.forked_input.content_blocks` | `session.started.data.forked_input.text` |
| Interactive input | `user.message.data.content_blocks` | `user.message.data.text`. The interactive `session.started.data.task` stays `null`. |
| Tool completion | `tool.finished.data.content_blocks` | `tool.finished.data.text` |
| Compaction window | `content_blocks` on the user message or on each individual tool result in `context.compacted.data.window.messages` | The corresponding message's or result's `text` |

A user message in a compaction window can look like this. Sizes and digests in both examples are illustrative.

```json
{
  "role": "user",
  "kind": "input",
  "text": "Compare the screenshot with the report.",
  "content_blocks": [
    {"type": "text", "text": "Compare the screenshot "},
    {"type": "image", "media_type": "image/png", "size_bytes": 1200, "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    {"type": "text", "text": "with the report."},
    {"type": "pdf", "media_type": "application/pdf", "size_bytes": 3800, "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
  ]
}
```

An excerpt from `tool.finished.data` shows how a tool returns a preview.

```json
{
  "call_id": "call_preview",
  "status": "completed",
  "text": "Preview of page 2",
  "is_error": false,
  "content_blocks": [
    {"type": "text", "text": "Preview of page 2"},
    {"type": "image", "media_type": "image/png", "size_bytes": 2400, "sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"}
  ]
}
```

### Capability checks and tool fallbacks

MCP image results carry base64 bytes and a declared MIME type. Wippen verifies the decoded image and keeps it in the original result order alongside text, subject to the 20 MB decode limit. The adapter sizes eligible new images before writing `tool.finished` and uses a paired error when an image cannot fit. Malformed or mismatched images become paired error text. Valid images from an MCP tool that reports an error keep the tool error flag. A supported result is archived using the same `tool.finished` content-block format and blob store as other media. Checked on 2026-12-02 against the installed SDK and the [MCP tool result specification](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#image-content).

One-shot `--image` and REPL intake apply the same sizing to each new image. The archive stores the resulting bytes. The limit checks count image blocks in the active local window, including earlier user and tool results. Base64 budgets below refer to image data. Text, PDFs, JSON framing and opaque native checkpoint contents also contribute to the provider's full request limit. The published vision limits were checked on 2026-12-02.


| Route | Documented bounds used for intake |
| --- | --- |
| Messages (verified first-party model) | 8,000 pixels per side. Above 20 images use 3,000 pixels per side as the documented safe edge. 10 MB base64 per image, 128 MB total request, up to 600 images for the verified model. [Vision limits](https://platform.claude.com/docs/en/build-with-claude/vision#request-limits) |
| Responses (verified first-party model) | 512 MB per request and 1,500 images. Patch-based families such as `gpt-6-astra` have a 30,000-patch limit per image after model- and detail-specific resizing. Sizing and patch limits for the configured `gpt-6.2-sol` are unverified. [Image input requirements](https://developers.openai.com/api/docs/guides/images-vision#image-input-requirements) |
| Gemini Interactions (verified first-party model) | 3,600 images and a conservative 20 MB budget for encoded image data pending a live check. On 2026-12-02, the vision guide gave a 20 MB inline request limit and the file-input guide gave 100 MB. The vision guide describes tiling and gives no hard pixel edge. [Vision guide](https://aistudio.google.com/docs/image-understanding#pass-image-data-inline) · [Inline size comparison](https://aistudio.google.com/docs/file-input-methods#method-comparison) |
| DeepSeek Flash Chat | 8,192 pixels per side, reduced to 4,096 at 15 images. Up to 32 MiB per inline image, 48 MiB per inline request, and 600 images. [Vision limits](https://api-docs.deepseek.com/guides/vision/#limits) |
| Kimi vision Chat | 100 MB request. The provider recommends 4,096 by 2,160 and documents no separate count limit. Wippen applies the recommendation only to new images. [Vision limits](https://platform.kimi.ai/docs/guide/use-kimi-vision-model) |

The adapters look up input capabilities by exact endpoint and model. Messages, Responses and Gemini Interactions declare inline PDF and image routes for their official default models. Gemini limits inline tool media to verified endpoint/model combinations. Chat uses the declarations in `wippen/providers/presets.py`, including separate image support for the tool role on DeepSeek Flash. An unverified endpoint or model returns `None`. In that case Wippen uses the standard protocol encoding for user input. Generic Chat tool outputs use text.

Check capabilities when the user adds an attachment. For a known text-only model such as `deepseek-v4-pro`, reject an image immediately and explain how to remove it or switch models. When a PDF has no supported direct input path, reject it the same way and suggest a model that reads PDFs. Wippen does not extract PDF text locally for now (author's decision, 2026-12-01); remote DeepSeek uploads and Kimi file extraction are deferred as well. For an unknown Chat endpoint, send the standard user image or file part. If the endpoint refuses it, explain how to remove the attachment and retry. If an adapter encounters committed media incompatible with its protocol or the model's known capabilities, it raises `ModelError` before sending.

Before writing `tool.finished` or appending the result to the conversation, replace each unsupported tool media block in place with a text block containing `[Attachment omitted: <media_type> is unsupported in tool results on this endpoint.]`, substituting the actual MIME type. Set `is_error` to true and retain the call ID, original text and supported media. If no media remains, commit the text projection as a string. The log and the conversation receive the same result. Generic Chat tool messages take text. A verified endpoint extension may also accept tool images.

DeepSeek Flash enforces an 8192-pixel maximum edge for fewer than 15 images, and 4096 for 15 or more. Wippen checks the dimensions before sending and includes earlier user and tool images when selecting the bound. New images from one tool result use the edge selected for that whole result. If admitting an image would invalidate an earlier image or a result already recorded in the same batch, the adapter can omit that new image with a paired error result and a size-limit explanation. When the remaining aggregate payload would force a new image below a 256-pixel long edge (or below its current dimensions if already smaller), the adapter reports an error in place of the image. Archived images stay byte-identical. The REPL resizes newly attached still images before recording them. One-shot `@` references use the same file-size checks before the CLI has selected a model. The one-shot adapter checks model-specific dimensions before submission. [DeepSeek vision limits](https://api-docs.deepseek.com/guides/vision/#limits)

### Withdrawing a provider-refused input

In v8, a queued user input or late steer recorded as `user.message` can
also be withdrawn on an initial context refusal. Restore the prior instruction
revision and conversation, keep the incurred usage and leave the delivery ID
consumed. An `inbox.delivered` event inside an open exchange retains that
exchange on interruption. The session picker follows these same boundaries.

Writers deliver nothing with a new input's first request, so a refusal there
withdraws only that input and pending messages stay in the spool. Replay still
accepts an `inbox.delivered` directly after `user.message` from the first v8
writer.

An `inbox.delivered` message may immediately follow the pending tool batch.
Live recovery and replay can replace a refused part in that batch while keeping
the delivery in place. The refusal must identify the exact message, call and
part. Replay checks the original tool sequence and normalized fallback. Neither
path searches older batches for a match.

On 2026-12-02, a first-party Messages HTTP 400 named the image in a leading path of the form `messages.0.content.2.image.source.base64:`, followed by the reason. Wippen resolves that path against the encoded request and requires an exact match to a tracked image. OpenAI Responses and Chat endpoints can instead identify a part through a documented image or file error code and a structured `param` path. The same rules apply at preflight and generation. Unrecognized diagnostics, including Gemini validation errors without a usable locator, remain unattributed. [Messages error shapes](https://platform.claude.com/docs/en/api/errors) · [Gemini multimodal function results](https://aistudio.google.com/docs/function-calling#multimodal)

Automatically withdraw input only when the first submission is definitively rejected because of new media, before any assistant output is accepted or any tool runs. For a sanitized but unattributed HTTP 400, 413, 415 or 422 at that point, the REPL offers to drop the new media. Accepting records the withdrawal and offers the exact text projection as a draft. Declining keeps the input. When an image in the retained conversation could have caused the rejection, the REPL offers a fresh session. It suggests handoff only when the local compaction plan would discard every possible rejected image. Timeouts, disconnections, rate limits, 5xx responses, authentication errors, context-window errors, malformed streams and unclassified errors retain the input and follow the existing error path. A refusal delivered as a normal model answer also stays in the conversation.

Before appending `user.message`, save the active conversation, pending startup messages, previous answer and visible exchange boundary. On a qualifying rejection, finish logging the failed attempt and append one terminal `reply.finished` with `input_disposition: "withdrawn"`, `input_sequence` pointing to that open `user.message`, and `stop_reason: "input_refused"`. Record the actual known usage and timing of the attempt by the usual rules. The explicit disposition distinguishes withdrawal from the existing interrupted-reply convention. The same boundary uses `stop_reason: "context_limit"` for an unaccepted input that still cannot fit after the overflow recovery attempt. Completed tool steps remain committed. After the marker is durable, restore the saved conversation (including an empty first session), pending messages and prior answer, and remove that exchange from the active transcript. Keep sequence and turn counters monotonic and retain incurred usage. Restore applies the same rollback when it reads the marker. It rejects a marker pointing to another or already closed input. A truncated run before the marker follows the existing unfinished-input recovery rule. On a one-shot refusal, exit with a failed final JSON and mark `session.finished` with the same disposition and the initial `session.started` sequence. Restore treats that task as withdrawn, with no active conversation or exchange.

The original input event, failed attempt and blob remain in the private archive. Resume validates the blob reference and excludes the withdrawn input from the next request. The editable draft uses the recorded `typed` value. Submitting it uses current reference contents and custom command templates. `draft_attachment_count` on `user.message` or one-shot `session.started` counts the trailing media blocks explicitly staged by the user, including pasted images. Writers record it, including zero, with every `typed` value. Replay puts those blocks back in the draft and expands reference media again on submission. A missing `typed` means the exact draft is unknown. The editor stays empty and the REPL displays a notice. A `typed` value without the count comes from an older writer, which cannot tell staged media from referenced media. When that input has media, the REPL restores the typed text without any attachments and says so. Neither field changes the request history.

A refused **tool result** is a different boundary. Keep the assistant call and every result in its batch. If the provider explicitly identifies newly submitted tool media as unacceptable before accepting that continuation, replace the affected block with the documented tool fallback, set `is_error`, and append `tool.result_replaced` with `turn`, `tool_sequence` naming the original `tool.finished` sequence, and `result` containing the complete normalized result (including the same call ID). Apply that record to the active batch during replay, preserving sibling results, ordering and loaded definitions. Resume must retain a durably recorded replacement and its paired calls even if the process stopped before the subsequent generation or `reply.finished`; that completed tool batch is the recovery boundary. Retry the corrected continuation without rerunning any tool. Each rejected submission and its retry have distinct audit turn numbers. A validation failure produces no model decision, so its retry keeps the same logical turn and final-turn tool policy. Each correction removes one newly submitted media part. An ambiguous error ends the run even when other media remains. Only replace a block on a definitive rejection of the first request carrying that result, with no accepted output. For an ambiguous failure or an already accepted result, retain the batch and surface the error.

Implementation tests must cover each adapter's definitive media rejection and a transient failure, first and later interactive inputs, pending messages, a one-shot refusal, and resubmission after editing the draft. Compare the next request before and after resume. Check the disposition, turn numbers, audit history, retained blob and a v2 session whose only media was withdrawn. Refuse one tool image in a batch with multiple calls and verify the replacement survives interruption and resume, preserves call pairing, and never repeats tool execution.

### Adapter encoding

Protocol references were checked on 2026-12-01. For PDF inputs on Responses and Chat, use the explicit display `name` as the filename when present. Otherwise use `attachment-<sha256>.pdf` with the full lowercase digest.

| Protocol | User message | Tool result |
|---|---|---|
| Anthropic Messages | Encode mixed blocks in order as `text`, `image` and PDF `document`. A media block's base64 `source` carries its MIME type and data. | Preserve block order in `tool_result.content` alongside `tool_use_id` and `is_error`. Place tool results before other blocks in the same user message. [Images](https://platform.claude.com/docs/en/build-with-claude/vision) · [PDFs](https://platform.claude.com/docs/en/build-with-claude/pdf-support) · [Tool results](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls) |
| OpenAI Responses | Encode mixed blocks in order as `input_text`, `input_image` with an inline data URL and explicit `detail: "auto"`, or `input_file` with a filename and data URL. | Preserve `call_id`. For text-only output, send the string from `ToolResult.as_text()`. For successful media output, put the ordered input blocks in `function_call_output.output`. For an error with media, the first block is `input_text` with its `text` set to `ToolResult.as_text()`. Append only the media blocks in their original relative order, so the text appears once. [Images](https://developers.openai.com/api/docs/guides/images-vision) · [Files](https://developers.openai.com/api/docs/guides/file-inputs) · [Tool results](https://developers.openai.com/api/docs/guides/function-calling#formatting-results) |
| Chat Completions | Use `text` and inline `image_url` parts. For a PDF on an endpoint that supports standard file input or whose capabilities are unknown, use a `file` part with `file.file_data` and `file.filename`. | The generic `tool` role carries the `ToolResult.as_text()` string and `tool_call_id`. A verified DeepSeek vision endpoint can take `text` and `image_url` parts. For an error with media, send `ToolResult.as_text()` in the first `text` part, followed only by images in their original order. [Chat schema](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) · [DeepSeek vision](https://api-docs.deepseek.com/guides/vision/) · [DeepSeek document parsing](https://api-docs.deepseek.com/guides/document_parsing/) · [Kimi file extraction](https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa) |
| Gemini Interactions | A mixed `user_input.content` contains ordered text, image and document parts. Inline images and PDFs use their MIME type and base64 data. | A mixed `function_result.result` holds ordered parts, with `name`, `call_id` and `is_error` on the step. Gemini 3.8 Flash accepts PNG, JPEG, WebP and PDF here. Text-only results keep their original string. [Interactions schema](https://aistudio.google.com/api-reference/interactions-api#Resource:FunctionResultStep) · [Gemini 3.8 Flash inputs](https://aistudio.google.com/docs/models/gemini-3.8-flash) · [Multimodal function results](https://aistudio.google.com/docs/function-calling#multimodal) |

Checked 2026-12-01. OpenAI's API reference documents `auto` as the default image detail and the installed OpenAI 3.60.0 SDK declares the field required. Wippen always encodes that value for user and tool images. The archive stores the original bytes. [Responses create reference](https://developers.openai.com/api/reference/resources/responses/methods/create)

Tool addition ordering was checked on 2026-12-07. Messages requires system
tool additions after the newest user message before an assistant reply. For
a batch followed by an input after interruption or a retained unsent input,
the encoder emits the addition after that input. A reminder alone keeps its
existing location inside the tool-result group. Replay reads the same
`tool.loaded` records and preserves earlier native assistant content.
[Claude tool and instruction changes](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/change-tools-or-instructions)

Responses places `additional_tools` in its ordered item array and replays the
item in that position. Gemini Interactions uses the request's tools and
system instruction plus paired function-result steps, with no late inline
declarations in Wippen. Chat Completions pairs tools by call ID, with no
documented Messages-style adjacency constraint in the reviewed reference.
[Responses prefix rules](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged) ·
[Gemini Interactions](https://aistudio.google.com/docs/interactions-overview) ·
[Chat Completions reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

### Compaction and old images

Local handoff summarizes the earlier prefix as text. The managed window can also replace images in the retained suffix with `{"type":"text","text":"[Image omitted from this context.]"}`. The original bytes and events stay available for replay, and ordinary continuation preserves the earlier request prefix.

Record substitutions in order in `context.compacted.data.media_replacements`. Each entry holds the `target` (`"compaction_input"` or `"window"`), the zero-based `message_index` in the **pre-compaction** active window, the zero-based `block_index` within the original message or tool result, the source image's `sha256` and the literal `replacement` block. For an image in a tool result, the replacement entry also records `call_id` to identify the result within the batch. Log input substitutions that were actually sent even if compaction failed. On failure the original window stays active. Resume only applies window placeholders from a successfully committed window.

The [old-image selector](../wippen/core/old_images.py) runs once the handoff summary exists. It estimates the new window (the summary, the retained messages and any unsent input that will follow) against the usable input budget, so history that the summary replaced does not count. A known overage selects images from the retained suffix in replay order, oldest first. It stops once the selected images cover the overage at an estimated 2,048 tokens per image, or once it runs out of eligible images. An unknown count or a count within budget keeps the retained images. The context meter counts the resulting placeholder as text and the outgoing window is sized again. Native checkpoints and their retained suffix are preserved.

- **Anthropic Messages.** Preserve any input that earlier signatures depend on, the signed summary itself and the retained suffix verbatim. After automatic post-tool compaction this includes the latest complete tool batch. For manual compaction it includes the suffix selected by the retention rule, with any kept calls, results and attached definitions intact. Today's on-demand compaction summarizes the original input. If a future implementation verifies that an image was omitted and can mark it in the new window, append the marker only at a legal position after the retained suffix. Avoid the encoding path that would fold it into a retained tool result. [On-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) · [Keeping recent turns](https://platform.claude.com/docs/en/build-with-claude/compaction-keep-recent-turns)
- **OpenAI Responses.** Continue with the entire window returned by `/responses/compact` in its original order. The endpoint may retain items from the input. Media retention still needs live verification. Append a placeholder only when the image is confirmed absent and the protocol permits appending it there. [Standalone compaction](https://developers.openai.com/api/docs/guides/compaction#standalone-compact-endpoint)
- **Chat Completions and Gemini.** Use a local handoff. If the resulting request still exceeds the input budget, report `context_limit`.

### Attachment storage and deletion

Store the final binary bytes next to the session log at `<session_id>.attachments/sha256/<sha256>`. Identical bytes share one file within the session. Create directories with mode `0700` and files, including temporary files, with mode `0600`. Write a temporary file in the same directory and publish it atomically before appending the first event that references it. Commit the conversation snapshot and send it only after both writes succeed. On resume, validate the digest syntax, construct the path from the session ID and digest, and reject symlinks in the store path or at the file. An interrupted write may leave an unreferenced file under the session's retention policy. Resume reads the archived copy even if the source file has changed or disappeared.

Omit `name` by default. File intake records a safe basename when available. Clipboard and screenshot intake use fixed display names. MCP image results omit the name. The original user text or tool arguments can still contain paths. When a parent adopts media from a subagent or MCP tool, copy those bytes into the parent's own store before recording the parent reference. Resuming the parent then requires only its own log and store.

Attachment metadata contains references to the bytes. Native signatures, encrypted reasoning and checkpoints are stored verbatim. A Responses checkpoint may retain inline media, so the JSONL itself may contain base64. Resume validates and replays one record at a time, and records the byte position at the end of that read for the writer's consistency check. A compacted window can discard historical attachments in memory while the original blobs remain available on disk. Treat the log and store as one unit of private session data for retention and migration. Deletion covers every log in the deletion plan: the session, its child and descendant logs, and the dreaming logs that quoted any of them. While holding the session's exclusive lock, after checking one at a time that no other log in the plan has a writer, it writes a visibility marker for each log, flushed to disk. Then, for each log, it removes the log's text from the derived recall index, including free pages and copies from earlier index revisions, removes the artifact directories, then deletes the JSONL. If interrupted before the JSONLs are removed, the command can retry the cleanup while the logs stay hidden. Compaction and placeholders do not delete individual blobs.

### Branch lineage

A branch writes a new private log. It copies the retained records through `forked_from_sequence - 1` under its own session ID, preserving their sequence numbers, native messages and original timestamps. Branching before a one-shot task keeps the startup settings with `task: null` and the selected draft. The selected input itself is outside the retained conversation. Later resumes can recover its draft until a new input replaces it. The branch copies media, saved outputs and file copies referenced by its retained records, and publishes the new log after its blobs. The branch replays inherited rules and context trust. Live approvals start afresh.

Copied child links remain historical. The children still belong to the source session. Choosing file restoration during branching reads the source lineage and journals the changes in the branch. In the branch’s `files.rewind_started`, optional `source_session_id` identifies the original log whose input sequence was selected.

## File copy storage

Each session owns `<log stem>.file-copies/sha256/` beside its private log. An archive must be separate from every workspace root. The store keeps exact bytes and deduplicates by digest within a session. The provisional cap is 64 MiB per session and the per-file cap is 16 MiB. An unavailable copy is recorded with a reason. A child writes to its own store. Copies have the same retention as their JSONL. Historical logs can have file version observations without any copies.

On file restoration, Wippen starts a new file operation after the user chooses a restore point. It reads the logs of the child sessions that started at or after that point. That includes background children that a crash left without a link. For each modified path the first confirmed write in scope supplies the copy. The current digest is compared to the latest recorded write, and a mismatch requires a separate decision. If the current file cannot be copied to support undo, the operation skips it. The same records cover restoring prior bytes and removing files created by the agent. Replay tracks the resulting digest without repeating the mutation.

Shell results report no file paths changed. The measurement script counts unique paths whose digest drift is observed after an executed shell command in the same input. It cannot attribute those changes to the shell with certainty or count unobserved paths.

## User context after compaction

A successful `context.compacted` window can end in a `compaction_resume` note
that includes verbatim excerpts of prior user inputs and a bounded list of
validated user quotations. Each quotation is a whole sentence, paragraph,
standalone list item, or recorded user input, compared with whitespace
collapsed. A list with governing prose is quoted with its source input. The optional
`window.constraints` field carries
that list into later compactions. The added text is already in
`window.messages`, so replay sends the recorded bytes even when the old
reader ignores the list. Historical windows without the field restore an
empty list. One-shot startup records include the original command-line input as `typed`.
Those written before 0.1.0b4 lack it. Their `task` can hold a custom
command template or referenced file content that cannot be told apart
from typed text, so they supply no excerpts or quotations. Interactive excerpts use `user.message.typed` when present. For older
records, plain input falls back to `text`. An older untyped resend matching
the preceding withdrawn text preserves that input’s recorded typed text,
or contributes no excerpt when a withdrawn startup record lacked it. The
selection ignores requests the parent model sent to a child and every input
that replay rolls back: a withdrawn input, an interrupted input whose
`reply.finished` has neither an answer nor tokens, and an input still open
when a later `session.resumed` was written. An input kept by a media
replacement or a retained tool batch still counts. The pending input is sent in its original
position after the note.

### Artifact context after compaction

Successful file writes can include an optional `file_version.operation` of
`created` or `wrote` on `tool.finished`. The digest replay is unchanged.
Historical writes without this field are listed as writes, with creation
unknown. The optional `session.started.compaction_artifacts` field enables
artifact context for a new session. Historical sessions preserve the
original behavior unless file rereads are explicitly enabled. A successful
compaction stores its bounded artifact note in
`window.messages`. The note is derived from the session's own event log. It
can also include a changed workspace instruction set and opt-in file
excerpts. Replay uses the exact note, without rebuilding the index or
rereading files. The index lives in the private session log and requires no
separate file or retention policy.

### Saved text output

A completed shell, MCP or shortened child result can carry a `saved_output` object in
`tool.finished` and when the result appears in a compacted window. Its fields
are `id` (32 lowercase hex digits), `size_bytes`, `sha256` (64 lowercase hex
digits), and `capped` (whether more output arrived than could be archived).
Replay preserves the reference in the result. It does not read or validate the
file on resume, so the bounded result and older logs still work independently.
The first untrusted-context marker continues to apply to subsequently retrieved
bytes. Text output never makes a previously marked session trusted.

The saved bytes live at `<session_id>.outputs/<id>`, using the same private
permissions and anchored paths as attachments. Wippen writes a private staging
file from the redacted text and publishes it before the tool result is logged.
The store permits at most 2 MiB per output and 64 MiB per session. An
interrupted staging file or a file published before a crash counts toward
retention. Wippen enables capture only when the state directory is explicitly
protected from shell reads and separate from the workspace roots. It refuses an
added workspace root inside the state directory, at startup or with `/add-dir`.
Native host-shell operation still relies on the user's approval.

`read_saved_output` reads only a reference written to the caller's own log,
with a bounded byte range. Page boundaries preserve intact UTF-8 characters.
If the requested length is shorter than the first character, it returns
that character to keep the next byte offset advancing. It reports a missing or damaged file as a tool
error. Partial captures contain the saved prefix. MCP media follows the
existing attachment rules. Live shell bytes pass through credential redaction
before Wippen writes them or chooses the preview. A child answer is redacted
with its configured API credential before it reaches the parent's preview
or archive. The child link and context marker retain their existing replay
effects. Concurrent child completions share the parent session's archive quota.

To delete a closed session, take its exclusive lock, delete its JSONL first,
then delete its attachment and output directories. Archiving retains both
directories alongside the log.

### Acceptance criteria for the implementation

- Verify the text-only v1 format, first media at session start or later, continued v2 writes after resume and rejection of mixed-version logs by an old reader. Check missing, size-mismatched and tampered blobs in interrupted inputs and compacted history.
- For all four adapters, test mixed input, request N+1 preserving the previous prefix, and agreement between the logged and sent result after fallback. Cover unnamed PDFs, unknown Chat endpoints, and attach-time rejection of images and PDFs on known text-only models.
- Simulate success, failure and a native compaction response that retains media. Check placeholder locations, archive retention and exact replay of signed summaries or checkpoints. Live media verification requires the author's approval.
- Check owner-only permissions and verify that a parent still resumes with its own media after the child session is deleted.

Active conversation instructions are included in the recorded compaction note inside `window.messages`, with the file instructions added since `session.started` (from the latest `file_instructions`) and the IDs of items removed since then, because the system prompt still shows the file instructions of the start. Replay uses that note unchanged. The active item list continues to come from the latest `chat_rules` snapshot.
