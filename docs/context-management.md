# Context management: research and plan

Wippen should keep as much of the original conversation available as it can while a session outgrows the model's context. This document records how Wippen managed context at the start of stage 4, how other harnesses do it, what published evidence shows, and the layered plan the author approved on 2026-12-06. Sources were read on 2026-12-06 unless a date says otherwise. **Source** means read in code at the pinned commit, **documented** means stated in official documentation, and **inference** marks our own reasoning.

## Wippen today

This section describes the **2026-12-06 baseline**. Wippen now estimates
input before counting near the threshold, saves bounded output, masks older
results and supports recall. See the [walkthrough](core-walkthrough.md)
and [offline results](context-management-results.md) for current behaviour.

- **Native or own summary.** Anthropic Messages and OpenAI Responses use the provider's compaction endpoint. Chat Completions (DeepSeek, Kimi) and Gemini have none, so Wippen asks the same model, without tools, for a structured handoff: objective and constraints, decisions and reasons, completed work and verification, open work and the next action, and files and evidence needed to resume ([prompt](../wippen/core/compaction.py)).
- **Trigger.** Before each model request, at 90% of the usable input by default (`--compact-at`, `--compact-after-turn`), when the provider rejects a request as too long, and on `/compact`. Automatic compaction is skipped if the window grew by less than a tenth of the threshold since the last compaction ([loop](../wippen/core/loop.py)).
- **Kept verbatim.** The author's rules keep the latest exchange, the final answer alone, or the last tool call with its results, depending on how the window ends ([plan](../wippen/core/manual_compaction.py)).
- **Repeated compaction.** The previous handoff stays in the window as a message and is summarized again with the newer turns.
- **Losses** (source):
  - The summary request carries at most twice the usable input in bytes of transcript, and drops the middle beyond that ([compaction](../wippen/core/compaction.py)).
  - Shell output keeps about 5 KB from the start and 5 KB from the end; the middle is discarded and stored nowhere ([shell tool](../wippen/tools/shell_tool.py)). The event log therefore does not hold complete shell output.
  - Old tool results stay in the window until compaction on every protocol except Anthropic, where `--clear-old-at` uses server-side clearing.
  - The model has no way to read history that compaction removed. The 2026-12-06 decision adds this to stage 4's `recall`.

## Other harnesses

| | Codex `4a7cc49` | OpenCode `43469a3` | Gemini CLI `8ba1fdb` | Claude Code (docs) |
| --- | --- | --- | --- | --- |
| Trigger | Lower of configured limit and 90% of the window; 95% hard limit; also mid-turn [c1][c4] | Window minus max(15%, 16k); once more on a too-long rejection; background summary 60k earlier [c27][c29][c30] | 50% of the model limit [c45] | Auto-compact window; about 367K on 1M models; thrashing guard [d1][d3] |
| Kept verbatim | Newest user messages up to 20k tokens (local), 64k (remote) [c14][c15] | About 15k tokens of recent messages [c33] | Newest ~30% of history [c48] | Re-reads up to 5 recently used files; re-injects CLAUDE.md, rules, memory, plan, skills [d8] |
| Summary | Free-form handoff, or the provider's encrypted item [c8][c11] | Markdown sections: Objective, Requirements, Decisions, Work State, Next Move, Relevant Files, Important Context [c31] | XML state snapshot including an artifact trail, then a second call that checks for omissions [c49][c50] | Structured; steerable by `/compact` instructions, CLAUDE.md and a PreCompact hook [d4][d6] |
| Tool outputs | Each output cut to about 10k tokens, middle removed [c18] | Over 50 KiB or 2,000 lines saved to a file with a path [c43]; earlier "prune" cleared old outputs [c41][c42] | Large outputs saved to a file; older outputs masked with a preview and path; history over 256 KB collapsed [c53][c55][c56][c57] | Large Bash and MCP output saved to a file with a preview [d9][d10] |
| Too-long summary request | Drop the oldest item and retry [c21] | Shrink old exchanges in stages, then retry at 85/70/50/35% [c37][c38] | Truncate after a summary that grew [c59] | Not documented |
| Repeated compaction | Summarizes over the old summary [c22] | Updates the existing checkpoint [c44] | Integrates the previous snapshot [c58] | Not documented |
| Dropped details | Experimental history and notes tools, off by default [c24][c25] | Messages stay stored; saved output files [c40][c43] | Saved output files | Re-reads files; full transcript as JSONL on disk [d13] |

**Inference.** Every harness trims or saves tool output long before it summarizes. Codex, OpenCode and Gemini CLI keep the user's own recent words verbatim, and Codex, Gemini CLI and Claude Code re-inject project instructions after compaction. Claude Code (re-reading files), Codex (experimental history tools) and OpenCode (session search and read tools, off in release builds) give the model a way back to dropped details.

## Provider features and evidence

**Documented.**
- **Anthropic context editing.** Replaces the oldest tool results with a placeholder once input passes a trigger (default 100k), keeping the last three. Each clear breaks the prompt cache, so it clears at least a configured amount ([context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing)).
- **Anthropic compaction.** Can keep a verbatim tail. It lists what the summary loses: images, documents, fetched URLs, mid-conversation system messages and earlier thinking ([compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)).
- **OpenAI compaction.** Returns an encrypted window that is "not intended to be human-interpretable" ([compaction](https://developers.openai.com/api/docs/guides/compaction)).

**Measured by others.** We have not reproduced any of these results.

| Work | Setup | Result |
| --- | --- | --- |
| [The Complexity Trap](https://arxiv.org/abs/2508.21433), NeurIPS 2025 DL4C workshop | SWE-agent on SWE-bench Verified, five model configurations | Masking all but the last 10 observations and LLM summarization both cut cost by 41–57% in four configurations, mostly without significant change in solve rate. Qwen3-Coder-480B: 53.4 raw, 54.8 masking, 53.8 summary. Gemini 2.5 Flash with thinking: 40.4, 36.4, 31.4. Summary runs were up to 15% longer. |
| [AgentDiet](https://arxiv.org/abs/2509.23586), FSE 2026 | Coding-agent trajectories | Input tokens cut 39.9–59.7% with performance kept. |
| [ACON](https://arxiv.org/abs/2510.00615) | AppWorld, gpt-4.1 | Without compression 56.0%. A naive prompted history summary 43.5%. Guidelines tuned on failed and successful runs 56.5%, with 26% lower peak tokens. |
| [CONPACT](https://arxiv.org/abs/2608.11242) | Agents given side constraints before compaction | The tested compactors kept 17% of injected side constraints. An inbox agent deleted email without approval in 30 of 100 sessions after compaction and 0 of 100 before. Re-appending extracted constraints raised retention above 90%. |
| [Factory's probe evaluation](https://factory.com/news/evaluating-compression), 2025-12-16 | Recall, artifact, continuation and decision probes over production sessions | The artifact trail scored lowest for every method tested. Vendor-run, one judge, no confidence intervals. |
| [Context rot](https://www.trychroma.com/research/context-rot), [NoLiMa](https://arxiv.org/abs/2502.05167), [Lost in the Middle](https://arxiv.org/abs/2307.03172) | Long-context retrieval and question answering | Accuracy falls with context length and with information placed mid-context. |
| [MemGPT](https://arxiv.org/abs/2310.08560) | Deep memory retrieval with GPT-4 | A recursive summary in context plus searchable full history raised accuracy from 32.1% to 92.5%. |
| [ACE](https://arxiv.org/abs/2510.04618) | Repeatedly rewritten context | Accuracy fell from 66.7 to 57.1. Itemized delta updates avoided the collapse. |

**Documented practice.**
- [Anthropic's context engineering guidance](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (2025-09-29) calls clearing tool results the lightest form of compaction, and advises tuning the summary prompt for recall first.
- [Manus](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus) (2025-07-18) keeps compression restorable by dropping content while keeping its path.

## Plan

Use the cheapest step that keeps information recoverable first, and spend a model call only when it is still needed.

0. **Keep cut output available within storage limits.** Save a long result with a reference when possible. A placeholder can lead `recall` back to retained text. Discarded bytes and deleted artifacts cannot be recovered this way.
1. **Mask old tool outputs without a model call.** Near the threshold, replace older tool outputs with placeholders, and keep the newest ones and protected tools such as the todo list. Clear in batches to limit cache breaks. On Anthropic, use server-side clearing.
2. **Pin the user's words.** Keep user messages verbatim up to a budget, newest first. Re-append a list of the user's explicit constraints and requirements after every compaction.
3. **An artifact index from the log, without a model call.** List the files read and changed, the commands with their exit codes, the test status and the commits, built from the event log. Re-attach it, with `AGENTS.md`, the todo list and the most recently changed files, after compaction.
4. **Summarize only when still over budget.** Update the previous checkpoint incrementally instead of rewriting it. Shrink oversized requests in stages instead of dropping the middle: clip tool output, then drop it, then keep only the user's text. Consider a second call that checks for omissions, as Gemini CLI does.
5. **Retrieval.** `recall` over the current session's compacted history (stage 4 decision, 2026-12-06).

**Measure first.** Replay recorded Wippen sessions, compact them at fixed points with each strategy, then:
- ask recall, artifact, continuation and decision probes;
- inject side constraints and check compliance;
- record tokens, cost and cache hits.

Compare the current behaviour, each layer and the provider's native compaction. The same benchmark decides whether Anthropic and OpenAI sessions should keep native summaries. It also feeds the M5 comparison of success on long tasks after compaction.

## Tool output masking

Wippen batches local placeholders only after a complete tool batch near the
summary threshold. It protects roughly 45,000 recent tool-output tokens, the
latest batch, todo updates, answers from `ask_user`, skill bodies and media.
Only complete saved text results are eligible. A batch has to reclaim at least
5,000 estimated tokens. Its event stores the change and the counts before the
next request. A fitting window can continue without a summary call. The token
band follows the idea of a protected suffix in the pinned Gemini CLI
implementation [c56]. Wippen's thresholds are starting values.

Provider notes, checked on 2026-12-06:

- Anthropic uses the existing opt-in service-side clearing path. Its request
  keeps tool arguments, excludes the protected tools it declares and uses a
  minimum batch on new sessions. Wippen leaves signed thinking blocks
  untouched and the provider performs the clearing. [Context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing) · [Preserved thinking](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking)
- On Responses, the native checkpoint stays opaque and intact. Local masking
  considers only the appended unified suffix after the checkpoint and after
  the last retained reasoning item, whose preceding prefix is preserved.
  [Compaction](https://developers.openai.com/api/docs/guides/compaction) · [Reasoning](https://developers.openai.com/api/docs/guides/reasoning)
- In Gemini stateless replay, Wippen passes thought steps through with their
  signatures. In Chat Completions, Wippen carries any returned
  `reasoning_content` in the native assistant message. Local masking stays
  disabled in both adapters pending live checks with retained reasoning.
  [Gemini thought signatures](https://aistudio.google.com/docs/thought-signatures) · [DeepSeek thinking mode](https://api-docs.deepseek.com/guides/thinking_mode/)

## User input after compaction

The handoff notes include up to 4,096 estimated tokens of the newest user input,
with a smaller allowance on small windows. The newest input goes first and the
budget edge may cut an excerpt. When that selection would displace the first
input, it gets up to a quarter of the budget, capped at 1,024 estimated tokens.
The remaining space goes to newer input in the same order. Tool output and
expanded file references are excluded. Where Wippen writes the handoff, it can ask for explicit requirements
from user text outside the budget. It only saves a candidate quote if that
exact text appears in recorded user input. The durable list can carry up to
1,024 estimated tokens. Compaction using a provider-written checkpoint can pin
verbatim input and retain earlier quotes. It makes no additional extraction call.

## Artifact context after compaction

Wippen rebuilds an artifact index from its own log. A bounded note carries
recent files and commands, test results, reported commit IDs and the current
todo list. The index includes confirmed built-in file operations in the
current session. It does not inspect linked child logs, infer shell-created
files or invoke Git. Once the session carries the untrusted marker, the
note keeps commands, exit codes and commit IDs but no text from tool output,
because it reaches the model as a user message. The adapter keeps the
initial workspace instructions in its request prefix. A later logged update
is carried only when it is no longer visible in the retained window.

The primary session can explicitly opt in to file excerpts with
`--compact-reread-files`. The feature checks current workspace and file-read
permissions, skips files requiring an approval, and stays off when pre-tool
hooks apply. It adds at most 2,048 estimated text tokens from up to five
recently changed files, with a smaller cap on limited windows. Claude Code
documents re-reading up to five files after compaction, checked on 2026-12-06
[d8]. The benchmark uses Wippen's default of no file rereads.

## Expected position against existing harnesses

**Inference, to be tested by the benchmark.** Layers 0–2 and the staged shrinking in layer 4 bring Wippen to parity with the practices above: saved outputs, masking, verbatim user messages and incremental checkpoints. Three parts aim further. None of this is a result yet. Masking breaks the prompt cache, re-attached context costs tokens, and a summary still depends on the model that writes it.

| Intended advantage | Why we expect it | Default in the four harnesses | How the benchmark checks it |
| --- | --- | --- | --- |
| Preserve evidence within storage limits | The log records model-visible results. Saved output and recall can recover additional text where retained. | Codex, OpenCode, Gemini CLI and Claude Code keep transcripts or saved outputs on disk. Codex's history-reading tools are experimental and off by default. OpenCode's session search and read tools reach history from before compaction but index no tool output, and are off in release builds (checked at `cb94979`: [tools](https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/tool/plugin/session-search.ts#L11-L88), [flag](https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/schema/src/config/flag.ts#L7-L35)). | Recall probes whose answers sit only in removed or truncated content. |
| Artifacts survive compaction | Layer 3 builds the list of changed files, commands, tests and commits from the log without a model call. | Artifact probes scored lowest for every method in Factory's evaluation. Gemini CLI asks its summary for an artifact trail. Claude Code re-reads five recent files. | Artifact probes. |
| The user's constraints survive compaction | Layer 2 keeps user messages verbatim and re-appends a constraint list after every compaction. | Codex keeps up to 20k tokens of user messages. The CONPACT study measured 17% retention of side constraints without re-appending. | Injected constraints, scored by compliance. |

**What counts as better.** Wippen may call its context management better than another approach only on the probe categories where the layered strategy beats both the current behaviour and the provider's native compaction on the same fixtures and model. Two further conditions apply:
- Task success after compaction must not drop.
- Tokens per task must not rise beyond what the report states.

The [offline results and proposed paid run](context-management-results.md)
distinguish implemented behaviour from an improvement in task outcomes.

[c1]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/protocol/src/openai_models.rs#L581-L592
[c4]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/session/context_window.rs#L86-L120
[c8]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact_remote_v2_attempt.rs#L251-L294
[c11]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/prompts/templates/compact/prompt.md#L1-L9
[c14]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact.rs#L748-L867
[c15]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact_remote_v2.rs#L677-L726
[c18]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/context_manager/history.rs#L782-L901
[c21]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact.rs#L356-L372
[c22]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact.rs#L637-L657
[c24]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/compact_token_budget.rs#L16-L40
[c25]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/ext/history-notes/src/extension.rs#L47-L62
[c27]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/runner/llm.ts#L265-L276
[c29]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/runner/llm.ts#L345-L351
[c30]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L345-L462
[c31]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L173-L227
[c33]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L1056-L1098
[c37]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L737-L817
[c38]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L633-L735
[c40]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/services/site/src/docs/content/compaction.mdx#L239-L268
[c41]: https://github.com/anomalyco/opencode/blob/8c94e9005ffe55a51aa664a47bbe58bb58b4ddb0/packages/opencode/src/session/compaction.ts#L28-L31
[c42]: https://github.com/anomalyco/opencode/blob/8c94e9005ffe55a51aa664a47bbe58bb58b4ddb0/packages/opencode/src/session/compaction.ts#L241-L287
[c43]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/tool-output.ts#L13-L152
[c44]: https://github.com/anomalyco/opencode/blob/43469a32eb8ac1ba87d3cd5c6cedc77392e46507/packages/core/src/session/compaction.ts#L229-L245
[c45]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L45
[c48]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L363-L420
[c49]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/prompts/snippets.ts#L898-L977
[c50]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L770-L799
[c53]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/scheduler/tool-executor.ts#L210-L267
[c55]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L462-L618
[c56]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/toolOutputMaskingService.ts#L25-L154
[c57]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L88-L252
[c58]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/context/chatCompressionService.ts#L741-L747
[c59]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/core/client.ts#L1298-L1333
[d1]: https://code.claude.com/docs/en/model-config#default-auto-compact-thresholds
[d3]: https://code.claude.com/docs/en/troubleshooting#auto-compaction-stops-with-a-thrashing-error
[d4]: https://code.claude.com/docs/en/commands
[d6]: https://code.claude.com/docs/en/hooks#precompact
[d8]: https://code.claude.com/docs/en/context-window#what-survives-compaction
[d9]: https://code.claude.com/docs/en/tools-reference#output-limits
[d10]: https://code.claude.com/docs/en/env-vars
[d13]: https://code.claude.com/docs/en/how-claude-code-works#work-with-sessions
