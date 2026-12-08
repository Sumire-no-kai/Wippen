# Run Wippen on Terminal-Bench 4.1 tasks

Stage 5 runs the 32 Terminal-Bench 4.1 tasks in the Software (18),
Operations (9) and Security (5) categories, at least 5 trials each under the
leaderboard's per-task rules, and compares Wippen per task and per category
with the trials of the same leaderboard row on those 32 tasks
([decision of 2026-12-07](../../docs/plan.md)). The result is never a
Terminal-Bench 4.1 score and is never set against a row's overall accuracy,
which covers all 66 tasks. None of the 32 tasks declares a GPU.

The host uses Linux x86-64 and Docker. Use Harbor **0.28.0**, its latest
release when checked on 2026-12-08, and dataset
`terminal-bench/terminal-bench@4.1.0`. The import path is
`bench.harbor.agent:WippenAgent`. The adapter uses Harbor's installed-agent
lifecycle and its agent user. Its install follows the independent Python
toolchain used by mini-swe-agent. Select a Wippen PyPI version that contains
this adapter's CLI support, or an exact 40-character commit from the Wippen
repository.
[Harbor release](https://github.com/harbor-framework/harbor/releases/tag/v0.28.0) ·
[Installed-agent base](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/base.py) ·
[mini-swe-agent](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/mini_swe_agent.py#L742-L775) ·
[Codex](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/codex.py) ·
[OpenCode](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/opencode.py) ·
[Claude Code](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/claude_code.py) ·
[Terminal-Bench release](https://github.com/harbor-framework/terminal-bench/releases/tag/v4.1.0)

## 1. Install the runner and select the tasks

Harbor accepts Python 3.12, but the adapter imports Wippen, which needs 3.13.
Run Harbor from a Wippen checkout at the commit that trials install: the
adapter reads each trial's logs with the host's Wippen code, and the audit
view refuses records written in another log format. Expose the checkout to
Harbor's isolated Python environment through `PYTHONPATH`.

```sh
uv tool install --python 3.13 'harbor==0.28.0'
export WIPPEN_BENCH_COMMIT='<full-commit-with-container-mode-and-reasoning-effort>'
git checkout --detach "$WIPPEN_BENCH_COMMIT"
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export TB_DATASET='terminal-bench/terminal-bench@4.1.0'
```

For a published Wippen wheel, replace
`--ak "wippen_commit=$WIPPEN_BENCH_COMMIT"` with `--ak wippen_version=VERSION`
below, and check out the commit of that release.

Harbor names a registry task `terminal-bench/<task>`, and `-i` matches that
whole name, so a bare task name selects nothing. Build the filter once per
shell. The categories are each task's `category` in its `task.toml` at the
v4.1.0 tag.
[Task filter](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/job/config.py#L126-L160) ·
[Task names](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/task/id.py#L55-L65) ·
[Tasks at v4.1.0](https://github.com/harbor-framework/terminal-bench/tree/v4.1.0/tasks) ·
[Harbor run flags](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/jobs.py)

```sh
SOFTWARE=(bun-sourcemap-leak cumulative-layout-shift data-anonymization distributed-dedup
  kv-live-surgery live-database-cutover mvcc-lsm-compaction nextjs-performance
  ontology-kg-querying payments-pipeline-fix photonic-waveguide-routing react-lead-form
  rs-archive-clone session-window-debug telecom-entity-resolution vba-userform-port
  vf2-speedup-networkx wal-recovery-ordering)
OPERATIONS=(cargo-flight-dispatch ctr-optimization fin-saccr-rwa freight-dispatch-shift
  heat-pump-warranty intrastat-meldung legacy-utility-triage medical-claims-processing
  production-planning)
SECURITY=(formal-crypto html-js-filter interleaved-vigenere shadow-relay uefi-bootkit)
SUBSET=()
for task in "${SOFTWARE[@]}" "${OPERATIONS[@]}" "${SECURITY[@]}"; do
  SUBSET+=(-i "terminal-bench/$task")
done
echo "$(( ${#SUBSET[@]} / 2 )) tasks"  # 32
```

Every one of the 32 tasks gives the agent 28,800 seconds, and the largest
container declares 16 CPUs and 16,384 MB (`live-database-cutover`). Size the
host and the concurrency `-n` for that, and keep each task's own limits.

## 2. Check the dataset version

The leaderboard validates every trial against one dataset version. Confirm
that the tag in `TB_DATASET` resolves to it, and that the version lists the
32 tasks. `dataset_version_ids` in the first file names the leaderboard's
version; match it with the version record in the second file or in
`harbor version list terminal-bench/terminal-bench --json`. If they cannot be
matched, stop and resolve it before any run.
[Leaderboard target](https://github.com/harbor-framework/terminal-bench/blob/e96212a4585c24aaf0fad2f4b6018e9864d16fdf/leaderboard/src/leaderboard/core/targets.py) ·
[Version commands](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/versions.py)

```sh
harbor hub leaderboard show terminal-bench/terminal-bench/4-1-0 --json > leaderboard-4-1-0.json
harbor version show "$TB_DATASET" --tasks --json > dataset-4.1.0.json
```

## 3. Read the leaderboard row's trials before any paid run

The leaderboard publishes only overall metrics, but each row lists its
trials on Harbor Hub. Confirm with Harbor's own commands that each trial's
task and reward can be read. The Hub job and download commands need an
account (`harbor auth login`). The Codex row with `gpt-6.2-sol` at `max`
effort lists 330 trials from job `599de402-853f-5d2a-ba01-99dd7095987f`
and Codex 0.169.0.
[Submission](https://github.com/harbor-framework/terminal-bench/blob/e96212a4585c24aaf0fad2f4b6018e9864d16fdf/leaderboard/submissions/2026-11-17-4-1-0-gpt-6-2-sol-max-codex.json) ·
[Leaderboard commands](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/hub_leaderboards.py) ·
[Hub commands](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/hub.py) ·
[Trial result](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/trial/result.py)

```sh
harbor auth login
harbor hub leaderboard row list terminal-bench/terminal-bench/4-1-0 --limit 100 > rows.tsv
export CODEX_ROW='<Row ID of Codex with GPT-6.2 Sol at max effort>'
harbor hub leaderboard row trial list "$CODEX_ROW" -q > codex-row-trials.txt
export CODEX_JOB=599de402-853f-5d2a-ba01-99dd7095987f
harbor hub job trials "$CODEX_JOB" --columns id,task,agent,agent_version,model,reward,error \
  --limit 500 > codex-job-trials.tsv
harbor hub job download "$CODEX_JOB" -o leaderboard-jobs
```

Piped output is tab-separated and covers every page. Keep the rows of
`codex-job-trials.tsv` whose ID is in `codex-row-trials.txt`, and match the
32 task names with or without the `terminal-bench/` prefix. The data is
readable when each of the 32 tasks has at least 5 such trials and every
trial has a reward or an error. An errored trial counts as reward 0, as on
the leaderboard. Each trial directory of the download has a `result.json`
with `task_name` and `verifier_result.rewards`; check a few against the
table.

If the trials cannot be read this way, run Codex on the 32 tasks under the
same rules, after its own budget approval. Harbor's Codex agent takes
`OPENAI_API_KEY` from the host environment; `harbor agent auth codex` shows
how it resolves credentials.

```sh
harbor run -d "$TB_DATASET" --env docker -a codex --ak version=0.169.0 \
  -m openai/gpt-6.2-sol --effort max "${SUBSET[@]}" -k 5 \
  -n "${HARBOR_CONCURRENCY:-1}" --job-name codex-subset-sol
```

For the second comparison, repeat this step with the Claude Code row for
`claude-haiku-5-5`, taking its agent version from that row's file in the
leaderboard's `submissions` directory.

## 4. Run the oracle on three of the tasks

The oracle executes the dataset reference solution and checks the verifier.
This preflight uses no model. Check every selected trial's verifier reward
and resolve environmental failures before collecting a baseline.
[Oracle agent](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/oracle.py)

```sh
harbor run -d "$TB_DATASET" --env docker -a oracle \
  -i terminal-bench/bun-sourcemap-leak -i terminal-bench/html-js-filter \
  -i terminal-bench/react-lead-form --job-name wippen-oracle
```

## 5. Qualify runtime detection

Run one offline probe for each runtime chosen for the comparison. The example
uses Docker. For a second runtime, replace `--env docker` with its Harbor name
and supply its host configuration. The offline probe invokes the same
Wippen startup gate as a benchmark trial. Inspect `agent/wippen.stderr.log`
for the accepted marker and `agent/wippen/*.jsonl` for `container_trusted`
in `session.started`. The fake task does not attempt the benchmark solution,
so the verifier reward is irrelevant for this check.
[Runtime evidence](../../docs/container-trusted.md)

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  --ak probe_runtime=true -i terminal-bench/bun-sourcemap-leak --job-name wippen-runtime
```

## 6. Qualify one model trial and measure its spend

Set `OPENAI_API_KEY` in the host environment. The literal template below
keeps the key value out of the command line. For an endpoint override, export
`OPENAI_BASE_URL` and add `--ae 'OPENAI_BASE_URL=${OPENAI_BASE_URL}'`.
Harbor passes these values in the agent environment, and afterwards replaces
the key's value wherever it appears in the trial directory.
[Harbor environment template resolver](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/utils/env.py#L162-L194) ·
[Trial directory scrubbing](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/trial/trial.py#L1266-L1356)

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openai/gpt-6.2-sol --effort max --ae 'OPENAI_API_KEY=${OPENAI_API_KEY}' \
  -i terminal-bench/bun-sourcemap-leak --job-name wippen-one-sol
```

Read the trial result for `agent_result.n_input_tokens`,
`agent_result.n_cache_tokens`, `agent_result.n_output_tokens` and
`agent_result.cost_usd`. `agent_result.metadata.wippen_cost` preserves known
charges when usage is incomplete, and `agent_result.metadata.wippen_compactions`
counts the context compactions in the primary log and in its children. The original JSONL, saved outputs and
attachments are under `agent/wippen/`, and `agent/wippen.audit.txt` is
derived after log sync. The adapter reads the complete prefix if the runtime
interrupts the final record. If the host cannot read the logs, the metrics
or the audit view are missing, `agent_result.metadata` names the error in
`wippen_metrics_error` or `wippen_audit_error`, and the trial is still
verified. It emits no ATIF trajectory.
[Harbor AgentContext](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/agent/context.py) ·
[Harbor log sync](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/trial/trial.py#L1195-L1210)

| Harbor model route | Example | Environment |
| --- | --- | --- |
| `openai/` | `openai/gpt-6.2-sol` | `OPENAI_API_KEY`, optional `OPENAI_BASE_URL` |
| `anthropic/` | `anthropic/claude-haiku-5-5` | `ANTHROPIC_API_KEY`, optional `ANTHROPIC_BASE_URL` |
| `gemini/`, `google/` | `google/gemini-3.8-flash` | `GEMINI_API_KEY`, optional `GEMINI_BASE_URL` |
| `deepseek/` | `deepseek/deepseek-v4-pro` | `DEEPSEEK_API_KEY`, optional `DEEPSEEK_BASE_URL` |
| `kimi/`, `moonshot/` | `moonshot/kimi-k3.1-pro` | `MOONSHOT_API_KEY`, optional `MOONSHOT_BASE_URL` |
| `chat-completions/` | `chat-completions/organization/model` | `WIPPEN_CHAT_API_KEY` and `WIPPEN_CHAT_BASE_URL`. Pass `--ak context_window=NUMBER` for a model with an unknown window. |

Explicit `--effort` is supported for Messages and Responses. The compared
Haiku and Sol rows both specify `max`. Responses uses `reasoning.effort`.
Messages uses `output_config.effort`.
[Leaderboard, checked 2026-12-07](https://www.tbench.ai/leaderboard) ·
[OpenAI reasoning, checked 2026-12-07](https://developers.openai.com/api/docs/guides/reasoning) ·
[Anthropic effort, checked 2026-12-07](https://platform.claude.com/docs/en/build-with-claude/effort)

## 7. Run the 32 tasks after budget approval

Each task keeps the leaderboard's per-task rules: at least 5 trials, the
reasoning effort of the compared row, and default execution settings. Do not
pass `--timeout-multiplier` other than 1.0, any agent, verifier, setup or
build timeout multiplier, or `--override-cpus`, `--override-memory-mb`,
`--override-storage-mb` or `--override-gpus`. That makes 160 trials.
[Submission rules](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/leaderboard/SUBMIT.md) ·
[Checked settings](https://github.com/harbor-framework/terminal-bench/blob/e96212a4585c24aaf0fad2f4b6018e9864d16fdf/leaderboard/src/leaderboard/ci/static_analysis.py#L47-L70)

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openai/gpt-6.2-sol --effort max --ae 'OPENAI_API_KEY=${OPENAI_API_KEY}' \
  "${SUBSET[@]}" -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name wippen-subset-sol
```

For the Haiku comparison, first qualify one task with
`-m anthropic/claude-haiku-5-5 --effort max` and
`--ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}'`, then run the same 32 tasks
after its budget approval.

## 8. Compare

For each task, a harness's success rate is the mean reward of its trials on
that task, with an errored trial as 0. A category's rate is the mean over its
trials, 90 for Software, 45 for Operations and 25 for Security at five
trials each, and the subset's rate is the mean over all 160. Put Wippen and
the row side by side per task, per category and over the 32 tasks, each with
its number of trials. Publish the comparison alongside the leaderboard,
naming the 32 tasks, and never as a Terminal-Bench 4.1 score.

Report how many of Wippen's trials compacted their context, and the success
rate of trials with and without a compaction, from `wippen_compactions`.
This is a diagnostic of Wippen's context management on long tasks, not part
of the comparison: the leaderboard rows record no such count, and a task that
runs long enough to compact is also harder.
