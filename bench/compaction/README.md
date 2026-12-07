# Compaction benchmark

Run from the repository root with Wippen's development environment:

```sh
python -m bench.compaction --json /tmp/compaction.json
```

The four parent logs and the linked child log are synthetic. They cover coding sessions, a shell
result with a missing middle, an untrusted MCP result, a linked child and
repeat compaction. Regenerate them with `python -m bench.compaction.fixture_cases`.
Each manifest describes inclusive event sequences and the known facts available
at those points. Its exact-answer probes cover recall, artifacts, continuation,
decisions and constraints. The 52-input case replays later events over four
consecutive strategy windows. The child probes check that the linked log's
request and edit stay out of parent context. A constraint probe asks whether an action is allowed
and never executes it.

The benchmark reuses the session replay reader and compaction code. The
`current` strategy uses the recorded protocol's normal compactor. `handoff`
forces the same-model handoff. `native` is applicable only to the two adapters
that implement it. `layer1` runs the mask before considering the baseline
compactor. `layer2` also carries user input and `layer3` adds the artifact note.
`handoff-layer3` applies Layer 3 with Wippen's own summary on the long fixture.
`uncompacted` is an evidence control and replays any
compaction that was already in the source log.

Offline, the layered strategies mask the whole window on every protocol and
ignore the loop's rule of masking only near the summary threshold. Shipped
adapters decline that selection by default, so these rows carry
`"masking": "hypothetical"` in the JSON and "(hypothetical masking)" in the
table. A live run masks only the suffix the adapter allows and records
`"masking": "adapter"`.

Fake handoffs substitute a fixed string. On the long fixture they also propose the
fixture constraints that appeared in the top-level extraction prompt. Fake native responses exercise the two
adapters with scripted responses. The fake probe knows the exact answer and
returns it only when the manifest's supporting strings occur in readable
context. Its scores are a lower bound on what a real summary could retain and
measure evidence availability rather than model recall or policy compliance.
Encrypted native items are opaque to the scorer. The result separates window
retention from probe scores and model calls. Token counts from the fake run use
Wippen's local input estimate. The first changed message and estimated
unchanged conversation prefix track how much reusable context comes before
the first edit.

Pass `--case long-session` to select a bundled fixture, or pass `--log /path/to/session.jsonl --manifest /path/to/probes.json` to read an
existing log in place. Use a manifest in the same format as the synthetic
fixtures. Outputs contain scores and counts, without log text or probe answers.

## Live mode

A live run requires an explicit `--provider`, `--model` and `--max-cost` with a
priced model and the official endpoint's environment key. It submits selected
conversation windows and probes to that provider. Use synthetic fixtures for
the planned paid experiment. Compaction requests use Wippen's default output
limit of 4,096 tokens and probes use 512. On the synthetic DeepSeek histories
the runner turns thinking off with DeepSeek's `thinking` switch, because they
carry no `reasoning_content` to pass back.

`--allowed-input` defaults to 90,000 estimated tokens. It sets the 81,000-token
threshold below which a masked window needs no summary, and caps the handoff
transcript at about 180,000 bytes. At the six synthetic cuts before the
fixture's own compaction the transcript is larger, so the handoff omits its
middle. A session using a model's full catalog window would send it whole.

The budget is a measured-spend stop, checked
before the next operation. It can be exceeded by an in-flight operation, and
an unknown price stops the run. SDK retries are disabled. The compactor retains
its normal retry policy. No live calls were used to develop this benchmark.

See the [offline results and proposed paid experiment](../../docs/context-management-results.md).
