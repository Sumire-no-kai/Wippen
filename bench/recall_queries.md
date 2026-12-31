# Which literal recall queries miss?

Decision rule recorded before the measurement, 2026-12-30. Consider a
replacement only if it adds a verified hit or halves the median short
query time, never loses a hit in any group, returns no stale or hidden
records, and stays within twice the current disk size and rebuild time.
Any partial index or unstable hit count calls for more evidence before
changing the default.

## Method

Run `python -m bench.recall_queries`. Add one probe per family at four
ages to the [synthetic logs](retrieval/fixtures.py). The 260 histories
span eight projects and exceed the scan's 8 MiB budget. Use embedded
two-character Chinese terms. For each of the other groups, place two
probes on word boundaries and two inside longer strings. Require the
expected session and record number. Reject any unexpected reference.

Compare the original cross-project path (bounded scan for short inputs,
trigrams otherwise), scan alone, FTS5 `unicode61` words and one ASCII
hex token per normalized character, including spaces and punctuation.
Only the candidate index and query encoding change. All four paths
use the current redaction, original-record checks and visibility rules.
After timing, verify a positive hit disappears after replacement and
another after archive.

## Original results

Measured on 2026-12-30, macOS arm64, Python 3.13, SQLite 3.49.1, at
6b802f7 on an idle machine. Three fresh builds per index. Each cell gives verified hits
out of 12 and median warm lookup time in milliseconds. Rebuild times
and sizes are medians. Every build here took one production refresh.

| Path | Two characters | Filename | Version | Mixed | Rebuild (ms) | Bytes |
|---|---:|---:|---:|---:|---:|---:|
| Trigram | 9 / 467.75 | 12 / 8.30 | 12 / 7.74 | 12 / 7.74 | 669.27 | 23,457,792 |
| Scan | 9 / 469.36 | 9 / 471.71 | 9 / 471.43 | 9 / 470.73 | n/a | 0 |
| Word | 0 / 7.57 | 6 / 7.71 | 6 / 7.63 | 6 / 7.59 | 537.15 | 9,859,072 |
| Character | 12 / 7.75 | 12 / 8.03 | 12 / 8.04 | 12 / 7.94 | 1,012.00 | 32,550,912 |

All repetitions returned the same references in this run. Source and
archive checks passed. The bounded scan missed the oldest probes.
Word boundaries lost embedded terms. Characters found every probe,
answered short ones about 60 times faster, and took 1.51 times the build
time and 1.39 times the size of the trigram index. Nine more builds of
each index, taken in turns, gave 1.49 times at 260 logs and 1.42 times at
520. The character index therefore meets the rule and was selected in the
[December 31 decision](https://github.com/Sumire-no-kai/Wippen/pull/539).

Timings depend strongly on load. A first run beside other work measured
3.37 times the build time, with two refreshes per rebuild, and a pilot
lost a younger short probe near the scan's one-second deadline. See the
[automatic upgrade measurement](recall_upgrade.md) for the larger follow-up. Real histories and slower disks remain unmeasured.

On 2026-12-31 the same four controls on 260 histories reproduced all
hit counts in the table. The trigram and word tokenizers live only in the
benchmark. Its scoped patches preserve the production refresh and source
checks. Only the trigram control routes short probes to the bounded scan.
