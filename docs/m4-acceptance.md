# M4 evidence

No M4 qualification has been run yet. The author chose the two kinds of
evidence for the [milestone](plan.md#stages-and-milestones) below on 2026-12-17:
scripted replay, and a run of the installed command against a local server.
Use disposable state, scripted providers and a controllable clock. Compare
the recorded outcome against an independent sequence of injected faults.

| Requirement | Check | Save for review |
| --- | --- | --- |
| Resume after interruption | Stop before and after each claim, handoff, acknowledgement and terminal record. Compare replay with uninterrupted execution. | Last committed revision, owner and generation, evidence digests, next request and settlement count. |
| Avoid unbounded retries | Inject repeated delivery, stale generations, expiry and a lost receipt for an external write. Restart while waiting for a person. | Attempt and effect IDs, permitted claim count, zero automatic redispatches on hold, unchanged five stop reasons. |
| Contain a member failure | Stop one reader while another works. Replace the first claim explicitly after confirming safe effects. Deliver its old result late. | Unaffected sibling result, retained late evidence and exactly one terminal outcome per completed task. |

Repeat selected faults from outside the process. Run the installed `wippen`
command against a local scripted server that cuts streams, delays replies and
returns errors, kill it at the chosen points, then compare its event log with
the requests the server received. This shares no code with the replay tests and
needs no other project. Record platform, commit, fixture and fault point.
The [ownership design](stage-4-teams.md) does not depend on parallel
writers. A writer timing experiment does not qualify M4.
