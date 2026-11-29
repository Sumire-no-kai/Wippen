# Wippen

**Wippen is a terminal coding agent you can replay and evaluate, step by step.** The command is `wippen`. Say it WIP-en.

**Status: planning.** The only code so far is [`prototype/`](prototype/), a hand-written agent loop that Wippen will grow from. The full plan, in Chinese, is in [docs/plan.md](docs/plan.md).

## The name

A wippen is the lever assembly in a piano action that passes the motion of a key to the hammer. A harness plays the same part between a person and a model: the model proposes a tool call, and the harness turns it into execution that stays within its rules.

## What it is meant to be

- A coding agent harness in Python: the agent loop, context management, tools and MCP, skills and subagents, hooks, sandboxing and permissions, memory, sessions that can be resumed, evaluation and tracing.
- Not tied to one model vendor. It adapts by protocol, Anthropic Messages and OpenAI-compatible, so a platform that offers either should work once its address and key are set.
- Built on an append-only event log, so a session can be resumed, replayed or forked from any step, and measured.
- Safety enforced by code, not by prompts: permission rules, hooks, a sandbox, and a minimal taint check that blocks outbound tools once untrusted content has entered the context.

Each part is added as it is studied in the notes repository [LLM-Applications-and-Agents](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents), and compared with how existing harnesses such as Codex, Claude Code and OpenCode do it. Every finished note is tagged here (for example `harness-note-02`), so a note always points at the code it describes.

## Related project

[Tapedeck](https://github.com/Sumire-no-kai/Tapedeck) is a planned local proxy for testing agent harnesses with injected faults, recorded runs and profiling. Wippen is one of the harnesses it will test. The two share a task set and its graders but no code.

## Running the prototype

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # then add your ANTHROPIC_API_KEY
cd prototype
../.venv/bin/python agent.py "What is the average score in scores.csv?" --workdir workspace
```

`run_python` executes model-written code without a sandbox, so the prototype asks before each run unless `--yes` is given.

## License

[Apache License 2.0](LICENSE).
