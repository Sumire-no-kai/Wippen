# M4 evidence

The author chose the two kinds of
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

## Scripted replay

On 2026-12-17, macOS 27.3 arm64, Python 3.13.5, commit `d0a17f6`,
all three [replay fixtures](../tests/test_m4_replay.py) passed.

| Requirement | Injected fault and observed evidence |
| --- | --- |
| Resume | `test_every_boundary_matches_uninterrupted` closes the writer before each of 12 steps and again at the end. It compares every revision, generation, owner, pending ID, delivered ID and next conversation window to the uninterrupted trace. The acknowledged report keeps the fixture digest. Revision 6 is accepted once at revision 7, despite duplicate publication, a stale verdict, a late result and a lost acknowledgement. |
| Bounded recovery | `test_lost_receipt_expiry_and_repeated_resume` loses receipt `write-17` on `attempt-1` at expiry. After three restarts the original hold remains. No additional claim, settlement or automatic dispatch occurs. |
| Containment | `test_stop_one_reader_then_replace_explicitly` runs two real background readers with scripted replies, cancels one, retires it explicitly and starts a successor. The untouched sibling returns its own answer. Injected late evidence stays on generation 1. Both tasks settle once. |

Run `python -m unittest discover -s tests -p test_m4_replay.py -v`.
The table of expected transitions is independent of the reducer. This
fixture compares reconstructed model inputs, not transport bytes or a
running process after a kill. It adds no stop reason. The installed checks
below cover a separate process boundary. Milestone sign-off remains with
the author.
