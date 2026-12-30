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
