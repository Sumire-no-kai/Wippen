# Interactive startup and resume

Run `python bench/startup.py --samples 9` from a checkout with the test
dependencies. Use `--compare /path/to/other/checkout` to alternate two
checkouts on one temporary workspace. Both must use the same Python
environment. Each case discards a warm-up per checkout, which also writes
the bytecode caches. The driver requires the same complete next request
before reporting any pair. A resumed fixture repeats a complete simulated
exchange and ends with a session name. The exact-ID case adds 300 unrelated
named logs.

Measured on 2026-12-17 at 8bcd2be, Python 3.13.5, macOS 27.3 arm64. Fixture generator and
case digest `b38ec4d41f1f8b1ffc3a3540405d99b503506192a98daea9233b3cd07a483ae3`.
Each cell with two values shows median and nearest-rank p95 (the maximum
of nine here). The timer starts at CLI entry, after the test harness is
imported, and stops at the first prompt. A probe then goes to the mock
transport. Each sample uses a fresh process. Resume samples prepare a seed session before timing.
Peak RSS includes interpreter, fixture and import overhead. Timings include
instrumentation, exclude real provider requests and terminal drawing,
and should only be compared within a scenario.

| Case | Wall ms | CPU ms | Peak MiB | Records / full passes | Registry builds | Request bytes |
|---|---:|---:|---:|---:|---:|---:|
| Empty | 66.246 / 78.328 | 59.137 / 69.681 | 109.19 / 109.34 | 0 / 0 | 3 | 8482 |
| Three exchanges | 33.771 / 35.161 | 27.647 / 28.777 | 112.83 / 113.06 | 97 / 4 | 3 | 8770 |
| 500 exchanges | 85.784 / 132.026 | 79.612 / 112.298 | 114.78 / 114.94 | 14013 / 4 | 3 | 56482 |
| Exact with distractors | 36.626 / 39.969 | 30.345 / 33.412 | 112.77 / 113.06 | 97 / 4 | 3 | 8770 |
| 250 extra definitions | 185.116 / 192.696 | 178.106 / 185.422 | 111.70 / 111.91 | 0 / 0 | 3 | 39122 |

The fresh builds contain 16, 15 and 15 tools, or 266, 265 and 265.
The third build costs 6.663 ms on an empty start and 44.177 ms with
additional definitions. Reuse is worth checking for fresh sessions
without scoped discovery. Resume filters against the saved schema instead.

The two summary reads together take 24.504 ms on the long case. One
equal share would be 14.3% of median time. The other two passes collect
rewind boundaries (9.560 ms) and replay the log. Preserve both until
their semantics can be met more simply. Exact lookups read the same
number of records with and without distractors.
