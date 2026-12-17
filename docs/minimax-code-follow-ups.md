# MiniMax Code follow-ups for Wippen

This is the working checklist for the [development plan](plan.md#work-from-the-minimax-code-comparison).
The first question is whether I can change my mind while several agents work,
restart Wippen, and still tell **which version was checked and what was applied**.
The second is whether a smaller request actually reduces the cost of finishing a task.

The numbers keep the order of the 80 comparisons made on 2026-12-12. Each
numbered link points to the relevant MiniMax Code source. The sections group
them by what to do in Wippen. Counts describe the original decisions. The
[stage 4 status](#stage-4-reliability) tracks what has since landed.

| Decision | Count | When to use it |
|---|---:|---|
| [Build first](#stage-4-reliability) (P0) | 12 | Stage 4 messaging, current instructions and team acceptance |
| [Build next](#rewind-preview) (P1) | 8 | File recovery and [stage 5 tools and evaluation](#stage-5-tools-and-evaluation) |
| [Measure first](#experiments-before-changing-defaults) (P2) | 18 | Compare against the current behaviour before selecting a default |
| [Keep](#keep-the-existing-design) | 14 | Regression checks for changes to existing behaviour |
| [Revisit](#later-candidates) | 26 | Review at M5 or when the listed need arises |
| [Set aside](#outside-the-current-scope) | 2 | No implementation scheduled |

## Evidence and scope

Compared [MiniMax Code 0.8.5 at eccd4e0](https://github.com/MiniMax-AI/minimax-code/tree/eccd4e06eef3dac11878fecdc33c034ef215b9f3)
with [Wippen at c0d8431](https://github.com/Sumire-no-kai/Wippen/tree/c0d84317b2aeb6386cdbd901d0591cee95a43bad),
including the [post-b5 changes](https://github.com/Sumire-no-kai/Wippen/pull/370).
The [Bunny coordinator](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/README.md#L277)
is a preview. Public production builds default it off subject to rollout and
configuration. Within Bunny, [report checks and read-only helpers](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/config/src/bunny-local-config.ts#L10)
are separate from opt-in memory and asynchronous review gating.

The baseline includes source inspection and offline function checks. It covers
the public CLI and local runtime. Live model quality, desktop UI behaviour and
cloud services remain unverified. The implementation update below uses
[Wippen at 7b45023](https://github.com/Sumire-no-kai/Wippen/commit/7b4502323d2d07dec120b449e75554e9591ed064).
The original comparison and measurements still refer to c0d8431.

## Stage 4 reliability

[PR #389](https://github.com/Sumire-no-kai/Wippen/pull/389) completed the first
[Messaging batch](https://github.com/Sumire-no-kai/Wippen/issues/371) on
2026-12-12. Later changes that touch these comparisons:

- [#393](https://github.com/Sumire-no-kai/Wippen/pull/393) fixed the problems
  found in a review of that batch. Mail no longer travels with a new input's
  first request. A child that closes passes unread results to its parent.
- [#404](https://github.com/Sumire-no-kai/Wippen/pull/404) runs foreground
  writers in one batch one after another and sets the default child depth to one.
- [#408](https://github.com/Sumire-no-kai/Wippen/pull/408) added an optional
  read-only review by a fresh child. It is not tied to a delivered revision.
- [#410](https://github.com/Sumire-no-kai/Wippen/pull/410) ends a wait when a
  background child finishes or needs an approval.

The table separates implemented behaviour from remaining work across the twelve P0 comparisons.

| Status at 7b45023 | Comparison IDs | Evidence and next check |
|---|---|---|
| Implemented for session messaging | 2, 45, 46, 53 | Keep [terminal input](../tests/test_messaging_ui.py), [receipt replay](../tests/test_inbox.py) and [background recovery](../tests/test_background.py) as regression tests. Physical console qualification remains open. |
| Partly implemented | 17, 55, 57 | Delivered corrections survive delegation and replay. [The task view](../wippen/repl/session.py) shows live progress. Team dependencies, objective acceptance and a structured record of missing evidence remain open. |
| Design only | 44, 54, 47, 48, 50 | The existing child limits, shared writer lease and optional review are the starting point. Isolate writes and verify integration first, then add team claims and acceptance against a particular revision. |

Follow the [stage 4 order of work](stage-4-research.md#order-of-work), after
the cleanups and measurements that the [plan](plan.md#work-from-the-minimax-code-comparison) puts first.
Keep the [session journal](session-format.md) authoritative for what the model
saw. The cases below describe both regressions to prevent and checks still
needed for M4. M4 acceptance remains open.

### Active requirements

[Delivered corrections](messaging.md#which-instructions-still-apply) now
carry a stable task sequence and a changing input revision. Compaction, resume,
branch and rewind retain the corrections for the selected history. The
[child runner](../wippen/tools/subagents.py) passes them to new delegations.
The next step is to connect these records to [retained user input](context-management.md#user-input-after-compaction)
and the [artifact index](../wippen/core/compaction_artifacts.py) when checking a team's work.

| Work | Current behaviour and follow-up | Acceptance case |
|---|---|---|
| [17. Current instructions](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/working-state/contracts.ts#L7) | Derive a view of active constraints, corrections, open questions and missing evidence from delivered inputs. Retain the source of each item and the input that superseded it. Keep ambiguous corrections visible for clarification. | Ask to edit two files, then withdraw permission to edit one. Compact, resume and delegate. The child gets the remaining scope and can trace the correction. Recall can still find the original words. |
| [55. Changed objectives](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/goal/src/types.ts#L5) | The host treats Enter during a run as a correction, even for a question. `/tasks` leaves the revision intact. Bind future team acceptance to the applicable revision without guessing intent from prose. | Switch from implementation to review only while a child is working. Preserve its output and charge, stop new writes under the old objective and refuse stale acceptance. A pending, undelivered message stays outside the model window. |

Replay the same fixture after a branch and a rewind. Each retained input prefix
must produce the corresponding view. Never rewrite previously sent messages or
treat the resulting summary as a new permission grant.

### Messages and background work

[Draft #368 at 8a57936](https://github.com/Sumire-no-kai/Wippen/blob/8a579369cdcb911d3c1163b69b5bab9c840fe89e/docs/stage-4-messaging.md#L24)
records the original design. The [implemented protocol](messaging.md) uses
a [private inbox](../wippen/core/inbox.py) and a single journal writer per
session. The [composer](../wippen/repl/composer.py) accepts running input on
interactive macOS and Linux terminals. Windows and redirected input retain
synchronous editing.

A cancelled reply keeps automatic delivery paused after a restart. A direct prompt
or `/tasks resume` releases it. The [two-wake limit](messaging.md#when-does-a-task-get-a-new-budget)
is independent of optional token and USD limits. A correction or automatic
reply shares its task's remaining allowance. A separate queued task gets
its own allowance even when the preceding task has exhausted its budget.

| Work | Behaviour to add or verify | Acceptance case |
|---|---|---|
| [2. Delivery timing](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/third_party/pi-mono/packages/agent/src/agent-loop.ts#L171) | Enter steers after a paired tool batch. Tab queues an independent task. A late correction runs against the original task before queued work. Hold it if the user has already moved to a new task. | Type during generation, a tool batch, an approval and final answer submission. Preserve the draft until enqueue succeeds. No approval consumes ordinary chat text. |
| [45. Durable delivery](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/turn-system/queue.dispatcher.test.ts#L245) | Reconcile message IDs and delivery receipts on reopen. Keep the session owner as the only journal writer. | Interrupt after enqueue, after journal commit and before pruning. Race cancellation with dispatch and drop a wake hint. A committed delivery appears once in reconstructed history. Pending mail remains visible. |
| [46. Grouped notices](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/orchestration/report.service.ts#L849) | Keep one receipt per completed run. Combine display updates and eligible wake-ups while preserving the result, sender and cost of each child. Questions and approvals remain individually addressable. | Finish six children together while a user input waits. Serve the user first. Recover all six receipts after restart. Check the limit of two consecutive automatic replies across the restart. |
| [53. Background recovery](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime/src/background-task/startup-recovery.ts#L86) | Require a finite deadline at launch. On resume, follow unsettled descendant links, count known usage once and keep unknown cost visible. Stop only the requested subtree. | Interrupt a launch, lose a worker and cancel a parent with active children. An uncertain external result stays unresolved. One-shot output waits for bounded cleanup and includes each child's usage once. |
| [57. Task status](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/tui/features/queue/panel.ts#L184) | `/tasks` shows the parent, child IDs, input revisions, queue time, progress, remaining time and pending messages. Extend it to distinguish team ownership, blocked dependencies and cancellation scope. | Distinguish waiting for an answer, approval, an execution slot and a dependency. Reopen with a missing worker and verify the view against the journals. |

### Parallel writers and team acceptance

On 2026-12-17 the author put off parallel writers after the
[isolation experiment](../bench/writer_isolation.md) and settled
[task ownership and handoff](stage-4-teams.md), which replaces the team part of
the earlier draft below.

[Draft #369 at 2f5571a](https://github.com/Sumire-no-kai/Wippen/blob/2f5571ae05346ec29a2db9961cef599942dbf412/docs/stage-4-teams.md#L104)
already proposes a fixed lead, dependencies, claim generations, isolated
worktrees and three-way integration. Keep that division of work. Record
evidence against the claim so the lead can distinguish execution, review,
acceptance and integration without adding another task scheduler.

| Work | Behaviour to add or verify | Acceptance case |
|---|---|---|
| [44. Admission](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/orchestration/assignment-queue.ts#L123) | Track ownership, execution slots, write leases and cost reservations separately. Retain [tree-wide limits](../wippen/tools/child_limits.py) for foreground and background work together. | Fill the tree, request approval in one child, queue another and cancel a sibling. No duplicate admission, abandoned reservation or wait cycle. An unresolved cost stays unknown. |
| [54. Worktree baseline](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/orchestration/execution-location.ts#L132) | Show the recorded base, worktree identity and which parent changes the child cannot see. Recheck preimages and permissions during [integration](https://github.com/Sumire-no-kai/Wippen/blob/2f5571ae05346ec29a2db9961cef599942dbf412/docs/stage-4-teams.md#L68). | Cover an uncommitted subdirectory, setup failure, a concurrent parent edit, a conflict and an interrupted application. Retain unique work and report exactly which paths changed. |
| [47. Delivery evidence](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/review-target-reader.ts#L71) | Bind the original goal and criteria to the task ID, objective revision, claim generation, child run, base and delivered change. Include artifact references and verification records. Read the original task when reviewing a shortened child report. | Truncate a child answer and omit one requirement from its summary. The reviewer still finds the requirement, the relevant diff and the recorded test outcome. |
| [48. Checks per criterion](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/review-checks/done-checks.ts#L217) | Report passed, failed or unchecked with evidence and a reason. Prefer existing test records, saved artifacts and diffs. Mark criteria requiring human judgement. | A required file known to be absent fails an existence check. A content check without readable evidence stays unchecked. Test matching, mismatching, missing and oversized inputs. No missing check silently passes. |
| [50. Review freshness](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/verdict/verdict-gate.ts#L54) | Bind a review and the lead's acceptance to the delivered revision. Invalidate that acceptance when the relevant goal, claim or change is replaced. Keep prior evidence. | Review A, receive B, then deliver A's verdict late. Restart between each step. B still needs review. An accepted change that conflicts during integration stays visibly unintegrated. |

Start with deterministic checks and explicit lead acceptance. A second model
is an [experiment](#experiments-before-changing-defaults). The optional
[MiniMax verdict gate](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/config/src/bunny-config.ts#L521) checks whether the
coordinator read the current verdict. Wippen also needs to show whether the
parent actually applied the reviewed change. Add these cases to the
[M4 acceptance draft](https://github.com/Sumire-no-kai/Wippen/blob/2f5571ae05346ec29a2db9961cef599942dbf412/docs/m4-acceptance.md)
when implementing the corresponding feature.

### Rewind preview

**P1, [63. File preview](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime/src/turns/diff-rewind.ts#L39)** can proceed independently of messaging.
It landed in [#429](https://github.com/Sumire-no-kai/Wippen/pull/429) on 2026-12-17. The cases below are its regression checks.
Reuse [rewind](../wippen/core/rewind.py) and the existing
[checkpoint scope](stage-4-checkpoints.md#decisions). For each path, show
restore, create, remove, conflict or skip, with the reason. Show the selected
conversation boundary separately. Preview must leave files unchanged.
Recheck before each write, report any completed subset after interruption and
verify that undo still works for supported changes. Explicitly identify gaps
such as changes made only by shell commands.

## Stage 5 tools and evaluation

### Measurement and automation

Establish the P1 baselines before changing the catalog or compaction policy.
On 2026-12-17 the first three landed: offline regressions (78) in
[#425](https://github.com/Sumire-no-kai/Wippen/pull/425), request prefix (10) in
[#432](https://github.com/Sumire-no-kai/Wippen/pull/432) and whole-task cost (11) in
[#421](https://github.com/Sumire-no-kai/Wippen/pull/421). The one-shot answer schema (71) has a
[proposal](https://github.com/Sumire-no-kai/Wippen/issues/437) and is put off for now.
Keep [Tapedeck's CLI boundary](plan.md#design-principles) and use the
[Harbor results reader](../bench/harbor/results.py) to cross-check accounting.

| Work | Starting point and change | Acceptance case |
|---|---|---|
| [78. Offline regressions](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/scripts/perf/run.mjs#L71) | Use a simulated model and fixed workspaces. Pair baseline and candidate runs after warm-up, alternating their order. Record the revision, platform, fixture digest, startup latency, records parsed, request bytes, CPU time and peak memory. | Compare an empty start, short and long histories, exact-ID resume among many unrelated logs, and a large tool set. Changing the distractor count should reveal any extra scans. Verify the same reconstructed state before comparing timings. |
| [10. Request prefix](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/llm-context-inspector/prefix-comparator.ts#L65) | At each adapter's test transport classify identical, append-only, unexpected change, incomparable and new model or session. Link intended changes to [context boundaries](architecture.md#two-constraints-on-context). Diagnostics need the first changed path, lengths and cause only. | Exercise all four adapters with normal continuation, tool loading, changed instructions, compaction, resume and model switch. A tool rename and an edited old message must be distinguishable. Compare provider cache counts separately. |
| [11. Whole-task cost](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/headless/contract.ts#L35) | The [Harbor results reader](../bench/harbor/results.py) now sums known charges for every trial, including interrupted ones. Extend the [existing ledger](../wippen/core/cost.py) and reports with a breakdown by logical request, attempts, children, compaction and review. Retain the original usage source and uncertainty. | Simulate a failed attempt followed by success, an interrupted child and an unpriced call. Reconcile known charges once after resume. Show unknown use or missing prices explicitly. Include failed work in cost per pass. |
| [71. One-shot answer schema](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/headless/contract.ts#L62) | Add optional validation of the answer inside the [existing CLI result](../wippen/cli.py). Keep answer validity, tool outcome and run stop reason distinct. Decide supported schema features and failure signalling before exposing the option. | With the option absent, existing consumers see unchanged JSON. With it enabled, distinguish valid, empty, invalid JSON and valid JSON of the wrong shape. Preserve the answer and log. Never repeat an external write to repair formatting. |

### Tool discovery and results

[Wippen's loading policy](architecture.md#deferred-loading-of-mcp-tool-definitions)
already delays schemas where supported. [The loader](../wippen/tools/tool_loading.py)
still lists each deferred tool. Compare against this baseline, including the
request that loads a schema. The adapter decides what the protocol allows.
The catalog policy then decides which supported presentation to use.

On 2026-12-17 the offline parts were measured: [tool catalogs](../bench/tool_catalogs.md)
(28 and 29) and [large result previews](../bench/output_previews.md) (35). Neither
changes a default. Whether a model finds and picks the right tool needs a paid
comparison, and the preview prototype does not handle compact JSON.

| Work | Behaviour to add | Acceptance case |
|---|---|---|
| [28. Adaptive disclosure](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/mcp-disclosure/plan.ts#L166) | Compare full definitions, the present summary list and a grouped catalog. Use count and estimated declaration size, with a separate budget for the directory itself. Preserve the initial snapshot and log later additions at complete batch boundaries. | Use small and large schemas at the same count. Keep routes without dynamic declarations on full definitions. Resume after loading a tool and verify a stable prefix, no duplicate declarations and unchanged argument and permission checks. |
| [29. Search and browsing](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/mcp-disclosure/catalog.ts#L188) | Support search across names, descriptions and parameters, exact names and full pagination by server. Keep server names and counts visible when a group is folded. | Include a last-page target, identical short names on two servers, a Chinese query over English metadata and a query with no match. Every eligible tool remains reachable. Measure first-choice accuracy, eventual success, requests, wrong calls and elapsed time. |
| [35. Large results](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/execution/ptc/structured-return.ts) | Build on [saved output](../wippen/core/saved_outputs.py) and [read-back](../wippen/tools/saved_output.py). Preserve keys, lengths, error summaries and omitted locations in a bounded JSON preview. Keep a plain-text fallback. | Put the only diagnostic midway through a nested result. Locate and read the original bytes. Repeat with capped output, an unavailable archive and invalid JSON. State what is incomplete and never promise unavailable evidence. |

**Why test both ends of the size range?** In the 2026-12-12 offline check,
the Wippen loader description and MiniMax deferred catalog occupied these
UTF-8 byte counts. Both were forced into the directory path.

| Tools | Servers | Wippen | MiniMax | MiniMax tools named individually |
|---:|---:|---:|---:|---:|
| 8 | 1 | 1,609 | 1,813 | 8 |
| 64 | 1 | 12,025 | 666 | 0 |
| 162 | 1 | 30,253 | 667 | 0 |
| 162 | 9 | 30,253 | 3,954 | 18 |
| 500 | 1 | 93,121 | 667 | 0 |

Use `mcp__demo__item_000` onwards, empty object properties and the first 160
characters of three repetitions of `Find matching issues and return the issue numbers and titles. `
(including the space). For nine servers cycle through `dem0` to `dem8`.
Compare `ToolLoading(enabled=True)` with
`renderDeferredToolCatalog(callForm=mcp_invoke, exactSelect=false)`.
These are directory bytes alone. The smaller representation can hide all
individual names. In a separate three-tool [search check](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/mcp-disclosure/search-index.ts#L248),
a Chinese query for issues missed the English tool. Adding "GitHub" found it.
Include the cost of discovery and failed lookups before choosing a default.

## Experiments before changing defaults

These 18 P2 questions are independent of the 20 development items. Start
with offline fixtures. For each candidate write down the baseline, expected
benefit, unacceptable regressions and decision rule before any paid comparison.
Keep the current behaviour if evidence is inconclusive.

### Context and memory

| Question | Comparison and decision evidence |
|---|---|
| [13. Where does the window go?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/context-manager/src/context-usage-estimator.ts#L17) | Compare estimated system, rules, memory, skills, tool and message shares with reported totals. Corrupt a section boundary. Show an unallocated total when attribution is unreliable. |
| [23. When to compact?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/context-manager/src/provider-budget.ts#L19) | Compare [Wippen's current threshold and cooldown](../wippen/core/context.py), an absolute input cap and a window ratio across tasks and price tiers. Record trigger cause, reserved output, effective input, net shrinkage, time to the next compaction and total charges. |
| [15. When to start a new segment?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/shared/src/segment-context-budget.ts#L28) | Vary usable input and output reserve while holding the conversation fixed. Measure growth room after retaining instructions, memory and artifacts. Compare continuation quality and rebuild frequency with ordinary compaction. |
| [16. Can a background summary commit safely?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/turn-system/compaction/segment/coordinator/commit.ts#L54) | Compare synchronous and background work. Change the goal, append mail, branch, rewind or restart during summarisation. Discard stale results, account for wasted work and compare user wait time. |
| [18. Can the model recover an omitted fact?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/turn-system/compaction/segment/algorithm/retention.ts) | Replay the same compacted history with and without recall. Ask for an exact finding only present in the old log. Score correct answers, source references, unnecessary reads and total cost. |
| [20. Which queries miss?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/session-system/messages/search-index/tokenizer.ts#L19) | Compare the [trigram index and fallback](../wippen/tools/recall_index.py) with word and character alternatives on two-character Chinese terms, filenames, versions and mixed-language queries. Measure recall, latency, rebuild time and disk size. Preserve source validation and visibility rules. |
| [21. Can a deleted preference return?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/bunny/memory/validation.ts#L19) | Change or delete a source while [dreaming](../wippen/core/dreaming.py) runs. Repeat after restart and with an archived or temporary session. Count stale proposals and check that unapproved items never enter active memory. |
| [26. Do todo reminders help?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/system-reminder/src/todo-state.ts#L68) | Compare ordinary completion with one reminder for unfinished items near the end. Count recovered omissions, unnecessary continuations and extra requests. Completed and cancelled items should stay quiet. |

**Calibration from 2026-12-12.** The [ordinary auto-compactor](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/compaction/automatic-context-compactor.ts#L195)
and the [segment calculation](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/shared/src/segment-context-budget.ts#L28) use different denominators.
With a 128,000-token window, the offline budget functions returned the following.

| Maximum output | Ordinary default | Ordinary setting of 0.6 | Bunny segment soft line |
|---:|---:|---:|---:|
| 16,000 | 106,400 | 76,800 | 67,200 |
| 64,000 | 91,200 | 76,800 | 57,600 |

The explicit ratio uses the whole window and can only lower the ordinary
trigger. The segment line uses 60% of the window left after reserving the
smaller of the output limit and one quarter of the window. These examples
explain why a shared percentage would be misleading. Recheck the
[existing Wippen control](../bench/harbor/README.md#compaction-threshold-control)
with its recorded revision and cooldown before extending it to other tasks.

### Tools and recovery

| Question | Comparison and decision evidence |
|---|---|
| [6. Where did a request fail?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-core/src/pi-turn-runner/llm-retry.ts#L354) | Interrupt before and after first output. Compare logical requests with individual attempts, delay, final outcome and known or unknown usage. Check that displayed output and charges are never duplicated. |
| [8. Can repetition be detected earlier?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/runaway-guard/src/signals.ts#L25) | Replay alternating failures, changed arguments with the same error and legitimate polling. Count early detections and false alarms in observation mode. Keep the [existing failure policy](architecture.md#tool-recovery-and-model-retries). |
| [31. Can argument feedback avoid a retry?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-core/src/tools/edit-prepare-arguments.ts#L22) | Compare existing errors with field-specific guidance on invalid types and missing values. Count corrected calls, changed intent and extra turns. Preserve original arguments for review. |
| [33. Do local tool programs help?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/runner/ptc/quickjs-runtime.ts#L33) | Compare the existing [parallel read batches](../wippen/core/tool_batches.py), ordinary approved shell workflows and a bounded search, read and aggregate prototype. Use built-in read-only tools only in the prototype. Test independent reads and dependent chains. Count model requests, subcalls, evidence recovered, timeouts and cost. |
| [38. How large should the skills catalog be?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/context-manager/src/skill-catalog.ts#L5) | Compare the current catalog with a description budget and name-only overflow. Include collisions and mixed languages. Measure startup, selection accuracy, missing skills and extra loads. |
| [64. What can shell changes be attributed to?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime/src/turns/file-changes.ts#L447) | In disposable worktrees, compare predicted and actual changed paths for redirects, formatters and generated files. Record missed changes, false matches and snapshot overhead. Keep rewind coverage explicit. |

### Delegation and review

| Question | Comparison and decision evidence |
|---|---|
| [42. Which work can use a smaller model?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/model-system/subagent-model-rules.ts#L40) | Compare a single model with cheaper read-only exploration under the same lead. Count cold starts, reassignments, corrections, reviews and total task cost. Keep this separate from same-model rankings. |
| [49. How much review does a task need?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/assignment/review-checks/review-tier.ts#L36) | Compare uniform review with tiers based on changed paths, interface impact, test gaps and artifact volume. Include a tiny consequential change and a large mechanical diff. Measure missed defects and mark sampled coverage. |
| [52. Does an independent reader help?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/application/session/advisor-review.ts#L57) | Compare lead-only review with a fresh reader given the original criteria and the same evidence. Count confirmed corrections, false positives, introduced errors, latency and additional cost. Record whether a reviewer actually ran. |
| [79. How often must I intervene?](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/docs/MiniMax_Code_Technical_Report.pdf) | Compare single and grouped notifications on identical work. Count clarification requests, approvals, duplicate notices, first-pass acceptance, rework and measured waiting separately. Distinguish measured time from estimates of user attention. |

## How to compare results

1. **Check correctness first.** Use fixed logs, simulated transports and deterministic verifiers. Record the input, expected durable events and final state. Run the same checks after restart, compaction and cancellation where applicable. A lost correction, duplicate effect or stale acceptance disqualifies the change.
2. **Compare matched runs.** Freeze the task, environment, model snapshot, reasoning effort, price schedule, time limit, tools and verifier. Vary one factor. Report paired outcomes, failures, timeouts, trial counts and uncertainty. Track elapsed time, cache reads, uncached input, output, model requests and tool calls separately.
3. **Include unsuccessful work.** Divide total cost across all attempts by the number of passes. With zero passes the ratio is undefined. If charges are missing, give the known subtotal and missing count. Report omissions from any time or usage denominator.
4. **Keep M5 comparable.** Follow the [Harbor runbook](../bench/harbor/README.md) for the 32 selected tasks with at least five trials each. Preserve the model, effort and per-task limits of the row under comparison. Keep held-out Tapedeck faults for the final run. Record any new default and its evidence in the [decision record](plan.md#decision-record).

### What the published experiments establish

The [MiniMax technical report](https://arxiv.org/abs/2612.13801) motivates
these comparisons. None of the following numbers measures Wippen.

| Evidence checked on 2026-12-12 | Consequence for the experiment |
|---|---|
| [Table 3](https://arxiv.org/pdf/2612.13801#page=14) reports a 43.8% estimated cost reduction for 162 tools against discovery disabled. Requests rose from 13.3 to 16.8 per session. | Use Wippen's existing deferred loader as the control. Count extra searches, selection errors and end-to-end latency. |
| [Table 4](https://arxiv.org/pdf/2612.13801#page=15) reports 23% fewer tokens and 28% fewer requests on 150 coding tasks with programmatic tool calling. The coding and GDPval quality intervals both cross zero. | Check accuracy and premature termination on each workload. A cheaper run alone cannot justify a new execution surface. |
| [Table 6](https://arxiv.org/pdf/2612.13801#page=18) compares retrieval off and on after the same replay. Scores were 0.47 and 0.65 across eight adapted conversations. Only three contributed to the partial cost comparison. | Separate retrieval quality from trigger choice. Include compaction and memory work when measuring total spend. |
| [Table 15](https://arxiv.org/pdf/2612.13801#page=37) compares eight harnesses on one model snapshot using MiniMax Code 0.8.0. Its score covered 229 of 230 assigned tasks while its resource average used 230. | Publish numerator, denominator and missing trials. Wippen was outside this comparison. Recheck the actual source revision at M5. |

## What to keep and what to revisit

### Keep the existing design

Use these 14 comparisons as regression checks. A different implementation in
another harness is insufficient reason to replace a working Wippen contract.

| Reference | Wippen behaviour to preserve |
|---|---|
| [1. Entrypoints](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/docs/architecture.md#L3) and [5. protocols](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/model-system/connectivity/discover-models.ts#L296) | The CLI and REPL share a [provider-neutral loop](architecture.md#four-protocols-one-loop). Adapters declare what they can do. |
| [3. Tool batches](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/third_party/pi-mono/packages/agent/src/agent-loop.ts#L424) and [34. subcall accounting](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/runner/ptc/run-code-tool.ts#L340) | Parallelise eligible reads, keep write barriers, pair each result with its call and account for cancellation even inside an aggregate operation. |
| [14. Stable prefixes](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/execution/turn-state-layer/prefix-freeze.ts#L33) and [24. older outputs](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/compaction/automatic-context-compactor.ts#L185) | Retain signed or encrypted state. Only mask eligible results with recoverable copies at recorded boundaries. |
| [25. Consolidation](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/memory-system/orchestration/consolidation/checkpoint.ts#L1) and [61. project rules](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime/src/project/instructions.ts#L6) | Preserve scoped instruction snapshots and user approval of memory proposals. Revisit resumable consolidation only if the work becomes multi-step. |
| [32. Uncertain outcomes](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/mcp/src/runtime/connection-pool.ts#L76) and [65. approval records](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/permission/permission-mode-mapping.ts) | An identical repeat after an uncertain external effect still needs human approval. A message, old approval or tool description grants no execution rights. |
| [62. Recovery](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/history/committed-history-writer.ts#L155) and [69. retention](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/session-system/storage-retention.ts#L3) | Retain single-writer replay, explicit archive and deletion choices and predictable file recovery. Surface storage costs before considering expiry. |
| [66. Shell isolation](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/config/src/sandbox-settings.ts#L13) and [67. network access](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/config/src/sandbox-config.ts#L32) | Keep platform-specific enforcement, explicit host-mode limits and destination-specific consent. Check the effective backend on each platform. |

### Later candidates

Revisit these 26 items at the next inventory. The last column identifies
when each group would help. Existing stage 6 goals retain their order.

| Area | Possible follow-ups | When to revisit |
|---|---|---|
| Model connections | [4. Opt-in connection probe](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/model-system/connectivity/test-connection.ts#L41), [7. timeout phases](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-core/src/pi-turn-runner/llm-stream-timeout.ts#L24), [9. repeated text detection](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-core/src/pi-turn-runner/llm-reply-loop-guard.ts#L62) | If listing models succeeds but generation fails, or users cannot tell a stalled stream from legitimate repeated output. |
| Session context | [12. Lightweight Q&A](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/harness/src/agent-host/execution/executor.ts#L750), [19. dated and paged recall](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/bunny/conversation-search/tools.ts#L13), [22. media budgets](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/context-manager/src/request-media.ts#L40) | When users need a tool-free session, finer navigation of long histories or a clear account of which attachments remain in context. |
| MCP lifecycle | [27. Connection diagnostics and OAuth](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/cli/mcp-command.ts), [30. catalog updates](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/mcp-disclosure/window.ts#L15) | When a real server requires interactive login or live changes. Test a replaced tool with the same name and a different schema. |
| File tools | [36. Ambiguous edit previews](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/core-tools/write-edit-tools.ts#L98), [37. read continuation](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/core-tools/read-tool.ts#L191) | If repeated reads or replacements are common, show match ranges and the next unread position while keeping exact edits. |
| Extensions | [39. Skill dependencies](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/shared/builtin-tool-namespaces.ts#L1), [40. reviewable installation](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/plugin/application.ts#L21), [41. more hook events](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/plugin-hooks/src/contracts.ts#L2) | When users need to inspect source, version, permissions or missing tools. Start with observation-only events and explicit failure behaviour. |
| Team workflows | [43. Artifact library](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/tui/features/bunny/library.ts), [51. optional goal verification](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-modules/goal/src/verification/verification-policy.ts#L18), [56. reply routing](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/channel-system/delivery/routing.ts#L39) | Once background work is reliable, connect each artifact to its producing task, show review cost and deliver results to the originating session. |
| Long interactions | [58. Temporary side questions](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/session-system/fork/side-history-boundary.ts#L14), [59. plan approval](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/plan/tool-guard.ts#L49), [60. diff-linked reviews](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/review/result.ts#L177) | Once input boundaries are stable, bind side questions, plans and findings to a specific history or code revision. |
| Local operation | [68. Terminal status](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/tui/platform/terminal-program-status.ts#L19), [70. Windows shell details](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/agent-shell/shell-snapshot.ts#L4), [77. installation diagnostics](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/update/prefix-update.ts#L21), [80. reviewable exports](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/tui/transcript/export.ts#L20) | If users need external progress indicators or reproducible reports. Keep private session material out of default diagnostics. |
| External clients | [72. Versioned events and SDKs](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/headless/events.ts#L68) | When another client needs a live interface beyond the current CLI, define cancellation and event compatibility before publishing an SDK. |
| Stage 6 | [74. Source-aware web retrieval](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/agent-tools/src/desktop/local-webfetch.ts), [75. browser and desktop actions](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/runtime/browser/headless-chrome-provider.ts) | Test page references, partial observations and recoverable failures in a browser first. Qualify desktop behaviour separately. |

### Outside the current scope

- [73. Editor integration over ACP](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/tui/src/acp/agent.ts#L890) waits for an editor use case and stable session, cancellation and approval semantics.
- [76. Scheduling and resident plugins](https://github.com/MiniMax-AI/minimax-code/blob/eccd4e06eef3dac11878fecdc33c034ef215b9f3/packages/local-runtime-v2/src/service/cron/orchestration/cron.service.ts) would require a resident service. Wippen remains a local command with a bounded lifetime under the [current scope](plan.md#feature-list).
