# Candidates for stages 3 to 6

Started on 2026-12-01. This page collects ideas for later stages so they are not lost; **none of them is decided**. Each stage decides its items when it starts, item by item, and writes the outcome into the [plan](plan.md#decision-record). The author's aim, recorded in the plan on 2026-12-01, is a harness that combines the strengths of existing harnesses and fixes their known pain points, rather than a copy of any one of them.

Most items come from an external research draft written on 2026-12-01 and kept outside this repository. Unless an item says **verified**, its description of another harness has not been checked against that harness's source or documentation, and it must be checked before a decision relies on it. The draft's numbers (cache hit rates, savings, issue counts) are not repeated here, because none of them was measured or verified.

## Stage 3: safety, permissions and hooks

- **Environment variables passed to shell commands.** Wippen removes variables whose names end in `API_KEY` or `API_TOKEN`; tokens such as `GITHUB_TOKEN` still reach commands. **Verified** at `openai/codex` 51957a2: Codex's default exclusion of `*KEY*`, `*SECRET*` and `*TOKEN*` applies only when `ignore_default_excludes` is false, and that setting defaults to true (`codex-rs/config/src/shell_environment_policy.rs`, `codex-rs/protocol/src/shell_environment.rs`), so by default Codex passes the whole environment. Decide between a pattern denylist, an allowlist with explicit additions, and the effect on tools like `gh` that need a token.
- **Saving full tool output to a file** next to the log when it is truncated, with a pointer in the result. Weigh disk use and the privacy of what lands on disk.
- **Sandbox mode and approval policy as separate settings**, with named presets combining them (reported for Codex and DeepSeek Harness).
- **Repository metadata read-only inside the sandbox**: `.git` (hooks are executable) and `.wippen` (reported for Codex).
- **A network allowlist through a local proxy** for sandboxed commands (reported for Codex and Claude Code's sandbox runtime).
- **Shell command parsing** before matching permission rules, so `a && b` or `$(…)` cannot hide a command behind an allowed prefix (reported for Codex's `execpolicy`).
- **Hooks**: project-level hooks need the same first-use consent as project MCP servers; arguments rewritten by a hook are validated, path-checked and approved again; a hook that sends the model back to work has a small limit.
- **Taint tracking as events**: record which result made the context untrusted, carry the mark across compaction, child sessions and resume, and require approval for actions that could send data out while it is set.

## Stage 4: state, memory, forks and teams

- **Steering and follow-up queues** in the REPL: a message typed while the model works is appended after the current tool batch, or after the reply ends (reported for Pi).
- **Forks that carry a summary of the abandoned branch**, so a retry keeps what the failed attempt learned (reported for Pi's session tree).
- **Bounded file checkpoints**: size limits, `.gitignore`, and cleanup, avoiding unbounded snapshot storage (a pain point reported for OpenCode).
- **Cross-session memory** stored outside the repository, loaded once at session start so the prefix stays stable, and never written automatically from a tainted session.
- **Team mailboxes and a shared task list** in SQLite from the standard library, with leases so a crashed member's task is released; one git worktree per parallel writer.
- **Resumable child sessions**: continue a child by its session ID instead of starting again.

## Stage 5: evaluation and observability

- **A fixed exit-code table** for one-shot runs (done, a user-set or context limit, refusal, interruption, error).
- **`--output-schema`** for structured final answers in automation.
- **An offline exporter** from the JSONL event log to OpenTelemetry spans, adding no runtime dependency.
- **Prompt-cache diagnostics**: report cache reads per call and find the first byte where two consecutive requests diverge.

## Stage 6: extensions and the challenge

- **Browser use through the accessibility tree** with short element references, falling back to screenshots (reported for `vercel-labs/agent-browser`).
- **Edit-format experiments**: exact match, tolerant match and line-hash anchors compared across models under the same faults.

## Not tied to a stage yet

- Diagnostics from a language server after an edit (reported for OpenCode).
- Tolerant matching for `edit_file` (whitespace and indentation) while still requiring a unique match (reported for OpenCode). Line-ending and byte-order-mark handling is already task 31.
- A repository map ranked by symbol references (reported for Aider).
- Path-scoped rule files loaded only when matching files are touched (reported for Claude Code).
- A fast path through `rg` for search when it is installed, keeping `.gitignore` semantics.
