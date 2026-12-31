# Upgrading the past-session recall index

Decision rule recorded before the larger measurement on 2026-12-30.
The initial experiment kept the default unchanged and evaluated the
[earlier rule](recall_queries.md)
on 1,024 synthetic histories. Require a verified hit gain or at least a
twofold improvement for short queries, no losses in any family and no
stale or hidden references. Compare median cold build time, total upgrade
time and final database size to twice the trigram baseline. Count every
bounded refresh needed to finish, including work after the first limit.
Report any partial results separately. Time the builds on an idle machine
and test overlapping reads in a separate experiment. A partial first
pass, unstable counts or loss of coverage during conversion still calls
for review before a default switch.

## Automatic upgrade and the time a user waits

The [decision of 2026-12-31](https://github.com/Sumire-no-kai/Wippen/pull/539)
makes characters the only index format. Run `python -m bench.recall_upgrade`.
The [driver](recall_upgrade.py) builds a working trigram control in a
temporary directory, restores the old revision column name, then asks
the real `recall` tool for the same two-character term in the newest log
until the upgrade finishes and once more on a complete index. The first
request includes opening the database, replacing the tables, a bounded
refresh, candidate search and source verification. No model time is
included. The three-second limit applies to refresh work, not the whole
request.

On 2026-12-31, two sets of three upgrades of 1,024 synthetic histories
gave these medians. Each set ran alone on the otherwise idle Mac described
below, without concurrent builds, tests or benchmark jobs. Host idle time
averaged 93% and 90% in the three seconds before the two sets and 80% and
73% after. Background desktop activity varied, especially during the second
set. The combined column takes the median of the six observations for
each row.

| Elapsed time (ms) | First set | Second set | Combined |
| --- | ---: | ---: | ---: |
| First query, including automatic upgrade | 3,256.48 | 3,215.56 | 3,218.58 |
| Second query, finishing the refresh | 1,396.78 | 1,679.68 | 1,538.23 |
| Both requests together | 4,657.93 | 4,894.87 | 4,776.40 |
| Same query on a complete index | 36.07 | 34.93 | 35.50 |

The first pass indexed 655 to 775 logs. All six first results included
`Some logs are not yet indexed.` The driver checks that warning against
the number of logs refreshed. Every second pass completed the upgrade.
Afterwards the character index found all 16 references and the trigram
control found 13 in every repetition. Median final sizes were 126,597,120
and 93,286,400 bytes respectively. Independent cold character builds took
two passes five times and three passes once. These timings do not predict
latency on another machine or on private histories.

## Original measurement before the decision

On 2026-12-30 the character index recovered three more short queries per
run. The median time to answer one fell from 502 to 30 ms. Building from
scratch took 1.44 times as long as trigrams. Upgrading an existing database
took 1.51 times the cold trigram time. Both character databases used 1.36
times the space. Each required a second refresh.

The [original driver](https://github.com/Sumire-no-kai/Wippen/blob/14cb167/bench/recall_upgrade.py)
used the [four probe families](recall_queries.py) at four ages across
eight synthetic projects. It times the real schema, refresh, query,
bounded fallback and original-record checks. It excludes fixture generation.
Each of three rounds upgrades the warm trigram database in place. A fresh
character build alternates between running first and last. The table gives
medians across runs. Size is the final database file, excluding transient
rollback journal space. The upgrade includes the format switch and all
refreshes through the last log.

| Path | Build (ms) | Bytes | Logs completed on first pass | Passes |
| --- | ---: | ---: | --- | ---: |
| Legacy trigrams | 2,806.81 | 93,286,400 | 1,024 / 1,024 / 1,024 | 1 |
| Fresh character | 4,051.22 | 126,828,544 | 773 / 758 / 772 | 2 |
| Upgraded character | 4,243.98 | 126,844,928 | 774 / 774 / 770 | 2 |

Each cell below gives exact session and record hits out of 12 and the
median warm lookup in milliseconds. The same references matched in every
round. The original default scanned for two-character queries. The other columns
exercise the index on all paths.

| Path | Two characters | Filename | Version | Mixed |
| --- | ---: | ---: | ---: | ---: |
| Legacy | 3 / 502.26 | 12 / 30.51 | 12 / 29.79 | 12 / 29.87 |
| Fresh character | 12 / 29.72 | 12 / 29.90 | 12 / 31.08 | 12 / 29.82 |
| Upgraded character | 12 / 29.59 | 12 / 30.00 | 12 / 31.05 | 12 / 29.75 |

Measured alone on an idle arm64 Mac, macOS 27.3.1, Python 3.13.5,
SQLite 3.49.1. No other builds, tests, benchmarks or workers ran alongside
the timed workload. The three one-second samples of host CPU idle time
averaged 94% before and 99% after. An earlier separate set with more
desktop activity gave the same references and pass counts. Median build
times in table order were 2,777, 4,080 and 4,269 ms.

## What a reader sees during the upgrade

Run `python -m bench.recall_upgrade --overlap` separately. Start from a
complete trigram database. Switch formats, pause a real refresh after
the first log is inserted but before commit, then query from another
connection. Both short and filename probes in the newest history were
found. Both in the oldest history were missed. All four searches took
the bounded scan. It cannot reach the oldest logs within 8 MiB. After
releasing the writer, all four probes returned the expected reference
through the index. The separate overlap run measures availability, not
latency or how often users encounter a busy index.

## Format and recovery

The first cross-project search uses [recall_index.py](../wippen/tools/recall_index.py)
to check the revision column. If conversion is needed, it takes the
SQLite write lock, checks again and replaces all three derived tables in
one transaction. Failure leaves the original cache intact. The ordinary
refresh repopulates the new tables from the session logs. It holds no
transaction while preparing its first write. There is no format setting.

Compatibility checks used the release sources from
[v0.1.0b8](https://github.com/Sumire-no-kai/Wippen/tree/v0.1.0b8) and
[v0.1.0b9](https://github.com/Sumire-no-kai/Wippen/tree/v0.1.0b9) in
separate Python processes. Each built an old index. A two-character
query upgraded it. Each older release then found the record by scanning
and deleted the session, removing the entries in both index tables.

A second check paused the old process after it read the old schema but
before its first write. With the previous implementation, both releases
could insert plain text after conversion. The next short query then missed
a valid record. The new schema checks the trust flag in the position where
the older writer sends a revision string, so SQLite rejects that insert.
Both releases fell back to scanning and the new reader found the expected
record. [Regression tests](../tests/test_recall_upgrade.py) cover the stale
writer, busy lock, rollback, partial refresh and source checks.
