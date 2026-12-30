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

Compare the current cross-project path (bounded scan for short inputs,
trigrams otherwise), scan alone, FTS5 `unicode61` words and one ASCII
hex token per normalized character, including spaces and punctuation.
Only the candidate index and query encoding change. All four paths
use the current redaction, original-record checks and visibility rules.
After timing, verify a positive hit disappears after replacement and
another after archive.

## Results

Measured on 2026-12-30, macOS arm64, Python 3.13, SQLite 3.49.1, at
6b802f7. Three fresh builds per index. Each cell gives verified hits
out of 12 and median warm lookup time in milliseconds. Rebuild times
and sizes are medians. A build can need several production refreshes.

| Path | Two characters | Filename | Version | Mixed | Rebuild (ms) | Bytes |
|---|---:|---:|---:|---:|---:|---:|
| Current | 9 / 870.39 | 12 / 19.87 | 12 / 16.47 | 12 / 16.34 | 1,108.80 | 23,457,792 |
| Scan | 9 / 753.55 | 9 / 821.78 | 9 / 864.47 | 9 / 835.30 | n/a | 0 |
| Word | 0 / 40.79 | 6 / 35.49 | 6 / 36.45 | 6 / 33.57 | 1,822.45 | 9,859,072 |
| Character | 12 / 37.23 | 12 / 40.80 | 12 / 38.71 | 12 / 34.23 | 3,735.23 | 33,644,544 |

All repetitions returned the same references in this run. Source and
archive checks passed. The bounded scan missed the oldest probes.
Results near its one-second deadline vary with machine load. A pilot
also lost a younger short probe. Word boundaries lost embedded terms.
Characters found every probe, but each rebuild took two refreshes and
the median was 3.37 times the current build time. Keep the current
path. If short probes prove common, measure a separate short-query
index on a wider range of histories before reconsidering.
