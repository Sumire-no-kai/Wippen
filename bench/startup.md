# Interactive startup and resume

Run `python bench/startup.py --samples 9` from a checkout with the test
dependencies. Use `--compare /path/to/other/checkout` to alternate two
checkouts on one temporary workspace. Both must use the same Python
environment. Each case discards a warm-up per checkout, which also writes
the bytecode caches. The driver requires the same complete next request
before reporting any pair. A resumed fixture repeats a complete simulated
exchange and ends with a session name. The exact-ID case adds 300 unrelated
named logs.

Measured on 2026-12-17 at 8bcd2be, Python 3.13.5, macOS 27.3 arm64. Fixture
generator and case digest
`0a7e3ef1f9839cf4dd5633c1575f75d0edec21326ac872b71c90ba4827d3cd80`.
Each cell with two values shows median and nearest-rank p95 (the maximum
of nine here). The timer starts at CLI entry, after the test harness is
imported, and stops at the first prompt. A probe then goes to the mock
transport. Each sample uses a fresh process. Resume samples prepare a seed
session before timing. Peak RSS includes interpreter, fixture and import
overhead. Timings include instrumentation, exclude real provider requests and
terminal drawing, and should only be compared within a scenario.

| Case | Wall ms | CPU ms | Peak MiB | Records / full passes | Registry builds | Request bytes |
|---|---:|---:|---:|---:|---:|---:|
| Empty | 64.225 / 64.831 | 57.151 / 57.619 | 109.25 / 109.38 | 0 / 0 | 3 | 8482 |
| Three exchanges | 32.903 / 38.247 | 26.691 / 30.830 | 112.81 / 113.00 | 97 / 4 | 3 | 8770 |
| 500 exchanges | 81.492 / 83.740 | 75.428 / 77.363 | 114.80 / 114.88 | 14013 / 4 | 3 | 56482 |
| Exact with distractors | 34.149 / 34.412 | 28.016 / 28.416 | 112.75 / 112.91 | 97 / 4 | 3 | 8770 |
| 250 extra definitions | 180.851 / 184.303 | 173.742 / 177.235 | 111.66 / 112.02 | 0 / 0 | 3 | 39122 |

The fresh builds contain 16, 15 and 15 tools, or 266, 265 and 265.
The third build costs 6.479 ms on an empty start and 43.399 ms with
additional definitions. Reuse is worth checking for fresh sessions
without scoped discovery. Resume filters against the saved schema instead.

The two summary reads together take 23.389 ms on the long case. One
equal share would be 14.4% of median time. The other two passes collect
rewind boundaries (9.225 ms) and replay the log. Preserve both until
their semantics can be met more simply. Exact lookups read the same
number of records with and without distractors.
