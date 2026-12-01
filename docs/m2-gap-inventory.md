# M2 feature gap inventory

Research baseline, checked on **2026-12-01**, against merged [Wippen at `c486a93`](https://github.com/Sumire-no-kai/Wippen/tree/c486a93ace03a987f14861e49011fc723dc06437). This snapshot includes session cost reporting and the stateless Gemini text/tool adapter. Image and PDF references in a prompt still supply paths, and MCP image results still become text notices. The approved v2 attachment format is a specification at this revision.

Each linked cell names the behavior its source establishes. **Gap** identifies a Wippen feature missing at the pinned revision. **Partial** or a narrower description identifies the part that exists. A **?** means that comparable behavior could not be confirmed in the reviewed sources. The comparison covers the named CLI or harness and its own optional components. Provider support, profile, platform and feature flags can change what is available in an installed copy. This is a source review. It contains no comparative measurements.

| Feature | Wippen | Codex | OpenCode | Gemini CLI | Qwen Code | DeepSeek Harness | Aider | Claude Code |
|---|---|---|---|---|---|---|---|---|
| Terminal and machine-readable one-shot output | [One final JSON object][w-guide] | [exec JSONL][codex-exec] | [run JSON events][open-std] | [JSON or stream-json][gem-cli] | [JSON or stream-json][qwen-cli] | [Headless JSON events][ds-run] | [One-shot text][aider-cli] | [Print mode with JSON formats][claude-cli] |
| Interactive terminal and status line | [Line-based REPL with live status][w-guide] | [Configurable TUI status line][codex-status] | [Terminal footer with context and cost][open-footer] | [Configurable footer with workspace, model and quota][gem-footer] | [Terminal footer with approval mode and context usage][qwen-footer] | [Browser UI verified (terminal status unconfirmed)][ds-webui] | [Interactive terminal prompt][aider-input] | [Custom status line in the terminal][claude-status] |
| Streaming and interrupting a running request | [Stream to stderr and interrupt a turn][w-guide] | [JSONL run events][codex-exec] | [Interrupt active sessions][open-batch] | [Stream with abort handling][gem-opts] | [Stream with turn interruption][qwen-opts] | [Headless event projection][ds-run] | [Streaming and keyboard interrupt][aider-core] | [Partial messages in stream-json][claude-cli] |
| Model protocols and routing | [Four adapters, including stateless Gemini text/tools][w-guide] | [Responses provider registry][codex-provider] | [Provider catalog][open-provider] | [Gemini client configuration][gem-core] | [Custom provider protocols][qwen-core] | [Provider plugins][ds-provider] | [Configurable models via LiteLLM][aider-models] | [Claude deployment options][claude-cli] |
| Built-in platform or model presets | [DeepSeek and Kimi presets with a user-supplied model][w-guide] | [Hosted and local provider presets][codex-provider] | [Provider and model catalog][open-provider] | [Google login, Gemini API key, Vertex AI or gateway][gem-login] | [Presets including DeepSeek and Moonshot][qwen-platform] | [Built-in provider catalog and custom profiles][ds-platform] | [Model aliases including DeepSeek and Gemini][aider-models] | [Built-in Bedrock, Google Cloud and Foundry deployment options][claude-platform] |
| Per-message or session bounds | [Optional turn/token bounds (cost cap pending)][w-limit] | ? | ? | [Session turn cap][gem-core] | [Session turn cap][qwen-cli] | ? | ? | [Max turns and USD budget in print mode][claude-cli] |
| Retrying transient model failures | [Gap · SDK retries disabled][w-arch] | [Provider request retries][codex-provider] | [Session retry policy][open-retry] | [Backoff helper][gem-retry] | [Backoff helper][qwen-retry] | [Model retry plugin][ds-retry] | [Bounded backoff][aider-core] | [CLAUDE_CODE_MAX_RETRIES defaults to 10, with earlier cutoffs for some errors][claude-retries] |
| Usage and cache accounting | [Provider counters in event log][w-arch] | [Input, cached, output, reasoning][codex-stats] | [Cache reads and writes][open-usage] | [Cached content tokens][gem-rec] | [Cached tokens in stats][qwen-stats] | [Per-attempt cache buckets][ds-usage] | [Token and cache counters][aider-core] | [Cache reads and writes][claude-cache] |
| Session cost in money | [USD in status line, /usage and JSON][w-guide] · [Gemini unpriced][w-price] | ? | [Provider cost or catalog estimate][open-usage] | [Usage stats, USD unverified][gem-stats] | [Estimated USD when priced][qwen-stats] | ? | [Message and session USD][aider-core] | [Usage and cost reporting][claude-cost] |
| Context compression | [Manual and automatic on Messages and Responses only][w-manual] | [Automatic and explicit][codex-compact] | [Automatic, overflow, manual][open-compact] | [Threshold][gem-compact] + [/compress][gem-cmd] | [Threshold][qwen-compact] + [/compress][qwen-cmd] | [Engine][ds-compact] + [command][ds-command] | [History summaries][aider-hist] | [Automatic and /compact][claude-context] |
| Old tool output and old images | [Partial · old Anthropic tool results only][w-clear] | [Retained-media budgeting][codex-media] | [Summarizes older context][open-compact] | [Collapses older function responses][gem-compact] | [Tool-image overflow trigger][qwen-compact] | [Tool result pruning][ds-prune] + [image offload][ds-media] | [General history summaries][aider-hist] | ? |
| Layered configuration | [User, project and CLI settings][w-cfg] | [Config layers and trust][codex-layers] | [Global and project discovery][open-cfgfiles] | [User, workspace and system][gem-settings] | [User and workspace settings][qwen-settings] | [Bundles, profile and launcher layers][ds-boot] | [Home, Git root and cwd][aider-entry] | [User, project and managed settings][claude-settings] |
| Project instruction files | [AGENTS.md in workdir, added roots opt in][w-guide] | [AGENTS.md ancestor walk][codex-inst] | [Instruction discovery with global fallback][open-inst2] | [Hierarchical context files][gem-cli] | [Hierarchical context files][qwen-cli] | [Scoped instruction discovery][ds-instruct] | [Explicit read-only context][aider-cmd] | [CLAUDE.md and scoped rules][claude-memory] |
| Reference local files or directories in a prompt | [Text, line range or directory listing][w-refs] | [File search][codex-refs] | [File argument][open-std] | [@ path or glob][gem-refs] | [@ path or MCP resource][qwen-refs] | [Agent-scoped @ discovery][ds-ref] | [/add and /read-only][aider-cmd] | [@ file references][claude-flow] |
| User image input | [Gap · @ supplies the path][w-refs] | [CLI image argument][codex-exec] | [Image file argument][open-std] | [Inline image part][gem-file] | [Image processing][qwen-file] | [RPC admission for browser image uploads][ds-input] | [Vision-capable model][aider-core] | [Image paste or path][claude-flow] |
| PDF content | [Gap · @ supplies the path][w-refs] | ? | [PDF file argument][open-std] | [PDF as a model part][gem-file] | [Text or rendered page path][qwen-file] | ? | [Model-dependent PDF input][aider-core] | [Read a PDF or page range][claude-tools] |
| Archiving the original attachment for replay | [Gap · approved v2 format][w-fmt] | ? | ? | ? | ? | [RPC admission returns durable references for browser uploads][ds-input] | ? | [Original MCP images can be saved][claude-mcp] |
| OS screenshot attached to the next prompt | [Gap · no /screenshot][w-guide] | ? | ? | ? | [Browser screenshot only verified][qwen-web] | [Browser driver only verified][ds-browser] | [Clipboard paste only verified][aider-cmd] | [Computer-use screenshot only verified][claude-cua] |
| Coding operations | [File read/write/edit, shell, glob and grep][w-built] | [Patch and command handlers][codex-tools] | [Read][open-read] + [edit][open-edit] + [shell][open-shell] | [Registered file and shell tools][gem-core] | [Registered coding tools][qwen-core] | [File tools][ds-fs] + [bash][ds-loop] | [Edit-format loop][aider-core] + [/run][aider-cmd] | [File, search and shell tools][claude-tools] |
| Truncating and paging tool results | [Paged file reads and shell output capped with an omission notice][w-guide] | [Caps shell output before the next request][codex-trunc] | [File reads accept an offset and limit][open-read] | [Bounded file reads with continuation instructions][gem-page] | [Bounded file reads with continuation instructions][qwen-page] | [File reads bounded by offset and limit][ds-read] | [User opts in to command output (paging unconfirmed)][aider-cmd] | [Paged file reads and bounded shell output][claude-tools] |
| Model-visible plan or todo list | [Session todos][w-built] | [Plan update tool][codex-tools] | [todowrite][open-todo] | [WriteTodos when enabled][gem-core] | [TodoWrite][qwen-core] | [todo_write plugin][ds-todo] | ? | [Task tools][claude-tools] |
| Concurrent tool execution | [Consecutive safe reads with write barriers][w-batch] | [Parallel or exclusive lock][codex-parallel] | ? | [Contiguous eligible calls][gem-scheduler] | [Contiguous safe calls][qwen-scheduler] | ? | ? | ? |
| Multiple working directories | [Startup or /add-dir with guarded config loading][w-guide] | [Additional writable roots][codex-cli] | ? | [Additional workspace directories][gem-cli] | [Additional workspace directories][qwen-cli] | ? | [Read-only files outside the primary tree][aider-cmd] | [--add-dir][claude-cli] |
| MCP client transports | [stdio and Streamable HTTP][w-mcp] | [stdio and Streamable HTTP][codex-mcpwire] | [Local and remote connections][open-transport] | [stdio and Streamable HTTP][gem-transport] | [stdio and Streamable HTTP][qwen-transport] | [stdio and Streamable HTTP][ds-transport] | ? | [Local stdio and remote HTTP][claude-mcp] |
| Deferred model-facing tool schemas | [Supported routes defer, others send upfront][w-load] | [Tool search][codex-search] | ? | ? | [Deferred schema search][qwen-search] | [Per-server loader][ds-toolload] | ? | [Model-dependent tool search][claude-mcp] |
| Images returned by MCP tools | [Gap · emits omission text][w-mcp] | [Normalizes result images][codex-mcp] | [Supported MIME types inline][open-mcp] | [Converts image blocks to parts][gem-mcp] | [Image-aware result handling][qwen-mcp] | [Archives admitted image results][ds-mcp] | ? | [Inline copy and optional saved original][claude-mcp] |
| Discover and load skills on demand | [Catalog, use_skill, resource reads][w-ext] | [Discovery and invocation][codex-skills] | [Skill tool][open-useskill] | [ActivateSkill][gem-core] | [Skill manager and tool][qwen-core] | [Skill loader tool][ds-skill] | ? | [Skills][claude-feature] |
| Additional slash commands | [Markdown templates][w-ext] | [Built-in slash commands verified][codex-slash] | [Plugin command dispatch][open-cmd] | [File commands][gem-loader] | [Markdown and TOML files][qwen-loader] | [Plugin command registration][ds-command] | [Built-in commands and /load scripts][aider-cmd] | [User-defined skills invoked by name][claude-feature] |
| Delegated work in its own context | [Read-only children with parent budget][w-child] | [Spawn agent][codex-fork] | [Subagent jobs][open-task] | [Agent tool][gem-agent] | [Forked agent contexts][qwen-agents] | [Provider-backed subagents][ds-sub] | [Partial · the architect sends its answer to a fresh editor conversation to apply edits][aider-architect] | [Subagents][claude-feature] |
| Peer agents with messaging and a shared task list | [Gap · separate from read-only children][w-plan] | [Agent mailboxes][codex-mail] + [message board, shared task list unverified][codex-board] | ? | ? | [Harness team tools][qwen-teams] | [Opt-in Team plugin][ds-teams] | ? | [Experimental agent teams][claude-teams] |
| User-configurable lifecycle hooks | [Gap · internal REPL callbacks only][w-arch] | [Pre/post events][codex-hooks] | [Plugin hooks][open-hooks] | [Hook event types][gem-hooks] | [Hook event types][qwen-hooks] | [PreToolUse bridge in ACP profile][ds-hooks] | ? | [Hooks][claude-feature] |
| Approval and permission rules | [Partial · interactive approval or --yes][w-guide] | [Scoped tool approvals][codex-tools] | [Rules and remembered choices][open-permission] | [Policy engine][gem-policy] | [Approval modes and allowlists][qwen-cli] | [Session approval policy][ds-approve] | [Confirmations and --yes-always][aider-cli] | [Permissions and modes][claude-cli] |
| Permission modes and read-only planning | [Gap · main session offers approvals without a read-only planning mode][w-guide] | [Non-mutating Plan instructions][codex-plan] · [separate read-only sandbox][codex-cli] | [Plan allows plan-file writes and checks shell permissions][open-plan] | [Plan mode permits writing designated plan Markdown][gem-plan] | [Plan mode blocks known shell writes and prompts for ambiguous commands][qwen-plan] | [Plan mode leaves all tools callable][ds-plan] | [/ask explores without applying edits][aider-cmd] | [Plan mode protects source files during exploration][claude-perms] |
| OS-enforced shell isolation | [Gap · approved commands use caller permissions][w-safe] | [Platform-specific sandboxes][codex-sandbox] | ? | [Sandbox manager][gem-core] | [Selectable sandbox backend][qwen-sandbox] | [Probed local sandbox plugin][ds-sandbox] | ? | [Sandboxed Bash][claude-sandbox] |
| Network destination allowlist for tools | [Gap · shell inherits user network access][w-guide] | [Domain allow/deny policy in proxy][codex-net] | [URL rules apply to WebFetch, shell uses host network][open-permdoc] | [Optional sandbox proxy with domain allowlist][gem-net] | [Optional sandbox proxy with allowlist][qwen-net] | ? | ? | [Allowed domains for sandboxed commands][claude-sandbox] |
| Secret isolation for model context or subprocesses | [Partial · file tools block .env, shell filters API_KEY/API_TOKEN suffixes][w-guide] | [Broker substitutes placeholders for recognized environment credentials][codex-secrets] | [Default prompt for sensitive .env reads][open-permdoc] | [Configurable environment sanitization for shell children][gem-secret] | [Strips internal credentials from child environments][qwen-secret] | [Credential-bearing proxy variables excluded from workflow and Node PTC workers][ds-secret] | [Scrubs the logged command line (subprocess isolation unverified)][aider-entry] | [Sandbox supports denying or masking configured files and environment variables][claude-sandbox] |
| Audit log of permission decisions | [Partial · tool.approval logs outcome, source and optional denial reason][w-session] | [Network policy audit records decision and reason][codex-audit] | [Permission request/reply events (persistence unconfirmed)][open-permission] | [Tool-call telemetry includes the permission decision][gem-audit] | [ACP bridge keeps a bounded, in-memory approval audit][qwen-audit] | [Logs approval requests and decisions in the session][ds-approve] | ? | [OpenTelemetry tool_decision records accept/reject and source][claude-monitor] |
| Durable session record | [Single-writer JSONL with sequence numbers][w-log] | [Rollout replay][codex-roll] | [Session history and snapshots][open-revert] | [JSONL recorder][gem-rec] | [JSONL recorder][qwen-rec] | [JSONL backend][ds-store] | [Chat history file][aider-cli] | [Stored sessions][claude-how] |
| Resume an existing session | [Continue and resume rebuild model history][w-resume] | [Resume command][codex-cli] | [Continue or choose session][open-std] | [Resume command][gem-resume] | [Resume command][qwen-resume] | [Resume across processes][ds-resume] | [Restore prior chat history][aider-cli] | [Continue or resume by ID][claude-cli] |
| Fork from existing history | [Gap · resume appends to same log][w-resume] | [Fork selected chat][codex-cli] | [--fork with session selection][open-std] | ? | ? | [Exact event-prefix fork][ds-fork] | ? | [--fork-session][claude-cli] |
| Restore files after an edit | [Gap · session replay restores conversation][w-resume] | [Git patch reversal primitive][codex-working] | [Snapshot revert][open-revert] | [Checkpoint restore when enabled][gem-restore] | [File and conversation restore][qwen-restore] | ? | [Undo last eligible Git commit][aider-cmd] | [Rewind tracked file edits][claude-check] |
| Memory written for later sessions | [Gap · project instructions and resume only][w-plan] | [Memory generation setting][codex-slash] | [Home-memory plugin][open-memory] | [Memory tool][gem-memory] | [Memory tools][qwen-memory] | ? | [Chat history only verified][aider-cli] | [Auto memory alongside instructions][claude-memory] |
| Timing and tracing | [Four turn timing parts, approval wait separate][w-batch] | [Tool batch spans][codex-parallel] | ? | [Tool statistics][gem-stats] | [Per-tool statistics][qwen-stats] | [LLM, tool, first-token and decode timing][ds-stats] | ? | [API and tool events with duration_ms, plus beta spans for first token, tool execution and user wait][claude-monitor] |
| Web content retrieval | [Gap · no registered web tool][w-built] | [Registers the hosted web search tool when supported][codex-web] | [Web fetch][open-fetch] | [Web fetch][gem-url] | [Web fetch][qwen-url] | [Experimental browser plugin][ds-browser] | [/web scrapes a URL][aider-cmd] | [Web tools][claude-tools] |
| Desktop control | [Gap · extension goal][w-plan] | ? | ? | ? | ? | [Experimental computer-use driver plugin][ds-cua] | ? | [CLI computer use preview][claude-cua] |
| IDE or editor integration | [Gap · IDE plugin decision deferred][w-plan] | [/ide shares the active file, selection and tabs][codex-ide] | [VS Code extension sends file references][open-ide] | [IDE companion opens edit diffs][gem-ide] | [IDE companion opens edit diffs][qwen-ide] | ? | [Optional file watcher picks up editor comments][aider-cli] | [VS Code extension][claude-ide] |
| Repository symbol map for context | [Gap · file name/content search][w-built] | ? | ? | ? | ? | ? | [Ranked symbol map in prompt][aider-map] | ? |
| Automatic Git commits for edits | [Gap · editing tools work on files][w-built] | ? | ? | ? | ? | ? | [On by default, can be disabled][aider-autocommit] | ? |

The same-model task suite, held-out fault injection and comparison of measured outcomes are outside this M2 inventory. The plan schedules that evaluation for M5. [Evaluation plan][w-plan]

## How to use the gaps at M2

1. **Task 2.** Check whether a mixed text/image/PDF input is archived, encoded and reconstructed after restart. Check an interrupted input and a definitive provider rejection. Inspect what the next request actually contains and whether the log still explains the withdrawal. [Approved format](session-format.md)
2. **Task 11.** Recheck the file-reference, user-image, PDF, screenshot and old-image rows from the CLI or REPL. Check model capability handling and distinguish the old-image selection skeleton from any rule supplied by the author. Record the platform that actually supports capture. [Task 11](stage-2-tasks.md#task-11--references-attachments-screenshots)
3. **Task 19.** Use an MCP result containing both text and an image. Check the next model request, resume from the parent log and exercise a model that cannot accept the image. Update the MCP result row only for verified paths. [Task 19](stage-2-tasks.md#task-19-image-results-from-mcp-tools)
4. **Final pass.** Repin Wippen after those merges. Also recheck provider routing, cost and limits against any intervening merges. For each remaining gap the author can record **adopt**, **defer** or **decline**, with a reason, before updating the plan. Daily use in the author's repositories remains the separate M2 acceptance check. [Trial guide](trying-wippen.md) · [Milestones and gap inventories](plan.md)

Claude Code documents `duration_ms` on `api_request` and `tool_result` events. Its beta traces expose `ttft_ms` on `llm_request` and time tool execution separately from waiting for the user. [Monitoring, checked 2026-12-01][claude-monitor]

## Source revisions

The linked cells point to implementation files, upstream tests, or Wippen's documented constraints. Upstream test cases serve as source evidence about a code path. They were not executed as part of this comparison. The DeepSeek column includes named plugins from its official workspace. The Qwen team entry specifically refers to its harness package. The Claude Code documentation links were checked on 2026-12-01 and can change independently.

- [Codex at `51957a2d`](https://github.com/openai/codex/tree/51957a2da59d330260046b92d5bed01b5a42d7b1)
- [OpenCode at `43a85e81`](https://github.com/anomalyco/opencode/tree/43a85e81ee284745b61c3866439eff722b2dd673)
- [Gemini CLI at `60f8082b`](https://github.com/google-gemini/gemini-cli/tree/60f8082b14ffa7f10b608270232f3f57b5abbec8)
- [Qwen Code at `a1903ea1`](https://github.com/QwenLM/qwen-code/tree/a1903ea1e4fb572494e2da151a25d593a66e950a)
- [DeepSeek Harness at `841f76d3`](https://github.com/deepseek-ai/deepseek-harness/tree/841f76d3c51966375ebed9b25512ebce4ac02079)
- [Aider at `5dc9490b`](https://github.com/Aider-AI/aider/tree/5dc9490bb35f9729ef2c95d00a19ccd30c26339c)
- [Claude Code official documentation](https://code.claude.com/docs/en/overview), checked 2026-12-01.

[aider-architect]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/architect_coder.py#L22-L47
[aider-autocommit]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py#L440-L443
[aider-cli]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/args.py
[aider-cmd]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/commands.py
[aider-core]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/coders/base_coder.py
[aider-entry]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/main.py
[aider-hist]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/history.py
[aider-input]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/io.py#L341-L361
[aider-map]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/repomap.py
[aider-models]: https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/models.py
[claude-cache]: https://code.claude.com/docs/en/prompt-caching
[claude-check]: https://code.claude.com/docs/en/checkpointing
[claude-cli]: https://code.claude.com/docs/en/cli-reference
[claude-context]: https://code.claude.com/docs/en/context-window
[claude-cost]: https://code.claude.com/docs/en/costs
[claude-cua]: https://code.claude.com/docs/en/computer-use
[claude-feature]: https://code.claude.com/docs/en/features-overview
[claude-flow]: https://code.claude.com/docs/en/common-workflows
[claude-how]: https://code.claude.com/docs/en/how-claude-code-works
[claude-ide]: https://code.claude.com/docs/en/vs-code
[claude-mcp]: https://code.claude.com/docs/en/mcp
[claude-memory]: https://code.claude.com/docs/en/memory
[claude-monitor]: https://code.claude.com/docs/en/monitoring-usage
[claude-perms]: https://code.claude.com/docs/en/permissions
[claude-platform]: https://code.claude.com/docs/en/third-party-integrations
[claude-retries]: https://code.claude.com/docs/en/env-vars
[claude-sandbox]: https://code.claude.com/docs/en/sandboxing
[claude-settings]: https://code.claude.com/docs/en/settings
[claude-status]: https://code.claude.com/docs/en/statusline
[claude-teams]: https://code.claude.com/docs/en/agent-teams
[claude-tools]: https://code.claude.com/docs/en/tools-reference
[codex-audit]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/exec-server/src/client/network_policy_audit.rs#L54-L74
[codex-board]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/message-board/src/tools/spec.rs#L50-L92
[codex-cli]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/cli/src/main.rs
[codex-compact]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/compact.rs
[codex-exec]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/exec/src/cli.rs
[codex-fork]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/tools/handlers/multi_agents_v2/spawn.rs
[codex-hooks]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/hooks/src/lib.rs
[codex-ide]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/tui/src/ide_context.rs#L8-L31
[codex-inst]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/agents_md.rs
[codex-layers]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/config/src/lib.rs
[codex-mail]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/agent/control/mailbox.rs#L1-L55
[codex-mcp]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/tools/handlers/mcp.rs
[codex-mcpwire]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/codex-mcp/src/mcp/mod.rs
[codex-media]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/compact_remote_v2_media.rs
[codex-net]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/network-proxy/src/network_policy.rs#L877-L922
[codex-parallel]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/tools/parallel.rs
[codex-plan]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/collaboration-mode-templates/templates/plan.md#L17-L37
[codex-provider]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/model-provider-info/src/lib.rs
[codex-refs]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/tui/src/file_search.rs
[codex-roll]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/session/rollout_reconstruction.rs
[codex-sandbox]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/sandboxing/src/lib.rs
[codex-search]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/tools/src/tool_search.rs
[codex-secrets]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/network-proxy/src/credential_broker.rs#L1037-L1057
[codex-skills]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/skills/src/lib.rs
[codex-slash]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/tui/src/slash_command.rs
[codex-stats]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/exec/src/event_processor_with_jsonl_output.rs
[codex-status]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/tui/src/app/status_line_settings.rs#L13-L36
[codex-tools]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/tools/handlers/mod.rs
[codex-trunc]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/tests/suite/truncation.rs#L108-L130
[codex-web]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/core/src/tools/spec_plan.rs#L701-L717
[codex-working]: https://github.com/openai/codex/blob/51957a2da59d330260046b92d5bed01b5a42d7b1/codex-rs/git-utils/src/apply.rs#L734-L766
[ds-approve]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/interaction/user-approval/src/index.ts
[ds-boot]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/boot/app-boot/src/profile.ts
[ds-browser]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/experimental/browser-use-playwright-mcp/src/index.ts
[ds-command]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/compaction/command-compact/src/index.ts
[ds-compact]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/compaction/compaction-basic/src/index.ts
[ds-cua]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/experimental/computer-use-cua-driver-mcp/src/index.ts
[ds-fork]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/core/session/src/fork.ts
[ds-fs]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/fs/tool-fs/src/index.ts
[ds-hooks]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/apps/cli/tests/profiles/acp/tests/hooks.e2e.ts
[ds-input]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/attachment/attachment/src/admission.ts#L39-L74
[ds-instruct]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/context/agent-instructions/src/files.ts
[ds-loop]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/apps/cli/tests/profiles/headless/tests/full-loop.e2e.ts
[ds-mcp]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/mcp/mcp-client/src/tools.ts#L596-L653
[ds-media]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/compaction/compaction-image-offload/src/index.ts
[ds-plan]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/plan/plan-mode/README.md#L10-L12
[ds-platform]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/docs/user/guide/providers.md#L21-L30
[ds-provider]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/llm/llm-pi-ai/src/provider.ts
[ds-prune]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/compaction/compaction-tool-result-pruner/src/index.ts
[ds-read]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/fs/tool-fs/src/read.ts#L51-L80
[ds-ref]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/api/session-controller/src/file-references.ts
[ds-resume]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/apps/cli/tests/profiles/headless/tests/resume.e2e.ts
[ds-retry]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/llm/llm-retry/src/index.ts
[ds-run]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/bundle/headless/src/json-stream.ts
[ds-sandbox]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/sandbox/sandbox-local/src/index.ts
[ds-secret]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/docs/user/guide/network-proxy.md#L65-L72
[ds-skill]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/skill/tool-skill/src/index.ts
[ds-stats]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/session/session-stats/src/index.ts
[ds-store]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/session/session-persistence-jsonl/src/index.ts
[ds-sub]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/tool-subagent/src/index.ts
[ds-teams]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/team/tool-agent-team/src/index.ts
[ds-todo]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/apps/cli/tests/profiles/headless/tests/todo-write.e2e.ts
[ds-toolload]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/mcp/mcp-client/src/tool-loading.ts
[ds-transport]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/mcp/mcp-client/src/transport.ts
[ds-usage]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/llm/token-meter/src/turn-usage.ts#L8-L29
[ds-webui]: https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/README.md#L23-L27
[gem-agent]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/agents/agent-tool.ts
[gem-audit]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/telemetry/types.ts#L297-L304
[gem-cli]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/config/config.ts
[gem-cmd]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/commands/compressCommand.ts
[gem-compact]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/chatCompressionService.ts
[gem-core]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/config/config.ts
[gem-file]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/fileUtils.ts
[gem-footer]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/config/footerItems.ts#L11-L40
[gem-hooks]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/hooks/types.ts
[gem-ide]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/ide/ide-client.ts#L226-L247
[gem-loader]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/services/FileCommandLoader.ts
[gem-login]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/core/contentGenerator.ts#L62-L93
[gem-mcp]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/tools/mcp-tool.ts#L641-L674
[gem-memory]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/tools/memoryTool.ts
[gem-net]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/examples/proxy-script.md#L25-L49
[gem-opts]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/nonInteractiveCli.ts
[gem-page]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/tools/read-file.ts#L178-L189
[gem-plan]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/policy/policies/plan.toml#L189-L203
[gem-policy]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/policy/policy-engine.ts
[gem-rec]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/services/chatRecordingService.ts
[gem-refs]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/hooks/atCommandProcessor.ts
[gem-restore]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/commands/restoreCommand.ts
[gem-resume]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/commands/resumeCommand.ts
[gem-retry]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/retry.ts
[gem-scheduler]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/scheduler/scheduler.ts
[gem-secret]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/services/environmentSanitization.ts#L13-L45
[gem-settings]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/config/settings.ts
[gem-stats]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/commands/statsCommand.ts
[gem-transport]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/tools/mcp-client.ts
[gem-url]: https://github.com/google-gemini/gemini-cli/blob/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/tools/web-fetch.ts
[open-batch]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/cli/src/run/noninteractive.ts
[open-cfgfiles]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/config/discovery.ts
[open-cmd]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/command.ts
[open-compact]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/compaction.ts
[open-edit]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/edit.ts
[open-fetch]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/webfetch.ts
[open-footer]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/tui/src/feature-plugins/prompt/footer.tsx#L31-L45
[open-hooks]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/plugin/hooks.ts
[open-ide]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/sdks/vscode/src/extension.ts#L9-L39
[open-inst2]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/config/plugin/instruction.ts
[open-mcp]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/mcp.ts#L155-L169
[open-memory]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/plugin/home-memory.ts
[open-permdoc]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/services/site/src/docs/content/permissions.mdx
[open-permission]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/permission.ts
[open-plan]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/services/site/src/docs/content/agents.mdx#L143-L148
[open-provider]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/plugin/models-dev.ts
[open-read]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/read.ts
[open-retry]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/runner/retry.ts
[open-revert]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/revert.ts
[open-shell]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/shell.ts
[open-std]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/cli/src/run/run.ts
[open-task]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/subagent-job.ts
[open-todo]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/todo.ts
[open-transport]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/mcp/connection.ts
[open-usage]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/session/usage.ts
[open-useskill]: https://github.com/anomalyco/opencode/blob/43a85e81ee284745b61c3866439eff722b2dd673/packages/core/src/tool/plugin/skill.ts
[qwen-agents]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/agents/forkedAgent.ts
[qwen-audit]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/serve/permission-audit.ts#L8-L25
[qwen-cli]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/config/config.ts
[qwen-cmd]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/commands/compressCommand.ts
[qwen-compact]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/services/chatCompressionService.ts
[qwen-core]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/config/config.ts
[qwen-file]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/utils/fileUtils.ts
[qwen-footer]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/components/Footer.tsx#L151-L199
[qwen-hooks]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/hooks/types.ts
[qwen-ide]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/ide/ide-client.ts#L273-L297
[qwen-loader]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/services/FileCommandLoader.ts
[qwen-mcp]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/mcp-tool.ts#L1727-L1767
[qwen-memory]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/manage-memory.ts
[qwen-net]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/docs/users/features/sandbox.md#L210-L219
[qwen-opts]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/nonInteractiveCli.ts
[qwen-page]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/read-file.ts#L73-L86
[qwen-plan]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/core/plan-mode-shell-policy.ts#L22-L30
[qwen-platform]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/providers/all-providers.ts#L55-L79
[qwen-rec]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/services/chatRecordingService.ts
[qwen-refs]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/hooks/atCommandProcessor.ts
[qwen-restore]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/commands/restoreCommand.ts
[qwen-resume]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/commands/resumeCommand.ts
[qwen-retry]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/utils/retry.ts
[qwen-sandbox]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/config/sandboxConfig.ts
[qwen-scheduler]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/core/coreToolScheduler.ts
[qwen-search]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/tool-search.ts
[qwen-secret]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/utils/sanitize-child-env.ts#L10-L48
[qwen-settings]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/config/settings.ts
[qwen-stats]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/cli/src/ui/commands/statsCommand.ts
[qwen-teams]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/harness/core/src/agents/teams/agent-team-tools.ts
[qwen-transport]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/mcp-client.ts
[qwen-url]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/core/src/tools/web-fetch.ts
[qwen-web]: https://github.com/QwenLM/qwen-code/blob/a1903ea1e4fb572494e2da151a25d593a66e950a/packages/browser-use/src/playwright/screenshot.ts
[w-arch]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/docs/architecture.md
[w-batch]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_tool_batches.py
[w-built]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/builtins.py
[w-cfg]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/config.py
[w-child]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_subagents.py
[w-clear]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_compaction.py
[w-ext]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/extensions.py
[w-fmt]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/docs/session-format.md#L241-L247
[w-guide]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/docs/trying-wippen.md
[w-limit]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_loop_limits.py
[w-load]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_tool_loading.py
[w-log]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/events.py
[w-manual]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_manual_compaction.py
[w-mcp]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/mcp_tools.py
[w-plan]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/docs/plan.md
[w-price]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/pricing.py
[w-refs]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_references.py
[w-resume]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/tests/test_resume.py
[w-safe]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/wippen/shell_tool.py
[w-session]: https://github.com/Sumire-no-kai/Wippen/blob/c486a93ace03a987f14861e49011fc723dc06437/docs/session-format.md#L50-L55
