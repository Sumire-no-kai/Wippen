# Stage 4 parallel writers and teams

Design for steps 6 and 7 of [Stage 4 research](stage-4-research.md#order-of-work).
Parallel writers depend on [checkpoints](stage-4-checkpoints.md) and
[messaging](messaging.md), which is built. Teams also depend on error recovery.
The [decision record](plan.md#decision-record) fixes the isolated writing
worktree from the parent's HEAD, integration with parent approval, separate
directory leases outside Git, one fixed lead, persisted file mailboxes, a
locked task list with dependencies and layered failure handling. This page
proposes the remaining design details. [M4 acceptance draft](m4-acceptance.md)

## Evidence

The Codex and OpenCode links pin their default branches as checked on
2026-12-10. Claude Code's official documentation was checked on 2026-12-10.

| Harness | Evidence |
| --- | --- |
| Codex | **Source.** Child configuration takes the turn's working directory, and a per-child worktree input was **not found** in the spawn schema. A separate managed worktree tool leaves uncommitted changes behind. [Child configuration](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/agent/child_config.rs#L223-L236) · [Spawn arguments](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/tools/handlers/multi_agents_v2/spawn.rs#L211-L225) · [Worktree tool](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/tui/src/managed_worktree_tool_specs.rs#L7-L13) |
| Codex | **Source.** A child failure can notify the parent with a follow-up instruction, and repeated Guardian denials call for human confirmation. A fixed lead with a shared task-claim list was **not found** in the inspected agent control, collaboration handlers or message board. [Completion](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/agent/control/completion.rs#L95-L128) · [Failure guidance](https://github.com/openai/codex/blob/289454b308e9fac0a79b75bae1a12905b5de65b4/codex-rs/core/src/session_prefix.rs#L13-L34) |
| OpenCode | **Source.** File mutations lock cooperating writers on one host. The subagent schema has no worktree input. The background job resumes a child on restart and the completion path passes its error or result to the parent. A locked team task list was **not found** in the inspected subagent, inbox or completion paths. [Mutation locks](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/file-mutation.ts#L90-L124) · [Subagent schema](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/tool/plugin/subagent.ts#L30-L49) · [Recovery](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/session/subagent-job.ts#L22-L44) · [Completion](https://github.com/anomalyco/opencode/blob/7cfe71d1c33f861f7819e6d691dc93f15b213f9d/packages/core/src/session/subagent-completion.ts#L66-L94) |
| Claude Code | **Documented.** Worktree subagents can start with isolation and keep changed worktrees. The default base is the remote default branch, with a current-HEAD option. Team tasks use dependencies and file locking for claims. The docs advise assigning separate files to avoid team edit conflicts. In-process teammates are not restored by session resume or rewind. An automatic retry or replacement policy for failed members was **not found** in the team docs. [Worktrees](https://code.claude.com/docs/en/worktrees) · [Teams](https://code.claude.com/docs/en/agent-teams) |
| Wippen | **Source.** A tree-wide lease serializes workspace write operations. Checkpoints capture built-in file operations and preserve the prior content. **Inference.** A lease on individual operations leaves longer edit and test sequences sharing the same checkout. Worktrees remove that shared working-file state, while integration still needs a single admitted writer. [Child write lease](../wippen/tools/child_limits.py) · [Checkpoint design](stage-4-checkpoints.md) |

## Parallel writers

### Checkout and access

Capture the parent's resolved repository root and exact HEAD when admitting
the child. A harness-owned checkout operation creates a detached worktree
under the user's private `~/.wippen-worktrees/<repository-key>/<child-session-id>`
directory on each platform. Keep this root disjoint from the private
configuration and journal state, the parent and other workspace roots,
including custom log directories. A conflicting location fails admission
without widening earlier path restrictions. Record the repository key,
base commit, path and child ID in the parent and child journals. Each
concurrent writer gets a distinct working tree. A read-only child continues
to use its existing read grants. If the parent has uncommitted changes,
report that the child will see the recorded commit. Leave staged, unstaged,
untracked and ignored parent files in place. An unborn HEAD or failed
checkout returns a paired error before any child work starts.

Expose the isolated checkout as the child's only writable workspace root.
Read access to additional paths can only come from the parent's current
grants. Re-evaluate effective restrictions and protected paths for the
child's canonical paths. The parent checkout and sibling worktrees receive
no write grant. Keep any admitted child shell confined and offline under
the current policy. On native Windows, or when confinement is unavailable,
give writing children only the built-in file tools. Existing approval
requirements continue to apply to every tool and integration operation.

Protect the worktree's Git pointer, per-worktree Git administration and
shared Git directory from child writes, including hooks and configuration.
Treat Git setup, export and cleanup as narrow harness operations with
canonical recorded paths. Use controlled Git settings and skip checkout
hooks or external filters in managed worktree setup. Never use a child
message or workspace configuration as authority to run a hook. Review any
unsupported checkout configuration before launching a child. [Stage 3 sandbox design](stage-3-sandbox-design.md)

Outside Git, lease a pre-authorized, canonical, non-overlapping directory
for the child's whole writing run. Each separate lease is visible at
delegation. If there is no disjoint writable directory, serialize ordinary
writers or use a read-only child. For multi-directory workspaces, start with
one writable repository or leased directory per child. Additional roots
are read-only within their earlier grants. Leave a task that needs a
multi-root write to the parent.

### Integration, cleanup and rewind

Record a child's change set against the saved base and report it with its
worktree ID and tests. The parent reviews the diff and proposes integration
through current approvals. Use a preflighted three-way application under
the parent's workspace write lease. Check all affected paths against the
parent's current grants and protected paths. Capture supported prior file
states and recheck each preimage before committing the corresponding write.
If the preflight conflicts, leave both trees in place and report paths and
the child worktree to the parent. The parent coordinates a resolution with
the user. A stale or conflicted patch is never applied silently. Journal
preimages and committed file changes at each boundary so an interrupted
application can report the persisted subset before any retry.

Remove a managed worktree automatically only after the terminal child
record, after verifying no live owner and no pending integration, and only
when the checkout is verified clean with no unique commit or untracked
work. Treat unknown ignored files as unverifiable until the user confirms
cleanup. Keep changed or unverifiable worktrees, show their paths and size, and
let the user decide when to remove them. Never evict a changed worktree to
make space. Share repository objects via Git and check free space against
the estimated tracked checkout before allocating a slot. Include retained
managed worktrees in the estimate and report their measured disk use.
Actual build output is accounted separately. Refuse a checkout if its estimate is larger than free space after any
user-configured reserve, and report the values before launch.

Keep file checkpoints local to the journal and checkout in which the
operation happened. A child rewind keeps its own worktree and follows the
existing recorded-content rules. A parent rewind restores only changes
recorded in the parent checkout, including integrated updates recorded
through supported checkpoint operations. It never moves a sibling's Git
state or treats a child shell edit as a checkpoint. An operation in progress
must settle or be cancelled before rewinding its checkout. Branching copies
the retained conversation as described by the [checkpoint design](stage-4-checkpoints.md),
with no live lease or integration in the new session.

## Teams

### Starting and claiming work

The recommended first interface is an explicit `/team start` in an
interactive session or `--team` for one-shot use. The current primary
session is the fixed lead. It creates a stable team ID, records admitted
member sessions and routes coordination through their existing file inboxes.
The lead owns the roster, task creation, dependency changes and final
integration. Members can claim ready tasks and update their own claim.
The original user approvals and scope checks still govern each action.

Store `teams/<team-id>/tasks.json` under the same private state directory as
the journal. Include schema version, lead ID, roster, revision and task
records. A task holds a stable ID, description, dependency IDs, state,
attempt count, current claimant and claim generation, plus a result or
failure reference. Put the task-list lock in a stable adjacent file. Use the
same cross-platform locking primitives as the inbox. Validate changes
while locked, flush the replacement and rename it atomically. The task list
is the task scheduler's current state. Replayed model windows use their
journaled snapshots and paired tool results.

States are `pending`, `claimed`, `complete` and `needs_human`.
`blocked` is derived for pending tasks whose dependencies have not completed.
Validate dependency references and reject cycles before publishing the new
revision. Claim a ready task and increment its attempt in one locked
transaction. Give the winner a generation tied to its session and attempt.
Only that generation can publish a result or release the claim. Each member
can hold one active claim at a time. A late
completion from a replaced worker is retained as evidence and cannot change
task state. Hold the lock only during state changes, with no tool, model or
journal wait inside it. Use a stable mutation ID to look up a committed
change after a lost tool result.

### Failure, cost and limits

1. **Provider failure.** The member uses the existing bounded provider
   retries. The failure and usage stay in its own journal. Siblings keep
   their slots, scopes and independent claims.
2. **Failed member run.** Record the terminal condition and notify the lead
   by the durable mailbox. For a safely repeatable task, release its claim
   to pending with the attempt and reason retained. Recommend a maximum of
   two claims, including the first. A terminal refusal, spent budget,
   uncertain side effect or exhausted attempts puts the task into
   `needs_human`. A dependent task remains blocked. Never infer that a write
   failed just because no result arrived.
3. **Lead or process failure.** Reopen the fixed lead's journal, load the
   latest task revision and reconcile claims against the recorded member
   run IDs. A terminal run with a verified result can settle its own claim
   once. A missing result remains interrupted until it can be reconciled.
   The lead may offer a new attempt only for work known to be safe to
   repeat. Keep the last verified worktree and report other pending or
   blocked work. No election replaces a failed lead.

Use one cost allowance shared by the lead and its active descendants, with
the generation charges attributed to their own journals. Admit new work
against the remaining known allowance with reservations for in-flight
requests. Link each member attempt's incremental usage and cost to the lead
once. Preserve unknown cost after a failed or cancelled request and refuse
further spending when the configured limit cannot be enforced. There is no
separate retry budget that can spend beyond the team allowance.

Reuse the six live descendant slots and the default child depth of one:
members are direct children of the lead. Use the same mail limits, automatic
wake cap and explicit finite child deadline as
[messaging](messaging.md#where-does-concurrency-stop).
Propose up to 64 task records per team to bound the locked JSON transaction.
Keep completed records and dependency references until the lead explicitly
ends or archives the team. Each team has one primary session and no
cross-team claims. Idle members do not hold a task or reserved write path
after releasing it.

### One-shot and resume

One-shot carries the existing waiting rule through the whole team. When the
lead finishes, wait for admitted work within its deadlines, then close the
logs and print the normal JSON with reconciled child usage. Expose incomplete
tasks and conflicts in the journal and the lead's partial result. A one-shot
run uses only its existing approvals. A task requiring a person remains
`needs_human` and its dependents stay blocked. Parent cancellation stops
further dispatch and requests teardown for active descendants.

Resume only the recorded lead for this team. Rebuild the conversation and
delivered mail from their journals. Load task state under its lock, validate
member references and leases, surface interrupted members, and settle
verified completions once. Restart permission checks for every new member
run or integration. An interrupted member's saved conversation and checkout
can help the lead or user continue, without replaying the old external work.
Conflicts, depleted budgets and `needs_human` tasks survive a restart.

## Decisions for the author

1. **Dirty parent and location.** Options are a private state-directory
   checkout of the fixed HEAD or a checkout with a transferred dirty
   snapshot. Recommend the commit-only checkout in a private root outside
   the journal store. Codex's
   separate worktree tool and Claude Code's HEAD option show the boundary,
   and reporting the base makes missing changes explicit without copying
   user state.
2. **Workspace grants.** Options are one writable root per child or several
   independently leased roots. Recommend one root first, with the fixed
   directory lease outside Git and built-in writes on hosts without
   confinement. This preserves Wippen's existing boundary and makes
   overlap checks and conflict reporting inspectable.
3. **Integration and cleanup.** Options are early merge, reviewed
   three-way application, or manual handoff. Recommend preflighted
   application through the parent with manual conflict resolution. Remove
   only verified clean idle worktrees, keep changed worktrees, and check
   checkout space against a configurable reserve. Current checkpoints
   capture parent operations, and Claude Code documents preserving work
   when safe removal is uncertain.
4. **Team admission and claim format.** Options are explicit team creation
   or letting ordinary delegation promote a session automatically, and
   time-based claims or revision-checked claims. Recommend explicit creation
   and generation-checked claims. Claude Code's documented file locking
   handles simultaneous claimers, and the generation handles late results
   after a durable reassignment.
5. **Failure allowance.** Options are one retry after a safe failed attempt,
   or human review after the first failure. Recommend two claims for
   repeatable work and immediate human review for safety failures or
   uncertain effects. Codex's failure messages and OpenCode's preserved job
   IDs support visible recovery. Verify the result with the fault matrix.
6. **Team limits and recovery.** Options are a separate team pool with
   automatic worker restart or existing tree limits with explicit member
   recovery. Recommend the existing limits, a 64-task starting cap and
   recovery by the fixed lead. This keeps the existing budget boundary and
   keeps durable task state independent of worker process lifetimes.
