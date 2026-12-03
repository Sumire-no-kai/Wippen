# Stage 2 task list

Written on 2026-12-01, based on the [project plan](plan.md) (stage 2, "Tools and extension mechanisms") and the [architecture](architecture.md) as they stood then, and translated from Chinese into English the same day. Stage 1 is done; the unified core message format, the v1 event log and the Chat Completions adapter from the start of stage 2 were merged in PR #9. The interactive interface (a line-based REPL) is the responsibility of another development session and is not in this list. Below are all the other development tasks of stage 2, for the development agent to implement in order.

This list only states **what to do** and **what counts as done**. How to write the code is up to the implementer, but it must follow [`AGENTS.md`](../AGENTS.md) and the "General rules" below. Where this list and the plan conflict, the plan wins, and the PR points out the conflict.

## General rules

**Workflow for each task**

1. Before starting, read `AGENTS.md`, `docs/plan.md`, `docs/architecture.md` and `docs/session-format.md`, plus the code and tests you are going to change.
2. Open an English issue (motivation, scope, acceptance criteria) and branch from the latest `master`.
3. Implement and add tests. Tests run with `.venv/bin/python -m unittest discover -s tests`, and the task is done only when they all pass.
4. **Review your own work before opening the PR**; see "Self-review" below.
5. Open an English PR, link the issue, and describe the problem, the approach, the validation and the remaining risks. The author reviews and merges PRs; the development agent does not merge its own.
6. One PR does one task. A task that is too large can be split into several PRs merged in sequence, but do not put unrelated changes into them.

**Language**

Everything of Wippen on GitHub is in English (the author's decision on 2026-12-01, see the plan's decision record): documentation, code comments, commit messages, issues and pull requests. The documentation was translated in #50 (2026-12-01). #21 was redone in English on top of the translated `docs/session-format.md` the same day.

**Author-owned decisions.** The author supplied the tool grouping for task 3 and the `/compact` retention rule for task 15. The author approved the old-image selection rule in task 11 and assigned its implementation.

**Self-review (required for every PR)**

- Read the complete diff from start to finish, check it against this task's acceptance criteria one by one, and look for these problems:
  - correctness problems and regressions;
  - anything that breaks `AGENTS.md`, especially the rules on append-only content, the event log, `max_turns` and safety;
  - unnecessary abstractions, duplicated code, dead code and unrelated changes.
- If possible, review it again separately in a fresh session without this implementation's context, or with the review command of the tool you use.
- Fix the problems you find before opening the PR. Add a `Self-review` section to the PR description saying what you checked, what you found and fixed, and what could not be verified and why. Do not describe checks you did not run as having been run.

**Constraints that must not be broken**

- **What is sent to the model is only appended to, never modified.** The top-level system prompt, the tool list and earlier messages stay byte-for-byte the same for the whole conversation. Everything added mid-session is appended as a new message, including adding a directory, loading a skill, adding tools and changing permissions. Operations such as adding or removing tools or clearing images mid-session may only use the provider's documented ways that do not edit the prefix. Where a protocol has no such way, fall back to providing everything at once at the start of the session, and say so in the PR.
- **Every tool call has a result**, including calls that were refused, skipped or timed out.
- **The event log** starts at `version: 1` and advances only when older readers would rebuild the wrong conversation. New events or fields are added to `docs/session-format.md` first. Changing the meaning of an existing field must be confirmed by the author first; see task 2.
- **Do not guess APIs.** For protocol behaviour, SDK parameters, the MCP specification and model capabilities, check the official documentation or the installed source, and give the source and the date checked in a code comment or the documentation.
- **Do not state numbers that were not measured.**
- **Add a dependency only when the existing ones cannot do the job.** Explain the reason in the PR and pin the version.
- **Safety:** stage 2 has no sandbox or permission system yet (that is stage 3), so side-effecting tools must follow the rules in the architecture document:
  - in non-interactive mode they are refused by default, returning "not approved, not executed" to the model as an error result, and run only when `--yes` is given explicitly;
  - in interactive mode the user is asked each time. The interactive interface provides the prompt; see "Division of work with the interactive interface".
- **Do not touch secrets.** Do not commit or print `.env`; API keys are not written into the log or the context.
- **Keep the interfaces Tapedeck relies on:** a configurable base URL; non-interactive mode writes one final JSON to stdout; transcripts are plain JSON.
- **The author decides on real model calls.** Mocked tests are the default. When a real call is needed, list the commands in the PR; the author runs them, or they are run only after the author explicitly agrees.
- Do not add any AI attribution or `Co-authored-by` style lines to commit messages, PRs or code.
- Do not change the decisions in `docs/plan.md`. When the plan needs changing, write the suggestion in the PR and let the author decide. `docs/architecture.md` is kept in step with the code.

**Parts the author writes by hand**

By the author's division of work, a few core decisions are written by the author. In these places the development agent delivers a skeleton:

- a function signature with clear input and output types and a docstring, with the body left as `TODO`, raising `NotImplementedError` until the author has written it;
- a set of tests that pin down the expected behaviour;
- all the surrounding code that calls this function.

Until the author has written it, the surrounding code uses the conservative behaviour stated in each item below, so that the feature still runs. These are:

- the tool scheduling decision in task 3;
- the old-image clearing decision in task 11;
- the `/compact` boundary decision in task 15.

## Division of work with the interactive interface

Stage 2's interactive interface is a line-based REPL, not a full-screen interface. The development session responsible for it builds the interface itself:

- starting without a task argument enters a multi-turn session;
- the input box and streaming display, with Ctrl+C interrupting the current turn;
- the slash command dispatch framework, plus the most basic commands `/help`, `/new`, `/usage`, `/todo` and `/exit`. `/compact` was not done this time; see task 15;
- the prompt shown before a side-effecting tool runs;
- the completion pop-up while typing;
- one status line at the bottom showing context usage, cumulative tokens, each turn's four-part timing and the todo list. Cost is shown once there is a checked price table.
- Session resume (moved forward from stage 4 on 2026-12-01): `wippen --continue`, `wippen --resume` and `/resume` rebuild the conversation exactly from the v1 event log, and a session can only continue with its original protocol and model. It is implemented on the interactive interface side and was merged in #42; the development agent does not build it. Tasks that change the event log or the session structure must take care not to break resume.

Where this list needs the interface (`@` completion, pasting images, `/add-dir`, `/screenshot`, custom slash commands, displaying the todo list), write only the core and command-side logic and connect it through the hooks the interactive interface provides. Before starting, read the interactive interface's merged code and check whether these hooks exist:

- if they do, use them directly;
- if they are not merged yet, do the parts that do not depend on the interface first;
- if the interactive interface does not provide a hook you need, write in the issue what is missing, and the author coordinates.

Do not write a second interface.

### Interactive interface hooks

The line-based REPL was implemented in [PR #33](https://github.com/Sumire-no-kai/Wippen/pull/33) and merged on 2026-12-01 (master `65cf756`). The definitions in `wippen/repl/interaction.py` and the [interactive interface](architecture.md#interactive-interface) section of the architecture are authoritative.

- **Slash commands**: `repl.add_command(Command(name, summary, run))`.
  - The handler's signature is `run(repl, args)`;
  - a duplicate name raises an error;
  - the built-in ones are `/help`, `/new`, `/usage`, `/todo` and `/exit`;
  - `/add-dir`, `/screenshot` and custom slash commands all connect through it.
- **Completion sources**: `repl.completion_sources.append(source)`.
  - `source` implements `suggest(before_cursor) -> Iterable[Suggestion]`;
  - `Suggestion(text, replace, display, meta)` means: replace the `replace` characters before the cursor with `text`;
  - task 11's `@` file completion connects here.
- **Approval**: `repl.approve(ApprovalRequest(call_id, tool, title, subject, effect)) -> Approval`.
  - The returned `ApprovalChoice` is one of three:
    - `ALLOW_ONCE`: allow this time only;
    - `ALLOW_SESSION`: do not ask again in this session for the same tool and the same `subject`;
    - `DENY`: refuse, optionally with a reason given by the user;
  - when the user presses Esc or Ctrl+C it raises `KeyboardInterrupt`, and the turn is handled as interrupted;
  - already connected: the interactive session wires `repl.approve` to the tool registry's `approve_tool` callback, and does not ask when `--yes` is given;
  - when the user gives a reason for a denial, the registry records it in the approval event and passes it to the model in the tool result.
- **Todo list**: `repl.todos = source`.
  - `source` returns a list of `TodoItem(text, status)`;
  - `status` is one of `pending`, `in_progress` and `completed`;
  - task 5's todo list is displayed through it.
- **Pasting images**: connected once task 2 settles the attachment format.
- **Three more extension points**, added in [PR #45](https://github.com/Sumire-no-kai/Wippen/pull/45), merged on 2026-12-01; the [interactive interface](architecture.md#interactive-interface) section of the architecture is authoritative:
  - `repl.add_message(message)`: a command adds a message to the conversation; when there is no input yet, it is queued before the first input. For example, `/add-dir` uses it to tell the model about the new directory;
  - `repl.session_hooks.append(hook)`: after a session opens, `hook(repl, restored)` is called, where `restored` is the resumed session, or `None` for a new session. In-process state (the todo list, added directories) uses it to follow the current session, and must not be lost when a session is resumed;
  - `ReplSettings.prepare_input`: turns the user's input into what is actually sent, for example expanding `@` references.

PR #45 connects every merged stage 2 feature to the interactive REPL (issue #43): built-in tools, child sessions, skills, MCP, `@` references and completion, `/add-dir` and custom slash commands. From now on, a task that adds a feature needed in the REPL connects it in the same PR instead of leaving it for the interactive interface side.

**Two project-wide conventions**

- `loop.run()` now takes `conversation` plus `first_turn` instead of `task`. `RunResult` gains two fields, `conversation` and `last_turn`. `session.finished` is now written by the command line after the run ends.
- When a batch of tools is interrupted, the results of all its calls (completed, interrupted, skipped) are written into the conversation; the batch executor already returns a result for every call. Changes to the tool execution layer must keep this.

All later tasks follow these two: always call `loop.run()` with `conversation=Conversation.start(task)` and `first_turn`; every call the tool execution layer did not actually finish leaves an error result in the conversation.

**Open PRs have to be reworked onto the new master.** On 2026-12-01, #23 (tool registry), #27 (tool batch execution) and #33 (line-based REPL) were merged. Any PR opened before that which calls `run(task=...)` or changes `cli.py` has to sync with master and be updated to the conventions above before review, resolving every conflict in favour of master. At the time, the open ones were #19, #25, #30, #31 and #34–#38.

## Remaining work, in order

**Status on 2026-12-03.** Every coding task on this list is on `master`. The six batches below landed through `integration/stage-2` in #158, followed by #159 and #160 for approval prompt errors and #164 for old-image selection. The real coding trial and gap decisions below close M2.

### Completed live checks

- **A real edit with Wippen.** On macOS 27.2.1, Wippen at `3889816` used Anthropic Messages with `claude-haiku-5-5` to fix singular and plural study counts in the Personal Study Portal Framework desktop reader. The interactive session recorded three edit approvals and one command approval. All nine Node tests passed both in the session and when rerun independently, and the new regression test failed against the original code. The session recorded six model calls, 61,992 tokens and an estimated cost of $0.007606. Execution took 17.6 seconds, including 17.3 seconds of model time, with 107.5 seconds of approval wait recorded separately. The edit stayed in a local worktree. [Trial repository at `02c6cd8`](https://github.com/Sumire-no-kai/Personal-Study-Portal-Framework/tree/02c6cd800149ca3124e3750d06034dc0327325e8)
- **macOS screenshot selection (#115).** The author selected an area in the system screenshot picker started by `/screenshot`. Wippen reported `Screenshot attached to the next message.` and showed `1 attached` in the status line. This check ended at local attachment staging. [Screenshot PR](https://github.com/Sumire-no-kai/Wippen/pull/115) · [Earlier live clipboard and replay check](https://github.com/Sumire-no-kai/Wippen/pull/115#issuecomment-7336333950)
- **Gemini request size (sixth batch).** A direct stateless Interactions API check used `gemini-3.8-flash`, `store: false` and inline synthetic PNGs. The largest completed request had a serialized body of 133,499,998 bytes (112 images). At 141,999,999 bytes (119 images), the API returned HTTP 200 and usage, with terminal status `incomplete`. The provider's hard limit remains unmeasured. Wippen still applies its 20 MB budget to encoded inline images.
- **DeepSeek (#111).** The normal tool-call path passed with `deepseek-v4-pro` on 2026-12-03. A mocked regression test covers malformed-argument recovery. [Live result](https://github.com/Sumire-no-kai/Wippen/pull/111#issuecomment-7346979932)

### Gap decisions

The [M2 inventory](m2-gap-inventory.md#decisions-for-the-author) records which items are already planned, which were deferred or adopted, and the provisional adoption of wider context cleanup. The comparison was rechecked on 2026-12-02 and updated for the final old-image rule at `5979967` on 2026-12-03. The [first PyPI beta](plan.md#first-pypi-beta) opens stage 3. Its release tooling and settings form landed in [#168](https://github.com/Sumire-no-kai/Wippen/pull/168).

### Follow-up during use

- **Daily use (Task 14).** The author will use Wippen in regular work and report issues as they come up. The completed coding trial covers the real-edit milestone check. No trial period is required to close M2.
- **Deferred provider check (Task 12).** Verify Kimi's `tool_choice: "none"` when `MOONSHOT_API_KEY` is available.

The batches below are kept as the record of how the work was divided.

Updated on 2026-12-02 (night). Everything from the first two batches has merged, including task 2 (#80, #85, #87, #89), task 20 and task 21 (#98). Two developers work in parallel today, each on their own files, so their PRs do not conflict.

**The development agent**, one PR each, in this order where it matters:

1. **#94**, the fix for a second resume that restores an abandoned interactive input. It touches `wippen/core/sessions.py`, so open it first.
2. **Task 23**, then **task 31** items 1 to 3 and item 4's second bullet (broken Chat tool arguments). Tasks 23 and 31 both touch `wippen/tools/file_tools.py`, so task 23 goes first. Task 31's first bullet of item 4 (output limits per model) waits for task 24.
3. **Task 30.**
4. **Task 11**, except the `--image` flag, which changes `wippen/cli.py` and waits for task 27, and the old-image clearing, which waits for task 25. That leaves `@` references to images and PDFs, adding attachments in the REPL (pasting, dragging, a path), `/screenshot` on macOS, size checks and automatic shrinking, and the explicit choice after an unattributed refusal.
5. **Task 19**, image results from MCP tools.

**Second batch for the development agent (2026-12-02):**

6. **Run the pending live checks** listed in #111, #115 and #117 (real model calls, the system screenshot and the clipboard) on the author's machine, and post the results on each PR.
7. **The core chain, one at a time in this order: task 27 → 22 → 24 → 25 → 26.** Each starts after the previous one merges, because they change the same core files. Task 25's summary prompt goes to the author for approval in its PR.
8. **Task 32, prices and model limits from an online catalog**, after #113 merges (it replaces the Gemini prices of issue #71).
9. **Stage 3 research, docs only**: how Codex, OpenCode and Claude Code implement sandboxing (macOS Seatbelt, Linux bubblewrap or Landlock), permission rules and modes, hooks, and the environment passed to commands, each claim with a commit SHA or a dated documentation link. Write it as `docs/stage-3-research.md` for the author's stage 3 decisions; it decides nothing. Start from the stage 3 items in [stage-3-6-candidates.md](stage-3-6-candidates.md) and verify them.

**Third batch for the development agent (2026-12-02, afternoon).** To avoid waiting on merges, each task branches from the PR it depends on and states its base in the description; the main development session reviews the whole stack at the end and merges it from the bottom up.

10. **Address the open reviews first**: #103 (keep task 5's history note, comment the file-type checks), #105 (the doubled byte order mark and the `edit_file` description), #109 (cut on UTF-8 character boundaries, the trial guide).
11. **The rest of the core chain, stacked**: task 22 on #122, task 24 on task 22, task 25 on task 24, task 26 on task 25.
12. **Task 32** (prices from models.dev) from `master`, which now has #113.
13. **Then, stacked where they touch the same files**: task 28 and task 29 (on #122), the optional cost limit from task 18, task 31's output limits (on tasks 24 and 32), and task 11's `--image` flag (on #122) and old-image clearing skeleton (on task 25; the author writes the decision function).

**Fourth batch for the development agent (2026-12-02, evening).** Every coding task on this list is now in an open PR (#103 to #146). This batch checks that work and prepares the author's stage 3 decisions. It starts no stage 3 code: stage 3 begins with those decisions.

14. **Check the whole stack together.**
    - In a local integration branch that you do not push, merge every open PR, the bottom of each stack first, and run `.venv/bin/python -m unittest discover -s tests` and the offline commands in [trying-wippen.md](trying-wippen.md).
    - Fix a failure or a wrong behaviour in the PR that introduced it: push a new commit to that branch, then merge that branch into each PR stacked on it. No rebase and no force push.
    - Leave conflicts between PRs that do not stack on each other (for example #136, #138 and #144, all on #122) for the main session to resolve when merging. Comment on the later PR with each conflicting file and the resolution you suggest.
    - Comment on each PR you changed with what changed and why.
15. **Live checks for the new PRs**, on the author's machine with the keys already set (Anthropic, OpenAI, Gemini). Post the commands and results on each PR:
    - resuming after an interrupted tool batch (#126);
    - automatic compaction in a long session, and resuming after it (#130);
    - catalog prices against a hand calculation for `claude-haiku-5-5` and `gpt-6.2-sol` (#134);
    - the cost limit stopping a message (#140);
    - `--image` on the Messages, Responses and Gemini routes (#144);
    - workspace folders after `/resume` (#136).
    Retries (#132) stay covered by the fake-adapter tests. Never print `.env`.
16. **Stage 3 sandbox experiments on macOS, docs only**: a new `docs/stage-3-experiments.md`, stacked on #123. On this Mac, using `sandbox-exec` with a Seatbelt profile written for the experiment, check:
    - whether a command can write only inside the working directories and the temporary directory;
    - whether a decoy secret directory is unreadable. Create a fake `.ssh` under a temporary home; never touch the real `~/.ssh`, `.env` or the keychain;
    - whether network access can be cut off entirely, or allowed only to one localhost port standing in for a proxy, and what Seatbelt cannot express (allowing by domain name);
    - whether everyday commands still work inside: `git status` and `git commit` in a temporary repository, `python -m unittest`, `rg`;
    - how much time `sandbox-exec` adds per command (the median of 20 runs of `true`, with and without it).

    Record the macOS version, the date, the exact profiles, the commands and the outputs, and mark what was measured and what is inferred. Compare the profile with Codex's Seatbelt policy at the commit used in #123. The document decides nothing; the author's stage 3 decisions draw on it. Linux bubblewrap is out of scope on this machine.

**Fifth batch for the development agent (2026-12-02, night): fixes from the review of the whole stack.** The main session merged every open PR into the branch `integration/stage-2`, resolved the conflicts, fixed the smaller findings (edit and shell edge cases, catalog refresh, cost limit with retries, shared child allowances) and ran the live checks. The author's decisions of 2026-12-02 are in the [decision record](plan.md#decision-record). Do four PRs **into `integration/stage-2`**, stacked in this order (17 on `integration/stage-2`, 18 on 17, and so on). `integration/stage-2` merges into `master` after them. Each PR lists the findings it fixes, with a regression test for each bug.

17. **Event log v3** (`core/sessions.py`, `core/events.py`, the docs):
    - Fold `input.tool_progress_retained` into v3 and remove v4.
    - Logs without the new events must replay exactly as `master` (e5688c7) replays them. Two known differences: a one-shot log with `tool.result_replaced` and a final reply but no `session.finished`, where master drops that reply; and an interactive log whose compaction follows a replacement, where master does not move the old recovery point. When the new rule would decide differently, write a v3 marker. Add regression tests built from logs that master's code wrote.
    - Replaying `tool.batch_recovered` takes `text` and `is_error` from the record. Validate only the call IDs, their order, and that recorded results are not overwritten, so changing a message's wording later cannot break old logs.
    - A one-shot log cut after `model.finished` with calls but before any `tool.started` gets the same recovery as the interactive case.
    - Overflow errors keep the operation and HTTP status in the logged message (without the provider's text).
    - Docs: `session-format.md` (v3 tags on the new rows, the `workspace_instructions` field, the rollback and token wording for `reply.finished`), `architecture.md` (the "may have run" wording, "Stage 2 logs use `version: 1`"), and the "stays at version 1" line in this file.
18. **Context, compaction, retries and the output limit** (`core/compaction.py`, `core/loop.py`, `core/context.py`, the adapters, `cli.py`):
    - The handoff request must not carry the last-turn note. Disable tools for it without the final-turn prompt.
    - Chat Completions sends `conversation.restored_tools` after a handoff, so tools loaded inline (Kimi) stay declared.
    - Automatic compaction between tool steps behaves the same on every adapter: its reminder names the latest input, not `conversation.task`.
    - Before planning, drop a trailing `compaction_resume` reminder from the window, so a second compaction on the same input does not read the first reminder as a request. Do not change `plan_manual_compaction`; it is the author's.
    - Automatic compaction does not run again until the estimate has grown by at least 10% of usable input since the last compaction. A window that compaction cannot bring under the threshold must not pay for a handoff on every step.
    - The hard input limit blocks only native compaction, not the size-capped handoff.
    - Restoring the context meter also uses `context.compacted.input_tokens_after`.
    - Retries: cap `Retry-After` at 120 seconds and fail at once when a server asks for longer. Treat overload, rate-limit and server errors that arrive inside a stream before any output (Anthropic's `overloaded_error`, Responses and Gemini stream errors) as retryable. Retry compaction and counting requests with the same policy.
    - Billing (author's decision): an attempt rejected with an HTTP error before any output is recorded as not billed and priced at zero. Timeouts and broken connections stay unknown. Record which case applies in `model.finished` and document its replay effect.
    - Output limit (author's decision): replace #142's whole-limit reservation with OpenCode's rule. Ask for the catalog's output limit (at most 256k; 32k when unknown), narrowed to the room left after the input estimate with a safety margin, never below 1,024. Admission and compaction reserve a small fixed allowance. Propose it in the PR with OpenCode's value at 43a85e8. `--max-output-tokens` stays a hard cap. Document how a large output allowance widens the overshoot under `--max-cost`.
    - Docs: the `session-format.md` rows for `context.compacted` (triggers, a window that ends with the unsent input, no more `request_sent: false`) and `model.finished` (`input_tokens`, a rejected reply), the retry policy in `architecture.md`, and the task 25 and 26 items marked done.
19. **Sessions, folders and child limits** (`cli.py`, `core/sessions.py`, `config.py`, `tools/subagents.py`):
    - `--resume <id>` uses the saved provider, preset and model unless the command line sets them. When a setting really differs, the error names it.
    - A configured folder that no longer exists is skipped with a warning that names it, instead of stopping Wippen.
    - When a session ID prefix matches in several directories, prefer the unique match in the current one.
    - `--allow-project-folder` resolves paths like `--add-dir`, and naming a folder that the project configuration does not declare is an error, like `--allow-project-mcp`. A deleted saved working directory gets its own message.
    - `--child-max-turns` must be at least 1. Add a test that limits from flags and configuration reach the child.
    - Docs: `session-format.md` (resume restores additional roots from `workspace_roots`, the child's `session_timeout_seconds`), the configuration key lists in `trying-wippen.md` and `README.md`, `config.log_data` recording `workspace_dirs` and their sources, and the task 28 and 29 items marked done.
20. **Attachments and the old-image hook** (`tools/attachments.py`, `repl/attachments.py`, `repl/session.py`, `providers/media.py`, `tools/mcp_tools.py`, `core/old_images.py`):
    - A multi-picture JPEG (Pillow reports `MPO`) is sent as `image/jpeg`. An unknown format raises `ModelError`, never `KeyError`.
    - A message made only of `@` references is not parsed as a bare path.
    - Ctrl+V without a clipboard image does nothing. Do not turn on quoted insert. A missing clipboard backend (`NotImplementedError`) gives a plain message.
    - Declare each provider's documented image limits (size, pixel edge, and the many-images rule) with a dated source, and shrink new images at intake. New MCP tool images go through the same shrinking before they are committed, or are replaced by a paired size-limit error. A committed image that the provider rejects must not make every later request fail.
    - Make the code or `session-format.md` agree on when `name` is recorded. Use `image_edge_limit()` in the Chat adapter. Recompress oversized clipboard images as files are.
    - Docs: MCP image results in `trying-wippen.md`, one-shot resizing in `session-format.md` and `trying-wippen.md`.
    - `--image` failures exit like a failed `@` image reference (the `input_refused` JSON and exit 1), and the error for a non-image file does not mention PDF.
    - Old images (#146): refuse whenever the input is over the limit (`before > allowed_input`), not only for the overflow trigger. Rework the skeleton before the author writes the rule: pass the cut point and the current token count, describe which positions take effect and that an empty tuple clears nothing, reject positions that would have no effect, and add skipped tests for the intended rule. `input_error` prefers the image-specific message. Use `replace(...)` for tool results so block indexes stay put. The refusal suggests `/compact` or `/new`.

The main session runs the live checks for these PRs and merges `integration/stage-2` into `master` after them.

**Sixth batch for the development agent (2026-12-02, late night): follow-ups from the fifth batch.** #150 to #153 are merged into `integration/stage-2`, and the main session counted rolled-back billed tokens in every log version (0e233e7). Live checks passed on 2026-12-02: interrupted-batch recovery after a killed one-shot run, resume by ID with the saved route and the mismatch errors, automatic compaction on Anthropic and Gemini with `--continue`, `--image` and MCP tool images on Anthropic, OpenAI and Gemini, and an Anthropic image shrunk from 9,000 to 8,000 px. Do two PRs **into `integration/stage-2`**, 22 stacked on 21.

21. **Attachment follow-ups** (`tools/attachments.py`, `providers/media.py`, the adapters, `core/compaction.py`, `repl/attachments.py`):
    - A multi-picture JPEG that needs resizing is refused as "animated". Treat `MPO` as a still image: resize its first frame and save it as JPEG.
    - Restore the condition that an image lies before the cut when refusing for old images; widen only the trigger. Images in the kept suffix stay verbatim, so a window whose images are all kept can still be compacted. A refused `/compact` must not tell the user to use `/compact`.
    - Malformed EXIF can raise `struct.error` or `TypeError` from `ImageOps.exif_transpose`. Turn it into a `ModelError` or skip the transpose, so a tool that already ran always gets its `tool.finished`.
    - Anthropic names the rejected part. A live request on 2026-12-02 returned HTTP 400 with `messages.0.content.2.image.source.base64: image exceeds 10 MB maximum: 14420208 bytes > 10485760 bytes`. Attribute Anthropic media rejections from this path, as the OpenAI adapters do, and document the format with that date. Where a rejection still cannot be attributed (Gemini), the error names only what will help: `/new`, and `/compact` only when the handoff would drop that image. One-shot errors do not name REPL commands.
    - Gemini's image page gives a 20 MB request limit for inline data and the file-input page gives 100 MB. Use 20 MB until a live check settles it, and record both pages with the date in `session-format.md`.
    - Choose the image edge for a whole new tool result before admitting any of its images, as user intake does, so images past the many-image threshold are not turned into errors.
    - When the request's remaining byte budget would shrink a new image below a useful size, give a paired error instead of a thumbnail. Propose the minimum in the PR.
    - Declare OpenAI's per-image patch limit where its guide states it for the model family, or mark it as unverified for the configured model.
    - Any token that starts with `@` means the message is not a list of bare paths (`a.png @b.png`).
    - `trying-wippen.md` should not say every attachment fits every endpoint limit; PDFs and request totals are not checked against endpoint limits.
    - The skipped old-image tests must fail for a body that returns `()` while images have to be cleared to fit.
22. **The approval prompt must not read type-ahead** (`repl/session.py`, `_choose`). In a live check on 2026-12-02, text typed while the model was working went to the single-key approval prompt: the `s` in "What was…" allowed a shell command for the whole session, and the rest of the line became the next message without its first word. Discard input typed before the prompt appeared (prompt_toolkit's type-ahead buffer and the terminal's pending input), then read the key, and say that typed text was discarded. Check how Codex handles this at a pinned commit and cite it. Add a test where pre-typed text containing `y` or `s` does not approve.

**The author** runs the two remaining live checks when convenient: #111 needs `DEEPSEEK_API_KEY`, and #115 needs one successful screenshot selection.

**The main development session** reviews everything at the end of the batch and merges in dependency order, resolving conflicts.

**Later**: task 14's final pass at M2.

Tasks 22 to 30 come from the author's architecture review on 2026-12-01; the target design and the comparison with Codex and OpenCode are in [Decisions from the 2026-12-01 architecture review](architecture.md#decisions-from-the-2026-12-01-architecture-review), and the principles are in `AGENTS.md`. Tasks 27, 22, 24 and 25 change the same core files, so do them one at a time in that order.

Real model calls wait for the author, as the general rules say: list the commands in the PR. `MOONSHOT_API_KEY` is not set on the author's machine yet; `DEEPSEEK_API_KEY` was set for #111's check on 2026-12-03. M2's daily use is done by the author.

## Tasks

Dependencies are stated in each task. Tasks without dependencies between them can be reordered.

### Task 1: Capability registry and tool execution layer

Replace `_execute` in `wippen/core/loop.py`, which only knows `read_file`, with a registry and an execution layer. The later built-in tools, MCP, skills and subagents all connect here.

- Each capability registers: a name, a description for the model, a JSON Schema for its parameters, its source (built-in, MCP, skill, subagent), and whether it is read-only or side-effecting.
- The execution layer validates the actual arguments against the schema. When validation fails, the reason is returned to the model as an error result.
- Unknown tools, bad arguments and exceptions during execution all become error results carrying the call ID, without crashing the process.
- The results of a batch of tool calls are returned in the order the model requested them.
- Side-effecting tools go through an "approval" step:
  - in non-interactive mode they are refused by default and allowed only with `--yes`;
  - in interactive mode the interactive interface's prompt hook is called.
- Each approval outcome (approved or refused, and who decided: `--yes` or the user) is recorded in `tool.finished`, or in a new event described in `session-format.md`.
- Tool definitions have a fixed order, so the same set of tools always encodes to the same request.

**Acceptance**
- The existing `read_file` behaviour and tests are unchanged.
- New tests cover: an unknown tool, arguments that do not match the schema, an exception during execution, a side-effecting tool refused in non-interactive mode, allowing it with `--yes`, and result order.

### Task 2: Extend the unified message format with attachments and content blocks (propose first, implement after the author confirms)

Attachments (task 11) need `UserMessage` to carry images and PDFs, and the results of subagents (task 9) and MCP (task 6) may carry images too. This changes the message format the author approved, so it is done in two steps:

1. **First open a separate PR that changes only `docs/session-format.md`**, proposing a design that states:
   - how `UserMessage` and tool results represent several content blocks (text, image, PDF);
   - where the raw bytes of attachments are stored. The event log must be able to rebuild the original request during replay, so it cannot store only a path whose content may have changed. One option is to store them next to the log by content hash, with the log recording only the hash, type and size;
   - how it stays compatible with existing v1 logs: only new optional fields, or a move to `version: 2`;
   - how each of the three adapters encodes it, with links to the official documentation and the dates checked.
2. Once the author confirms the design, implement the message types, log reading and writing, and the encoding in all three adapters.

**Acceptance**
- The proposal PR is merged only after the author confirms it.
- In the implementation PR, all three adapters have tests checking that requests with images are encoded correctly and that the start of request N+1 matches request N.

### Task 3: Tool scheduling: read-only in parallel, side-effecting serially

The architecture requires:

- consecutive read-only calls may run in parallel;
- a write waits for the earlier reads to finish before starting; reads after a write wait for the write to finish;
- results are returned in the original order.

**The author writes** the scheduling decision by hand. The function takes this batch of calls and whether each one is read-only, and returns an execution plan divided into groups. The development agent is responsible for:

- the function skeleton and tests, covering at least all reads, all writes, interleaved reads and writes, a single call, and an empty batch;
- the execution layer running the plan concurrently, using threads, without introducing a new concurrency framework;
- timing in parallel: tool time is the union of the intervals, as described under measuring a turn's time in [How the event log supports replay and evaluation](architecture.md#how-the-event-log-supports-replay-and-evaluation);
- a single log writer: concurrent tools write the log through the session, never on their own;
- on Ctrl+C, calls already started are recorded as `interrupted` and calls not yet started as `skipped`.

Until the author has written it, the execution layer runs calls one at a time, which is the current behaviour.

**Progress:** the execution layer was merged in #27. [Issue #44](https://github.com/Sumire-no-kai/Wippen/issues/44), where time spent waiting for the user's approval in interactive mode was counted as tool time, was fixed in #51 (2026-12-01): `turn.finished` now records the wait on its own as `approval_ns`, outside the four parts and outside `total_ns` (author's decision, see the plan's decision record). The scheduling decision is written ([issue #39](https://github.com/Sumire-no-kai/Wippen/issues/39), closed on 2026-12-01) and its contract tests now run and pass, so consecutive read-only calls run in parallel.

**Depends on**: task 1.

### Task 4: Multiple working directories

- Added at start-up with `--add-dir <path>`, which can be given several times. Mid-session they are added with `/add-dir`, whose command side is implemented here and whose interface side connects to the interactive interface.
- All file and search tools work from the directory list:
  - path resolution, out-of-bounds checks and `.env` protection apply to every directory;
  - after resolving symbolic links, the target must still fall inside one of the listed directories.
- Added directories get file access only by default, without loading their `AGENTS.md`, skills and configuration. They are loaded only with an explicit `--load-dir-config` (the name is open for discussion; propose it in the PR).
- When a directory is added mid-session, append a message telling the model the new directory's path and permissions, without changing the system prompt or tool definitions. The log records the addition.
- "Each added directory can be set read-only on its own" and "adding a directory triggers a hook" belong to stage 3 and are not done here, but the data structures leave room for a read-only flag.

**Depends on**: task 1.

### Task 5: Built-in tools and the todo list

Every tool gives the model a clear description and, on error, returns information the model can act on to correct itself.

- **Read file**: building on the existing `read_file`:
  - supports multiple directories;
  - supports reading a range of lines;
  - PDF reading is connected in task 11.
- **Edit file**: exact replacement.
  - The text to be replaced must appear exactly once in the file; zero or several occurrences return an error explaining which;
  - following Claude Code: the file must have been read earlier in this session; if it was changed externally after being read, the edit is refused and the model is told to read it again. *Superseded on 2026-12-01: task 23 removes this rule.*
  - It is a side-effecting tool.
- **Write file**: create a new file or overwrite one entirely.
  - Writes are atomic: write a temporary file, then rename it;
  - it is a side-effecting tool.
- **Search**: by file name (glob) and by content (regular expression).
  - Files in `.gitignore` are skipped by default, and so is the `.git` directory;
  - results have a count limit; beyond it, say how many more there are and how to narrow the search;
  - it is a read-only tool.
- **Run command**: run one shell command in the working directory.
  - It has a timeout; oversized output is truncated, saying which part was left out; the exit code is returned;
  - every provider's API key variable is removed from the child process's environment;
  - it is a side-effecting tool. Stage 2 has no sandbox, and the README must say so.
- **Todo list**: the model uses it to write down and update the plan and progress of a multi-step task.
  - The list is stored in the session, and every update is recorded in the log;
  - it is displayed in the interactive interface's status line and by `/todo`; in non-interactive mode the final JSON includes the last list (a new field, without changing existing ones).

Every tool with large output truncates it before it is first sent to the model, saying how to read on.

**Acceptance**
- Every tool has tests covering both normal use and errors.
- With `--fake` or a mocked adapter, the chain "search → read → edit → run the tests" runs end to end.
- The README is updated with how to run it.

**Depends on**: tasks 1 and 4.

### Task 6: Layered configuration

- Configuration has three layers: user level (in the user's home directory), project level (in the project), and command-line arguments. Precedence is command line > project > user > defaults.
- Propose the file format and exact locations in the PR, saying which harnesses you looked at and why you chose this. Note: the project requires Python ≥ 3.10, and the standard library's `tomllib` only exists from 3.11.
- What can be configured: the default protocol, preset and model, base URL, budgets and turn limits, context management parameters, MCP servers, and the directories for skills and slash commands.
- **Secrets cannot be written into configuration files**; they are read only from environment variables and `.env`.
- Project-level configuration may come from someone else's repository, so:
  - MCP servers defined in project-level configuration need the user's consent before they first start: asked in interactive mode, and allowed only with an explicit argument in non-interactive mode;
  - when project-level configuration changes the base URL, say so clearly on stderr at start-up.
- The log's `session.started` records the effective configuration, excluding secrets.

**Depends on**: nothing; it can run in parallel with task 1.

### Task 7: Deferred loading of tool definitions

When there are many capabilities, give the model only the names and one-line descriptions at start-up, and load the full definitions when they are used.

- First check the official documentation of the three protocols for a way to add tool definitions mid-session without editing the prefix, and write the conclusions and links into `docs/architecture.md`.
- For protocols that have such a way, implement it as documented. For those that do not, fall back to providing all definitions at once at the start of the session. Never modify a tool list that has already been sent for the sake of deferred loading.
- There are few built-in tools, so they can always be loaded in full; deferred loading is mainly for MCP tools.

**Acceptance**
- Tests check that the start of request N+1 matches request N before and after new tool definitions are loaded.

**Depends on**: tasks 1 and 8.

### Task 8: MCP client

- Supports both the stdio and the Streamable HTTP transports.
- First evaluate whether to use the official MCP Python SDK, explain the reason in the PR and pin the version; implement against the MCP specification version current at the time, stating the version and the date checked.
- MCP tools enter the same registry, with names prefixed by the server to avoid collisions. Hints such as "read-only" declared by a server cannot be relied on for safety: MCP tools are always treated as side-effecting, go through approval, and do not run in parallel.
- Server start-up, timeouts, crashes and exits all produce clear error messages and are recorded in the log. One server failing does not affect other servers or the session itself.
- When an MCP tool returns an image, it is passed to the model in task 2's format.
- Servers are read from configuration (task 6), and project-level servers follow task 6's consent rule.

**Acceptance**
- A tiny stdio test server in the repository and a local HTTP test server each complete one tool call.
- Two failures are also covered: a server crash and a call timeout.

**Depends on**: tasks 1 and 6. Image results depend on task 2.

### Task 9: Read-only subagents

- The main agent sends out a subagent with one tool call, giving it a task description.
- The subagent is an independent session with its own event log:
  - its log records the parent session ID and the ID of the call that sent it out;
  - the parent session's log also records the child session ID.
- The subagent has only read-only tools (read file, search); it cannot run commands, write files, call MCP, or send out further subagents.
- The subagent uses the same protocol and model as the main agent, has its own turn and token limits, and counts towards the main session's total cost.
- Several can be sent out at once, with a limit on how many run at the same time. The PR states that this default is provisional; the final value is decided in stage 3 as the plan says.
- The subagent's final answer is returned to the main agent as a tool result. When the subagent fails, times out or is cancelled, an error result explaining why is returned.
- When Ctrl+C is pressed in the main session, running subagents are cancelled with it.

**Depends on**: tasks 1 and 3.

### Task 10: Skills and custom slash commands

**Skills**
- The format follows the public Agent Skills specification: one `SKILL.md` per directory, starting with frontmatter that has `name` and `description`. First check the specification itself, stating the source and the date checked.
- Three-level loading on demand:
  1. at start-up, the model is told only each skill's name and description;
  2. when the model decides to use a skill, the body of its `SKILL.md` is loaded;
  3. other files the body refers to are read by the model with the read-file tool as needed.
- The body is loaded by appending a message or a tool result, without modifying the system prompt.
- Skills directories exist at user level and project level, with locations proposed in the PR and consistent with task 6. Skills in added directories are not loaded by default (see task 4).

**Custom slash commands**
- Each Markdown file in the user-level and project-level directories is one command. Arguments replace `$ARGUMENTS`, following Claude Code.
- The command side is implemented here; the interface side connects to the interactive interface.

**Depends on**: tasks 1 and 6.

### Task 11: `@` references, attachments, screenshots

Implemented as in the plan's "Attachments and file references" section, with the principle of not fighting the user.

**`@` references**
- A fuzzy file search function for the interactive interface to use, skipping files in `.gitignore` by default.
- A text file of at most 256 KB goes straight into the conversation, preceded by its path; a larger one is included only by path.
- A referenced directory includes only a one-level file list.
- `@path#20-45` references only some lines.
- `@` is also resolved in the task text in non-interactive mode.

**Attachments**
- Supported types: PNG, JPEG, GIF, WebP and PDF.
- Ways to add one: pasting, dragging in a file or pasting a path (the interface side connects to the interactive interface), `@` references, and `--image` in non-interactive mode (can be given several times).
- Each attachment is limited to 20 MB.
- Images that are too large are shrunk and recompressed automatically. Size limits follow each provider's official documentation and live in the adapter or preset, not hard-coded in the core.
- Each adapter and preset declares which inputs its models accept. **Check at the moment the attachment is added**, and when it is not supported, say so in plain words, for example "The current model does not support images. You can switch to model X, or remove this image."
- For a model the user filled in themselves, whose capabilities are unknown, send as usual first; if refused, translate the error into plain words.
- *Added on 2026-12-01:* when a provider refuses a request that carried new attachments and the refusal cannot be attributed to one of them (only OpenAI's documented image and file codes with a structured `param` path can be; Anthropic and Gemini give no stable index), offer the user an explicit choice to drop the new attachments and resend the text, recorded with the withdrawal marker from task 2. Until then the input stays and the error is shown.
- When a PDF is about to go to a model that does not support PDFs, say so in plain words and suggest a model that reads PDFs. *Changed on 2026-12-01: Wippen does not extract PDF text locally for now, so there is no consent step.*
- *Deferred on 2026-12-01 together with local extraction, because splitting pages also needs a local PDF library:* reading a long PDF page by page (over 10 pages, at most 20 at a time). Until then a PDF within the 20 MB limit goes to the model whole when the model reads PDFs.

**Screenshots**
- `/screenshot`, macOS first: call the system's screenshot command and attach the result to the next message automatically.
- If screen recording permission is missing, or the user cancels the screenshot, explain in plain words.

**Clearing old images**

- A local handoff can replace images in its retained suffix with single-line placeholders. Original logged messages and attachment blobs remain available for replay.
- The author approved the policy on 2026-12-03. When the estimated new window (summary, retained messages and any unsent input) exceeds the input budget, choose the oldest retained images first, estimating 2,048 tokens each until the estimated savings cover the overage or there are no eligible images left. Keep the retained images when the count is unknown or within the budget.
- The contract and replay checks are in `tests/test_old_images.py`.

**Depends on**: task 2; `@` references depend on tasks 4 and 5; PDF reading depends on task 5.

### Task 12: Complete the platform presets

- Add input capability declarations to the DeepSeek and Kimi presets, for task 11 to use. The data comes from the official documentation, with dates.
- Kimi's `tool_choice: "none"` and real calls to both platforms wait until the author has set up the keys; the author runs them, or they are run after the author explicitly agrees, and the results are written into `docs/session-format.md`.

### Task 13: How to connect Gemini (research only, no implementation)

- Check Gemini's official documentation and answer these questions:
  - How far does Gemini's OpenAI-compatible interface support Chat Completions: tool calls, streamed tool calls, streamed usage, whether `tool_choice: "none"` is supported, and how thinking content is carried forward;
  - without the compatible interface, does the native interface need an adapter of its own;
  - what each option costs.
- Write the conclusion as a short recommendation, with links and dates checked, for the author to decide. "Which format Gemini uses" in the plan is the author's decision; this task does not change the plan or write an adapter.

**Progress:** the research merged in #20 as [`gemini-integration-research.md`](gemini-integration-research.md). On 2026-12-01 the author chose its recommendation, the native Interactions API in stateless mode (plan decision record); the adapter is task 16.

### Task 14: M2 acceptance and the first gap inventory

The [M2 feature gap inventory](m2-gap-inventory.md) records the research baseline and the checks to repeat after attachment support merges.

- **M2**: verify that Wippen can change code in one of the author's repositories. The development agent prepares a short guide covering installation, configuration and common commands. The author uses Wippen as needed and reports issues as they arise.
- **Gap inventory**: as the plan requires, take the source code of Codex, OpenCode, Gemini CLI, Qwen Code, DeepSeek Harness and Aider and the documentation of Claude Code, make one large "feature × harness" table, and mark item by item whether Wippen has it.
  - Every harness's features are checked at the time, with sources and dates, not from memory;
  - the author decides item by item what to add and what not to.

**Depends on**: the research part can start now (author's go-ahead, 2026-12-01). The Wippen column is checked again, and the inventory finished, after all the earlier tasks are done, including task 15, which is listed after it.

### Task 15: `/compact` in the interactive interface: compacting between two user inputs

Added on 2026-12-01. The line-based REPL did not include `/compact` because the current compaction recognises only one situation: the conversation ends with a complete batch of tool results. Specifically:

- `loop._prepare_turn` compacts only when the last message is a `ToolMessage`;
- the Anthropic adapter keeps the last "model call + tool result" pair verbatim and then appends a reminder to continue the "original task", which is the session's first input.

When the user types `/compact` in the REPL, the conversation ends with the model's final answer and no tool results follow. In a multi-turn conversation, what the user is working on now is also often in a later input rather than the first. So two things need deciding anew here.

**The author writes the decision by hand**
- The function's input is the messages in the current window.
- It outputs two things: which messages stay verbatim after compaction (which part follows the summary), and what reminder is appended for the model after compaction.
- The development agent provides the skeleton and tests, covering at least:
  - ending on a final answer;
  - only one user input;
  - several user inputs with tool calls in between;
  - compacting a window that has already been compacted once.
- Until the author has written it, `/compact` says "compaction is not supported here yet" and sends no request.

**Progress:** `/compact` with the author-owned hook was merged in #48, and the author's retention rule in #49 (2026-12-01).

**The development agent is responsible for**
- Registering `/compact` with the dispatch framework.
- First checking both providers' official documentation on native compaction, with links and dates checked, to confirm how to call it at this kind of boundary:
  - Anthropic's on-demand compaction, and what it requires of the end of the request's messages;
  - OpenAI's standalone compaction endpoint.
- Building the new window from the author's function's output, while making sure that:
  - signed thinking and encrypted reasoning stay valid;
  - nothing already sent is modified, and the new window is produced only by the methods the provider's documentation allows.
- Chat Completions has no native compaction endpoint, so on that protocol `/compact` says clearly that it is not supported, without silently deleting history.
- The log records `context.compacted` with `trigger` set to manual by the user; compaction usage counts towards the cumulative tokens.
- After compaction, the context usage in the status line is updated.

**Acceptance**
- Each of the two providers has tests: compact after a final answer, then enter a new message, and the request is encoded correctly.
- In the new window, the position of the signed summary or compaction item matches what the protocol's documentation requires.
- Verification with the real APIs is decided by the author as in the "General rules".

**Depends on**: the interactive interface (merged). Do it before task 14.

### Task 16: Gemini Interactions adapter

Added on 2026-12-01 after the author's decision on task 13. Gemini gets a fourth adapter that uses the native Interactions API in stateless mode. Read [`gemini-integration-research.md`](gemini-integration-research.md) first; its links are the starting point, but check the documentation again and give the date checked.

- **Transport.** Find out whether the official Google Gen AI Python SDK supports the Interactions API, and whether its automatic retries can be turned off, as every other adapter uses `max_retries=0`. If both hold, use it and pin the version. Otherwise send the HTTP requests directly with a client already in the dependency tree. Either way, explain the choice in the PR.
- **Stateless.** Every request sets `store: false` and carries the full history from the core `Conversation`. Never send `previous_interaction_id`. The event log alone must rebuild each request, so resume and replay work as they do for the other adapters.
- **Native content.** Thought steps, thought signatures and function call IDs are kept as the adapter's `NativeContent` and sent back exactly, in order. Conversations from another protocol raise `ModelError`, as for the other adapters.
- **Tools.** Definitions keep a fixed order. Parallel calls are supported, and each result carries its call's ID. On the last turn under `max_turns`, the tool definitions stay and the function-calling mode is set to `none`.
- **Usage and stop reasons.** Usage comes from the completion event and counts towards the token budget before any tool runs. Stop reasons map onto the core's normalized set, and context-window errors raise `ContextWindowError`.
- **Context management.** Check the documentation for token counting and for native compaction. Where Gemini has no native compaction, `/compact` and the compaction flags say clearly that it is not supported, as on Chat Completions.
- **Starting it.** A `gemini` provider that reads `GEMINI_API_KEY` (already in `.env.example`), with a default model and its context window taken from the documentation with dates. The base URL stays configurable.
- **Documentation.** `docs/session-format.md` gets the new protocol value and native content before the code does. `docs/architecture.md`, the README and `docs/trying-wippen.md` describe the fourth adapter.
- Attachments are encoded in task 2. If task 2 merges first, add the Gemini encoding in this task instead.

**Acceptance**
- Mocked tests cover stream assembly with argument deltas and thought signatures, a two-turn tool exchange where the start of request N+1 matches request N byte for byte, parallel calls, the last turn with mode `none`, usage, error mapping, and resume.
- The PR lists the real calls for the author to run. They must show the four checks from the research: tool arguments assembled correctly, thought signatures returned unchanged, final usage present, and no tool calls on the last turn.

**Depends on**: nothing in this list. Attachments depend on task 2.

### Task 17: Fixes from the first trial

Added on 2026-12-01. Writing the trial guide found these. Each is small and independent: one PR each, with a regression test. Each PR also corrects what [`trying-wippen.md`](trying-wippen.md) says about the old behaviour.

1. **The reason for a denial reaches the model.** In interactive mode, `n` asks for a reason, but the registry's `ToolApproval` has no field for it, so the model only sees a generic refusal. Add the reason to `ToolApproval`, put it into the error result returned to the model, and record it in `tool.approval`. Document the field in `docs/session-format.md`.
2. **`python -m wippen` works.** It currently exits with status 0 and does nothing, because the package has no `__main__.py`. Add one that runs the same entry point as the `wippen` script.
3. **"Allow for this session" ends with the session.** The REPL keeps these approvals in `Repl._allowed` for the whole process, so they still apply after `/new` and `/resume`. Clear them whenever a session opens.
4. **MCP shutdown events are written.** In the REPL, MCP servers outlive sessions. When the process exits, their `mcp.server` `exited` or `exit_failed` events arrive after the last session's log has closed, and `CurrentLog` holds them forever. Close the MCP servers while the last session's log is still open, or record the shutdown another way, and say which in `docs/session-format.md`.
5. **A refused resume says what changed.** "The session was started with a different system." does not tell the user that `AGENTS.md`, a skill, an MCP server or `--add-dir` changed. Name the part that differs and what the user can do, for example restore it or start a new session. The rule itself stays.

**Depends on**: nothing.

### Task 18: Cost in the status line and reports

Added on 2026-12-01. The plan requires cost "calculated with the price for the corresponding model and date", and reports that show the gap when usage or a price is missing.

- A price table for the default models and preset models, taken from each provider's official pricing page, with the URL and the date checked next to every entry. Include the prices that apply to cached input and to native compaction where the provider lists them. Never guess a price.
- Cost per model call is computed from its usage, including the usage of child sessions and of compaction, and accumulated per session.
- The REPL status line, `/usage` and the non-interactive final JSON show the cost (a new field; existing fields stay). When a model has no price, or a call has no usage, show that the cost is unknown or incomplete, never zero.
- **An optional cost limit per message** (added on 2026-12-01, after #66 was opened; its own PR): `--max-cost` in US dollars and a `max_cost` configuration key, unset by default like `--max-turns` and `--token-budget` (plan decision record). When the accumulated cost reaches it, stop the same way as at the token budget, with the stop reason `cost_limit`. When the cost is unknown or incomplete for the model in use, refuse to start with `--max-cost` rather than ignore the limit.
- Document the new fields in `docs/session-format.md`, and remove the cost item from the known limits in [`trying-wippen.md`](trying-wippen.md).

**Depends on**: nothing.

### Task 19: Image results from MCP tools

Added on 2026-12-01, split out of task 8. When an MCP tool returns an image, pass it to the model in task 2's format, checked against the model's input capabilities like an attachment. Until then, image content is replaced by a text note saying an image was left out.

**Depends on**: tasks 2 and 8.

### Task 20: Fixes from the architecture review

Added on 2026-12-01. A read-only review of `master` at 69a12c7 found these. Each is small and independent: one PR each, with a regression test.

1. **A malformed record crashes resume.** `_message` and the batch rebuild in `wippen/core/sessions.py` construct `ToolResult(**…)` and `ToolDefinition(**…)` directly, so an unexpected or missing field raises `TypeError` or `KeyError`. The callers catch only `ResumeError` (`wippen/repl/session.py` `/resume` and startup resume, `list_sessions`), so `/resume` crashes instead of explaining. Turn any record-decoding error into a `ResumeError` that names the record's sequence number.
2. **An error from `prepare()` is reported as a counting error.** `_prepare_turn` in `wippen/core/loop.py` calls `session.prepare()` inside the `try` that guards token counting, so a `ModelError` from encoding (for example a conversation from another protocol) is logged as `context_count_error`. Report it as `error`.
3. **Billed usage from a failed Responses compaction is dropped.** When the compaction request succeeds but returns an invalid window (`wippen/providers/openai_responses.py`, the checks after the HTTP call), the adapter raises a plain `ModelError`, so usage the provider reported is not counted. Raise `CompactionError` with the usage when it is present, as the Anthropic adapter does.
4. **Child session logs record stale directories.** The child `session.started` takes `workspace_roots` from a value computed once when the CLI starts (`wippen/cli.py`, child session options), while child tools read the live workspace. After `/add-dir` the two disagree. Record the roots when each child starts.
5. **Approval scope is not logged.** `tool.approval` records `by: "user"` for allow-once, allow-for-session and an answer remembered from earlier in the session alike (`wippen/repl/session.py`). Add the scope to the event and document it in `docs/session-format.md`.

**Depends on**: nothing.

### Task 21: Split `wippen/` into subpackages (move only)

Added on 2026-12-01 by the author's decision. `wippen/` holds about thirty modules side by side. Group them by the boundaries the architecture already has, before task 2 and the coming refactors build on the current layout.

**Target layout**
- `wippen/core/`: the provider-neutral core: messages, the loop, context limits and compaction, the event log, session resume, the tool registry and batch execution. The core imports nothing from the other three subpackages.
- `wippen/providers/`: the protocol adapters (Anthropic Messages, OpenAI Responses, Chat Completions, Gemini Interactions), platform presets, model limits and prices, and the offline fake adapter.
- `wippen/tools/`: built-in tools (files, search, shell, todos), workspace roots, `@` references, child sessions, MCP, deferred tool loading, skills and custom commands.
- `wippen/repl/`: the interactive interface, its display, the extension-point types, and the REPL commands such as `/add-dir`.
- `cli.py`, `config.py`, `__init__.py` and `__main__.py` stay at the top level. `wippen/tools.py` clashes with the new `wippen/tools/` package; give the registry module a new name inside `core/`.

**Process**
1. Open an issue that lists every current module with its destination and new name, and every import that would point from `core/` into another subpackage. Wait for the review on the issue before moving anything. Do not fix dependency-direction problems in this task; list them in the issue.
2. Start only when the code PRs open on 2026-12-01 have merged (#66, #68, #77, #79, #80, #82, #83, #85, #86, #87, #89) and no other code PR is open, so nothing else conflicts.
3. One PR: `git mv` each file so history follows, update imports, the `wippen` entry point in `pyproject.toml`, test imports, and links to module paths in the docs (README, `docs/architecture.md`, `docs/core-walkthrough.md`, `docs/session-format.md`, `docs/trying-wippen.md`, `AGENTS.md`). No logic changes, and no renamed functions or classes.

**Acceptance**
- The full offline suite passes, with test changes limited to import lines.
- `wippen --help`, `wippen --fake "hello"` and `python -m wippen --fake "hello"` work from a fresh editable install.
- `git log --follow` shows each moved module's history.
- Every relative link to a moved module resolves.

**Depends on**: the code PRs listed in step 2 merged. Task 2's later PRs start after it.

### Task 22: Event log and resume rules

Added on 2026-12-01 from the architecture review. The event log is a session's only source of truth (`AGENTS.md`).

- **Every event states its replay effect.** For each event in `docs/session-format.md`, say whether resume rebuilds the conversation from it, restores another piece of state, or ignores it. Readers ignore unknown fields and unknown events with no replay effect; a missing required field is a `ResumeError` naming the record's sequence number. Check that task 20's resume fix (#79) follows this.
- **A call that started but has no result** (the process stopped mid-tool) gets an error result on resume: "Interrupted: this call may or may not have run. Check before repeating it." Write it as an event, so the log stays the source of truth; keep the user's input instead of rolling it back, and do not continue the run automatically. Update the promise in `docs/architecture.md` that the code did not keep.
- **Resume uses the recorded prefix.** Take the system prompt, the tool list and the request-shaping settings (Anthropic prompt cache, `clear_old_at`, request options) from the log instead of refusing when the current ones differ. When the current `AGENTS.md` text differs from what the log recorded, append one message with the new instructions. Tools added since are available after `/new`; a call to a tool that no longer exists returns an "unknown tool" error. Provider, preset and model must still match. Turn and token limits and compaction thresholds come from the current start.
- **Billed usage of an interrupted or cut-off message counts toward token totals**, live and after resume, so tokens and cost cover the same calls.

**Acceptance**: tests for each replay rule; a resume after a mid-tool crash; a resume after an `AGENTS.md` edit whose next request starts with the previous request byte for byte; a resume with a different prompt-cache flag that keeps the recorded one; tokens after an interrupted message.

**Depends on**: tasks 21 and 27.

### Task 23: Drop read-before-edit

Added on 2026-12-01 from the architecture review. `edit_file` requires the file to have been read in this session, but the read state lives only in process memory: after resume in a new process every edit fails, and the state leaks across `/new`. Codex and OpenCode keep no such state. Remove the rule and the state; keep the exact-once `old_string` match and its error messages. Update the tool description, the docs and the trial guide.

**Depends on**: task 21.

### Task 24: A protocol-neutral core

Added on 2026-12-01 from the architecture review. Move protocol details out of the core:

- Declare the optional capabilities on the session interface instead of probing with `getattr`: token counting, native compaction, manual compaction (`compact_window`), deferred tool loading, and the compaction cut rules that `manual_compaction.check_plan` now applies to every protocol.
- Adapters map every provider stop reason onto the core's closed set, including context-window stops such as Anthropic's `model_context_window_exceeded`, which the loop now matches by name. An unknown value is an error whose note shows the raw value; in one-shot mode it exits non-zero.
- Move `before_edits` handling and the model limits table out of the core into the adapters and the provider catalog. Once task 32 has merged, the context and output limits come from the same online catalog as prices, with the current table as the fallback for models it lacks.
- Each adapter maps its provider's context-overflow errors to `ContextWindowError`, citing the provider's documented signal.
- The REPL's messages no longer name protocols.
- The cost ledger in the core gets prices through the provider side instead of importing the price table (one of the two edges from `core/` into another subpackage left by task 21, issue #92).

**Acceptance**: no module in the core branches on a protocol or provider name (a test can scan for it); existing behaviour unchanged for all four adapters.

**Depends on**: task 22.

### Task 25: Context management (done)

Added on 2026-12-01 from the architecture review.

- **Estimate fullness for every protocol**: the last reported usage plus a local estimate of what was added since. Use the count endpoint only when the estimate is near the limit; protocols without one keep a safety margin. State the estimate's unit and margin in the docs.
- **Automatic compaction is on by default** at 90% of the usable input (configurable), checked before a new user message and between tool steps.
- **A summary fallback** for protocols without native compaction: the same model writes a handoff summary, and messages are kept by the author's `/compact` retention rule. Draft the summary prompt as Wippen's own text, structured after Codex's handoff prompt and OpenCode's template (goal, requirements, decisions, current state, next step, relevant files, important context), and put it up for the author's approval in the PR.
- **Overflow**: when a request does not fit or the provider rejects it for length, compact and retry once; if it still does not fit, withdraw the input with the mechanism from the attachment design and tell the user why.
- **One implementation**: automatic, manual and overflow compaction share one core function; the REPL only triggers it, and manual compaction respects the token budget.
- **`--compact-after-turn` counts turns within the current message**, like `--max-turns`.

**Depends on**: task 24.

### Task 26: Retries (done)

Added on 2026-12-01 from the architecture review; retrying moves forward from stage 4. Retry transient errors (HTTP 429, 5xx, connection failures, timeouts) up to 4 times with exponential backoff, honouring `Retry-After`, and only when no output has arrived yet. Adapters classify the errors; the loop owns the retry. Write each retry as an event with the error class and the wait. The wait counts as model time in the four-part timing. SDK retries stay off (`max_retries=0`).

**Depends on**: task 24.

### Task 27: One path to open a session

Added on 2026-12-01 from the architecture review. One-shot runs, the REPL and child sessions each build the client, the adapter session, the event log with its `session.started` record, and the tool registry separately (three copies of most of it). Move this into one function all three call, as Codex and OpenCode do. No behaviour change. Building the default read-file tool moves out of the core registry module into this path, removing the other edge from `core/` into `tools/` left by task 21 (issue #92).

**Depends on**: task 21.

### Task 28: Projects and folders (done)

Added on 2026-12-01 from the architecture review. A project is the start directory; there is no project entity.

- **Fixed folders in configuration**: a new key (propose its name in the PR) lists folders to add at start, like `--add-dir`. Folders from the user configuration apply directly; folders from project configuration need the user's consent the first time (asked in a session, an explicit flag in one-shot mode), like project MCP servers. They grant file access only, as added folders do now.
- **Session-scoped `/add-dir`**: a new session starts with the folders from `--add-dir` and configuration; folders added with `/add-dir` belong to the current session only; `/resume` restores that session's own folders from the log. Today a process-wide list carries `/add-dir` folders into every later session.
- **Resume by ID from anywhere**: `--resume <id>` finds the session from any directory and runs it in its own start directory, saying so. `--continue` and the `--resume` list stay per directory.

**Depends on**: task 21.

### Task 29: Child session limits (done)

Added on 2026-12-01 from the architecture review. Remove the fixed defaults of 4 turns, 10,000 tokens and the 120-second timeout from child sessions; they follow the same rule as the main session (no limit unless set) and can be configured. Keep at most two children at once and children cannot start children. When the parent has a token budget, children draw from it as now.

**Depends on**: task 21.

### Task 30: Follow-ups from the cost and Gemini reviews

Added on 2026-12-01. Small items left from #66 and #68:

- ~~Give the price table a "verified through" date per entry and report cost as unknown after it.~~ *Dropped on 2026-12-02: prices do not expire; task 32 takes them from an online catalog instead.*
- `docs/session-format.md`'s attachment section still says "all three adapters"; there are four.
- Say in the docs that Gemini cost shows as unknown until its prices are added (issue #71).

**Depends on**: task 21.

### Task 31: Small fixes from the external harness research

Added on 2026-12-01. An external research draft (not checked into the repository) pointed at these; each was confirmed against Wippen's code and the cited harness source before being listed. One PR each, with a regression test.

1. **`edit_file` fails on files with CRLF line endings.** `wippen/tools/file_tools.py` reads with `newline=""`, so `\r\n` stays in the text, while models send `\n` in `old_text`; the match fails. A UTF-8 byte order mark has the same effect on edits that touch the first line. Match on normalised line endings, and write back the file's own line endings and BOM.
2. **`.env.example` is treated as a private environment file.** `is_environment_path` blocks every name starting with `.env.`. Allow the usual template names (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`) and keep blocking the rest.
3. **Long command output keeps only the beginning.** `shell_tool.py` keeps the first 10,000 bytes and drops the end, where test failures and compiler errors usually are. Keep the head and the tail and say how much was cut from the middle, as Codex does (`codex-rs/utils/string/src/truncate.rs`, `truncate_middle_chars`, at 51957a2). Saving the full output to a file is a stage 3 decision.
4. **A turn's output limit and broken tool arguments.**
   - The default output reservation is 4,096 tokens (`wippen/core/context.py`), small for writing a long file or for models that think. Codex sends no output limit and OpenCode uses the model catalog's limit. Use each model's documented output limit where known and keep `--max-output-tokens` to lower it.
   - When a Chat Completions model returns tool arguments that are not valid JSON, the run stops with `error`. Return an error result for that call instead, so the model can correct itself; this is not a new stop condition.

**Depends on**: task 21.

### Task 32: Prices and model limits from an online catalog

Added on 2026-12-02 by the author's decision, following OpenCode. The hand-checked price table goes stale and needed rechecking; instead, take prices from the open models.dev catalog, as OpenCode does (`anomalyco/opencode` 43a85e8, `packages/core/src/models-dev.ts`). Prices do not expire: a model's price is the catalog's price.

- **Source**: `https://models.dev/api.json` from `anomalyco/models.dev` (MIT; checked 2026-12-02). It covers every model Wippen uses, with `cost` (per million tokens: `input`, `output`, `cache_read`, `cache_write`, sometimes `reasoning`, and context `tiers`) and `limit` (`context`, optional `input`, `output`). Check the schema in that repository and cite it; do not guess fields.
- **Fetching**: keep a cached copy under `$XDG_CACHE_HOME/wippen/` (or `~/.cache/wippen/`). At start, refresh it in the background when it is more than 24 hours old, without delaying the session. Ship a trimmed snapshot of the providers Wippen supports inside the package for first use offline. When neither the network nor the cache is available, use the snapshot and say once which date the prices come from. Allow turning fetching off in the configuration.
- **Computing cost**: base prices, cache reads and writes, context tiers (the tier whose size the call's input exceeds), and a separate reasoning price where the catalog has one. A model that is not in the catalog, or a call without usage, shows cost as unknown, never zero. The rule that only official endpoint origins are priced stays.
- **Mapping**: map each Wippen provider and preset to its catalog provider ID (Anthropic, OpenAI, Google for Gemini, DeepSeek, Moonshot for Kimi) in one place, and say in the docs which ones were checked.
- **Known differences**, written into the docs: the catalog has one price per model, so DeepSeek's peak and off-peak hours, cache-write durations (Anthropic's 5 minutes and 1 hour, OpenAI's 30 minutes and 12 hours) and dated price changes such as Gemini's are not represented.
- **Remove** the hand-written price table and its "verified through" logic once the catalog path works; the tests use a fixed catalog fixture, never the network.

**Acceptance**: tests for each cost rule against a fixture (including a context tier and a cache read), the offline fallback, the background refresh not blocking the start, an unknown model, and the existing session cost totals unchanged for the fixture's prices.

**Depends on**: #113. Task 24 then takes the model limits from the same catalog.
