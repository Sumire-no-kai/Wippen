# Which paths did a shell command change?

Decision rule recorded before the measurement, 2026-12-30. Consider
attributing a path to a shell command only if its method misses no
fixture change, never reports a false match (including an unrelated
writer), and adds at most 50 ms median observation time per command
with 1,000 background files. Even a perfect path list would need a
separate preimage and restore design before changing rewind.
