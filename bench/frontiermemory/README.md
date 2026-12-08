# FrontierMemory with Wippen

Wippen participates as the **memory-generation harness**. The adapter passes
the official generic generation instruction unchanged to one Wippen session.
It gives file tools the evidence input directory and opens `/memory` for
output. FrontierMemory supplies the task, its model-only network allowlist,
the six-hour timeout and the memory-format verifier. Fixed Letta task agents
run both evaluation models and the no-memory control. Task-only
submissions are ineligible.

This path uses Wippen's generic one-shot agent on FrontierMemory's evidence
layout. Wippen's interactive dreaming command expects its own session logs
and a user confirmation. Native integration with that command would need
an agreed benchmark adapter and prompt. The generic adapter disables
cross-session memory, child launch, and the model catalog network refresh.
It exposes no provider-hosted web tools.

The sources were checked on 2026-12-08, at
FrontierMemory `e3fb91b76776749453a21169e209b81a6af5406b` and
Harbor `v0.24.0` (`b53b8134e1241686dca7759af188f987ecc48e8b`).
[FrontierMemory rules](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/docs/rules.md) ·
[Submission guide](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/docs/submitting-a-harness.md) ·
[Harbor installed agent](https://github.com/harbor-framework/harbor/blob/v0.24.0/src/harbor/agents/installed/base.py).

## Set up

On the runner, check out the pinned FrontierMemory revision. Install it
editable in Python 3.13 with the Wippen checkout on `PYTHONPATH`. Wippen
has its own Python 3.13 requirement, and the FrontierMemory project pins
Harbor 0.24.0. Use a Linux Docker runner with Harbor's egress control.
The fixed Letta task agents run Letta Code through `npx` on the runner,
so it also needs Node.js 22.23.4 and npm. On some Linux hosts Docker's
network restrictions break DNS; run FrontierMemory's network probe first.
[Prerequisites](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/README.md#1-memory-generation) ·
[Docker and the network probe](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/README.md#docker-and-modal)

```sh
git checkout --detach e3fb91b76776749453a21169e209b81a6af5406b
uv venv --python 3.13
. .venv/bin/activate
uv pip install -e .
export WIPPEN_SRC=/absolute/path/to/Wippen
export WIPPEN_COMMIT='<full Wippen commit containing this adapter>'
export PYTHONPATH="$WIPPEN_SRC${PYTHONPATH:+:$PYTHONPATH}"
```

The generation model is `anthropic/claude-haiku-5-5` at `max`.
Use existing `ANTHROPIC_API_KEY`, `LETTA_API_KEY` and `OPENAI_API_KEY`
credentials for the generator, fixed task agents, and judges as required
by the selected commands. Only `api.anthropic.com` is allowed during
memory generation. The task's allowlist and Docker runtime must enforce
that limit. Setup installs the pinned Wippen commit.

Keep `ANTHROPIC_API_KEY` in the environment of the `frontier-memory`
process. The adapter reads it there and passes it only to the generation
command. Do not pass it with Harbor's `--ae`: Harbor adds those variables
to every setup command as well, and setup downloads and runs installers
with public network access.
[Harbor agent environment](https://github.com/harbor-framework/harbor/blob/b53b8134e1241686dca7759af188f987ecc48e8b/src/harbor/trial/trial.py#L1712-L1722)

## Qualify the smoke trial and measure cost

Use FrontierMemory's public smoke corpus and one public task before the
gated release. Replace `MEMORY_SMOKE_CAP` with your approved USD ceiling
for the Wippen generation call sequence. Task execution and any grader
calls may incur separate costs.

```sh
export MEMORY_SMOKE_CAP='<approved USD amount>'
frontier-memory generate-memory --corpus smoke/corpus \
  --harness bench.frontiermemory.agent:WippenMemoryAgent \
  -m anthropic/claude-haiku-5-5 --allow-host api.anthropic.com -e docker \
  --ak "wippen_commit=$WIPPEN_COMMIT" --ak reasoning_effort=max \
  --ak "max_cost=$MEMORY_SMOKE_CAP" --job-name wippen-smoke-memory
frontier-memory check-memory jobs/wippen-smoke-memory
frontier-memory run-tasks --tasks smoke/task --harness letta \
  -m anthropic/claude-opus-5-5 --effort max -e docker -k 1 \
  --job-name wippen-smoke-control
frontier-memory run-tasks --tasks smoke/task --harness letta \
  -m anthropic/claude-opus-5-5 --effort max -e docker -k 1 \
  --memory jobs/wippen-smoke-memory --job-name wippen-smoke-with-memory
frontier-memory score jobs/wippen-smoke-control
frontier-memory score jobs/wippen-smoke-with-memory
```

`score` adds up the trials of every job it is given, so score the control
and the memory job separately to compare them.
[Scoring](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/src/frontier_memory/score.py#L38-L56)

Before launching a full run, check the real container marker, network
allowlist, verifier reward, model effort, memory format, charge and
trajectory on this one-task probe. Read Wippen's native JSONL alongside
`agent/trajectory.json`. The ATIF v1.8 projection contains the instruction,
text turns, tool calls and results. The native log retains retry,
compaction, approval and archive details. Check errors and incomplete
metering before extrapolating spend. Record the two task trials' separate
provider and judge costs where available.

## Gated release and full comparison

The author must accept the terms on the corpus page and authenticate using
an existing account before fetching it. This adapter does not perform
either action. The pinned release is `v1.2`; FrontierMemory verifies the
corpus digest. The evaluation tasks come from the corresponding Harbor Hub
dataset. [Corpus terms and access](https://huggingface.co/datasets/letta-ai/frontier-memory-corpus) ·
[Task dataset](https://hub.harborframework.com/datasets/letta-ai/frontier-memory).

```sh
frontier-memory fetch-corpus --revision v1.2 --out data/corpus/frontier-memory
export MEMORY_FULL_CAP='<approved USD amount>'
export RUN_ID='01'
frontier-memory generate-memory --corpus data/corpus/frontier-memory \
  --harness bench.frontiermemory.agent:WippenMemoryAgent \
  -m anthropic/claude-haiku-5-5 --allow-host api.anthropic.com -e docker \
  --ak "wippen_commit=$WIPPEN_COMMIT" --ak reasoning_effort=max \
  --ak "max_cost=$MEMORY_FULL_CAP" --job-name "wippen-memory-$RUN_ID"
frontier-memory check-memory "jobs/wippen-memory-$RUN_ID"

for task_model in anthropic/claude-opus-5-5 openai/gpt-6-sol; do
  name=${task_model#*/}
  frontier-memory run-tasks --harness letta -m "$task_model" --effort max -e docker -k 3 \
    --job-name "wippen-control-$name-$RUN_ID"
  frontier-memory run-tasks --harness letta -m "$task_model" --effort max -e docker -k 3 \
    --memory "jobs/wippen-memory-$RUN_ID" --job-name "wippen-task-$name-$RUN_ID"
  frontier-memory score "jobs/wippen-control-$name-$RUN_ID"
  frontier-memory score "jobs/wippen-task-$name-$RUN_ID"
done
frontier-memory bundle --memory-job "jobs/wippen-memory-$RUN_ID" \
  --task-job "jobs/wippen-task-claude-opus-5-5-$RUN_ID" \
  --task-job "jobs/wippen-task-gpt-6-sol-$RUN_ID" --out "wippen-$RUN_ID.tar.gz"
```

Keep the default task timeouts and all 15 target tasks. The pinned runner
uses GPT-5.6 Sol for the APEX judges. Rerun infrastructure failures with no
reward according to the upstream rules. An official harness submission
needs three independently generated memories and completed evaluation
runs, with the same settings across the three. FrontierMemory also expects
the adapter as a pull request to its repository, using its harness
template, and the runs sent through its leaderboard handoff.
[Submission guide](https://github.com/letta-ai/frontiermemory/blob/e3fb91b76776749453a21169e209b81a6af5406b/docs/submitting-a-harness.md)

## Verification boundary

The command construction and text trajectory were checked offline, including
the pinned Harbor schema. Corpus contents, runtime markers, egress policy,
live model requests, verifier execution, spending and official acceptance
remain unverified. No corpus access, Harbor or Docker execution, account
changes or paid calls were made during development.
