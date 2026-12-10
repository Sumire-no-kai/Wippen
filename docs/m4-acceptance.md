# M4 state and reliability acceptance draft

**Status: not yet run.** This draft proposes the evidence needed for the
three conditions in [M4](plan.md#stages-and-milestones). It follows the
requirement, executable evidence and qualification format of
[M3 acceptance](m3-acceptance.md). The relevant designs are
[messaging](stage-4-messaging.md), [parallel writers and teams](stage-4-teams.md)
and [checkpoints and rewind](stage-4-checkpoints.md).

Run against one recorded Wippen commit with the features under test.
Use disposable state and Git workspaces, local services, fake provider
responses and an injected clock. Use the Stage 4 scripted and mock-transport
fault fixtures first. For the plan's Tapedeck check, use recorded or synthetic
provider traffic and a local fault proxy, with the same expected transcript
invariants. Record the injection point independently of Wippen's stop reason.

| Requirement | Proposed executable evidence | Qualification to record |
| --- | --- | --- |
| Resume after an interruption | For every prefix of a scripted conversation, reopen the original log through the CLI with the configured fake provider. Interrupt generation before and after output, stop a subprocess executing a harmless fixture tool, and truncate the last journal write at multiple byte boundaries. Compare the resumed window, next provider request, preserved tool-call IDs and attempt count against the expected prefix. Assert that unknown outcomes stay unknown and completed calls never run twice. | Fixture seed, process exit, last known sequence, retained and discarded events, original and actual next-request payloads, and independently counted calls. |
| Resume after an interruption | Kill the owner at each message boundary, including enqueue before delivery, delivery before pruning and child terminal record before parent completion. Include a team claim committed before its tool result, then a lead restart. Confirm ordered durable receipts, stable child and task IDs, one terminal settlement per attempt, pending versus delivered mail, and explicit recovery for interrupted workers. Check `/rewind`, `/branch`, compaction and current-session recall. | Before-and-after log excerpts, spool IDs, task revisions, claim generations, worktree state, replay request and independent counts. |
| No crash or endless retry under injected faults | Use a bounded matrix of transient and permanent transport errors, a cut stream, a hanging response, malformed tool arguments on every protocol, timed-out tools, repeated calls, mirrored agent mail, lock contention and a failed state write. Exercise recovery across a restart. Check exact request, retry, mail-wake and tool-invocation bounds with the injected clock, balanced tool pairs, visible stop reasons and a responsive prompt after failure. | Catalog the fault type and injection point, configured limit, observed attempts, timings, journal events and observed process exit status. Include a clean control run per protocol. |
| A failed member does not affect others or the overall task | Give two members independent work and a third task that depends on the first. Inject a recoverable failure into the first member. Verify that the second completes once without resetting its budget or working copy, the dependent task waits, a safe reassignment completes the first, and the final integrated files and answer assertions match the clean control. Race two members for the same ready task and try a late result from the released generation. | Actor and attempt IDs, task revision, claim winners, sibling timeline, independent usage, resulting Git diff or file digests, and clean versus faulted output assertions. |
| A failed member does not affect others or the overall task | Repeat with a policy denial, an uncertain external result and a failed integration preflight. Verify that independent work finishes and survives resume. The affected task needs a human, dependents wait, the lead reports the reason with usable partial output, and the parent's preexisting files and other worktrees remain intact. | Denial or unknown-outcome records, count of repeated write attempts, unaffected sibling results, worktree digests, open task states and final diagnostic. |

## Platform qualification

Run portable scripted, replay and claim tests on macOS, Linux and native
Windows x64 and Arm. Exercise the terminal composer with real native console
input on Windows and terminal input on macOS and Linux. Record the terminal,
Enter and Tab behavior, interruption, completion wake, approval focus and
Unicode input. Pipe-input tests cover the state machine and never substitute
for a native-console result.

On macOS and Linux, use the native sandbox to check that a writing child can
edit its configured worktree and that the parent's checkout, a sibling
worktree and shared Git controls stay protected. Include changed-checkout
retention and an integration rollback check. On hosts without confinement,
verify the built-in write path and the unavailable child shell separately.

Publish the exact commit, platform, commands, logs and assertions for each
row when executed. A draft row gives no pass result.
