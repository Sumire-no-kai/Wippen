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
| Layer 1, hypothetical masking | 4/24 | 12/18 | 5/6 | 6/9 | 9/15 | 36 / 12 / 24 | 33,473 | 3 + 72 | 2,313,921 | 40 |
| Layer 2, hypothetical masking and pinned user input | 4/24 | 12/18 | 5/6 | 6/9 | 15/15 | 42 / 12 / 18 | 33,490 | 3 + 72 | 2,315,238 | 40 |
| Layer 3, hypothetical masking, pinned input and artifact index | 4/24 | 17/18 | 5/6 | 6/9 | 15/15 | 47 / 12 / 13 | 33,665 | 3 + 72 | 2,328,889 | 40 |

The uncompacted control does not apply a new compaction at the chosen cut.
It still includes any compaction already present in the log. The fake
summaries omit content, and the scorer cannot inspect opaque native
checkpoints. Treat summary scores as lower bounds on readable retention in
this experiment.

The masking in the layered rows is hypothetical. Offline, the runner masks
the whole window on every protocol and ignores the loop's rule of masking
only near the summary threshold. In default configurations Layer 1 is inert
on all four protocols. Anthropic has no local masking, and its service-side
clearing is opt-in. Chat Completions and Gemini keep local masking off.
Responses allows edits only after the last retained reasoning item, and with
the default reasoning settings that leaves only the newest batch, which
masking protects. The six cuts before each fixture's own compaction start
from 64,699–66,869 estimated tokens. That is below the 72,000 tokens at
which the loop would consider masking and the 81,000-token summary
threshold, so shipped code would neither mask nor summarise there.

Compare Layer 1 with the uncompacted control, not with the summaries.
Hypothetical masking reduced the mean estimated window from 43,966 to
33,473 tokens and changed 40 earlier messages. It moved six recall answers
from the window to saved outputs that the read-back tool can return, so
verbatim / recoverable / lost went from 43 / 6 / 23 to 36 / 12 / 24. The
extra lost probe and the three summary calls come from the cuts after each
fixture's own compaction, where nothing was eligible and the baseline
compactor ran. Layer 2 restored permission constraints at those three cuts.
Layer 3 restored the edited path at all three and the test result at two. The
`cache` fixture carries the untrusted marker, so its note keeps the test
command and exit code but not the output line that the probe's evidence
needs. File rereads stayed off.

Limits of these measurements:

- Input sizes are Wippen's local estimates. The benchmark did not capture
  provider cache hits or measure downstream coding task success.
- "Earlier messages changed" counts old messages that differ or are gone. It
  does not show how much prompt cache survives, because a cache reuses only
  the unchanged prefix. At the six cuts it masks, hypothetical masking first
  changes the third message, leaving 155–184 of about 50,000 estimated
  tokens unchanged.
- The third condition for calling a strategy better needs a per-task token
  ceiling stated before the paid run. Setting it is an author decision.

The [criteria for calling a strategy better](context-management.md#expected-position-against-existing-harnesses)
need a same-model comparison against both current behavior and native
compaction where available, task success that does not drop, and tokens per
task within the ceiling the report states. This run establishes differences
in readable evidence. It does not yet establish better overall task
performance or cost.

### First-input reserve

On 2026-12-07, rerunning `python -m bench.compaction` before and after
adding the reserve reproduced every row above. The original fixtures had
at most three short user inputs per cut, so the first input already fit
whenever pinning ran. Layer 3 remained at 4/24 recall, 17/18 artifact,
5/6 continuation, 6/9 decision, and 15/15 constraint probes. Its mean
window stayed at 33,665 estimated tokens. A separate regression test
uses enough pasted text to displace the first request and verifies
retention across repeated compaction and replay.

### Four consecutive compactions

On 2026-12-07 the expanded offline suite kept the original nine cuts and
added a 52-input fixture with cuts after inputs 6, 21, 36 and 52. Each
compacting strategy writes its window at one cut and replays later source
events onto it before applying that strategy again. The uncompacted control
keeps the full long session. The worker case also has a real linked child
log. Both child-exclusion probes pass at all three worker cuts.

| Strategy | Recall | Artifact | Continuation | Decision | Constraint | Verbatim / recoverable / lost | Mean window tokens (est.) | Calls | Tokens spent | Mean unchanged prefix tokens (est.) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| current | 0/25 | 6/24 | 8/10 | 2/10 | 5/19 | 21/1/66 | 825 | 101 | 482396 | 17 |
| handoff | 0/25 | 6/24 | 10/10 | 3/10 | 3/19 | 22/1/65 | 836 | 101 | 463709 | 33 |
| native | 0/16 | 0/12 | 6/8 | 1/7 | 4/14 | 11/1/45 | 1000 | 67 | 352743 | 10 |
| uncompacted | 11/25 | 18/24 | 10/10 | 7/10 | 13/19 | 59/6/23 | 40629 | 88 | 3810726 | 40613 |
| layer1 (hypothetical masking) | 4/25 | 18/24 | 9/10 | 6/10 | 9/19 | 46/13/29 | 23842 | 95 | 2597106 | 85 |
| layer2 (hypothetical masking) | 4/25 | 18/24 | 9/10 | 7/10 | 15/19 | 53/13/22 | 24534 | 95 | 2631047 | 85 |
| layer3 (hypothetical masking) | 4/25 | 23/24 | 9/10 | 7/10 | 15/19 | 58/13/17 | 24655 | 95 | 2645802 | 85 |
| handoff-layer3 (hypothetical masking) | 0/1 | — | 4/4 | 1/1 | 4/4 | 9/1/0 | 4435 | 14 | 119102 | 17 |

On the long fixture by itself:

| Strategy | Recall | Artifact | Continuation | Decision | Constraint | Verbatim / recoverable / lost | Mean window tokens (est.) | Calls | Tokens spent | Mean unchanged prefix tokens (est.) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| current | 0/1 | — | 4/4 | 0/1 | 0/4 | 4/1/5 | 2170 | 14 | 78694 | 25 |
| handoff | 0/1 | — | 4/4 | 0/1 | 0/4 | 4/1/5 | 2160 | 14 | 78840 | 17 |
| native | 0/1 | — | 4/4 | 0/1 | 0/4 | 4/1/5 | 2170 | 14 | 78694 | 25 |
| uncompacted | 1/1 | — | 4/4 | 1/1 | 4/4 | 10/0/0 | 33119 | 10 | 505958 | 33110 |
| layer1 (hypothetical masking) | 0/1 | — | 4/4 | 0/1 | 0/4 | 4/1/5 | 2170 | 14 | 78694 | 25 |
| layer2 (hypothetical masking) | 0/1 | — | 4/4 | 1/1 | 0/4 | 5/1/4 | 4382 | 14 | 111216 | 25 |
| layer3 (hypothetical masking) | 0/1 | — | 4/4 | 1/1 | 0/4 | 5/1/4 | 4382 | 14 | 111216 | 25 |
| handoff-layer3 (hypothetical masking) | 0/1 | — | 4/4 | 1/1 | 4/4 | 9/1/0 | 4435 | 14 | 119102 | 17 |

The long fixture's first task is visible at the final cut under Layer 3 and
the forced Wippen handoff with Layer 3. Replaying both with the earlier
newest-first-only selection changes that probe from 1/1 to 0/1. The forced
handoff keeps 4/4 side constraints through the recorded verified-quote list
in both runs. The native Layer 3 arm gets 0/4 on the fixed fake native summary.
Its pinned first-input result comes from user input, independent of summary
wording. The first retry trace is outside every compacted window and
recoverable with the real `recall` search. The exact probe scores still
measure first answers from the supplied window.

The fake Wippen handoff is a fixture response. In the long fixture it
proposes the known constraints that appear in the extraction prompt. The
fake native summary omits them. Constraint scores that depend on those
summaries are measurements of the scripted responses. In a paid run, actual
summary wording also affects window size, prefix reuse and all probes whose
evidence depends on the summary. Pinned text, child exclusions and direct
read-back from the source log are independently observable.

The JSON includes the first changed message and the estimated unchanged
conversation prefix. On all six original cuts where hypothetical masking
applies, it first edits message 3 and leaves 136–165 estimated conversation
tokens unchanged. This prefix measure excludes system and tool declarations.
It measures reusable context, not provider-billed cache hits.

## Proposed paid run

Run only after the author approves the amount. Use synthetic histories and
an approved account. Nothing in the experiment runs the fixture's commands or
grants tools that can change files or contact another service.

### Phase A. Probe comparison

- Start with `claude-haiku-5-5` and the DeepSeek Chat Completions preset
  `deepseek-flash`. Use all three synthetic cases and their nine cuts. The
  benchmark prepares the same conversation facts in the chosen protocol's
  wire format. The runner turns DeepSeek thinking off with its
  `thinking: {"type": "disabled"}` switch. Thinking is on by default, and
  with tools present DeepSeek requires every earlier `reasoning_content`
  back, which these synthetic histories do not have.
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
Probes allow 512 output tokens. Compaction requests use Wippen's default
output limit of 4,096 tokens, so a summary is not cut short. The runner's
default `--allowed-input` of 90,000 estimated tokens caps the handoff
transcript at about 180,000 bytes. At the six cuts before each fixture's own
compaction the transcript is larger, so the Haiku `handoff` arm and both
DeepSeek compaction arms summarise it with its middle omitted. A session
using the model's full catalog window would send it whole. Native
compaction receives the whole window. The commands below run one
repetition. Compare like-for-like output files.

```sh
python -m bench.compaction --provider anthropic --model claude-haiku-5-5 \
  --max-cost 3.00 --strategy uncompacted --strategy native --strategy handoff \
  --strategy layer3 --json /tmp/wippen-haiku-repetition-1.json

python -m bench.compaction --provider deepseek --model deepseek-flash \
  --max-cost 3.30 --strategy uncompacted --strategy current --strategy layer3 \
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
The estimate assumes 90,000 input tokens per Phase A request, with 512
output tokens per probe and 4,096 per compaction request, and 24,000 input
and 512 output tokens per Phase B request. These are planning allowances.
Check the actual metered sizes before repeating an arm.
The Haiku input allowance stays under the 100,000-token price boundary.
[Claude pricing, checked 2026-12-06](https://platform.claude.com/docs/en/about-claude/pricing)

| Model | Phase A requests | Phase B requests | Input / output USD per million under these assumptions | Estimated USD |
| --- | ---: | ---: | ---: | ---: |
| `claude-haiku-5-5` | 630 | 10 | 0.10 / 0.50 | 5.95461 |
| `deepseek-flash` | 468 | 10 | 0.15 / 0.60 | 6.57826 |
| `gpt-6.2-sol` | 0 | 10 | 2.00 / 10.00 | 0.53120 |
| `gemini-3.8-flash` | 0 | 10 | 0.75 / 3.75 | 0.19920 |
| **Total** | **1,098** | **40** | | **13.26** |

Per request, a Haiku probe costs USD 0.009256, a Haiku compaction USD
0.011048 and a Phase B request USD 0.002656. Haiku comes to
2 × (288 × 0.009256 + 27 × 0.011048) + 10 × 0.002656 = 5.95461. For
DeepSeek the same terms are USD 0.0138072, 0.0159576 and 0.0039072, so
2 × (216 × 0.0138072 + 18 × 0.0159576) + 10 × 0.0039072 = 6.57826. One
repetition costs at most USD 2.96402 for Haiku and USD 3.26959 for DeepSeek,
under the `--max-cost` values above. The subtotal is **USD 12.47** for the
probe matrix and **USD 0.80** for preserved-reasoning qualification. Those
limits and Phase B add up to USD 13.40. Propose **USD 14** for author approval.
The live runner stops before the next operation when measured spend reaches
its limit, and fails closed if pricing is missing. An in-flight call can
overshoot the local limit. Check usage after each repeat and stop if the
remaining author-approved budget cannot cover the next request. Reprice if
the catalog snapshot, model, service tier or routing changes.
