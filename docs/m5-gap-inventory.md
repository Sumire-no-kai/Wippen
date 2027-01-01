# M5 feature gap inventory (draft)

Checked on **2026-12-30**. This is the source review requested in the
[plan](plan.md). M5 remains open. The questions here are which parts of a
coding task Wippen can now finish and which omissions still merit a test.
A tool name, a source change or a longer feature list cannot establish a
higher pass rate.

## What changed for Wippen

At the [M2 baseline](m2-gap-inventory.md), a child could read files, and
reopening a session restored its history. The harness still lacked a built-in
way to undo an edit. The following changes affect that same job.

1. **Get permission to work.** [Scoped rules and modes](trying-wippen.md#configuration),
   [pre-tool vetoes](trying-wippen.md#pre-tool-hooks) and recorded decisions
   cover the stage 3 choices. The default shell and local stdio MCP boundary
   uses Seatbelt on macOS and bubblewrap on Linux. A confined shell gets a
   small environment and a broker for approved destinations. On native
   Windows, approved PowerShell runs with the user's permissions. Retain the
   explicit distinction. A host command and a confined command have different
   access to the network and environment.
2. **Continue through a long investigation.** [Saved output](session-format.md#saved-text-output),
   masking, compaction and [recall](stage-4-memory.md) let the agent look up
   earlier evidence. This extends M2's paging and image selection. A lost
   artifact or an unavailable original can still make a citation impossible
   to verify. Cross-session memory proposals need approval.
3. **Recover the right work.** [Branch and rewind](stage-4-checkpoints.md#implementation-status)
   separate conversation history from bounded file restoration. Preview
   shows conflicts before confirmation. A shell-only edit has no general
   inverse. Explicit uncertainty still matters if a request may have taken
   effect. Restoring a file cannot undo that request.
4. **Delegate and settle.** Children can work in the background, receive
   [corrections](messaging.md) and request permission. With [teams](stage-4-teams.md)
   enabled, a fixed lead owns the ledger, verifies the latest report and
   can hand the task on. Unresolved effects wait for a person. This addresses
   handoff without claiming a shared dependency scheduler, concurrent writers
   or automatic integration. [M4](m4-acceptance.md) records the fault tests.
5. **Account for the whole job.** The [ledger](../wippen/core/cost.py)
   distinguishes primary, delegated, review, compaction and failed charges.
   Missing usage or pricing can still leave totals unknown. Timings and
   model attempts are in the journal. At this pin Wippen has no general
   OpenTelemetry exporter.

## Changes in the comparison set

The source links compare the M2 revision of each named file with the
default-branch snapshot checked here. These are selected changes relevant
to coding tasks. A date here is a check date, not a release date.

| Harness | Change or confirmed continuity | Why it matters |
|---|---|---|
| Codex | [Earlier local compaction][before-codex-compact] handled errors locally. [Current compaction][now-codex-compact] passes a local-compaction phase and cancellation through a shared stream retry handler. | Account for retries during summarization as well as answer generation. |
| OpenCode | [Earlier revert][before-open-revert] already accepted a file toggle but captured an initial snapshot before planning. [Current revert][now-open-revert] validates the target first, offers a callback and skips that capture with files disabled. [Editing][now-open-edit] maps normalized matches back to original line endings. | Test conversation-only retries independently of file rollback. Compare edit recovery on mixed line endings. |
| Gemini CLI | [Earlier compression][before-gem-compact] already collapsed older results. [The current helper][now-gem-compact] can decline a rewrite below a caller-supplied minimum saving. The helper defaults that minimum to zero. | Measure bytes reclaimed and evidence lost before adding another cutoff. |
| Qwen Code | [Earlier delivery][before-qwen-teams] and [current delivery][now-qwen-teams] differ when a message joins a pending wake or waits for the next tool round. The current response distinguishes both from a resumed agent. | A sender needs to know whether help is running or still waiting. |
| DeepSeek Harness | [Earlier pruning][before-ds-prune] used the configured limits. [The current helper][now-ds-prune] can also take per-call head, tail and threshold limits. | A compiler error and a long test report may need different previews. Test whether the retained excerpt answers the next question. |
| Aider | The default branch is still at the [M2 commit][aider-pin]. The [ranked map][now-aider-map] and [automatic commit default][now-aider-autocommit] remain useful comparisons. | Finding callers and undoing an edit are separate choices. They need different evidence. |
| Claude Code | The [current documentation][cc-agent-teams] still describes experimental teams. [Subagent worktrees][cc-sub-agents] and [trace spans][cc-monitoring-usage] provide explicit comparison points. The earlier documentation was dated, so no introduction date is inferred. | Test separation of writers and the cost of coordination independently. |
| MiniMax Code | New to this inventory. Since the [December comparison](minimax-code-follow-ups.md), the repository pin changed. The [review tier function][now-mini-review] is unchanged at the two pins. It uses file count, bytes and criteria needing judgement. [Done checks][now-mini48] distinguish unchecked work. | A small edit can still break an interface. Judge the quality of evidence separately from diff size. |

## The same 48 questions

The rows follow [M2](m2-gap-inventory.md#source-revisions) in order, with
MiniMax Code added. Each labelled cell links to the relevant implementation, test,
configuration or project documentation at the checked revision. Claude Code
uses its live official documentation. The table describes the named surface,
including optional components. It does not assert that every platform,
provider or installed build enables it.

A short label states only the part confirmed. For example, a mailbox is
evidence for coordination, a URL rule for destination policy and a file
upload reference for handling attachments. None alone establishes a shared
scheduler, general shell confinement or durable media replay. A question
mark means the reviewed source did not settle the question. **Gap** marks
an absent built-in Wippen capability at this pin. The final column covers the local
MiniMax runtime, TUI, headless contract and named optional adapters.

### Calls and context

| Capability | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code | MiniMax Code |
|---|---|---|---|---|---|---|---|---|---|
| One-shot output | [Final JSON](trying-wippen.md) | [exec JSONL][codex-exec] | [JSON][open-std] | [stream JSON][gem-cli] | [stream JSON][qwen-vcli] | [JSON events][ds-run] | [message][aider-cli] | [print JSON][cc-cli-reference] | [exec contract][mini11] |
| Interactive interface | [Terminal](architecture.md#interactive-interface) | [status line][codex-status] | [footer][open-footer] | [footer][gem-footer] | [footer][qwen-footer] | [web UI][ds-webui] | [prompt][aider-input] | [custom][cc-statusline] | [TUI][mini1] |
| Streaming or interruption | [Both](messaging.md) | [event stream][codex-exec] | [cancel][open-batch] | [abort][gem-opts] | [interrupt][qwen-opts] | [event stream][ds-run] | [interrupt][aider-core] | [stream JSON][cc-cli-reference] | [events][mini72] |
| Model routing | [Four protocols](architecture.md#four-protocols-one-loop) | [Responses registry][codex-provider] | [catalog][open-provider] | [client][gem-core] | [registry][qwen-core] | [plugins][ds-provider] | [models][aider-models] | [deployments][cc-third-party-integrations] | [discovery][mini5] |
| Presets and endpoints | [DeepSeek, Kimi](trying-wippen.md#configuration) | [providers][codex-provider] | [models][open-provider] | [login modes][gem-login] | [providers][qwen-platform] | [providers][ds-platform] | [aliases][aider-models] | [platforms][cc-third-party-integrations] | [discovery][mini5] |
| Run bounds | [Turns, tokens, USD](messaging.md#when-does-a-task-get-a-new-budget) | ? | ? | [turns][gem-core] | [turns][qwen-vcli] | ? | ? | [print limits][cc-cli-reference] | [limit status][mini11] |
| Transient failure handling | [Bounded retries](architecture.md#tool-recovery-and-model-retries) | [retry config][codex-provider] | [retry policy][open-retry] | [backoff][gem-retry] | [backoff][qwen-retry] | [retry plugin][ds-retry] | [backoff][aider-core] | [retry limit][cc-env-vars] | [retry budget][mini6] |
| Usage and cache | [Provider counters](session-format.md) | [cached input][codex-stats] | [cache split][open-usage] | [cached tokens][gem-rec] | [stats][qwen-stats] | [attempt usage][ds-usage] | [cache hits][aider-core] | [cache stats][cc-statusline] | [cache split][mini11] |
| Money | [Known subtotal](../wippen/core/cost.py) | ? | [usage cost][open-usage] | ? | [estimate][qwen-stats] | ? | [session cost][aider-core] | [costs][cc-costs] | ? |
| Compression | [Native or handoff](context-management-results.md) | [compact][codex-compact] | [summary][open-compact] | [summary][gem-compact] | [summary][qwen-compact] | [compactor][ds-compact] | [summary][aider-hist] | [compact][cc-context-window] | [automatic][mini24] |
| Old output or images | [Mask and recall](../wippen/core/loop.py) | [image budget][codex-media] | [shorten outputs][open-compact] | [collapse results][gem-compact] | [image checks][qwen-compact] | [pruning][ds-prune] | [summary][aider-hist] | ? | [image cap][mini22] |

### Input and tools

| Capability | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code | MiniMax Code |
|---|---|---|---|---|---|---|---|---|---|
| Configuration | [Layered](architecture.md#run-configuration-and-trusted-sources) | [layers][codex-layers] | [discovery][open-cfgfiles] | [scopes][gem-settings] | [scopes][qwen-vsettings] | [profiles][ds-boot] | [files][aider-entry] | [scopes][cc-settings] | [sandbox config][mini67] |
| Project rules | [AGENTS.md](architecture.md#run-configuration-and-trusted-sources) | [ancestor walk][codex-inst] | [discovery][open-inst2] | [hierarchical rules][gem-cli] | [context files][qwen-core] | [instructions][ds-instruct] | [explicit files][aider-cmd] | [CLAUDE.md][cc-memory] | [AGENTS.md][mini61] |
| Path references | [Files and ranges](architecture.md#text-references) | [file search][codex-refs] | [file flag][open-std] | [@ paths][gem-refs] | [@ paths][qwen-refs] | [@ paths][ds-realref] | [add][aider-cmd] | [@ files][cc-common-workflows] | ? |
| Image input | [CLI and REPL](trying-wippen.md#everyday-commands-and-keys) | [flag][codex-exec] | [file][open-std] | [inline][gem-file] | [file][qwen-file] | [upload][ds-input] | [vision][aider-core] | [images][cc-common-workflows] | [image budget][mini22] |
| PDF input | [Route specific](session-format.md#attachments-and-content-blocks) | ? | [file][open-std] | [part][gem-file] | [pages][qwen-file] | ? | [model specific][aider-core] | [Read][cc-tools-reference] | [PDF reads][mini-local] |
| Archive and replay | [Digest validation](session-format.md#attachment-storage-and-deletion) | ? | ? | ? | ? | [upload refs only][ds-input] | ? | ? | ? |
| User screenshot | [macOS](trying-wippen.md#everyday-commands-and-keys) | ? | ? | ? | [web capture][qwen-web] | [browser][ds-browser] | [paste only][aider-cmd] | [desktop capture][cc-computer-use] | [browser][mini75] |
| Coding operations | [Read, edit, shell](architecture.md#built-in-tools-and-session-todos) | [handlers][codex-tools] | [edits][open-edit] | [registry][gem-core] | [registry][qwen-core] | [files][ds-fs] | [edit loop][aider-core] | [tools][cc-tools-reference] | [edits][mini31] |
| Bounded results | [Pages and archive](session-format.md#saved-text-output) | [truncation][codex-trunc] | [offset][open-read] | [limit][gem-page] | [offset][qwen-page] | [pages][ds-read] | ? | [PDF pages][cc-tools-reference] | [byte limit][mini35] |
| Plan or todos | [Session todos](architecture.md#built-in-tools-and-session-todos) | [plan][codex-tools] | [todos][open-todo] | [optional todos][gem-core] | [optional todos][qwen-core] | [todos][ds-todo] | ? | [tasks][cc-tools-reference] | [todos][mini26] |
| Concurrent tools | [Read groups](../wippen/core/tool_batches.py) | [parallel][codex-parallel] | ? | [scheduler][gem-scheduler] | [scheduler][qwen-scheduler] | ? | ? | ? | [parallel or serial][mini3] |
| Extra roots | [Additional roots](architecture.md#multiple-working-directories) | [writable][codex-cli] | ? | [include][gem-cli] | [include][qwen-vcli] | ? | [read-only][aider-cmd] | [add-dir][cc-cli-reference] | [worktrees][mini54] |

### Extensions and delegation

| Capability | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code | MiniMax Code |
|---|---|---|---|---|---|---|---|---|---|
| MCP transport | [stdio, HTTP](architecture.md#mcp-sessions-and-tools) | [stdio, HTTP][codex-mcpwire] | [local, remote][open-transport] | [stdio, HTTP][gem-transport] | [stdio, HTTP][qwen-transport] | [stdio, HTTP][ds-transport] | ? | [connections][cc-mcp] | [stdio, SSE][mini32] |
| Schema loading | [Route specific](architecture.md#deferred-loading-of-mcp-tool-definitions) | [search][codex-search] | ? | ? | [search][qwen-search] | [loader][ds-toolload] | ? | [search][cc-tools-reference] | [MCP deferral][mini28] |
| MCP images | [Route specific](session-format.md#attachments-and-content-blocks) | [images][codex-mcp] | ? | [images][gem-mcp] | [images][qwen-mcp] | [images][ds-mcp] | ? | ? | ? |
| Skills | [On demand](architecture.md#skills-and-custom-slash-commands) | [discovery][codex-skills] | [tool][open-useskill] | [activation][gem-core] | [manager][qwen-core] | [loader][ds-skill] | ? | [skills][cc-features-overview] | [catalog][mini38] |
| Commands | [Templates](trying-wippen.md#skills-and-custom-commands) | [built-ins][codex-slash] | [plugins][open-cmd] | [file commands][gem-loader] | [file commands][qwen-loader] | [plugins][ds-command] | [built-ins][aider-cmd] | [skills][cc-features-overview] | [slash menu][mini-slash] |
| Delegated work | [Child runs](messaging.md#who-owns-a-delegated-run) | [spawn][codex-fork] | [jobs][open-task] | [agent][gem-agent] | [forked agent][qwen-agents] | [subagent][ds-sub] | [editor role][aider-architect] | [subagents][cc-sub-agents] | [assignment queue][mini44] |
| Coordination | [Opt-in lead](stage-4-teams.md) | [mailbox][codex-mail] | ? | ? | [team messages][qwen-teams] | [board][ds-teams] | ? | [experimental teams][cc-agent-teams] | [queue][mini44] |

### Policy and recovery

| Capability | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code | MiniMax Code |
|---|---|---|---|---|---|---|---|---|---|
| Hooks | [Pre-tool veto](trying-wippen.md#pre-tool-hooks) | [pre/post][codex-hooks] | [tool plugins][open-hooks] | [before/after][gem-hooks] | [pre-tool][qwen-hooks] | [ACP veto test][ds-hooks] | ? | [lifecycle][cc-features-overview] | [start, pre/post][mini41] |
| Approval rules | [Scoped](trying-wippen.md#configuration) | [approvals][codex-tools] | [rules][open-permission] | [policy][gem-policy] | [approval mode][qwen-vcli] | [approval][ds-approve] | [confirmation][aider-cli] | [permissions][cc-permissions] | [modes][mini65] |
| Planning | [Plan restrictions](trying-wippen.md#configuration) | [no mutation prompt][codex-plan] | [plan file][open-plan] | [policy][gem-plan] | [shell rule][qwen-plan] | [mode][ds-plan] | [ask][aider-cmd] | [plan][cc-common-workflows] | [guard][mini59] |
| Shell boundary | [OS dependent](trying-wippen.md#what-you-need) | [sandbox][codex-sandbox] | ? | [manager][gem-core] | [backends][qwen-vsandbox] | [sandbox][ds-sandbox] | ? | [Bash][cc-sandboxing] | [settings][mini66] |
| Destination checks | [Broker grants](stage-3-sandbox-design.md#b-where-network-policy-is-enforced) | [domain rules][codex-net] | [web URLs][open-permdoc] | [proxy][gem-net] | [proxy][qwen-net] | ? | ? | [network][cc-sandboxing] | [deny or allow all][mini67] |
| Secret handling | [Path and env](trying-wippen.md#what-the-model-can-do-and-what-asks-first) | [broker][codex-secrets] | [file rules][open-permdoc] | [environment][gem-secret] | [environment][qwen-secret] | [proxy][ds-secret] | [log scrub][aider-entry] | [rules][cc-permissions] | ? |
| Audit | [Decisions](session-format.md) | [network audit][codex-audit] | [replies][open-permission] | [telemetry][gem-audit] | [decision ring][qwen-vaudit] | [approvals][ds-approve] | ? | [events][cc-monitoring-usage] | ? |
| Durable record | [JSONL](../wippen/core/events.py) | [rollout][codex-roll] | [revert state][open-revert] | [recorder][gem-rec] | [recorder][qwen-rec] | [JSONL][ds-store] | [history][aider-cli] | [transcript][cc-checkpointing] | [history][mini62] |
| Resume | [Journal replay](trying-wippen.md#continue-later) | [resume][codex-cli] | [continue][open-std] | [command][gem-resume] | [command][qwen-resume] | [resume test][ds-resume] | [history][aider-cli] | [resume][cc-cli-reference] | [resume event][mini72] |
| Fork history | [Branch](stage-4-checkpoints.md#implementation-status) | [fork][codex-cli] | [fork][open-std] | ? | ? | [prefix][ds-fork] | ? | [fork][cc-cli-reference] | ? |
| File restoration | [Preview, undo](trying-wippen.md#drafts-and-restore-points) | [patch reversal][codex-working] | [snapshot][open-revert] | [checkpoint][gem-restore] | [restore][qwen-restore] | ? | [Git undo][aider-cmd] | [rewind][cc-checkpointing] | [preview, apply][mini63] |
| Cross-session memory | [Reviewed](stage-4-memory.md) | [memory UI][codex-slash] | [home memory][open-memory] | [tool][gem-memory] | [tool][qwen-memory] | ? | [history only][aider-cli] | [auto memory][cc-memory] | [consolidate][mini25] |

### Observability and other interfaces

| Capability | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code | MiniMax Code |
|---|---|---|---|---|---|---|---|---|---|
| Timing and traces | [Timings](architecture.md#how-the-event-log-supports-replay-and-evaluation) | [spans][codex-parallel] | ? | [stats][gem-stats] | [stats][qwen-stats] | [model, tool, TTFT][ds-stats] | ? | [spans][cc-monitoring-usage] | ? |
| Web content | [Gap](plan.md) | [hosted search][codex-web] | [URL rule][open-permdoc] | [fetch][gem-url] | [fetch][qwen-url] | [browser][ds-browser] | [web][aider-cmd] | [web tools][cc-tools-reference] | [fetch][mini74] |
| Desktop actions | [Gap](plan.md) | ? | ? | ? | ? | [driver][ds-cua] | ? | [macOS CLI][cc-computer-use] | ? |
| Editor integration | [Gap](plan.md) | [IDE context][codex-ide] | [extension][open-ide] | [companion][gem-ide] | [companion][qwen-ide] | ? | [watch][aider-cli] | [VS Code][cc-vs-code] | [ACP][mini73] |
| Repository map | [Gap](plan.md) | ? | ? | ? | ? | ? | [ranked map][aider-map] | ? | ? |
| Automatic commits | [Gap](plan.md) | ? | ? | ? | ? | ? | [default on][aider-autocommit] | ? | ? |

## Which gaps can change a coding outcome?

Consider a rename that breaks a distant caller. A symbol map could help
find the caller, a narrow replacement could avoid the wrong edit, and a
saved test failure could prevent the agent from declaring victory after
compaction. They fail at different steps. Test them separately.

| Priority | Decision proposed to the author | Evidence that would change it |
|---|---|---|
| First | **Improve edit feedback before relaxing matching.** Keep [one matching span](trying-wippen.md#what-the-model-can-do-and-what-asks-first). Compare showing candidate ranges or the next unread offset against the current error. | Replay failed edits against the original file versions. Score the intended span, wrong matches and extra reads. A recovered edit that picks the wrong site fails. |
| First | **Keep failure evidence available.** Evaluate whether a bounded result, its saved copy and recall preserve the last failing test and the original requirement after a long tool sequence. | Hold task, tool output and model replies fixed. Check facts before and after compaction and restart, counting missing artifacts separately. Reject a smaller request if it loses required evidence. |
| First | **Keep interrupted work and costs explainable.** Measure retries, tool outcomes and review separately. Prefer offline trace export over another runtime dependency. | Interrupt before output and after the first fragment. Reopen and count visible text, paired results and known charges exactly once. Preserve unknown usage. A trace should reproduce the journal totals without exposing content by default. |
| Next | **Prototype the planned symbol map offline.** Compare ranked definitions and callers against file search with the same context budget. | Measure correct file and caller retrieval, stale references after an edit, bytes and elapsed time. Include small projects where a map adds overhead. |
| Conditional | **Keep the single writer and fixed lead.** Retain opt-in team checks. Defer peer claiming, automatic integration and general dependency scheduling. | Compare completed work including review, conflicts, rework and human intervention. Require no stale acceptance and no lost updates before revisiting [writer isolation](../bench/writer_isolation.md). |
| Later | **Keep automatic commits optional and unscheduled.** An unrelated staged file must never enter an agent commit. Prefer checkpoint preview for ordinary recovery. | Revisit if users need a durable Git boundary. First demonstrate exact ownership on a dirty index, interrupted commits and shell-created files. |
| Later | **Keep web retrieval and browser actions in stage 6.** Desktop control follows a demonstrated browser need. | A coding task must depend on external documentation or a rendered state that local files and test output cannot establish. Require destination checks, disclosure controls and replay evidence. |
| Later | **Defer IDE integration and additional hook events.** Current file tools, CLI and pre-tool checks are the starting point. | Name a client workflow or post-edit check that cannot be expressed through the current boundary. Specify cancellation, trusted code and compatibility before adding a live protocol. |

## Other MiniMax follow-ups

Keep the [14 existing contracts](minimax-code-follow-ups.md#keep-the-existing-design)
as regression targets. For the [later candidates](minimax-code-follow-ups.md#later-candidates),
the priority table covers edit recovery (36, 37), more hooks (41), web and
browser work (74, 75) and a client protocol (72). For the rest I recommend
the following conditions before scheduling work.

- **Connection and MCP diagnostics (4, 7, 9, 27, 30).** Prefer recording
  which phase failed. Add connection probes, reply guards, interactive
  login or live catalog changes only for a reproducible failure. Check that
  a catalog change cannot silently reuse an old permission.
- **Context and skills (12, 19, 22, 39, 40).** Keep the current model route,
  recall and skill discovery while measuring missed facts, displaced media
  and unnecessary catalog bytes. Installation or dependency resolution
  needs a trusted source, an explicit approval and a concrete user workflow.
- **Review and long interactions (43, 51, 56, 58, 59, 60).** Preserve the
  objective revision and current report identity. Evaluate whether a second
  check finds missed criteria or stale evidence before adding review levels,
  alternate reply routing, plan gates or a shared artifact library.
- **Local operation (68, 70, 77, 80).** Prefer an observed setup or terminal
  problem over another indicator. Any export needs a review of what leaves
  the machine. Evaluate native Windows separately from WSL.

## Before closing M5

Refresh the links and the Wippen column against the release actually tested.
A changed default or a new tool can make an older result incomparable.
Keep the [evaluation cohorts and conditions](plan.md#stages-and-milestones)
separate and report failures and unknowns. This inventory uses no benchmark
statements, trial logs, provider calls or inferred scores. The author still
decides what to schedule and whether the milestone is reached.

## Revisions

The [first inventory](m2-gap-inventory.md#source-revisions) preserves the
earlier pins and the 2026-12-01 documentation date. For this review the
GitHub links below identify immutable source revisions. Official Claude Code
pages are dated observations and can change in place.

- [Wippen at `6b802f79e`](https://github.com/Sumire-no-kai/Wippen/tree/6b802f79eb38f55b2b94069e619b3dc1c1d54429)
- [Codex at `cfbdbdcc4`](https://github.com/openai/codex/tree/cfbdbdcc4a6308425c91e70d30fca332f1bdd530)
- [OpenCode at `dd518ef3e`](https://github.com/anomalyco/opencode/tree/dd518ef3e2502cdefb33bdae0aef0e0013e1b845)
- [Gemini CLI at `d27a93168`](https://github.com/google-gemini/gemini-cli/tree/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1)
- [Qwen Code at `1bab539a7`](https://github.com/QwenLM/qwen-code/tree/1bab539a7177488b5ec2bc22cffafaa67418c517)
- [DeepSeek Harness at `c66d09512`](https://github.com/deepseek-ai/deepseek-harness/tree/c66d0951286d8351e85186dc50d660ae2703ba4c)
- [Aider at `5dc9490bb`](https://github.com/Aider-AI/aider/tree/5dc9490bb35f9729ef2c95d00a19ccd30c26339c)
- [MiniMax Code at `83d6ef829`](https://github.com/MiniMax-AI/minimax-code/tree/83d6ef829e74471eef2ab0adfac9fad361c71967)
- [Claude Code][cc-features-overview] checked 2026-12-30

[aider-architect]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/architect_coder.py
[aider-autocommit]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py
[aider-cli]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py
[aider-cmd]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/commands.py
[aider-core]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py
[aider-entry]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/main.py
[aider-hist]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/history.py
[aider-input]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/io.py
[aider-map]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py
[aider-models]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/models.py
[aider-pin]: https://github.com/Aider-AI/aider/tree/5dc9490bb35f9729ef2c95d00a19ccd30c26339c
[before-codex-compact]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/compact.rs
[before-ds-prune]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/compaction/compaction-tool-result-pruner/src/index.ts
[before-gem-compact]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/chatCompressionService.ts
[before-open-revert]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/revert.ts
[before-qwen-teams]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/harness/core/src/agents/teams/agent-team-tools.ts
[cc-agent-teams]: https://code.claude.com/docs/en/agent-teams
[cc-checkpointing]: https://code.claude.com/docs/en/checkpointing
[cc-cli-reference]: https://code.claude.com/docs/en/cli-reference
[cc-common-workflows]: https://code.claude.com/docs/en/common-workflows
[cc-computer-use]: https://code.claude.com/docs/en/computer-use
[cc-context-window]: https://code.claude.com/docs/en/context-window
[cc-costs]: https://code.claude.com/docs/en/costs
[cc-env-vars]: https://code.claude.com/docs/en/env-vars
[cc-features-overview]: https://code.claude.com/docs/en/features-overview
[cc-mcp]: https://code.claude.com/docs/en/mcp
[cc-memory]: https://code.claude.com/docs/en/memory
[cc-monitoring-usage]: https://code.claude.com/docs/en/monitoring-usage
[cc-permissions]: https://code.claude.com/docs/en/permissions
[cc-sandboxing]: https://code.claude.com/docs/en/sandboxing
[cc-settings]: https://code.claude.com/docs/en/settings
[cc-statusline]: https://code.claude.com/docs/en/statusline
[cc-sub-agents]: https://code.claude.com/docs/en/sub-agents
[cc-third-party-integrations]: https://code.claude.com/docs/en/third-party-integrations
[cc-tools-reference]: https://code.claude.com/docs/en/tools-reference
[cc-vs-code]: https://code.claude.com/docs/en/vs-code
[codex-audit]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/exec-server/src/client/network_policy_audit.rs
[codex-cli]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/cli/src/main.rs
[codex-compact]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/compact.rs
[codex-exec]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/exec/src/cli.rs
[codex-fork]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/handlers/multi_agents_v2/spawn.rs
[codex-hooks]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/hooks/src/lib.rs
[codex-ide]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tui/src/ide_context.rs
[codex-inst]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/agents_md.rs
[codex-layers]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/config/src/lib.rs
[codex-mail]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/agent/control/mailbox.rs
[codex-mcp]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/handlers/mcp.rs
[codex-mcpwire]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/codex-mcp/src/mcp/mod.rs
[codex-media]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/compact_remote_v2_media.rs
[codex-net]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/network-proxy/src/network_policy.rs
[codex-parallel]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/parallel.rs
[codex-plan]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/collaboration-mode-templates/templates/plan.md
[codex-provider]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/model-provider-info/src/lib.rs
[codex-refs]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tui/src/file_search.rs
[codex-roll]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/session/rollout_reconstruction.rs
[codex-sandbox]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/sandboxing/src/lib.rs
[codex-search]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tools/src/tool_search.rs
[codex-secrets]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/network-proxy/src/credential_broker.rs
[codex-skills]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/skills/src/lib.rs
[codex-slash]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tui/src/slash_command.rs
[codex-stats]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/exec/src/event_processor_with_jsonl_output.rs
[codex-status]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/tui/src/app/status_line_settings.rs
[codex-tools]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/handlers/mod.rs
[codex-trunc]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/tests/suite/truncation.rs
[codex-web]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/tools/spec_plan.rs
[codex-working]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/git-utils/src/apply.rs
[ds-approve]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/interaction/user-approval/src/index.ts
[ds-boot]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/boot/app-boot/src/profile.ts
[ds-browser]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/experimental/browser-use-playwright-mcp/src/index.ts
[ds-command]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/compaction/command-compact/src/index.ts
[ds-compact]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/compaction/compaction-basic/src/index.ts
[ds-cua]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/experimental/computer-use-cua-driver-mcp/src/index.ts
[ds-fork]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/session/src/fork.ts
[ds-fs]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/fs/tool-fs/src/index.ts
[ds-hooks]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/apps/cli/tests/profiles/acp/tests/hooks.e2e.ts
[ds-input]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/attachment/attachment/src/admission.ts
[ds-instruct]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/context/agent-instructions/src/files.ts
[ds-mcp]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/mcp/mcp-client/src/tools.ts
[ds-plan]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/plan/plan-mode/README.md
[ds-platform]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/user/guide/providers.md
[ds-provider]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-pi-ai/src/provider.ts
[ds-prune]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/compaction/compaction-tool-result-pruner/src/index.ts
[ds-read]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/fs/tool-fs/src/read.ts
[ds-realref]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/context/file-reference/src/index.ts
[ds-resume]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/apps/cli/tests/profiles/headless/tests/resume.e2e.ts
[ds-retry]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-retry/src/index.ts
[ds-run]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/bundle/headless/src/json-stream.ts
[ds-sandbox]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/sandbox/sandbox-local/src/index.ts
[ds-secret]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/user/guide/network-proxy.md
[ds-skill]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/skill/tool-skill/src/index.ts
[ds-stats]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/session/session-stats/src/index.ts
[ds-store]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/session/session-persistence-jsonl/src/index.ts
[ds-sub]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/subagent/tool-subagent/src/index.ts
[ds-teams]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/team/tool-agent-team/src/index.ts
[ds-todo]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/apps/cli/tests/profiles/headless/tests/todo-write.e2e.ts
[ds-toolload]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/mcp/mcp-client/src/tool-loading.ts
[ds-transport]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/mcp/mcp-client/src/transport.ts
[ds-usage]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/token-meter/src/turn-usage.ts
[ds-webui]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/README.md
[gem-agent]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/agents/agent-tool.ts
[gem-audit]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/telemetry/types.ts
[gem-cli]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/config/config.ts
[gem-compact]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/context/chatCompressionService.ts
[gem-core]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/config/config.ts
[gem-file]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/utils/fileUtils.ts
[gem-footer]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/config/footerItems.ts
[gem-hooks]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/hooks/types.ts
[gem-ide]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/ide/ide-client.ts
[gem-loader]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/services/FileCommandLoader.ts
[gem-login]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/core/contentGenerator.ts
[gem-mcp]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/tools/mcp-tool.ts
[gem-memory]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/tools/memoryTool.ts
[gem-net]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/docs/examples/proxy-script.md
[gem-opts]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/nonInteractiveCli.ts
[gem-page]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/tools/read-file.ts
[gem-plan]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/policy/policies/plan.toml
[gem-policy]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/policy/policy-engine.ts
[gem-rec]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/services/chatRecordingService.ts
[gem-refs]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/ui/hooks/atCommandProcessor.ts
[gem-restore]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/ui/commands/restoreCommand.ts
[gem-resume]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/ui/commands/resumeCommand.ts
[gem-retry]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/utils/retry.ts
[gem-scheduler]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/scheduler/scheduler.ts
[gem-secret]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/services/environmentSanitization.ts
[gem-settings]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/config/settings.ts
[gem-stats]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/cli/src/ui/commands/statsCommand.ts
[gem-transport]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/tools/mcp-client.ts
[gem-url]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/tools/web-fetch.ts
[mini-local]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-tools/src/desktop/local-pi-tools.ts
[mini-slash]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/tui/src/tui/engine/components/editor.ts
[mini1]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/docs/architecture.md
[mini11]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/tui/src/headless/contract.ts
[mini22]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-modules/context-manager/src/request-media.ts
[mini24]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/harness/src/compaction/automatic-context-compactor.ts
[mini25]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/memory-system/orchestration/consolidation/checkpoint.ts
[mini26]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-modules/system-reminder/src/todo-state.ts
[mini28]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-tools/src/mcp-disclosure/plan.ts
[mini3]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/third_party/pi-mono/packages/agent/src/agent-loop.ts
[mini31]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-core/src/tools/edit-prepare-arguments.ts
[mini32]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-modules/mcp/src/runtime/connection-pool.ts
[mini35]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/harness/src/agent-host/execution/ptc/structured-return.ts
[mini38]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-modules/context-manager/src/skill-catalog.ts
[mini41]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-modules/plugin-hooks/src/contracts.ts
[mini44]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/assignment/orchestration/assignment-queue.ts
[mini5]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/model-system/connectivity/discover-models.ts
[mini54]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/assignment/orchestration/execution-location.ts
[mini59]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/plan/tool-guard.ts
[mini6]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-core/src/pi-turn-runner/llm-retry.ts
[mini61]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime/src/project/instructions.ts
[mini62]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/harness/src/agent-host/history/committed-history-writer.ts
[mini63]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime/src/turns/diff-rewind.ts
[mini65]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/permission/permission-mode-mapping.ts
[mini66]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/config/src/sandbox-settings.ts
[mini67]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/config/src/sandbox-config.ts
[mini72]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/tui/src/headless/events.ts
[mini73]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/tui/src/acp/agent.ts
[mini74]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/agent-tools/src/desktop/local-webfetch.ts
[mini75]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/tui/src/runtime/browser/headless-chrome-provider.ts
[now-aider-autocommit]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py#L439-L444
[now-aider-map]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py#L513-L530
[now-codex-compact]: https://github.com/openai/codex/blob/cfbdbdcc4a6308425c91e70d30fca332f1bdd530/codex-rs/core/src/compact.rs#L409-L419
[now-ds-prune]: https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/compaction/compaction-tool-result-pruner/src/index.ts#L85-L96
[now-gem-compact]: https://github.com/google-gemini/gemini-cli/blob/d27a9316881a8e3d9d63bdfc8576422b0cd0a9d1/packages/core/src/context/chatCompressionService.ts#L404-L426
[now-mini-review]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/assignment/review-checks/review-tier.ts#L41-L55
[now-mini48]: https://github.com/MiniMax-AI/minimax-code/blob/83d6ef829e74471eef2ab0adfac9fad361c71967/packages/local-runtime-v2/src/service/assignment/review-checks/done-checks.ts#L27-L38
[now-open-edit]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/tool/plugin/edit.ts#L179-L195
[now-open-revert]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/revert.ts#L26-L51
[now-qwen-teams]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/harness/core/src/agents/teams/agent-team-tools.ts#L939-L950
[open-batch]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/cli/src/run/noninteractive.ts
[open-cfgfiles]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/config/discovery.ts
[open-cmd]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/command.ts
[open-compact]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/compaction.ts
[open-edit]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/tool/plugin/edit.ts
[open-footer]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/tui/src/feature-plugins/prompt/footer.tsx
[open-hooks]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/plugin/hooks.ts
[open-ide]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/sdks/vscode/src/extension.ts
[open-inst2]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/config/plugin/instruction.ts
[open-memory]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/plugin/home-memory.ts
[open-permdoc]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/services/site/src/docs/content/permissions.mdx
[open-permission]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/permission.ts
[open-plan]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/services/site/src/docs/content/agents.mdx
[open-provider]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/plugin/models-dev.ts
[open-read]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/tool/plugin/read.ts
[open-retry]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/runner/retry.ts
[open-revert]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/revert.ts
[open-std]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/cli/src/run/run.ts
[open-task]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/subagent-job.ts
[open-todo]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/tool/plugin/todo.ts
[open-transport]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/mcp/connection.ts
[open-usage]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/session/usage.ts
[open-useskill]: https://github.com/anomalyco/opencode/blob/dd518ef3e2502cdefb33bdae0aef0e0013e1b845/packages/core/src/tool/plugin/skill.ts
[qwen-agents]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/agents/forkedAgent.ts
[qwen-compact]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/services/chatCompressionService.ts
[qwen-core]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/config/config.ts
[qwen-file]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/utils/fileUtils.ts
[qwen-footer]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/ui/components/Footer.tsx
[qwen-hooks]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/hooks/types.ts
[qwen-ide]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/ide/ide-client.ts
[qwen-loader]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/services/FileCommandLoader.ts
[qwen-mcp]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/mcp-tool.ts
[qwen-memory]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/manage-memory.ts
[qwen-net]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/docs/users/features/sandbox.md
[qwen-opts]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/nonInteractiveCli.ts
[qwen-page]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/read-file.ts
[qwen-plan]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/core/plan-mode-shell-policy.ts
[qwen-platform]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/providers/all-providers.ts
[qwen-rec]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/services/chatRecordingService.ts
[qwen-refs]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/ui/hooks/atCommandProcessor.ts
[qwen-restore]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/ui/commands/restoreCommand.ts
[qwen-resume]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/ui/commands/resumeCommand.ts
[qwen-retry]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/utils/retry.ts
[qwen-scheduler]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/core/coreToolScheduler.ts
[qwen-search]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/tool-search.ts
[qwen-secret]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/utils/sanitize-child-env.ts
[qwen-stats]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/cli/src/ui/commands/statsCommand.ts
[qwen-teams]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/harness/core/src/agents/teams/agent-team-tools.ts
[qwen-transport]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/mcp-client.ts
[qwen-url]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/core/src/tools/web-fetch.ts
[qwen-vaudit]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/serve/src/permission-audit.ts
[qwen-vcli]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/serve/src/support/config/config.ts
[qwen-vsandbox]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/serve/src/support/config/sandboxConfig.ts
[qwen-vsettings]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/settings/src/config/settings.ts
[qwen-web]: https://github.com/QwenLM/qwen-code/blob/1bab539a7177488b5ec2bc22cffafaa67418c517/packages/browser-use/src/playwright/screenshot.ts
