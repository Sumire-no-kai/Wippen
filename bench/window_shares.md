# Where the first request spends its window

Decision rule recorded before the measurement, 2026-12-30. Recommend a
labelled estimate for the first request only if at least 90% of eligible
reported inputs have a complete split within 10% of the reported total,
and every deliberately damaged boundary returns the entire input as
unallocated. A missing total must stay missing. No inference about later
turns or changes to the runtime defaults.
