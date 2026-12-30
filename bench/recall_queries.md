# Which literal recall queries miss?

Decision rule recorded before the measurement, 2026-12-30. Consider a
replacement only if it adds a verified hit or halves the median short
query time, never loses a hit in any group, returns no stale or hidden
records, and stays within twice the current disk size and rebuild time.
Any partial index or unstable hit count calls for more evidence before
changing the default.
