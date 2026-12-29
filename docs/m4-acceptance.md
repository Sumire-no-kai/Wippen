# M4 evidence

The author accepted M4 on 2026-12-18 on the evidence below. Native Windows
recovery was qualified separately before 0.1.0b7 ([#470](https://github.com/Sumire-no-kai/Wippen/issues/470)).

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
below cover a separate process boundary.

## Installed command

The [process fixture](../bench/m4_installed.py) uses only the standard
library. It starts the installed executable outside the checkout, with an
empty home, isolated configuration, catalog refresh disabled and an HTTP
server bound to loopback. The server records generation requests separately
from token counts. It blocks at a specific request before each kill. No
replay helper, production import or remote model is involved.

| Requirement | Test and observed evidence |
| --- | --- |
| Resume without duplicate work | The three `test_kill_*` cases kill the process before the first answer, at the first child request after a claim, and after a report reaches the spool but before the lead acknowledges it. In each case one started call lacks a finish record. Reopening with `--resume` adds no generation request. The last case recovers one claim and one report with `receipt-9`. |
| Bound retries | `test_retry_and_delay` sends 429 and 503 before a delayed answer. Three identical requests and two retries are recorded. The three other protocols each recover from 503 with one identical retry. A cut provisional tool call on attempt one retries once. After an HTTP retry the same cut ends in error, with no tool execution. |
| Preserve pairing | `test_broken_arguments` sends unfinished JSON in a completed tool call. The next request contains the matching call ID and the error from the journal. The target file stays absent. |
| Contain a member failure | `test_failed_member_leaves_its_sibling_and_the_task_intact` refuses the first member's only request. Its sibling reports, the lead retires the failed claim, starts a successor and settles both tasks once. The replay suite also cancels a running sibling. |
| Team decisions | `test_team_settlement` records one claim, delivery and settlement across six generation requests. The read-only owner names a file without a digest, and the lead verifies it against the owner's journal. `test_team_hold` ends normally with the unresolved receipt in `waiting_tasks` and no settlement. |

On 2026-12-17 the first 12 installed-command cases passed on both target
platforms. The review on the same day changed how claims expire, how a new
prompt affects open work and how a refused launch ends, and added the failed
member. All 13 cases then passed again. The process-kill, tool and team cases
use Chat Completions. Messages, Responses and Interactions each have an HTTP
retry case.

| Platform | Commit | Evidence |
| --- | --- | --- |
| macOS 27.3 arm64, Python 3.13.5 | `2dd8746` | Fresh wheel, dependency check and all 12 cases passed. Both full suites ran 1,086 tests, with 71 skipped in plain mode and 36 with the sandbox. |
| Linux, Ubuntu runner, Python 3.13 | `2dd8746` | The [installed loopback step](https://github.com/Sumire-no-kai/Wippen/actions/runs/50029611852/job/154223658756#step:8:1) passed using the wheel built in that job. The full offline suite is a separate step. |
| Native Windows, Python 3.13 | `dd31d74` | The [x64](https://github.com/Sumire-no-kai/Wippen/actions/runs/50028558177/job/154220049821) and [ARM64](https://github.com/Sumire-no-kai/Wippen/actions/runs/50028558177/job/154220050408) offline suites each ran 1,041 tests, 59 skipped. All three scripted replay cases passed. This precedes the tool-ID reuse regression test. |

The rows above come before the review changes. After them, a fresh wheel passed
all 13 cases and both full suites on macOS 27.3 arm64 with Python 3.13.5, and the
wheel job of [the pull request](https://github.com/Sumire-no-kai/Wippen/pull/456)
repeats the 13 cases on Linux and macOS.

### Native Windows recovery

The [Windows workflow](../.github/workflows/windows.yml) builds and installs
the wheel. The three kill cases start its module directly so TerminateProcess
stops the writer instead of the pip launcher. Resume uses the installed
command in ConPTY because redirected input does not exercise the console editor.

| Platform | Installed fault cases | Evidence |
| --- | --- | --- |
| Windows x64 | 13 passed including three interrupted runs | [Wheel at `d1eb447`](https://github.com/Sumire-no-kai/Wippen/actions/runs/51556411165/job/159340612036) |
| Windows ARM64 | 13 passed including three interrupted runs | [Wheel at `d1eb447`](https://github.com/Sumire-no-kai/Wippen/actions/runs/51556411165/job/159340612512) |

To reproduce in a fresh Python 3.13 virtual environment, from the repository root:

    python -m pip wheel --no-deps --wheel-dir dist .
    python -m pip install dist/wippen-*.whl
    python -m pip check
    python bench/m4_installed.py -v

In PowerShell, use `python -m pip install (Get-Item dist/wippen-*.whl).FullName`
for the wheel and install `pywinpty==3.1.2 pyte==0.8.2` before running the cases.

### Request compatibility

A separate macOS comparison used the same temporary workspace for the
`c74b64b` CLI, the reviewed CLI and the reviewed CLI with `--teams`. For each
protocol the loopback server captured the raw first generation body for
`inspect`, model `fixture`, context 64,000 and output limit 512.
The original and default bodies matched byte for byte, including the system
prompt and tools. Teams added 1,519 bytes in each fixture. Absolute sizes
include the temporary path and vary with the workspace and configuration.

| Protocol | Original and default bytes | Enabled bytes |
| --- | ---: | ---: |
| Messages | 8,435 | 9,954 |
| Chat Completions | 8,920 | 10,439 |
| Responses | 9,035 | 10,554 |
| Interactions | 8,749 | 10,268 |

[The regression test](../tests/test_lead.py) isolates the four agent tool
declarations. Neither comparison measures token usage or task success.
