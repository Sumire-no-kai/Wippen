# Stage 4: rules, recall and memory

The [decision record](plan.md#decision-record) covers rules as items, recall over compacted history and the December 8 update to memory across sessions. This page describes the implementation. The [stage 4 research](stage-4-research.md#rules-and-memory) records the earlier comparison with other harnesses.

## Already decided

- Rules have three scopes: all my projects, this project for me only (stored outside the repository), and this conversation (stored in its event log). Rules shared with a project stay in `AGENTS.md`.
- Items load once at session start. A change mid-conversation is appended as a message, because what was sent is reused byte for byte. A removed rule disappears fully only in the next session, and the interface says so.
- Conversation rules survive compaction. A rule that restricts tools becomes a permission rule, because instructions are context rather than enforcement.
- The user writes personal rules. Model memory proposals enter a separate review queue. An untrusted session cannot propose memory.
- Reading and writing memory across projects are on by default. They can be configured independently, and a temporary session disables both.
- Past-session recall searches user and assistant text and summaries. Cross-project searches use a rebuildable SQLite FTS5 character index.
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
- `scope`: `session` (default) or `past`. Access to past-session text follows the current memory-read setting.
- `sequence`: instead of a query, return the full text of one record of this session, bounded like `read_file`.

**This session.** It scans the session's own log: the user's typed text, assistant text, tool results, compaction summaries and notes. It also scans the session's saved outputs, so text from the part of a command's output the model never saw can be found. Each hit is a short excerpt with its sequence number, or with a saved output ID and byte offset to continue with `read_saved_output`. All hits together fit in one tool result of at most 10,000 bytes. Linked child sessions are not searched.

**Past sessions.** When memory reading covers all projects, SQLite FTS5 indexes
one token per normalized character. A phrase matches the characters in
order, including spaces and punctuation. One- and two-character queries
take the same path as longer queries. BM25 ranks candidates. A hit is
checked against the original event and the complete source's trust state
before return. Wippen uses a bounded scan when reading only this
project or when the index is busy or unavailable.

The first cross-project search [upgrades an older index](../bench/recall_upgrade.md)
automatically. The old trigram tables and their revision stamps are
replaced atomically. The session logs remain the source of truth. A
search can return before all eligible logs have been indexed. Its status
then says `Some logs are not yet indexed.` Further searches continue
the work. Earlier releases can still scan and delete sessions.

An index refresh has three seconds and 64 MiB of source input, and one log can use the full byte budget. Scrubbing credentials from the searchable text costs most, and the deadline cannot interrupt one record's scrub, so a log with more than 8,388,608 characters of searchable text is reported as too large to index without scrubbing any of it, as is a log over 64 MiB. Every character takes at least one byte of the log, so each log within the earlier 8 MiB limit still fits. Logs that cannot finish within the refresh budget are reported as not yet indexed and retried on a later refresh. A log that ran out of time is tried after the other pending logs, so it cannot keep older logs out of the index. See the [retrieval experiment](retrieval-experiment.md) for why the index was added and why vector retrieval remains experimental.

**Logging.** A `recall` call and its result use the ordinary tool events. A hit from an untrusted source marks the current context untrusted, including when the source belongs to another project.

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
- The fallback scan uses one second and 8 MiB. A qualifying log larger than
  the remaining bytes is skipped whole. Partial or unreadable logs withhold
  all matches because an untrusted marker can follow the matching event.
  Older logs use their recorded start directory when it still resolves.
- Past recall excludes the current session by its logged ID, along with
  child, temporary, dreaming, archived and deleted sessions.

The [user guide](trying-wippen.md#personal-rules) covers the commands and the
[past-session setting](trying-wippen.md#look-up-earlier-details).

## Approved memory and dreaming

`/memory` reviews pending candidates and manages approved items. Candidates
and approved items live in a private SQLite database beside the rule files.
The database records a schema version. Wippen refuses a store from a newer,
incompatible version and upgrades an older one at its next write. Rows are
written by column name, so a compatible version can add a column.
Approval moves a candidate atomically and retains its source. Each item is
limited to 1,000 characters. New sessions can load up to 20 approved items and
10,000 characters, newest approval first. When more apply, a warning at session
start and in `/memory` names how many did not load. Reading scoped to the current
project loads global items and items scoped to that project. A resume reuses the
original prompt and recorded item IDs. A new child inherits the snapshot from
its parent and saves it for its own resume. The primary session's
`propose_memory` tool and confirmed dreaming runs can queue candidates.

An interactive start can offer a quoted dreaming run if it finds eligible idle
sessions and can estimate cost. The run needs fresh consent. It makes one
background request without tools over up to four trusted sessions, each idle
for at least 12 hours. Logs up to 8 MiB qualify. Each source contributes up to
20,000 characters after credential redaction, in sections labelled "User
inputs:", "Compaction summaries:" and "Assistant replies:"; the labels count
toward the cap. The newest compaction summary is kept first, cut to the cap if
it is longer, then the earliest typed inputs and older summaries. The remaining
room holds the most recent assistant replies, oldest first. Only items that
appear are redacted, each as a whole, and each log may use a quarter of the
one-second discovery budget, so a slow log is skipped while older logs are
still read.
The worker checks the source files again inside the transaction that saves
the batch. If a log changed, disappeared or became hidden during the request,
the whole batch is discarded. The request still counts toward usage.
The pending list and approval both check that a dream candidate's source log
is still in the selected log directory. Archiving hides the candidate until
restore. An unavailable candidate still occupies a slot, and the queue shows
only its ID and rejection command. Continuing the source session keeps the
candidate: a log only grows, so the text it came from is still there.
Approved items and direct proposals are independent of these checks.
When an interactive exit or settings relaunch finds a request in flight,
Wippen offers to wait or abandon it. An abandoned request has an unknown
charge. The dream log and accounting are available through `/audit dream` and
`/usage`. See the [memory controls and commands](trying-wippen.md#review-saved-memory).

## Session lifecycle

Archiving hides a closed session from the normal picker, past recall and
dreaming. Restoring makes it available again. Deleting removes the selected
session, its recursive child sessions and their sidecars, and dreaming logs that
quoted any of them. A shared dream log is derived data, so deletion removes it
even when it quoted other sessions. The confirmation lists all affected files.
Independent branches remain available. The user decides separately what to do
with approved memory from the selected source. Archived and deleted state is checked by the logged session
ID, including for copied logs in the same log directory. See the
[session lifecycle commands](trying-wippen.md#archive-or-delete-a-session).

## Decisions for the author

1. **What counts as one project for "this project, me only".** **Recommended:** the Git repository, so every worktree and subdirectory of a repository shares its items, and the start directory outside Git. The identity is read from `.git` without running Git. Claude Code documents its auto memory as shared by the worktrees and subdirectories of one repository ([memory](https://code.claude.com/docs/en/memory), checked 2026-12-07), while a gitignored `CLAUDE.local.md` exists only in the worktree that has it.
2. **Caps.** **Recommended:** 1,000 characters per item and 10,000 characters for all instruction items loaded together, the same limit as `AGENTS.md`. Adding past the cap is refused with the current sizes. Claude Code loads the first 200 lines or 25 KB of its auto memory index at start ([memory](https://code.claude.com/docs/en/memory)).
3. **Restrictions only narrow.** **Recommended:** `ask` or `deny`, never `allow`.
4. **Children.** **Recommended:** a child receives the parent's active instruction items and restrictions.
5. **Past-session results from an untrusted session.** The December 8 decision allows cross-project recall by default. A result from an untrusted source marks the receiving session untrusted.
