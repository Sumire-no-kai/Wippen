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

### Private logs and verifier staging

On Linux run `python -m bench.harbor.launch OUTPUT_DIR` followed by the
arguments after `harbor run` in the examples below. Use a fresh directory
per job. Supervisors can call [start_run](launch.py) and monitor its process.
It creates private output and jobs directories (0700) and a console log
(0600). Only the Harbor subprocess receives umask 022. Harbor 0.28.0's
tar transfer recreates nested directories under that mask. A supervisor's
077 can otherwise leave the separate verifier user unable to traverse them.
Keep the enclosing directory private when copying results.

### Task extensions

The adapter passes Harbor's in-container skill directory to `--skill-dir`.
It forwards stdio MCP definitions and relays SSE or Streamable HTTP through
[an in-container stdio bridge](mcp_bridge.py) using the installed MCP SDK.
Use trusted Docker task definitions with a single-label service name and an
explicit port. Headers, URL credentials, queries and fragments are unsupported.
The bridge runs in the trial network. It does not grant the host access to
task services. Record the adapter revision alongside the installed Wippen pin
when comparing runs. Check `mcp.server` for a ready event and a positive tool
count before counting a trial that requires a server.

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

### Held-out tasks

Several changes to Wippen were prompted by failures on the 32 tasks, so the
`gpt-6.2-sol` comparison also runs 16 tasks that had no part in its development
([decision of 2026-12-17](../../docs/plan.md)). Picked on 2026-12-17 from
`task.toml` metadata alone:

1. Take the 66 tasks at v4.1.0 without the 32 above. The remaining 34 are in
   Science, ML, Hardware and Media.
2. Leave out `fp8-rmsnorm-gemm`, `jax-speedrun-gpu` and `math-eval-grader`,
   which ask for a GPU. That leaves 31.
3. In each category, sort by the SHA-256 of `wippen-held-out-2026-12-17:<task>`
   and take the first 7 of 14 in Science, 4 of 8 in ML, 3 of 5 in Hardware and
   2 of 4 in Media.

```sh
HELD_OUT=(gsea-proteomics glycan-ms2-elucidation atrx-vep-crispr foodstuff-beta-activity
  coq-block-bound biped-contact-dynamics protein-autointerp-disulfide
  batched-eval-parity embedding-drift-monitor mp-checkpoint-consolidation sglang-qwen-burst
  freecad-spring-clip freecad-platform-drawing retro-console-soc
  satb-audio-transcription layout-config-recreation)
echo "${#HELD_OUT[@]} tasks"  # 16
```

Each gives the agent 28,800 seconds, and the largest container declares 4
CPUs and 8,192 MB. Until the comparison has run, nobody working on Wippen opens
the statement, tests, solution or trial logs of any of the 34 tasks. Once a held-out
task has prompted a change, it is no longer held out: pick a new set from
the 15 tasks left over, by the same order.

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
account (`harbor auth login`). The Haiku pilot compares two Software tasks,
`mvcc-lsm-compaction` and `nextjs-performance`, with the Claude Code row for
`claude-haiku-5-5` at `max` effort: 330 trials from job
`7c0a5496-b45a-56f9-bd0a-b6e13bbd4485` and Claude Code 2.1.311. The full
32-task comparison is with the Codex row for `gpt-6.2-sol` at `max` effort:
330 trials from job `599de402-853f-5d2a-ba01-99dd7095987f` and Codex 0.169.0
([decision of 2026-12-08](../../docs/plan.md)).
[Claude Code submission](https://github.com/harbor-framework/terminal-bench/blob/b0864e7b4f619a2cbb293d5fe05d1c3e459fe796/leaderboard/submissions/2026-11-12-4-1-0-haiku-5-5-max-claude-code-regrade.json) ·
[Codex submission](https://github.com/harbor-framework/terminal-bench/blob/e96212a4585c24aaf0fad2f4b6018e9864d16fdf/leaderboard/submissions/2026-11-17-4-1-0-gpt-6-2-sol-max-codex.json) ·
[Leaderboard commands](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/hub_leaderboards.py) ·
[Hub commands](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/hub.py) ·
[Trial result](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/trial/result.py)

```sh
harbor auth login
harbor hub leaderboard row list terminal-bench/terminal-bench/4-1-0 --limit 100 > rows.tsv
export ROW_ID='<Row ID of Claude Code with Haiku 5.5 at max effort>'
export ROW_JOB=7c0a5496-b45a-56f9-bd0a-b6e13bbd4485
harbor hub leaderboard row trial list "$ROW_ID" -q > row-trials.txt
harbor hub job trials "$ROW_JOB" --columns id,task,agent,agent_version,model,reward,error \
  --limit 500 > job-trials.tsv
harbor hub job download "$ROW_JOB" -o leaderboard-jobs
```

For the Codex row, set `ROW_ID` to its row and
`ROW_JOB=599de402-853f-5d2a-ba01-99dd7095987f`, and keep its files apart.

Piped output is tab-separated and covers every page. Keep the rows of
`job-trials.tsv` whose ID is in `row-trials.txt`, and match the
32 task names with or without the `terminal-bench/` prefix. The data is
readable when each of the 32 tasks has at least 5 such trials and every
trial has a reward or an error. An errored trial counts as reward 0, as on
the leaderboard. Each trial directory of the download has a `result.json`
with `task_name` and `verifier_result.rewards`; check a few against the
table.

If the trials cannot be read this way, run the row's own agent on the 32
tasks under the same rules, after its own budget approval. Harbor's agents
take the provider key from the host environment; `harbor agent auth
claude-code` and `harbor agent auth codex` show how each resolves
credentials.

```sh
harbor run -d "$TB_DATASET" --env docker -a claude-code --ak version=2.1.311 \
  -m anthropic/claude-haiku-5-5 --effort max "${SUBSET[@]}" -k 5 \
  -n "${HARBOR_CONCURRENCY:-1}" --job-name claude-code-subset-haiku
harbor run -d "$TB_DATASET" --env docker -a codex --ak version=0.169.0 \
  -m openai/gpt-6.2-sol --effort max "${SUBSET[@]}" -k 5 \
  -n "${HARBOR_CONCURRENCY:-1}" --job-name codex-subset-sol
```

The Gemini reference rows use Antigravity CLI. Use the same section 3 job
lookup procedure with these IDs before attempting a comparison:

| Row | Effort | Reference job |
| --- | --- | --- |
| Gemini 4 Carbon | `high` | `67143d52-f46c-5074-8f6b-90416e627c2b` |
| Gemini 4 Hydrogen | `high` | `67e8bb27-fed1-5143-b7d5-58f7a2a1d6af` |
| Gemini 4 Argon | `high` | `08384265-9b85-5534-b330-6f25f7d5d1fb`, `5b18d89c-7bc2-50be-b461-a87f9df68364` |
| Gemini 4 Neon | `xhigh` | `dc187a75-4c76-52ea-8616-eb89847d4542` |

The reference agent forwards the effort unchanged as Antigravity CLI's
`--effort`. Wippen requests that effort at
`generation_config.thinking_level` in Gemini Interactions. Google lists
`high` for the three first models and `xhigh` for Neon. The commands below
are one-task probes for use after separate approval. The request bodies
were verified offline. Provider acceptance and reference-job download
remain runtime checks.
[Reference submissions at 9e0eb83](https://github.com/harbor-framework/terminal-bench/tree/9e0eb83d84c68ae926184f8922112411b15c7692/leaderboard/submissions) ·
[Harbor Antigravity CLI, checked 2026-12-08](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/antigravity_cli.py#L1668-L1697) ·
[Gemini thinking levels, checked 2026-12-08](https://aistudio.google.com/docs/thinking#thinking-levels)

```sh
gemini_trial() {
  harbor run -d "$TB_DATASET" --env docker \
    -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
    -m "gemini/$1" --effort "$2" --ae 'GEMINI_API_KEY=${GEMINI_API_KEY}' \
    -i terminal-bench/bun-sourcemap-leak --job-name "wippen-one-$1"
}
gemini_trial gemini-4-carbon high
gemini_trial gemini-4-hydrogen high
gemini_trial gemini-4-argon high
gemini_trial gemini-4-neon xhigh
```

### Claude Code via OpenRouter

Read the regrade jobs using the same section 3 lookup procedure.

| Row | Effort | Reference job | Original job |
| --- | --- | --- | --- |
| Kimi K3.1 Pro | `max` | `61269eca-eaf6-53e9-a719-4fa5f39fe564` | `6bb7dbb5-8f71-55ac-aa81-5b8dda24524d` |
| DeepSeek V4.1 Flash 1017 | `max` | `050bd68b-06d0-535c-9017-4e44402c2933` | `8d4322c8-a83a-533a-80fe-3476eef7c964` |

Both originals used Claude Code 2.1.311 through OpenRouter's Messages
endpoint. The DeepSeek original set `ANTHROPIC_MODEL` to
`deepseek/deepseek-v4.1-flash-1017`. The
one-task probes below use `OPENROUTER_API_KEY` and the captured request
settings: `output_config.effort: max`, adaptive thinking with display
updates, retained thinking history, and a first-request output limit of
128,000 tokens for a short prompt. Wippen uses local input estimates and
its own compaction handoff on this route. Gateway and upstream provider
behavior remain runtime checks.
[Original Kimi job](https://hub.harborframework.com/jobs/6bb7dbb5-8f71-55ac-aa81-5b8dda24524d) ·
[Original DeepSeek job](https://hub.harborframework.com/jobs/8d4322c8-a83a-533a-80fe-3476eef7c964) ·
[OpenRouter Messages API, checked 2026-12-08](https://openrouter.ai/docs/api/api-reference/anthropic-messages/create-messages?explorer=true)

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openrouter/moonshotai/kimi-k3.1-pro --effort max --ae 'OPENROUTER_API_KEY=${OPENROUTER_API_KEY}' \
  -i terminal-bench/bun-sourcemap-leak --job-name wippen-one-kimi-k3.1-pro

harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openrouter/deepseek/deepseek-v4.1-flash-1017 --effort max --ae 'OPENROUTER_API_KEY=${OPENROUTER_API_KEY}' \
  -i terminal-bench/bun-sourcemap-leak --job-name wippen-one-deepseek-v4.1-flash-1017
```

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

Set the provider's key in the host environment: `ANTHROPIC_API_KEY` for
Haiku, `OPENAI_API_KEY` for Sol. The literal template below keeps the key
value out of the command line. For an endpoint override, export
`ANTHROPIC_BASE_URL` or `OPENAI_BASE_URL` and add it the same way with
`--ae`.
Harbor passes these values in the agent environment, and afterwards replaces
the key's value wherever it appears in the trial directory.
[Harbor environment template resolver](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/utils/env.py#L162-L194) ·
[Trial directory scrubbing](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/trial/trial.py#L1266-L1356)

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m anthropic/claude-haiku-5-5 --effort max --ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}' \
  -i terminal-bench/bun-sourcemap-leak --job-name wippen-one-haiku
```

Anthropic prompt caching is on by default on Anthropic's own endpoint.
Check that the trial's `session.started` records `prompt_cache: true` and
that later model calls report cache reads.

For Sol, use `-m openai/gpt-6.2-sol --effort max`,
`--ae 'OPENAI_API_KEY=${OPENAI_API_KEY}'` and `--job-name wippen-one-sol`.

Read the trial result for `agent_result.n_input_tokens`,
`agent_result.n_cache_tokens`, `agent_result.n_output_tokens` and
`agent_result.cost_usd`. `agent_result.metadata.wippen_cost` preserves known
charges when usage is incomplete. In that case,
`agent_result.metadata.wippen_known_tokens` keeps the subtotals from calls
with reported token usage. Harbor's totals stay null when some usage is missing.

For a job, pass one `result.get("agent_result")` per trial to
[`job_spend`](results.py). Use `known_usd` for the sum of all known charges,
including partial trials. `complete_usd` covers fully priced ledgers only.
Both amounts come from the native ledger, which already includes linked
children. Never add Harbor's top-level charge a second time. A null
`total_usd`, nonzero `unpriced_calls` or `invalid_trials` means the job needs
reconciliation before authorizing another round.

`agent_result.metadata.wippen_compactions` counts completed context
compactions in the primary log and in its children. Failed attempts still
contribute any recorded usage and cost. The original JSONL, saved outputs and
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
| `openrouter/` | `openrouter/moonshotai/kimi-k3.1-pro` | `OPENROUTER_API_KEY` |
| `gemini/`, `google/` | `google/gemini-3.8-flash` | `GEMINI_API_KEY`, optional `GEMINI_BASE_URL` |
| `deepseek/` | `deepseek/deepseek-v4-pro` | `DEEPSEEK_API_KEY`, optional `DEEPSEEK_BASE_URL` |
| `kimi/`, `moonshot/` | `moonshot/kimi-k3.1-pro` | `MOONSHOT_API_KEY`, optional `MOONSHOT_BASE_URL` |
| `chat-completions/` | `chat-completions/organization/model` | `WIPPEN_CHAT_API_KEY` and `WIPPEN_CHAT_BASE_URL`. Pass `--ak context_window=NUMBER` for a model with an unknown window. |

Explicit `--effort` is supported for Messages, Responses and the
verified Gemini and OpenRouter model pairs in section 3. The compared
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

Run each category as its own job, so a finished category can be copied
off the host before the next starts, and an interrupted one is resumed
alone. Keep one Wippen commit for all 160 trials of a comparison.

```sh
run_category() {
  name=$1; shift
  filter=()
  for task in "$@"; do filter+=(-i "terminal-bench/$task"); done
  harbor run -d "$TB_DATASET" --env docker \
    -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
    -m anthropic/claude-haiku-5-5 --effort max --ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}' \
    "${filter[@]}" -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name "wippen-haiku-$name"
}
run_category software "${SOFTWARE[@]}"
run_category operations "${OPERATIONS[@]}"
run_category security "${SECURITY[@]}"
```

In the Sol comparison, run `run_category held-out "${HELD_OUT[@]}"` first, with the
same release. That adds 80 trials.

Each trial writes its `result.json` under `jobs/<job-name>/` when it ends.
After an interruption, `harbor jobs resume -p jobs/<job-name>` keeps the
finished trials and runs the rest. It refuses a changed configuration, and
by default it first removes trials that stopped with `CancelledError`, such
as those interrupted with Ctrl+C. An interrupted trial starts again from the
beginning, so its spend so far is lost; stop between jobs where possible.
The commands above show the Haiku model. The full 32-task run uses Sol:
change the model, effort, key and job names as in section 6. The Haiku pilot
runs only its two tasks:

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m anthropic/claude-haiku-5-5 --effort max --ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}' \
  -i terminal-bench/mvcc-lsm-compaction -i terminal-bench/nextjs-performance \
  -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name wippen-haiku-pilot
```

Report the pilot per task against the same tasks' trials in the Claude
Code row, and only as a two-task pilot.
[Job resume](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/jobs.py#L2481-L2700) ·
[Existing trials](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/job.py#L296-L428)

### Resumable comparison with a cumulative spending limit

For the final series use [final_run.py](final_run.py) from a clean, committed
host checkout on Linux. The host needs the code here and the Wippen
dependencies. Install Harbor as in section 1. Complete the dataset, reference
and runtime checks above first. The new entry point invokes real jobs.
Keep a separate private output directory per model, outside the checkout.
Set `WIPPEN_VERSION` to an exact published version and `LIMIT_USD` to the
approved cumulative amount. Supply the provider key in the environment or
pipe one line to standard input with `--stdin-key`. Never pass a key as an
argument. Example for the first part:

```sh
python -m bench.harbor.final_run "$OUTPUT" --part held-out \
  --wippen-version "$WIPPEN_VERSION" --model openai/gpt-6.2-sol --limit "$LIMIT_USD"
```

Repeat the same command to resume. Change only `--part` to `regular` after
the first part completes. The cumulative limit includes both parts. The other
model is `anthropic/claude-haiku-5-5`. Both use max effort. The runner pins
the dataset ID and digest returned for 4.1.0, runs by digest and checks the
tag again at resume. It checks Harbor 0.28.0 and the host revision before
each dispatch. The adapter installs the specified distribution in every
fresh trial. A different pin needs a new series.

**Why five jobs per task.** Checked 2026-12-30 in Harbor 0.28.0:
[`-k` sets the sample count](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/jobs.py#L471-L482).
[The plan expands all samples up front](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/job_plan.py#L145-L172).
One job with five samples saves four launches, but the next sample can start
before a supervisor reads the previous charge. Harbor's
[resume matching](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/job.py#L315-L424)
uses completed results and [the CLI normally removes cancellations](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/jobs.py#L2481-L2504).
Each job runs one task, one sample and one worker. The supervisor admits
jobs in schedule order, cycling through all tasks before repeating them.
No resource, timeout or retry overrides. Use `--concurrency N` to admit
up to N jobs at once (default 1). Size the host for all N environments
and verifiers. When the cumulative limit is reached, admission stops and
the remaining jobs finish. Spend can exceed the last check by at most N
trials. There is no fixed USD bound on the cost of those trials.

**Incomplete charges.** Without an additional option an unpriced trial
pauses dispatch, even on resume. After reviewing the exposure, repeat the
command with `--reserve-unpriced USD` to add a positive reserve **per
unpriced trial** to that trial's known subtotal for admission only. The
amount applies again to the same trials on every budget calculation,
including across both parts. Supply the option on each restart. No
reserve is written as a charge. The trial's total stays null. A low
reserve may understate actual spending independently of the N in-flight
jobs. An inconsistent ledger still needs reconciliation.

**Lost trials.** A trial has no result when the host restarts, or when
Harbor stops before it writes `result.json`. Its slot stays pending and
blocks dispatch. Check the end of `harbor.log` in the slot's directory for
the cause, and the provider's usage page for the charge. Stop containers
that the trial left running, as their agent can still spend. Then repeat the
command with `--reserve-unpriced USD --rerun-lost`. The directory is kept as
`0003.lost-1`, the checkpoint lists the attempt under `lost`, the reserve
counts for it, and the slot runs again. Report the number of lost attempts
with the results. A trial with a readable result, including an error, is
never run again.

**Restart and privacy.** Use private, durable local storage with enough
space for every job. The supervisor passes a literal environment template
to Harbor, keeps its console output only in `harbor.log` (mode 0600) in the
slot's directory and never uploads jobs. The
owner-only output directory holds the lock and `comparison.json`. Each
array follows the dispatch order. A null slot means pending. A completed
slot contains only the permitted statistics, with compaction counts
only for regular tasks. Completion order cannot change task assignment.

Harbor writes directly into a permanent, private trial directory (mode
0700), for example `$OUTPUT/held-out/0001/jobs/sample/` under slot
`0001`. The runner never removes the raw evidence. It reads only a
trial's `result.json` for settlement. Keep all raw artifacts private.
Do not open held-out logs before the report is final. The `harbor.log` of a
lost trial is the exception, since that trial has no outcome. Never include
prompts, task material or raw errors in reports or shared files.

Interrupt once to stop admitting jobs. Every surviving child holds the
lock until it exits. On restart the runner imports all available finished
results before dispatch, including later slots when an earlier one is
missing. A missing, ambiguous or unusable result keeps its pending slot
and blocks new work until you decide. Never assume that it was free. A
nonzero exit with a valid result saves the trial and pauses. A failure
before the process starts can be retried.

## 8. Compare

For each task, a harness's success rate is the mean reward of its trials on
that task, with an errored trial as 0. A category's rate is the mean over its
trials, 90 for Software, 45 for Operations and 25 for Security at five
trials each, and the subset's rate is the mean over all 160. Put Wippen and
the row side by side per task, per category and over the 32 tasks, each with
its number of trials. Publish the comparison alongside the leaderboard,
naming the 32 tasks, and never as a Terminal-Bench 4.1 score.

Report the 16 held-out tasks in their own table with their 80 trials, next to
the row's trials of the same tasks. Do not pool them with the 32. Their categories
differ, so a gap between the two sets is not by itself evidence of fitting.

Each harness keeps its own output and compaction policies
([decision of 2026-12-08](../../docs/plan.md)). List the known request
differences beside the results, as captured in
[#330](https://github.com/Sumire-no-kai/Wippen/issues/330):
- the compaction threshold and output reservation of each harness;
- Claude Code's `thinking.display: "updates"`, its context editing and its betas;
- Wippen's explicit `reasoning.context: "all_turns"` on Responses.

Report how many of Wippen's trials compacted their context, and the success
rate of trials with and without a compaction, from `wippen_compactions`.
This is a diagnostic of Wippen's context management on long tasks, not part
of the comparison: the leaderboard rows record no such count, and a task that
runs long enough to compact is also harder.

### Offline comparison report

Use [report.py](report.py) once per cohort after the run. Supply the exact
section 3 row ID list and its extracted job directory containing the trial
directories. Keep the output private. No fetch or model call is involved.

```sh
python -m bench.harbor.report --part held-out --model openai/gpt-6.2-sol \
  --wippen-version "$WIPPEN_VERSION" --checkpoint "$OUTPUT/comparison.json" \
  --row "$ROW_JOB_DIRECTORY" --row-ids row-trials.txt > held-out.json
```

Repeat with `--part regular` and a different output. For existing Wippen
Harbor jobs of a single pinned install, replace `--checkpoint FILE` with
one `--wippen-job DIRECTORY` per completed job, for example
`--wippen-job "$OUTPUT/regular/0001/jobs/sample"`. Prefer the frozen
checkpoint because it also binds the dataset and checkout. Pending slots
count as missing, even when later slots have finished.
`wippen_lost_attempts` counts the attempts that ended without a result and
ran again. Their cost is not in the USD columns. A spending reserve never
substitutes for an unknown price. Confirm the dataset and
absence of overrides separately for raw jobs. The reader selects only
[Harbor's task-prefixed trial directories](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/models/trial/config.py#L603-L606)
for this cohort and reads only `result.json`. It checks row membership,
job, agent, model and effort. Inspect coverage before interpreting results.
A different layout or an empty intersection can leave every trial missing.
Duplicate IDs or more than five selected trials for any task are errors.

Means are per trial. Token columns are input (including cache), cached
input and output. Each column gives the sum of fully known entries and
how many are missing. USD is decimal text. Missing prices suppress the
mean, including when only part of a trial is priced. Errors take priority
over rewards and timeouts are a subset of errors. Missing outcomes suppress
both rates and differences in the affected task and its containing groups.
Observed pass^5 counts tasks with all five trials successful. The two
differences use independent Jeffreys posteriors per task, fixed task
weights and 95% credible intervals. The intervals describe sampling
uncertainty under that model. They can be wide or prior-sensitive at five
trials and do not capture task selection or service changes.

For regular tasks the diagnostic groups observed Wippen trials by whether
they compacted and counts unknowns separately. For held-out tasks the field
is null because the checkpoint excludes that information. Neither group
comparison establishes causation. The request notes describe the captures
in #330. They cannot reconstruct the settings of an individual row trial.

### Compaction threshold control

Claude Haiku 5.5 charges higher rates for a whole request when its prompt,
cache reads and writes included, exceeds 100,000 tokens
([pricing](https://platform.claude.com/docs/en/about-claude/pricing#long-context-pricing),
checked 2026-12-09). Wippen compacts by default at 90% of the context
window, about 900,000 tokens on this model. None of the ten pilot trials
compacted, and 208 of the 255 priced requests on `mvcc-lsm-compaction` were
above the tier (pilot logs, 2026-12-09).

To measure whether compacting below the tier keeps the pass rate and lowers
the cost, rerun only that task with one change, `--ak compact_at=80000`.
The compaction request carries the history it summarises, so the margin
below 100,000 keeps that request under the tier as well. Keep the pilot's
model, effort and Wippen 0.1.0b5 in the container, which already has
`--compact-at`; the host checkout needs a commit that includes the adapter's
`compact_at` option.

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak wippen_version=0.1.0b5 --ak compact_at=80000 \
  -m anthropic/claude-haiku-5-5 --effort max --ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}' \
  -i terminal-bench/mvcc-lsm-compaction \
  -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name wippen-haiku-compact-80k
```

Compare it with the pilot's five trials on the same task: rewards,
`cost_usd`, `wippen_compactions`, the number of requests above 100,000
tokens, and the cost of the compaction requests themselves. This is a
control on Wippen alone. It changes no comparison row, where each harness
keeps its own compaction policy.

The control ran on 2026-12-09 on the pilot's host, with the adapter at
`f1c7bdb`. All five trials passed, as in the pilot. Their `cost_usd` came to
USD 1.52 against the pilot's USD 3.14, including USD 0.25 for eight
compaction requests. Requests above 100,000 tokens fell from 208 to 53
(50 model requests and 3 compaction requests), and their share of the cost
from 90% to 53%. Each of those 50 model requests came after a compaction,
while Wippen waited for the window to grow by a tenth of the usable input,
about 100,000 tokens on this model, before compacting again. In two trials
the first summary barely shrank the window, because the retained tool batch
was a turn that had produced 70,000 to 78,000 output tokens, nearly all of
them thinking.

On 2026-12-09, `6ef5fa1` changed the wait to a tenth of the threshold,
8,000 tokens here. At that revision the runtime was otherwise unchanged
from 0.1.0b5 and the pilot never compacted. The planned follow-up on
`nextjs-performance` called for the command below with that change. Later
releases include other runtime changes. To isolate the threshold on a
new release, run both settings on that same release.

```sh
harbor run -d "$TB_DATASET" --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" --ak compact_at=80000 \
  -m anthropic/claude-haiku-5-5 --effort max --ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}' \
  -i terminal-bench/nextjs-performance \
  -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name wippen-haiku-compact-80k-nextjs
```

The plan specified the pilot's five `nextjs-performance`
trials as the baseline.
