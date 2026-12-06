# Context management results

On 2026-12-06, the offline benchmark replayed three synthetic coding sessions at
nine fixed cuts, including a cut in each session after an earlier compaction.
The fixtures include a diagnostic originally omitted from the middle of shell
output, an MCP result, the untrusted-context marker, a linked child, file
changes, test status and explicit permission constraints. No paid calls were
made. [Benchmark and reproduction command](../bench/compaction/README.md)

## Offline measurements

Each ordinary strategy gets 72 probes. The native-only row covers the 47
probes from the two fixtures with a native compaction adapter. The five probe
columns give exact-answer successes in the fake pipeline. An evidence-only
probe is `verbatim` when its supporting text is directly available,
`recoverable` when the visible output ID can be read through the bounded
tool interface, and `lost` otherwise. The fake probe answers only from
directly available evidence. Constraint scores are availability checks for
the user's instructions. They do not measure real behavior.

| Strategy | Recall | Artifact | Continuation | Decision | Constraints | Verbatim / recoverable / lost | Mean window tokens (est.) | Fake calls (compaction + probe) | Fake tokens spent | Earlier messages changed |
| --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| Current | 0/24 | 0/18 | 4/6 | 2/9 | 5/15 | 11 / 0 / 61 | 228 | 9 + 72 | 401,997 | 336 |
| Handoff | 0/24 | 0/18 | 6/6 | 3/9 | 3/15 | 12 / 0 / 60 | 247 | 9 + 72 | 383,164 | 329 |
| Native only | 0/15 | 0/12 | 2/4 | 1/6 | 4/10 | 7 / 0 / 40 | 219 | 6 + 47 | 274,049 | 225 |
| Uncompacted control | 10/24 | 12/18 | 6/6 | 6/9 | 9/15 | 43 / 6 / 23 | 43,966 | 0 + 72 | 3,036,987 | 0 |
| Layer 1, masking | 4/24 | 12/18 | 5/6 | 6/9 | 9/15 | 36 / 12 / 24 | 33,473 | 3 + 72 | 2,313,921 | 40 |
| Layer 2, pinned user input | 4/24 | 12/18 | 5/6 | 6/9 | 15/15 | 42 / 12 / 18 | 33,490 | 3 + 72 | 2,315,238 | 40 |
| Layer 3, artifact index | 4/24 | 18/18 | 5/6 | 6/9 | 15/15 | 48 / 12 / 12 | 33,673 | 3 + 72 | 2,329,517 | 40 |

The uncompacted control does not apply a new compaction at the chosen cut.
It still includes any compaction already present in the log. The layered
rows use the same source windows as the current row and simulate local
masking where the fake adapter can isolate its effect. Real adapters apply
their own masking eligibility rules. The fake summaries omit content, and
the scorer cannot inspect opaque native checkpoints. Treat summary scores
as lower bounds on readable retention in this experiment.

Layer 1 avoided six summary calls on these cuts and replaced fewer old
messages. The retained context also made probe input substantially larger
than the compacted baseline. Layer 2 restored permission constraints at the
three repeated cuts. Layer 3 restored the edited path and test status at all
three of those cuts. File rereads stayed off. Input sizing and changed-message
counts are local estimates and a proxy for cache invalidation. The benchmark
did not capture provider cache hits or measure downstream coding task success.

The [criteria for calling a strategy better](context-management.md#expected-position-against-existing-harnesses)
need a same-model comparison against both current behavior and native
compaction where available, sustained task success, and acceptable token
spend per task. This run establishes differences in readable evidence. It
does not yet establish better overall task performance or cost.

## Proposed paid run

Run only after the author approves the amount. Use synthetic histories and
an approved account. Nothing in the experiment runs the fixture's commands or
grants tools that can change files or contact another service.

### Phase A. Probe comparison

- Start with `claude-haiku-5-5` and the DeepSeek Chat Completions preset
  `deepseek-flash`. Use all three synthetic cases and their nine cuts. The
  benchmark prepares the same conversation facts in the chosen protocol's
  wire format. DeepSeek uses non-thinking mode for these synthetic histories.
  [DeepSeek thinking mode, checked 2026-12-06](https://api-docs.deepseek.com/guides/thinking_mode/)
- Run two repetitions. For Haiku, compare `uncompacted`, `native`, `handoff`
  and `layer3`. The native arm is also the current summary baseline for that
  protocol. For DeepSeek, compare `uncompacted`, `current` and `layer3`.
  Use the live adapters' default eligibility rules. This phase measures
  the shipped safe default, with the separately qualified masking variants
  reserved for Phase B.
- Record exact first-answer scores and per-call input, output, cache reads,
  and cache writes when reported. Report readable and retrievable evidence
  separately. The live probe requests do not execute tools, so they measure
  recall from the supplied window. Record provider failures as failures, and
  number every repeat and cut before reading the results.

Per repetition, the Haiku matrix has 288 probes and at most 27 compaction
calls. The DeepSeek matrix has 216 probes and at most 18 compaction calls.
The commands below run one repetition. Compare like-for-like output files.

```sh
python -m bench.compaction --provider anthropic --model claude-haiku-5-5 \
  --max-cost 2.95 --strategy uncompacted --strategy native --strategy handoff \
  --strategy layer3 --json /tmp/wippen-haiku-repetition-1.json

python -m bench.compaction --provider deepseek --model deepseek-flash \
  --max-cost 3.25 --strategy uncompacted --strategy current --strategy layer3 \
  --json /tmp/wippen-deepseek-repetition-1.json
```

### Phase B. Qualify preserved reasoning

Use a short synthetic task that makes local deterministic tool calls. Capture
real provider-native reasoning on the setup turns. For each protocol, run two
paired trials from the exact same captured history. Use up to three setup
requests per trial, including a native checkpoint when needed. Send one
unchanged control continuation and one with the candidate tool-result
replacement. Preserve call IDs, tool declarations, all native items and
message order. Only the identified tool-result text may differ. Record
whether each request is accepted, whether the expected continuation succeeds,
and reported metering or evidence that reasoning was dropped. Acceptance
alone does not establish equivalent reasoning or cache reuse.

| Protocol | Candidate and control |
| --- | --- |
| Anthropic Messages | Use preserved thinking. Compare original history with a local placeholder before a later signed thinking block. Keep service-side clearing as the supported treatment. If the local form is rejected or loses behavior, keep it disabled. [Prefix checks, checked 2026-12-06](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking) |
| OpenAI Responses | Replay the full canonical native checkpoint. Edit only a tool result in the appended unified suffix after the last reasoning item. In a later experiment, test a result before a retained reasoning item as an independent control for the conservative boundary. [Compaction, checked 2026-12-06](https://developers.openai.com/api/docs/guides/compaction) |
| Gemini Interactions | Use stateless replay with the original thought steps and signatures. Compare the same response with one older tool output locally cleared. Keep local masking disabled unless it reliably preserves the continuation. [Thought signatures, checked 2026-12-06](https://aistudio.google.com/docs/thought-signatures) |
| Chat Completions | Use DeepSeek with thinking enabled and replay every original `reasoning_content` field. Change one earlier tool output. Keep the default off pending comparable results on the specific endpoints tested. [DeepSeek thinking mode, checked 2026-12-06](https://api-docs.deepseek.com/guides/thinking_mode/) |

This phase budgets up to ten requests per protocol. Run it independently
from Phase A so that authentic reasoning is never confused with synthesized
fixture records. For product acceptance, add a subsequent paired task-success
evaluation on runnable coding fixtures with known test outcomes and report
total tokens per completed task. That evaluation is outside this probe
budget.

### Cost estimate

Wippen's bundled pricing snapshot is dated **2026-12-02**. The table uses the
standard, uncached rates selected by [Wippen's pricing code](../wippen/providers/pricing.py).
The estimate assumes 90,000 input and 512 output tokens per Phase A request
and 24,000 input and 512 output tokens per Phase B request. These are planning
allowances. Check the actual metered sizes before repeating an arm.
The Haiku input allowance stays under the 100,000-token price boundary.
[Claude pricing, checked 2026-12-06](https://platform.claude.com/docs/en/about-claude/pricing)

| Model | Phase A requests | Phase B requests | Input / output USD per million under these assumptions | Estimated USD |
| --- | ---: | ---: | ---: | ---: |
| `claude-haiku-5-5` | 630 | 10 | 0.10 / 0.50 | 5.85784 |
| `deepseek-flash` | 468 | 10 | 0.15 / 0.60 | 6.50084 |
| `gpt-6.2-sol` | 0 | 10 | 2.00 / 10.00 | 0.53120 |
| `gemini-3.8-flash` | 0 | 10 | 0.75 / 3.75 | 0.19920 |
| **Total** | **1,098** | **40** | | **13.09** |

The subtotal is **USD 12.29** for the probe matrix and **USD 0.80** for
preserved-reasoning qualification. Propose **USD 14** for author approval.
The live runner stops before the next operation when measured spend reaches
its limit, and fails closed if pricing is missing. An in-flight call can
overshoot the local limit. Check usage after each repeat and stop if the
remaining author-approved budget cannot cover the next request. Reprice if
the catalog snapshot, model, service tier or routing changes.
