# Where the first request spends its window

Decision rule recorded before the measurement, 2026-12-30. Recommend a
labelled estimate for the first request only if at least 90% of eligible
reported inputs have a complete split within 10% of the reported total,
and every deliberately damaged boundary returns the entire input as
unallocated. A missing total must stay missing. No inference about later
turns or changes to the runtime defaults.

## Method

Run `python -m bench.window_shares SESSION.jsonl ...` on an explicit list
of text sessions. This reads through the first `model.finished` only. Use
the first tool-enabled attempt because later turns can reuse a checkpoint
or adjust their estimate using prior usage. Count workspace instructions
and personal rules together. Charge the skill list and name enum to skills
and the rest of the loader to tools. Round the prefix once. Require the
sum to reproduce `context.checked` using [the context meter](../wippen/core/context.py).
Check skill names and rule IDs against metadata and verify the recorded
suffixes before splitting.

Keep raw estimates separate from attribution. Count a reported input in
full as unallocated when a check fails or the estimate misses by over
10%. For a close estimate include any unexplained positive remainder.
Record overestimates separately. Never scale the sections to fit.

## Result

Measured on 2026-12-30 with Python 3.13 on macOS, at 6b802f7, across
280 sessions (96 roots and 184 children) from three development rounds.
All 280 estimates matched the logged estimate. **None** came within 10%
of the reported input. All 289,851 input tokens remain unallocated.

| Section | Raw estimate | Relative to reported input |
|---|---:|---:|
| System | 38,904 | 13.42% |
| Rules | 0 | 0% |
| Memory | 0 | 0% |
| Skills | 1,003 | 0.35% |
| Tools | 431,231 | 148.78% |
| Messages | 93,038 | 32.10% |
| Total | 564,176 | 194.64% |

Tool schemas alone exceed the reported input. The totals cannot tell
how much error belongs to any one section. There were no active rules
or memories here. [Synthetic tests](../tests/test_window_shares.py)
cover all six sections, damaged rule, workspace, memory and loader
boundaries, missing usage and excess estimates. They cannot detect
arbitrary same-size edits to a log.

Keep reporting the total. Before showing users a breakdown, repeat with
independent section counts and sessions that use rules and memory.
