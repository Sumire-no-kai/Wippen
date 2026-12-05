# Child slot measurement

The run took place on 2026-12-05, from 17:13 to 17:16 Australia/Sydney (AEDT). The host was arm64 macOS 27.2.1, build 26B131, with Python 3.13.5. Wippen was at master `9c95d21`. This is the comparison of two and six slots called for by the [child-agent defaults](stage-3-sandbox-design.md#c-child-agent-defaults) and by the 2026-12-03 row of the [plan's decision record](plan.md). After this measurement, the author kept six as the release default for concurrency ([decision record](plan.md#decision-record)).

## Setup

| Setting | Value |
| --- | --- |
| Provider and model | Anthropic Messages at the official endpoint, `claude-haiku-5-5` |
| Slots compared | `--child-concurrency 2` and `--child-concurrency 6`, both with `--child-depth 2` |
| Runs | Three per setting, in alternating order (2, 6, 2, 6, 2, 6), the script's default |
| Budget | `--max-cost 0.08` per run. Every run used Wippen's catalog prices, and every model call was priced. |
| Workspace | A detached checkout of the same commit. One-shot runs without `--yes`. |

All six runs used the same prompt:

```text
Do not modify any files. In a single batch, call run_subagent six times with read access, one child per file:
wippen/safety/outbound_broker.py, wippen/safety/managed_network.py, wippen/tools/subagents.py,
wippen/tools/child_limits.py, wippen/core/tool_batches.py and wippen/tools/file_tools.py.
Ask each child to read its file and report, in at most five bullet points, what the module is responsible for
and which other Wippen modules it calls. When all six have answered, reply with one short paragraph per file.
```

## Results

| Run | Slots | Elapsed (s) | Peak memory (MiB) | Tokens | Cost (USD) | Peak active children |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 2 | 30.8 | 132.6 | 117,969 | 0.0147473 | 2 |
| 1 | 6 | 18.5 | 115.2 | 102,528 | 0.0129064 | 6 |
| 2 | 2 | 29.8 | 113.5 | 110,034 | 0.0138606 | 2 |
| 2 | 6 | 14.4 | 115.2 | 102,356 | 0.0127592 | 6 |
| 3 | 2 | 29.7 | 113.5 | 118,858 | 0.0149378 | 2 |
| 3 | 6 | 15.8 | 115.3 | 95,573 | 0.0122449 | 6 |

| Slots | Median elapsed (s) | Median peak memory (MiB) | Median tokens | Median cost (USD) |
| --- | --- | --- | --- | --- |
| 2 | 29.8 | 113.5 | 117,969 | 0.0147473 |
| 6 | 15.8 | 115.2 | 102,356 | 0.0127592 |

In every run the parent started six children, and all six finished. Each parent ended with `end_turn`. No log recorded a rate-limit retry. The six runs cost USD 0.0815 in total.

## What it shows

- **The work stayed the same, and the time almost halved.** With two slots, four of the six children waited in the queue. With six slots, all six ran at once. The median elapsed time fell from 29.8 s to 15.8 s.
- **Six slots did not raise memory.** Children run as threads inside the Wippen process, so the peak covers them. The medians were 113.5 MiB for two slots and 115.2 MiB for six. The highest value, 132.6 MiB, came from the first run with two slots.
- **Tokens and cost did not increase.** The concurrency limit changes how many children run at once, not how much work they do. The total is governed by the token and cost budgets.
- **No throttling.** Six concurrent requests to this provider and account caused no retries.

## Limits

This is one read-heavy task with one model and provider, three runs per setting, on one host. Depth two was allowed, but no child delegated again, so grandchildren were not exercised. Children did not write files or run commands. Throttling at higher concurrency, or with other providers and account tiers, was not measured. Settings above both trial values are covered only by offline fixtures, such as `test_user_can_configure_above_the_trial_limits` in [the child execution tests](../tests/test_child_execution.py).

## Reproduce

Save the prompt above as `task.txt`. Then run the [slot measurement script](../scripts/measure_child_slots.py) from a checkout that can load the provider key:

```sh
python scripts/measure_child_slots.py --execute --workdir PATH/TO/CHECKOUT --task-file task.txt --output NEW_DIRECTORY \
  -- --provider anthropic --model claude-haiku-5-5 --max-cost 0.08
```

Without `--execute`, the script only prints the six commands and makes no paid calls. It writes each run's logs and `comparison.json`, which holds every run and the medians, to the output directory.
