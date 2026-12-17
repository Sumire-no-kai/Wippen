# Two scripted writers through integration

On 2026-12-17 at 601784f, run `python -m bench.writer_isolation` with Python 3.13
and Git. Each writer waits 80 ms and appends one line. Every scenario starts
at fixture commit `7e3e7f097c4707094fc3f6b9d6fe58cb1f296270`. The serial case
reads the latest parent file before each edit. The isolated case creates two
detached checkouts and runs the scripts concurrently. File tools reject the
Git pointer, private and shared administration files, parent and sibling paths.
The parent holds the workspace lease and checks preimages at publication.

Each pair is serial / isolated. Elapsed milliseconds include setup of the
extra checkouts through the final journaled write, including scripted decisions.
Extra bytes measure logical file growth before cleanup, including the journal
and Git administration. They exclude filesystem allocation overhead. SHA-256
prefixes are the final contents in **both** modes on all hosts. The JSON lines
include full hashes of originals, proposals, stopped and final states.

| Scenario | macOS ms | Linux ms | Windows x64 ms | Windows ARM ms | macOS extra bytes | Final hashes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| independent | 179.79 / 148.94 | 179.18 / 163.76 | 285.54 / 514.85 | 237.87 / 573.78 | 357 / 1822 | a f6828b751f, b 32e0481de7 |
| conflict | 178.36 / 149.46 | 177.43 / 168.26 | 221.43 / 428.92 | 238.42 / 579.56 | 369 / 1834 | a f47391bd15, b f34848ca92 |
| dirty | 178.85 / 158.83 | 179.17 / 163.78 | 222.84 / 429.81 | 235.59 / 585.21 | 389 / 1854 | a 4f2b560935, b 32e0481de7, local 528eee7ba2 |
| checkout | 179.28 / 154.63 | 177.51 / 163.48 | 224.39 / 573.11 | 236.47 / 633.4 | 357 / 1826 | a f6828b751f, b 32e0481de7 |
| interrupt | 179.08 / 151.35 | 179.94 / 163.85 | 225.87 / 428.41 | 236.53 / 570.25 | 357 / 1822 | a f6828b751f, b 32e0481de7 |

macOS arm64 used the median of three local runs. Single CI observations on
[Linux](https://github.com/Sumire-no-kai/Wippen/actions/runs/50003591436/job/154135523881),
[Windows x64](https://github.com/Sumire-no-kai/Wippen/actions/runs/50003591276/job/154135523531)
and [Windows ARM](https://github.com/Sumire-no-kai/Wippen/actions/runs/50003591276/job/154135523266)
include built-in writes and path checks. No shell confinement, physical
console, large checkout, external filter or crash during an atomic write was tested.

The 80 ms delay decides these times, because overlap can never save more than
one delay. What carries over is the fixed cost. Three runs of the independent
case per delay on the same macOS host on 2026-12-17 gave these medians:

| Delay per writer | Serial ms | Isolated ms | Isolated minus one delay |
| ---: | ---: | ---: | ---: |
| 0.08 s | 185 | 165 | 85 |
| 1 s | 2036 | 1105 | 105 |
| 3 s | 6039 | 3106 | 106 |

Two checkouts of two files plus integration therefore cost about 0.1 s here,
and about 0.35 to 0.5 s in the Windows runs above. A checkout grows with the
repository. The median of five `git worktree add --detach` calls on fresh
clones, same host and date, and the size of the checked-out files:

| Repository | Files | One checkout ms | One checkout MB |
| --- | ---: | ---: | ---: |
| Wippen at 694c867 | 315 | 70 | 4.0 |
| OpenHands software-agent-sdk at 1d2e6374d | 2,334 | 397 | 29.0 |
| OpenCode at d58e2b8325 | 15,764 | 1,815 | 218.4 |

Files that Git ignores, such as installed dependencies and build output, are
missing from a fresh checkout. Recreating them is not measured and can cost
more than the checkout itself.

- Independent work requires no resolution. Both modes kept both additions.
- For the same file, the parent keeps the first edit and the second proposal.
  A scripted reviewer reapplies the second append to the latest content.
- A dirty checkout retains the index, staged and unstaged text and an untracked
  file. The isolated writer sees only HEAD. The parent must reconcile the edit.
- A blocked checkout stops before dispatch, preserves the occupying file and
  requires a free destination. The fixture supplies one explicitly.
- Interruption after the first committed write requires checking the journal
  and current digests, then applying only the remaining edit. Any mismatch
  fails the experiment. The fixture raises the interruption inside the same
  process. It does not kill the process or restart from the journal. All
  temporary checkouts are discarded after inspection.

Keep serial writers for now. Time is not the reason. Writers that work for
minutes would gain far more from overlap than a checkout costs. The reasons are
what a feature has to own: durable ownership and recovery across crashes,
confined checkouts, approval and conflict UI, arbitrary patch handling, space
reservations, ignored files that a checkout lacks and safe retention of dirty
trees. Each would need ongoing platform tests. These fixtures also do not show
how often real tasks split into independent edits, or how long a parent needs to
review two results. The owner can revisit the decision with evidence on both.
