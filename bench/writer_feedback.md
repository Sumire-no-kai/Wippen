# When an editor meets a busy writer

On 2026-12-30 the [development replay](https://github.com/Sumire-no-kai/Wippen/pull/513)
found 21 busy edits among 40 failed edits. All 21 came from eight child
sessions in round two. All eight were foreground writers launched alongside
at least one other foreground writer in a single parent turn. This identifies
a scheduling pattern. The launch records alone cannot tell us which
operation owned the lease.

## What came back

Each edit returned the same error from [the workspace lease](../wippen/tools/child_limits.py).

> An agent is already writing to the workspace. Retry after its operation finishes.

[The loop](../wippen/core/loop.py) appends tool results to the conversation.
Twenty of these errors had a subsequent model request. One child stopped
on repeated failure before another request. None of the eight child catalogs
offered `wait`. The logs record results and requests but do not establish
what a model understood.

| First tool on the next model turn | Busy again | Stale file | Tool succeeded |
| --- | ---: | ---: | ---: |
| Same edit, identical arguments | 5 | 1 | 2 |
| Another edit | 1 | 0 | 0 |
| Shell command | 5 | 0 | 1 |
| Send a message | 0 | 0 | 3 |
| Read a file | 0 | 0 | 1 |
| Write a file | 0 | 0 | 1 |

Eleven of twenty next actions met the same lock. Switching to the shell
did not avoid it. Across all three rounds the same message occurred on
48 commands and 10 whole-file writes as well. A successful tool result
does not mean the edit was eventually applied or the task succeeded.

## What still happens

The [foreground scheduling change](https://github.com/Sumire-no-kai/Wippen/issues/399)
already addresses this batch pattern. With simulated child models, two
foreground writers from the same response run in separate groups and
both edits succeed. With a lease held independently, a child's edit
still fails before touching the file. The next model input contains the
exact error above. A subsequent child can edit after release. This held
lease simulates overlap, for example with a background operation. It does
not estimate how often that occurs.

The same checks passed with the runtime from `b815518` (b8), `6b802f7`
and `bfb4ae5` (b9 candidate). The [batch planner](../wippen/core/tool_batches.py)
serializes foreground writers. The [built-ins](../wippen/tools/builtins.py)
put edits, file writes and shell commands under one lease. A [child's
tool selection](../wippen/tools/subagents.py) still omits `wait`.

Keep the scheduler and the single writer. If independent collisions recur,
test this narrower hint against the current text before changing it.

> Another operation holds the workspace writer. Edits, file writes and
> shell commands share it. Do independent reads or tell the parent about
> the conflict. Check the file again before retrying after the writer finishes.

Five of six switches to a command failed busy, and one identical retry
encountered stale content. Those observations motivate the hint. They do
not measure its benefit. A retry loop, shell sleep or recommendation to
use an unavailable tool would be a poor next experiment.

## Reproduce offline

```sh
python -m bench.writer_feedback "$PRIVATE_DEVELOPMENT_ROOT"
python -m unittest discover -s tests -p test_writer_feedback.py
```

[The counter](writer_feedback.py) uses the same validated 32-task selection
in each round (280 session files). It looks up parent calls only in that
selection. It counts one observation per failed busy edit, excludes siblings
already requested in the same response and keeps a later request without
a tool separate from no request. The [tests](../tests/test_writer_feedback.py)
exercise both the counting rules and the model-facing result with real
tool dispatch. No model provider or benchmark environment is needed.
