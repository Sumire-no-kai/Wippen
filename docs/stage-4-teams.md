# Task ownership and handoff

Design for [Stage 4](stage-4-research.md#order-of-work). The [December 17 decisions](plan.md#decision-record)
limit the first version to answering two questions. Who may finish this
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
| Expired or replaced claim | Revoke the old generation before allowing a successor. Check for outstanding effects. Expiry alone gives no assurance that the old process stopped. An expired claim keeps its owner's report but nothing can be accepted until the lead renews it. |
| Launch refused | Release the claim and record why. The child wrote no journal, so nothing ran and no person has to check it. |
| Work no longer needed | Drop the task with a reason once no effect is outstanding. It is terminal, frees its place under the cap and never counts as accepted. |
| Owner stopped without a handoff | Nothing is reassigned automatically. Give a successor the original request, the last committed evidence and a note that later work is unknown. The lead may do this only when no effect is outstanding. Otherwise a person decides. |
| Late result | Keep its evidence with the old generation. It cannot close the task, replace current evidence or trigger a second settlement. |
| Uncertain effect | Record that a person must reconcile the effect. Hold dispatch across restarts and expiry. Only an explicit human decision with evidence can resolve the hold. Never send the operation again automatically. A command that timed out counts as uncertain, because part of its work may be done. A later run of the same command does not settle the first one. |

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

- Parallel writing, checkout integration, retention and cleanup are put off
  after the [isolation experiment](../bench/writer_isolation.md).
- Defer dependency scheduling, automatic replacement, team creation commands,
  additional roles, shared budgets and dashboards.

## Decisions

The author settled these on 2026-12-17.

1. **Claim count.** A task starts with one claim. Nothing replaces it
   automatically. Every later claim needs a recorded decision by the lead,
   after a handoff or after checking what a stopped owner left. The task's
   existing token and cost limits bound repeated decisions.
2. **Task cap.** At most 16 tasks can be unsettled. The number is a starting
   guess, not a measurement, so measure pressure before adding configuration.
   Creating a task above the cap returns an error and ends nothing. Child
   concurrency does not change.
3. **Expiry.** Only an explicit renewal, acknowledged by the lead, extends a
   claim. Unrelated mail cannot.
4. **M4 evidence.** Scripted replay, plus a run of the installed command against
   a local server that injects faults, as described in
   [M4 evidence](m4-acceptance.md). Neither needs a paid call.

## Using tracked assignments

Start a fresh session with `--teams`. Leave it out for the original tool
schemas and prompts. Resume keeps the original declarations. Supply the flag
again to enable their handlers. A todo is a local planning note. A team task
binds a named piece of work to one child and records who can deliver it.

Use `run_subagent` as usual, adding an `assignment` object with `id`,
`revision` (initially zero), a unique `proposal` and a positive lease in
`seconds`. The lead syncs the owner before launching the ordinary child.
Repeated proposals return the prior record and never start another child.
Reusing an ID for a different change is an error. A stopped child
cannot be continued outside the ledger. Background admission, usage, child
limits, workspace leases and approvals stay on the existing paths.

The child sends a `task-report` message to its parent with the host-assigned
generation. The lead records authenticated deliveries before acknowledging
mail. Inspect the task with `wait_agents`, using `targets=[]`, `timeout=0`
and a `decision` containing `id` and `action=inspect`. Without `id` it lists the
unsettled tasks, because compaction or a rewind can remove their IDs from the
conversation. Changes also require the observed revision, generation and a
unique proposal. Use `renew` with a duration, `retire` with a reason after
checking a stopped owner, `settle` with the terminal outcome, or `drop` with a
reason. Expiry never triggers dispatch. The lead cannot renew while it waits
for a foreground owner, so it can also renew after the claim expired.

## Evidence format

A worker sends text beginning with `task-report ` followed by one JSON object.
The inbox supplies the sender, which alone decides whose report it is. The task
ID and generation in the text must match it.

The owner's last report counts, even if nobody can read it. Otherwise a failure
with a mistake in its format would leave an earlier success in place. A line that
starts with `task-report`, or an `"evidence"` field with data, makes a message to
the lead a report, also with quotes or line breaks that the model escaped by
mistake. Paths such as `.task-report`, `task-report.md` and `task-report/` are
ordinary text. If the lead cannot read a report, `send_message` says so and the
worker can send a corrected one. Until then the task stays unsettled. The
uncertain effects that such a report lists still hold the task, also after a
correction.

A report can fail to arrive if it is too long, the inbox is full, the target
is wrong, or the run stops first. The owner's journal still has it. Once the
owner has stopped, the lead reads that journal, and a last report that never
arrived counts as one that nobody can read. Sending a report to oneself is a
failed send. A copy addressed to another worker leaves the lead's report alone.
A refused call without a report in its arguments does too. The ledger keeps no
more of an undelivered report than a message can hold.

List outstanding effects once, under `evidence.effects`, using `[]` for none. The
lead keeps every `"effects"` list of a report that it cannot read, wherever the
list stands in the text or in the arguments of the call. This includes a JSON
payload encoded twice and plain string lists with single quotes or a trailing
comma. These reports still require correction. If a writer's last
report shows no complete list, a person has to check the writer's actions. The
lead reads the worker's final answer and ordinary messages separately from the
task ledger.

The `sha256` of an artifact is optional. A read-only owner has no tool that
computes one, so the lead falls back to the digest that the owner's journal
recorded at its last read or write of the file before it sent this report.
The lead finds that moment by the ID of the message it received, so a copy sent
to another session proves nothing here. What the owner sees afterwards needs a
new report. Without a digest the owner must have used the reported path itself,
or reported the full path of the file. When the journal identifies the file,
the path must still lead to it even if the owner supplied a digest. A link to
a different file with identical content still leaves a gap.

Each message counts once, by its ID. A report repeats the owner's latest one if
it has the same evidence and its artifacts still are the same files with the same
versions. Other files do not matter. Every other report raises the
revision, so the lead has to decide again. That includes a return to an earlier
statement, such as failed, passed and failed again, and a new message about an
uncertain effect that a person has already settled. A worker's `proposal` is
optional and ignored. The inbox supplies the message ID and the sender.
Discarding mail does not withdraw the report from the ledger.

Logs from before this rule can lack a report that reused a `proposal`. If it is
still pending, its place in the inbox decides whether it replaces the current
report or is kept as a late one. If the current report has no known place,
neither counts, and the task needs a successor.

```json
{"id":"startup","generation":1,"proposal":"sample","evidence":{
  "covered":"default config","observations":"fixture was empty",
  "artifacts":[{"path":"fixture.txt","sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}],
  "checks":[{"criterion":"fresh start","conditions":"empty fixture","status":"unchecked","reason":"process stopped"}],
  "effects":[],"next":"run the cold start check"}}
```

A lead decision names the exact task revision. New evidence changes that
revision. A correction to the request needs an owner that has received it before
anything is accepted. The task keeps its corrections, so they also reach an
owner assigned later, or under another prompt, in the order the user gave them.
A new prompt alone changes
nothing here, so a person can settle a hold and then simply ask the lead to
continue. If the lead assigns a successor under it, the task keeps that prompt too.
The lead checks each file using the current read tool and full file digest
without updating its own edit permissions. A denied, unreadable or changed
file leaves a gap. Failed, unchecked and missing checks also leave gaps.
The lead must still compare the criteria to the request. A check marked
passed is a worker assertion, not an independent correctness guarantee.

Use `handoff` to retire a claim and record the exact report with its gaps.
A successor receives the original request, later user messages, initial scope
and handoffs. Even a stopped owner with no report leaves a note about unknown
work. Each later assignment requires a reason.

## Held effects

Use `/tasks` to inspect ownership, generation, remaining seconds, verification
gaps and numbered holds. A capacity refusal means waiting for an execution
slot and requires an explicit new claim. The background view distinguishes a
pending model reply from a waiting approval. Expiry does not prove the owner
stopped. An uncertain operation stays on hold even after restart or expiry.

At the idle terminal use `/tasks resolve ID REV NUMBER applied EVIDENCE` or
replace `applied` with `not-applied`. Check a receipt or other independent
record first. This records the human decision for the next owner. It grants
no approval and sends nothing. Agent mail cannot resolve a hold.

A normal one-shot run with `--teams` includes `waiting_tasks`, mapping IDs to
unresolved effects. A worker can report these explicitly. The lead also checks
stopped writer journals, and those of the children they started, for unknown
results, interrupted operations and commands that timed out. A command that was
stopped partway may have done some of its work, and running it again does not
settle the first attempt. An unavailable writer log is itself a gap requiring
reconciliation. This cannot prove a remote service's final state or detect an
unreported side effect inside an otherwise completed command.
