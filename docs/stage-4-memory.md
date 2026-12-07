# Stage 4: rules and recall

Design for rules the author writes as items, and for `recall`. The direction is decided: the [decision record](plan.md#decision-record) rows of 2026-12-05 (rules as items), 2026-12-06 (`recall` over the current session's compacted history) and 2026-12-07 (stage 4 decisions). This page turns it into a buildable design. The author accepted its five choices, listed at the end, on 2026-12-07. Evidence about other harnesses is in [stage 4 research](stage-4-research.md#rules-and-memory); Claude Code's memory page was checked again on 2026-12-07.

## Already decided

- Rules have three scopes: all my projects, this project for me only (stored outside the repository), and this conversation (stored in its event log). Rules shared with a project stay in `AGENTS.md`.
- Items load once at session start. A change mid-conversation is appended as a message, because what was sent is reused byte for byte. A removed rule disappears fully only in the next session, and the interface says so.
- Conversation rules survive compaction. A rule that restricts tools becomes a permission rule, because instructions are context rather than enforcement.
- At first only the author adds items. An item the model proposes needs approval, and it is never written from a session that untrusted content influenced. The interface shows the number and size of the items, and they are capped.
- `recall` over the current session is on by default. Memory across sessions, meaning past sessions in `recall` and the consolidation step that proposes items, is off by default.
- Past sessions are searched by scanning their logs, over user and assistant text and summaries, not tool output. An SQLite FTS5 index with the `trigram` tokenizer comes only if scanning is measured too slow, so the search works for every language.
- Text recalled from the current session does not change the untrusted marker.

## Items

An item is one of two kinds:

- **Instruction:** text the model reads, such as "Reply in English in commit messages".
- **Restriction:** a permission rule in the existing `permission_rules` shape (`action`, `effect`, optional `resource`), enforced in code. Its effect is `ask` or `deny`, never `allow`. Allowing stays in `config.json`.

Each item has an ID, its kind, its text or rule, and when it was added.

**Where items live.**

| Scope | Store |
| --- | --- |
| All my projects | `rules.json` in Wippen's user configuration directory, beside `config.json` |
| This project, me only | `projects/<key>/rules.json` in the same directory, with the project's path recorded in the file. The key is a hash of the project's identity (see the decisions below) |
| This conversation | The session's event log only |

The files are written atomically with private permissions, like other user configuration. Nothing is written inside the workspace.

**Loading.** At session start, instruction items of the two file scopes join the system prompt after the workspace instructions, in a section that names each scope. `session.started` already records the system prompt, so resume reuses it unchanged, and it also records the loaded items' IDs and a digest for comparison. Restriction items join the permission policy as one more layer that can only ask or deny.

**Changing items.** In the interactive interface:

- `/rules` lists every active item with its scope, ID and size, and the total against the cap.
- `/rules add [all|project|chat] TEXT` adds an instruction. Without a scope it goes to this conversation.
- `/rules deny|ask ACTION [PATH] [all|project|chat]` adds a restriction.
- `/rules remove ID` removes an item.

The model cannot run these commands. A change writes the file for a file scope, then appends a `rules.changed` event whose replay effect appends one user message that states the change, as `workspace.instructions_updated` does for `AGENTS.md`. A removed instruction stays in the system prompt until the next session, and the confirmation says so. A restriction takes effect in code at once, added or removed.

**Conversation items** live only in the log. Each compaction re-appends the active ones in the compaction note beside the verified constraint list from layer 2, so they survive any number of compactions.

**Resume.** Wippen compares the files with the latest recorded digest for each scope. If they differ, it appends one message stating the change, like a changed `AGENTS.md`, and rebuilds restrictions from the current files. Conversation items come from the log.

**Children** receive the parent's active instruction items and restrictions when they start. A child's permissions can still only narrow.

## `recall`

A built-in, read-only tool.

- `query`: text matched as a literal substring after Unicode normalization and case folding, so it works for every language and script.
- `scope`: `session` (default) or `past`. `past` is offered only when memory across sessions is turned on.
- `sequence`: instead of a query, return the full text of one record of this session, bounded like `read_file`.

**This session.** It scans the session's own log: the user's typed text, assistant text, tool results, compaction summaries and notes. It also scans the session's saved outputs, so text from the part of a command's output the model never saw can be found. Each hit is a short excerpt with its sequence number, or with a saved output ID and byte offset to continue with `read_saved_output`. All hits together fit in one tool result of at most 10,000 bytes. Linked child sessions are not searched.

**Past sessions.** It scans the logs of the project's other sessions, most recently written first, over user and assistant text and summaries only. A scan stops after a fixed budget of time and bytes and says how far it got.

**Logging.** A `recall` call and its result use the ordinary tool events. Hits from a marked past session can set the existing `security.context_marked` event with source `recall`.

## Implementation status

- The 10,000-character cap covers file and conversation instructions
  together, and each new instruction is checked against both caps. A set
  already over a cap still loads in full, so no item is silently left out,
  and the interface warns with the totals whenever a session opens. Until
  removals bring the set within the caps, new instructions are refused in
  every scope; restrictions, which are not counted, and removals stay
  available. The default command scope for instructions and restrictions
  is the conversation.
- A `rules.changed` record carries the latest file digests and, for a rule
  command, the full conversation item list. This avoids repeating a resume
  notice and lets replay reconstruct a conversation edit after interruption.
- The primary session offers `recall` on new starts. Resume uses the original
  tool declarations. Children keep their narrower tool allowlist, and the
  parent can search its stored copy of a shortened child answer.
- Query mode returns the first excerpt per record or archive and skips earlier
  recall results to avoid repeated copies. A query has at most 1,000
  characters and 20 lines after normalization, since each archive line is
  matched together with the lines a query can span. A sequence lookup reads a record
  in pages within the result limit, continued by character offset as with
  `read_file`.
- The past scan uses one second and 8 MiB. Only logs of this project count
  toward the 8 MiB, so the first records of other projects' and child logs do
  not use it up. A project log larger than the remaining bytes is skipped
  whole and counted in the result. The scan withholds matches from a log that
  it could not finish, since an untrusted marker can appear after the matching
  text. Logs without a stored project identity use the recorded start
  directory when it still resolves.
- Apart from child logs, the scan skips only this session, matched by its
  session ID so that a copy of its log is skipped too. A resumed session
  therefore also finds sessions opened after it first started. A log that
  another process is still writing can end in a partial record. It then
  counts as unreadable and gives no matches.

The [user guide](trying-wippen.md#personal-rules) covers the commands and the
[past-session setting](trying-wippen.md#look-up-earlier-details).

## Not in the first build

- The consolidation step that proposes items for approval.
- The FTS5 index and any vector retrieval.
- `recall` over child sessions.
- Command-line management of items, such as `wippen rules`.

## Decisions for the author

1. **What counts as one project for "this project, me only".** **Recommended:** the Git repository, so every worktree and subdirectory of a repository shares its items, and the start directory outside Git. The identity is read from `.git` without running Git. Claude Code documents its auto memory as shared by the worktrees and subdirectories of one repository ([memory](https://code.claude.com/docs/en/memory), checked 2026-12-07), while a gitignored `CLAUDE.local.md` exists only in the worktree that has it.
2. **Caps.** **Recommended:** 1,000 characters per item and 10,000 characters for all instruction items loaded together, the same limit as `AGENTS.md`. Adding past the cap is refused with the current sizes. Claude Code loads the first 200 lines or 25 KB of its auto memory index at start ([memory](https://code.claude.com/docs/en/memory)).
3. **Restrictions only narrow.** **Recommended:** `ask` or `deny`, never `allow`.
4. **Children.** **Recommended:** a child receives the parent's active instruction items and restrictions.
5. **Past-session results from an untrusted session.** **Recommended:** search only the same project, and mark this session as untrusted when a result comes from a session that carried the marker, as an MCP result would.
