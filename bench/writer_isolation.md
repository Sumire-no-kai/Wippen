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

- Independent work requires no resolution. Both modes kept both additions.
- For the same file, the parent keeps the first edit and the second proposal.
  A scripted reviewer reapplies the second append to the latest content.
- A dirty checkout retains the index, staged and unstaged text and an untracked
  file. The isolated writer sees only HEAD. The parent must reconcile the edit.
- A blocked checkout stops before dispatch, preserves the occupying file and
  requires a free destination. The fixture supplies one explicitly.
- Interruption after the first committed write requires checking the journal
  and current digests, then applying only the remaining edit. Any mismatch
  fails the experiment. All temporary checkouts are discarded after inspection.

Keep serial writers for now. Checkout overhead exceeded the scripted overlap on
both Windows hosts. The other hosts saved tens of milliseconds before human
review. A feature would require durable ownership and recovery across crashes,
confined checkouts, approval and conflict UI, arbitrary patch handling, space
reservations and safe retention of dirty trees. Each would need ongoing platform
tests. These two-file runs cannot estimate actual project savings. The owner can
revisit the decision with representative repository sizes and measured review time.
