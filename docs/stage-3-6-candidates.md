# Candidates for stages 3 to 6

Started on 2026-12-01. This page records the original proposals and tracks which ones have since moved into the [plan](plan.md#decision-record). The remaining ideas are candidates for discussion. The author's aim, recorded in the plan on 2026-12-01, is a harness that combines the strengths of existing harnesses and fixes their known pain points, rather than a copy of any one of them.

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

### Implemented

- **Steering and follow-up queues.** [PR #389](https://github.com/Sumire-no-kai/Wippen/pull/389) merged session messaging on 2026-12-12. In a supported interactive terminal, Enter corrects the running task and Tab queues a separate task. [Delivery receipts](messaging.md#what-can-a-receipt-prove) survive restart. Ctrl+C pauses automatic delivery until the user explicitly resumes it or submits a new request.
- **Child sessions.** Continue a finished child in the foreground by ID. A new [background child](messaging.md#who-owns-a-delegated-run) requires a finite deadline. Its parent can send messages, wait for a result or request a cooperative stop.
- **Bounded file checkpoints.** [File copies](stage-4-checkpoints.md#implementation-status) have per-file and per-session limits. A [preview before rewind](minimax-code-follow-ups.md#rewind-preview) remains planned.
- **Cross-session memory.** [Approved items](trying-wippen.md#review-saved-memory) can load at session start. The user reviews proposed changes.

### Still open

- **Parallel writers and teams.** The original SQLite suggestion was superseded by the [file-backed design](plan.md#decision-record). The per-session inbox is in place. [Writer isolation and team acceptance](minimax-code-follow-ups.md#parallel-writers-and-team-acceptance) still need separate worktrees, integration checks, a shared task list, claims and dependencies.
- **Forks that carry a summary of the abandoned branch**, so a retry keeps what the failed attempt learned (reported for Pi's session tree).

## Stage 5: evaluation and observability

Optional answer validation and prompt-cache diagnostics moved into the
[stage 5 plan](minimax-code-follow-ups.md#measurement-and-automation) on 2026-12-12.
The exact interface for `--output-schema` remains open.

- **A fixed exit-code table** for one-shot runs (done, a user-set or context limit, refusal, interruption, error).
- **[Offline trace export](session-traces.md)** reads JSONL event logs and writes OpenTelemetry spans without a new runtime dependency.

## Stage 6: extensions and the challenge

- **Browser use through the accessibility tree** with short element references, falling back to screenshots (reported for `vercel-labs/agent-browser`).
- **Edit-format experiments**: exact match, tolerant match and line-hash anchors compared across models under the same faults.

## Not tied to a stage yet

- Diagnostics from a language server after an edit (reported for OpenCode).
- Tolerant matching for `edit_file` (whitespace and indentation) while still requiring a unique match (reported for OpenCode). Line-ending and byte-order-mark handling is already task 31.
- Path-scoped rule files loaded only when matching files are touched (reported for Claude Code).
- A fast path through `rg` for search when it is installed, keeping `.gitignore` semantics.
- **A read-only session replay viewer**, added on 2026-12-08 when the author asked whether Wippen needs a desktop app. A local web page opens one JSONL log and lays out its model calls, tool calls, approvals, compactions, checkpoints, rewinds and cost on a timeline that can be stepped through. Because the log is the only source of truth, the view is exact. It writes nothing, so it needs no approvals or sandbox. It would show what sets Wippen apart on the website and in demos.
- **A stable local protocol for driving Wippen**, added on the same day. A documented interface starts a session, streams its events and answers its approvals, so that the Harbor adapter, an editor extension and any later graphical client share one layer (reported for Codex's app server and Claude Code's SDK; not verified). A desktop application waits until this protocol and stage 6 exist, and until there is user demand for it, because it would turn the terminal agent into a second product with its own packaging, signing and updates.
