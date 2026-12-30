# Checkpoints, rewind and branching: research and decisions

Stage 4 asks for checkpoints and rollback, and for fork and rerun with `/branch` ([plan](plan.md#stages-and-milestones)). Several writing subagents in parallel and teams of agents build on them. This document records what Wippen has today, how other harnesses do it, the options, and the decisions the author made on 2026-12-06. Sources were read on 2026-12-06. **Source** means read in code at the pinned commit, **documented** means stated in official documentation, and **inference** marks our own reasoning. The rest of the stage 4 research (memory, recall, error recovery, subagent messaging and teams) is kept in a separate document.

## Terms

- A **checkpoint** here is a point in a session that the files and the conversation can return to. It is not a state checkpointer such as LangGraph's, which saves run state so an interrupted run can resume. Wippen's event log already does that.
- `Conversation.checkpoint` in the code is the provider-native window after compaction ([session format](session-format.md)). To avoid a second meaning, the code for this feature should use another word, such as restore point.
- **Rewind** returns the current session to an earlier user input. **Branch** copies a session up to a point into a new session and leaves the original as it was. **Rerun** is a branch that sends the chosen input again, edited or not.

## Wippen today

This section records the baseline at `4336dca`. See [implementation status](#implementation-status) for the shipped behaviour.

**In place:**
- **Append-only log.** One writer under `flock`. Compaction replaces the active window, but older events stay, so the log can be replayed to any earlier `user.message`, including one before a compaction ([session format](session-format.md), [restore](../wippen/core/sessions.py)).
- **File hashes.** `tool.finished` carries `file_version {path, sha256}` for the built-in read, edit and write tools. An edit is refused when the file changed since the agent last saw it ([file tools](../wippen/tools/file_tools.py)). This detects drift. The content before an edit is not stored.
- **Atomic writes.** Writes go through a temporary file with stat checks, which a restore can reuse ([file tools](../wippen/tools/file_tools.py)).
- **Blob store.** Each session has a content-addressed store at `<log>.attachments/sha256/` with owner-only directories, kept and deleted with the log ([attachments](../wippen/core/attachments.py)).
- **Lineage.** A child session's `session.started` records `parent_session_id`, `parent_turn` and `parent_call_id`. The session list hides every log with `parent_session_id`, so a branch needs a different field to stay visible ([sessions](../wippen/core/sessions.py)).
- **One writer per tree.** Only one child may write to the workspace at a time ([child limits](../wippen/tools/child_limits.py)).

**Missing:**
- The content of a file before the agent changed it, so nothing can be restored.
- Any record of files changed by shell commands. `run_command` writes no file observation ([shell tool](../wippen/tools/shell_tool.py)).
- Events for restore points, rewinds and branches, a `forked_from` field, how a branch appears in the session list, and a retention rule.
- Wippen never runs Git. A design that needs Git adds a dependency and has to keep Git from loading the repository's configuration, such as `core.fsmonitor` ([#185](https://github.com/Sumire-no-kai/Wippen/pull/185)).

## Other harnesses

| | Codex `4a7cc49` | OpenCode `cb94979` | Gemini CLI `8ba1fdb` | Claude Code (docs) |
| --- | --- | --- | --- | --- |
| What is captured | Nothing restorable. Ghost snapshots and `/undo` were removed in [#19481](https://github.com/openai/codex/pull/19481) (merged 2026-04-28), which states no reason [cx1][cx2]. Before that: the whole Git worktree, so shell changes too [co2] | The whole tree as a Git tree ID in a separate Git directory, so shell changes too [oc1][oc2] | Two mechanisms. `/rewind`: the full content before and after each edit, kept in the session record [g7]. `/restore`, off by default: the whole project in a shadow Git repository [g1][g3] | Only files changed by its file tools. A file that only Bash changed is not tracked; once tracked, later Bash changes to it are undone too [d1] |
| When | Before removal: the start of every turn [co4] | The start and end of every step [oc5] | `/restore`: before `write_file` and `replace` calls that wait for approval, so auto-approved edits get none ([#15786](https://github.com/google-gemini/gemini-cli/issues/15786)) [g2] | Every prompt that starts a turn [d1] |
| Bounds and retention | Before removal: `.gitignore`, skips `node_modules` and similar, untracked files over 10 MiB; no cleanup found [co1][co7] | Git repositories only; untracked files over 2 MiB skipped; objects packed, "Nothing is pruned" [oc2][oc3][oc15] | `/restore`: no size limit and no cleanup; one report of 3.8 GB ([#7328](https://github.com/google-gemini/gemini-cli/issues/7328)) [g3] | 100 most recent checkpoints per session; swept after about 30 days [d1][d3] |
| Rewind | Conversation only: `thread/revert` "does not revert local file changes"; writes a new rollout that references the kept prefix [cx5][cx6] | Files and conversation, staged with redo until the next prompt; only paths in recorded step changes [oc6][oc7] | `/rewind`: per prompt, files and conversation, conversation only, or files only. A file the user changed since gets a reverse patch, with a warning if it fails. Shell changes are never reverted. An appended `$rewindTo` record drops the later messages on reload [g6][g8][g9]. `/restore` puts back the whole tree and the conversation and proposes the tool call again [g4] | Per prompt: code and conversation, conversation only, code only, or summarize from or up to there [d1] |
| Branch | `/fork` and `thread/fork` record `forked_from_id`; history copied or referenced; files not restored; offers a new Git worktree [cx9][cx12][cx14] | `session.forked` event; rows copied under new IDs; files not restored [oc9][oc10][oc11] | No branch command. Saved chats copy the model history under a tag, and loading one replaces the current conversation [g10]. Open issue [#30462](https://github.com/google-gemini/gemini-cli/issues/30462) asks for `/fork` | `/branch` copies the conversation into a new session and switches to it; `--fork-session` from the command line; files not restored; subagent edits usually not restored [d1][d2] |

**Git hygiene where Git is used.** Gemini CLI runs its shadow repository with `GIT_DIR` and `GIT_WORK_TREE` set, system and global configuration replaced, and `core.fsmonitor`, `core.hooksPath` and credential helpers blanked, and commits with `--no-verify` [g5][g3]. Other inherited `GIT_*` variables still pass through ([#29003](https://github.com/google-gemini/gemini-cli/issues/29003)). Its store is not excluded from the macOS sandbox's writable paths (inference from its Seatbelt profile [g11]).

**Inference.** Every harness that restores files keeps its copies outside the user's Git history: OpenCode and Gemini CLI's `/restore` in a separate Git directory, Gemini CLI's `/rewind` in the session record, Claude Code as plain file copies. Codex, the one that used the user's own `.git`, removed the feature. Capturing the whole tree catches shell changes, but needs Git, captures the user's own concurrent edits as the agent's, copies files such as `.env` unless an ignore rule covers them, and has grown without bound in two of the three implementations. Capturing only the agent's file tools is simple and bounded, but misses shell changes. No harness restores files on branch, none carries a summary of the abandoned branch, and Claude Code's documentation says subagent edits are usually not restored.

## Options

**A. Pre-edit copies for the file tools (as Claude Code and Gemini CLI's `/rewind`).**
- Before the first edit or write to a path after each user input, store its bytes, or "absent", in the blob store, and log the hashes before and after.
- Rewinding to input N restores the first copy taken after N through the existing atomic write.
- Needs no Git, grows only with files the agent touched, and reuses the blob store, the hashes and atomic writes. Shell-only changes are missed.

**B. A Git tree of the workspace at every step (as OpenCode).**
- Catches shell changes.
- Needs Git, scans every step, captures the user's concurrent edits as the agent's, copies unignored secrets, and needs a retention design.

**C. A, plus changes made by shell commands.**
- Covers shell changes while turns that use only the file tools stay cheap.
- A changed file can be restored only from a copy taken before the command, so this needs a tree snapshot before each shell command in a writable root, in a separate Git directory as OpenCode does or a copy-on-write filesystem clone. Two capture paths and two restore paths.

**D. No file restore (Codex today).** Rewind the conversation only and leave files to Git. This does not meet the plan's row for checkpoints and rollback.

**How often the shell changes files is measurable before choosing C.** When the agent reads or edits a file whose hash differs from its last observation, something other than its file tools changed it: a shell command, the user or another program. Counting these in real logs gives a lower bound.

## Decisions

The author accepted every recommendation on 2026-12-06 (decision record in the [plan](plan.md#decision-record)).

1. **What is captured.** Option A. `/rewind` and the user guide say that files changed only by shell commands are not restored, as Claude Code does. Shell-made changes are counted in real sessions, and option C is decided with that number.
2. **Where copies live and how long.** In the session's blob store, deleted with the log. A file over the edit tool's 16 MiB limit gets no copy, and `/rewind` says so. A per-session size cap, with the default set after measuring. No time-based sweep until Wippen has a retention rule for whole sessions.
3. **What `/rewind` offers and how it is recorded.**
   - List the user inputs. For each, offer files and conversation, conversation only, or files only, as Claude Code and Gemini CLI do.
   - Record a conversation rewind as an appended event that names the input. Replay rebuilds the window as it was at that input, including any compaction or masking before it. The rewound input goes back into the input box.
   - Before overwriting a file, store its current content, so the rewind itself can be undone, as OpenCode's redo does.
   - Leave "summarize from here" to the context management work.
4. **A file that changed since the agent last wrote it.** Restore it only when its hash still matches the agent's last write. Otherwise show the difference and ask whether to overwrite or keep it. Never merge silently. Gemini CLI applies a reverse patch here instead, which keeps the user's edit when it applies cleanly.
5. **Subagent edits.** Included. A child stores its own pre-edit copies, and rewinding the parent to input N also restores files changed by children started after N, read from the linked child logs. Claude Code usually does not, and parallel writing subagents later depend on it.
6. **`/branch`.**
   - Copy the log up to the chosen input into a new log, with the blobs it references. `session.started` records `forked_from_session_id` and `forked_from_sequence`, and the session list shows it as a branch of its source.
   - Leave files as they are by default, as all four harnesses do, and offer to restore them to that point with the rewind code.
   - Put the chosen input back in the input box, so rerunning it, edited or not, is one step.
   - Keep the protocol and model, as resume does. Ask again for approvals remembered for a session, as after resume.
   - The untrusted marker follows the copied history: the branch is marked if the copied part already was.
   - Separate worktrees were deferred with [parallel writers](../bench/writer_isolation.md).

**With the context management work.** Rewind and branch replay the log to a point, so events added by the context management layers are replayed with everything else. Neither needs changes to the compaction code.

## Implementation status

The stage 4 checkpoint work captures built-in edits as file pre-images and confirmed write digests in private sibling archives. Each file copy is bounded at 16 MiB. The initial session cap is 64 MiB pending measurements. Run `python -m scripts.measure_file_copies` from this checkout to measure local logs. The script counts observed digest drift after shell execution, because shell tool results cannot identify every path or its writer. Close the session and delete the JSONL and its archive directories as a unit.

[Rewind preview](minimax-code-follow-ups.md#rewind-preview) shows the conversation boundary and planned file operations before confirmation. File restoration commits one path at a time and records inverse copies. A path is skipped if the current state cannot be copied, so every completed mutation has an undo record. A killed process can leave a pre-write record without a confirmed digest. That record alone is insufficient to claim that the write took place.

Conversation rewind retains cumulative usage, turn numbers and the sticky untrusted marker. Branching keeps the copied history and creates fresh approvals. Each branch archives the blobs directly referenced by its copied records. Linked child sessions retain their original parent ownership. The optional file restore when branching reads the original lineage and journals its effects in the branch. Worktree isolation remains deferred.

[User guide](trying-wippen.md#drafts-and-restore-points) · [Event format](session-format.md#branch-lineage)

[cx1]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/features/src/lib.rs#L583-L585
[cx2]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/core/src/config/mod.rs#L262-L264
[cx5]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L1369-L1379
[cx6]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/thread-store/src/local/revert_thread.rs#L15-L18
[cx9]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/app-server-protocol/src/protocol/v2/thread.rs#L605-L616
[cx12]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/protocol/src/protocol.rs#L3613-L3622
[cx14]: https://github.com/openai/codex/blob/4a7cc49a2350e06aed1fcda8125a043bc18ed36b/codex-rs/tui/src/chatwidget/worktree_picker.rs#L53-L93
[co1]: https://github.com/openai/codex/blob/7e8594fc198615068018b198ab86a9ae0a541dff/codex-rs/git-utils/src/ghost_commits.rs#L24-L48
[co2]: https://github.com/openai/codex/blob/7e8594fc198615068018b198ab86a9ae0a541dff/codex-rs/git-utils/src/ghost_commits.rs#L342-L405
[co4]: https://github.com/openai/codex/blob/7e8594fc198615068018b198ab86a9ae0a541dff/codex-rs/core/src/session/turn.rs#L359-L360
[co7]: https://github.com/openai/codex/blob/7e8594fc198615068018b198ab86a9ae0a541dff/codex-rs/core/src/tasks/ghost_snapshot.rs#L118-L121
[oc1]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/snapshot.ts#L102-L117
[oc2]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/snapshot.ts#L131-L160
[oc3]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/git.ts#L1188-L1195
[oc5]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/session/runner/step.ts#L358-L381
[oc6]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/session/revert.ts#L22-L112
[oc7]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/session/projector.ts#L1172-L1215
[oc9]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/schema/src/session-event.ts#L192-L205
[oc10]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/session.ts#L364-L416
[oc11]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/session/projector.ts#L122-L260
[oc15]: https://github.com/anomalyco/opencode/blob/cb94979ab56ca075d1cd0968ef3045604eb69065/packages/core/src/snapshot.ts#L86
[g1]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/config/settingsSchema.ts#L303-L322
[g2]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/ui/hooks/useGeminiStream.ts#L2424-L2474
[g3]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/services/gitService.ts#L384-L413
[g4]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/commands/restore.ts#L11-L58
[g5]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/utils/gitUtils.ts#L11-L88
[g6]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/ui/components/RewindConfirmation.tsx#L21-L48
[g7]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/tools/edit.ts#L1066-L1075
[g8]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/ui/utils/rewindFileOps.ts#L183-L285
[g9]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/core/src/services/chatRecordingService.ts#L1501-L1546
[g10]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/ui/commands/chatCommand.ts#L160-L232
[g11]: https://github.com/google-gemini/gemini-cli/blob/8ba1fdb293b6647f5f66a0a2fe91cb590d16b6f6/packages/cli/src/utils/sandbox-macos-permissive-open.sb#L71-L83
[d1]: https://code.claude.com/docs/en/checkpointing
[d2]: https://code.claude.com/docs/en/sessions#branch-a-session
[d3]: https://code.claude.com/docs/en/claude-directory#cleaned-up-automatically
