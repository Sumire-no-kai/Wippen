# Run Wippen on Terminal-Bench 4.1

The host uses Linux x86-64 and Docker. Use Harbor **0.28.0** and dataset
`terminal-bench/terminal-bench@4.1.0`. The import path is
`bench.harbor.agent:WippenAgent`. The adapter uses Harbor's installed-agent
lifecycle and its agent user. Its install follows the independent Python
toolchain used by mini-swe-agent. Select a Wippen PyPI version that contains
this adapter's CLI support, or an exact 40-character commit from the Wippen
repository. Installation, runtime and provider commands below are for
qualification on the benchmark host.
[Harbor release](https://github.com/harbor-framework/harbor/releases/tag/v0.28.0) ·
[Installed-agent base](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/base.py) ·
[mini-swe-agent](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/mini_swe_agent.py#L742-L775) ·
[Codex](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/codex.py) ·
[OpenCode](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/opencode.py) ·
[Claude Code](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/installed/claude_code.py) ·
[Terminal-Bench release](https://github.com/harbor-framework/terminal-bench/releases/tag/v4.1.0)

## 1. Install the runner

From the Wippen checkout containing this adapter, expose it to Harbor's
isolated Python environment through `PYTHONPATH`.

```sh
uv tool install 'harbor==0.28.0'
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export WIPPEN_BENCH_COMMIT='<full-commit-with-container-mode-and-reasoning-effort>'
```

For a published Wippen wheel, replace
`--ak "wippen_commit=$WIPPEN_BENCH_COMMIT"` with `--ak wippen_version=VERSION`.
[Harbor run flags](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/cli/jobs.py)

## 2. Run the oracle on CPU tasks

The oracle executes the dataset reference solution and checks the verifier.
This preflight uses no model. Check every selected trial's verifier reward
and resolve environmental failures before collecting a baseline.
[Oracle agent](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/agents/oracle.py)

```sh
harbor run -d terminal-bench/terminal-bench@4.1.0 --env docker \
  -a oracle -i bun-sourcemap-leak -i html-js-filter -i react-lead-form \
  --job-name wippen-oracle
```

## 3. Qualify runtime detection

Run one offline probe for each runtime chosen for the comparison. The example
uses Docker. For a second runtime, replace `--env docker` with its Harbor name
and supply its host configuration. The offline probe invokes the same
Wippen startup gate as a benchmark trial. Inspect `agent/wippen.stderr.log`
for the accepted marker and `agent/wippen/*.jsonl` for `container_trusted`
in `session.started`. The fake task does not attempt the benchmark solution,
so the verifier reward is irrelevant for this check.
[Runtime evidence](../../docs/container-trusted.md)

```sh
harbor run -d terminal-bench/terminal-bench@4.1.0 --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  --ak probe_runtime=true -i bun-sourcemap-leak --job-name wippen-runtime
```

## 4. Qualify one model trial and measure its spend

Set `OPENAI_API_KEY` in the host environment. The literal template below
keeps the key value out of the command line. For an endpoint override, export
`OPENAI_BASE_URL` and add `--ae 'OPENAI_BASE_URL=${OPENAI_BASE_URL}'`.
Harbor passes these values in the agent environment.
[Harbor environment template resolver](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/utils/env.py#L162-L194)

```sh
harbor run -d terminal-bench/terminal-bench@4.1.0 --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openai/gpt-6.2-sol --effort max --ae 'OPENAI_API_KEY=${OPENAI_API_KEY}' \
  -i bun-sourcemap-leak --job-name wippen-one-sol
```

Read the trial result for `agent_result.n_input_tokens`,
`agent_result.n_cache_tokens`, `agent_result.n_output_tokens` and
`agent_result.cost_usd`. `agent_result.metadata.wippen_cost` preserves known
charges when usage is incomplete. The original JSONL, saved outputs and
attachments are under `agent/wippen/`, and `agent/wippen.audit.txt` is
derived after log sync. The adapter reads the complete prefix if the runtime
interrupts the final record. It emits no ATIF trajectory.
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

## 5. Run the full comparison after budget approval

Use a Docker host with NVIDIA container support and an H100. The 66-task
dataset includes three GPU tasks. Harbor's Docker environment allocates
the declared GPUs and uses the host's GPU type. Choose concurrency for
the host and account, and keep each task's native resource and timeout
configuration. The leaderboard rules require all tasks and at least five
trials per task. Publish the comparison alongside the leaderboard.
[fp8-rmsnorm-gemm](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/tasks/fp8-rmsnorm-gemm/task.toml) ·
[jax-speedrun-gpu](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/tasks/jax-speedrun-gpu/task.toml) ·
[math-eval-grader](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/tasks/math-eval-grader/task.toml) ·
[Harbor GPU handling](https://github.com/harbor-framework/harbor/blob/v0.28.0/src/harbor/environments/docker/docker.py#L272-L278) ·
[Submission rules](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/leaderboard/SUBMIT.md)

```sh
harbor run -d terminal-bench/terminal-bench@4.1.0 --env docker \
  -a bench.harbor.agent:WippenAgent --ak "wippen_commit=$WIPPEN_BENCH_COMMIT" \
  -m openai/gpt-6.2-sol --effort max --ae 'OPENAI_API_KEY=${OPENAI_API_KEY}' \
  -k 5 -n "${HARBOR_CONCURRENCY:-1}" --job-name wippen-full-sol
```

For the Haiku comparison, first qualify one task with
`-m anthropic/claude-haiku-5-5 --effort max` and
`--ae 'ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}'`, then use the same full matrix
after its budget approval.
