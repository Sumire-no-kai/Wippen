# Task ownership and handoff

Design draft for [Stage 4](stage-4-research.md#order-of-work). Nothing on
this page is implemented. The [December 17 decision](plan.md#decision-record)
limits the first design to answering two questions. Who may finish this
task now? What evidence will the next owner receive?

## Ownership

The lead's session log is authoritative. A task has a stable ID, the original
request, a revision and at most one current claim. A claim identifies the
owner session, its generation and an expiry. A worker's [message](messaging.md)
proposes a change. Only the lead may commit one, under the single writer
lock, against the current revision and generation. Persist the transition
before acknowledging it or dispatching work. A repeated proposal ID returns
the recorded outcome. No claim grants workspace access or tool approval.

| Situation | Action by the lead |
| --- | --- |
| First assignment | Record the claim, then send the task ID, generation, request and scope. A competing claim against the old revision fails. |
| Restart | Rebuild ownership, handoffs, outstanding effects and terminal outcomes from the log. Match any pending delivery to its recorded ID. A lost acknowledgement cannot start a second attempt. |
| Expired or replaced claim | Revoke the old generation before allowing a successor. Check for outstanding effects. Expiry alone gives no assurance that the old process stopped. |
| Owner stopped without a handoff | Nothing is reassigned automatically. Give a successor the original request, the last committed evidence and a note that later work is unknown. The lead may do this only when no effect is outstanding. Otherwise a person decides. |
| Late result | Keep its evidence with the old generation. It cannot close the task, replace current evidence or trigger a second settlement. |
| Uncertain effect | Record that a person must reconcile the effect. Hold dispatch across restarts and expiry. Only an explicit human decision with evidence can resolve the hold. Never send the operation again automatically. |

## Handoff

The current owner returns the task ID, generation, request covered, observations,
artifact references with digests, checks and their conditions, failed or
unperformed checks, outstanding effects and the next action. The lead verifies
that references are readable under current grants. An inaccessible reference
is a gap. A message claiming success alone cannot close a task.

Commit one revision that records the handoff and retires the current claim.
A successor receives that exact evidence and unresolved scope. If work is
complete, the lead instead records the terminal decision once against the
current claim. A terminal task cannot be claimed or settled again. Record
actual usage for late or failed attempts independently of task settlement.

For example, a reader checks the default configuration, records the command
and artifact digest, then loses its acknowledgement. After restart the lead
finds the committed handoff and gives the remaining cold-start check to the
next owner. A late duplicate from the reader cannot finish the cold-start
check. If the first worker may have submitted an external write, a person
must reconcile the receipt before any replacement can proceed.

## Later

- Parallel writing, checkout integration, retention and cleanup remain an
  [isolated experiment](https://github.com/Sumire-no-kai/Wippen/pull/435).
- Defer dependency scheduling, automatic replacement, team creation commands,
  additional roles, shared budgets and dashboards.

## Decisions for the author

1. **Claim count.** One claim, or a bounded automatic replacement for verified
   repeatable work. Start with one. Every later claim needs a recorded decision
   by the lead, after a handoff or after checking what a stopped owner left.
   The task's existing token and cost limits bound repeated decisions.
2. **Task cap.** A small fixed limit on unsettled tasks, or one the owner
   configures. Start with a fixed cap of 16 and measure pressure before adding
   configuration. The number is a starting guess, not a measurement. Creating a
   task above the cap returns an error and ends nothing. This proposal does not
   change child concurrency.
3. **Expiry.** Renew by explicit lead acknowledgement or on any progress
   message. Prefer explicit renewal so unrelated mail cannot extend a claim.
4. **M4 evidence.** Scripted replay alone, or replay plus a run of the installed
   command against a local server that injects faults. Prefer both, as outlined
   in the [acceptance draft](m4-acceptance.md). Neither needs a paid call.
