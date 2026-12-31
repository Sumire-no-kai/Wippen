# Cross-project recall scan

Run `python -m bench.retrieval.measure_scan` from the repository with
Wippen's environment active. The fixture uses eight synthetic projects,
about 33 KiB per session, and four exact queries per age band. Queries
cover an error line, a path, a number and a requirement in Chinese.
Age zero is the newest session. Each hit is checked against the expected
session and sequence.

Measured on 2026-12-08 on Apple Silicon with Python 3.13 and SQLite 3.49.1.
The table shows per-age hits out of four, with the median of the four scan
times in milliseconds. The log-byte counter excludes discovery headers.

| Sessions | Newest | 25% | 50% | 75% | Oldest | Bytes read | Queries limited |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 10 | 4 (12.93) | 4 (20.31) | 4 (14.35) | 4 (14.48) | 4 (13.64) | 342,875 | 0 / 20 |
| 100 | 4 (127.29) | 4 (123.90) | 4 (123.52) | 4 (126.15) | 4 (127.27) | 3,372,741 | 0 / 20 |
| 1,000 | 4 (358.93) | 0 (326.21) | 0 (323.99) | 0 (326.54) | 0 (325.72) | 8,383,830 | 20 / 20 |

The scan reached the byte budget below one second. On the same
1,000-session fixture, the lazy FTS5 index built in 2.24 seconds from
33,671,257 bytes. It found all 20 exact probes, with the 19 subsequent
queries taking 9.3–19.7 ms. These are local measurements for one
synthetic log shape, and exclude any provider time.

The measured index used SQLite's case-sensitive trigram tokenizer over the
same normalized text as substring recall. Since the
[decision of 2026-12-31](../../docs/plan.md#decision-record) Wippen indexes
single characters, so running the comparison again measures
[that index](../recall_upgrade.md). BM25 orders candidates. A hit must
still match the original record at the recorded position in the same
complete file revision. The database is private and rebuildable from the
event logs. [SQLite FTS5, checked 2026-12-08](https://sqlite.org/fts5.html#the_trigram_tokenizer)
