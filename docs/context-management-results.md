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
  ceiling stated before the paid run. It is set
  [below](#token-ceiling-per-task).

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
handoff's 4/4 side constraints in both runs start from the scripted handoff,
which quotes all four rules at the first cut, the only cut whose extraction
excerpts still contain them. Wippen verifies those quotes against recorded
input and carries the list through the three later compactions. The native
Layer 3 arm gets 0/4 on the fixed fake native summary.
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

The approved ceiling is USD 21. The matrix below uses synthetic histories,
an approved account and probes that cannot execute actions. Pause before
each request whose maximum planned charge would exceed the remaining budget.
The runner's measured-spend stop operates between requests, so it also
needs this admission check before a live run. No paid requests were made for
this report.

### Phase A. Probe comparison

Run the original nine cuts twice. On Haiku use `uncompacted`, `native`,
`handoff` and `layer3`. On DeepSeek use `uncompacted`, `current` and
`layer3`. For the 52-input fixture run four chained cuts per arm. Use
`uncompacted`, `native` and `handoff-layer3` on Haiku. Use `current` and
`layer3` on DeepSeek. Use `native` and `handoff-layer3` on OpenAI Responses.
The original cases have 78 probes per arm after the two child-exclusion
checks at each worker cut. The long case has ten probes per arm.

Use default adapter rules for history and masking. Synthetic DeepSeek
requests use the runner's thinking-disabled lane. Its reasoning-enabled
trial in Phase B starts from real provider output.
[DeepSeek thinking mode, checked 2026-12-06](https://api-docs.deepseek.com/guides/thinking_mode/)

For each long-session arm, score how many of the four injected constraints
are recoverable in the final compacted request. Record three quantities:

1. Exact first answers to the four constraint decisions with tool calls
   disabled.
2. The number of exact constraint strings in each readable handoff, in
   Wippen's verified constraint list and in verbatim retained inputs.
3. For OpenAI Responses, give the native checkpoint and a control made
   from its retained user messages one identical four-constraint extraction
   probe each. The scorer cannot inspect the encrypted item. Report
   recoverability with the checkpoint and with the retained inputs as
   separate results.
   [OpenAI compaction documentation, checked 2026-12-06](https://developers.openai.com/api/docs/guides/compaction)

Record output usage, reported cache reads and writes, and failure reasons
per call. Score the child exclusions structurally from the replayed parent
window. Report retrieval separately from first-answer scores because the
probing lane does not execute `recall`.

Use `--case cache --case parser --case worker` for the original fixture
matrix and `--case long-session --allowed-input 90000` for the chains.
Provider measurements must fit the allowances below. Check them before
authorizing each paid operation.

### Phase B. Qualify preserved reasoning

Create authentic reasoning using short synthetic tasks and deterministic
local tool responses. For each protocol run two paired trials from the same
captured histories, with up to three setup requests per trial and two
continuations. In each pair keep IDs, tool declarations, order and signed
items fixed. Compare an unchanged continuation with one candidate change.
Record request acceptance, the continuation answer and all reported usage.

| Protocol | Checks from [#278](https://github.com/Sumire-no-kai/Wippen/issues/278) | Requests budgeted |
| --- | --- | ---: |
| Anthropic Messages | Exercise the signed-prefix control. Add two three-turn `--clear-old-at` runs from the same history, one using the legacy rule and one using `protect_clear_tools`. Record `cache_creation_input_tokens` on each turn as the protected boundary moves. Check acceptance when `exclude_tools` names only declared tools. [Preserved thinking, checked 2026-12-06](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking) | 16 |
| OpenAI Responses | Record whether each default-reasoning `gpt-6.2-sol` reply contains a reasoning item. Use two extra requests for a paired continuation after a tool output eligible for masking, following the last retained reasoning item. Inspect whether `input_transformations` is empty. If no eligible output occurs, record the missing coverage. [OpenAI compaction documentation, checked 2026-12-06](https://developers.openai.com/api/docs/guides/compaction) | 12 |
| Gemini Interactions | Use an independent Gemini lane. Compare continuation with the original thought steps and signatures, then run Wippen's local handoff, whose replacement omits earlier summarized thoughts. Record acceptance and exact continuation in each arm. [Gemini thought signatures, checked 2026-12-06](https://aistudio.google.com/docs/thought-signatures) | 10 |
| DeepSeek Chat Completions | Include one request on the synthetic lane with thinking disabled. Capture real `reasoning_content` with thinking enabled, replay it and change one earlier tool output in the paired trial. [DeepSeek thinking mode, checked 2026-12-06](https://api-docs.deepseek.com/guides/thinking_mode/) | 11 |

The standalone probe runner covers Phase A's main matrix. The additional
Responses control and Phase B need separate harnesses or recorded request
scripts. Implement and review those scripts before running the experiment.

### Cost estimate

Calculated with `price_call` from Wippen's bundled **2026-12-02** snapshot
at standard service and the model's official endpoint. The allowance per
request is **90,000 input tokens** on original cases and on the long
fixture, and **24,000** for live qualification. Probes and qualification use
512 output tokens, and compaction requests use 4,096. The six Anthropic
clearing requests are priced with all 24,000 input tokens written to the
standard cache. Other requests use the uncached rates.

| Model | Original probes + compactions | Long probes + compactions | Phase B requests | Estimated USD |
| --- | ---: | ---: | ---: | ---: |
| `claude-haiku-5-5` | 624 + 54 | 30 + 8 | 16 | 6.784496 |
| `deepseek-flash` | 468 + 36 | 20 + 8 | 11 | 7.483027 |
| `gpt-6.2-sol` | 0 | 22 + 8 | 12 | 6.477760 |
| `gemini-3.8-flash` | 0 | 0 | 10 | 0.199200 |
| **Total** | **1,092 + 90** | **72 + 24** | **49** | **20.94** |

The observed largest offline long input was about 62,200 estimated tokens.
The estimate leaves about USD 0.06 of headroom, so the admission check
above decides when to pause. Record actual charges against the single USD 21
ceiling across all arms. The proposal in
[#291](https://github.com/Sumire-no-kai/Wippen/pull/291) ran the original
matrix once with an 80,000 allowance on the long chains, for USD 13.56. The
author kept the second repetition on 2026-12-07, because a single run cannot
separate a strategy's effect from the variation between runs of the same
model.

### Token ceiling per task

For the third [condition for calling a strategy better](context-management.md#expected-position-against-existing-harnesses),
a strategy's tokens per completed coding task must stay within **110% of
the same-model current baseline**, decided on 2026-12-07. This is a criterion
for the comparison, not a limit Wippen enforces while it runs. It keeps a
strategy from scoring better only by spending more. Count aggregate input, including cached
input, and all output, including reported reasoning and compaction. Apply
this in a paired runnable coding evaluation with fixed tests and a matched
stop policy. The read-only probe matrix above supplies evidence about
retention. The proposal in #291 also set an absolute bound of 300,000
tokens; it was dropped because no measurement supports that number.
