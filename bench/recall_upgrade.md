# Upgrading the past-session recall index

Decision rule recorded before the larger measurement on 2026-12-30.
Keep the default unchanged. Evaluate the [earlier rule](recall_queries.md)
on 1,024 synthetic histories. Require a verified hit gain or at least a
twofold improvement for short queries, no losses in any family and no
stale or hidden references. Compare median cold build time, total upgrade
time and final database size to twice the trigram baseline. Count every
bounded refresh needed to finish, including work after the first limit.
Report any partial results separately. Time the builds on an idle machine
and test overlapping reads in a separate experiment. A partial first
pass, unstable counts or loss of coverage during conversion still calls
for review before a default switch.

## Measured results

On 2026-12-30 the character index recovered three more short queries per
run. The median time to answer one fell from 502 to 30 ms. Building from
scratch took 1.44 times as long as trigrams. Upgrading an existing database
took 1.51 times the cold trigram time. Both character databases used 1.36
times the space. Each required a second refresh.

Run `python -m bench.recall_upgrade`. The [driver](recall_upgrade.py)
reuses the [four probe families](recall_queries.py) at four ages across
eight synthetic projects. It times the real schema, refresh, query,
bounded fallback and original-record checks. It excludes fixture generation.
Each of three rounds upgrades the warm trigram database in place. A fresh
character build alternates between running first and last. The table gives
medians across runs. Size is the final database file, excluding transient
rollback journal space. The upgrade includes the format switch and all
refreshes through the last log.

| Path | Build (ms) | Bytes | Logs completed on first pass | Passes |
| --- | ---: | ---: | --- | ---: |
| Default trigrams | 2,806.81 | 93,286,400 | 1,024 / 1,024 / 1,024 | 1 |
| Fresh character | 4,051.22 | 126,828,544 | 773 / 758 / 772 | 2 |
| Upgraded character | 4,243.98 | 126,844,928 | 774 / 774 / 770 | 2 |

Each cell below gives exact session and record hits out of 12 and the
median warm lookup in milliseconds. The same references matched in every
round. The default scans for two-character queries. The other columns
exercise the index on all paths.

| Path | Two characters | Filename | Version | Mixed |
| --- | ---: | ---: | ---: | ---: |
| Default | 3 / 502.26 | 12 / 30.51 | 12 / 29.79 | 12 / 29.87 |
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

New directories keep trigrams. There is no new CLI flag. In an isolated
experiment, `set_character_index(directory, enabled=True)` in
[recall_index.py](../wippen/tools/recall_index.py) switches one private
derived database. Pass `enabled=False` to return it to trigrams. Repeating
the selection keeps the existing index. The transaction replaces the
FTS table, revision stamps and skipped-log queue together. A failure rolls
back to the previous format. Once committed, the usual bounded refresh
can resume after any completed pass. The original logs are untouched.
The new format indexes one ASCII hex token per folded character, including
punctuation and spaces. Both formats recheck visibility, trust, revision
and the original text before returning a hit.

The revision column distinguishes formats. A separate compatibility
check seeded an index with b8 (`b815518`), upgraded it, then used b8
again. Its index lookup declined the new format so its caller can scan.
Its deletion path could still remove the record. No simultaneous writes
by different releases were tested. [Regression tests](../tests/test_recall_upgrade.py)
also cover rollback, redaction, archive, erase, stale revisions and
resumption after the time limit.

Keep trigrams as the default for now. Completed character indexes meet
the hit, speed and space thresholds. The partial first pass and the
temporary loss of older results during a busy refresh warrant testing on
representative private histories and slower storage before deciding
whether to switch or retain a readable old index during conversion.
