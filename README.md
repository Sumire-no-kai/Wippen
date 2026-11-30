<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/wippen-mark-dark.svg">
    <img src="docs/brand/wippen-mark-light.svg" width="128" height="128" alt="Wippen logo: five piano keys forming a W, the middle one pressed">
  </picture>
</p>

<h1 align="center">Wippen</h1>

<p align="center"><strong>A terminal coding agent you can replay and evaluate, step by step.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/status-in%20development-E0A93B?style=flat-square" alt="Status: in development">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-121110?style=flat-square" alt="License: Apache 2.0"></a>
  <img src="https://img.shields.io/badge/language-Python-121110?style=flat-square&amp;logo=python&amp;logoColor=F3EEE2" alt="Written in Python">
  <img src="https://img.shields.io/badge/prototype-Anthropic%20Messages-121110?style=flat-square" alt="Prototype API: Anthropic Messages">
  <a href="https://github.com/Sumire-no-kai/LLM-Applications-and-Agents"><img src="https://img.shields.io/badge/built%20with-study%20notes-8A857B?style=flat-square" alt="Built alongside study notes"></a>
</p>

<p align="center">
  <code>wippen</code> · said <em>WIP-en</em> · <a href="docs/plan.md">Plan (中文)</a> · <a href="docs/brand/">Brand</a>
</p>

---

## About Wippen

Wippen is an open-source Python harness for running a coding agent locally from the terminal. It sends the task and available tool definitions to a language model, runs the tools the model requests, and feeds their results back into the conversation. The project aims to make each step inspectable, so you can see what the agent tried, resume a session, replay a run, and measure what happened.

The core will use an append-only JSONL event log to record model and tool calls, tool results, stop reasons, token usage, and timings. It will connect to model providers through separate adapters for Anthropic Messages and OpenAI-compatible APIs. Evaluation will use a fixed task set and measure success, token use, and cost, including runs under faults injected by Tapedeck. Later stages cover permission rules, approval hooks and sandboxing, plus MCP, skills, subagents, multiple working directories, attachments, and memory.

**In development · Stage 1.** Stage 0 completed the introductory studies and the first agent loop exercises. Today you can run the Python script in [`prototype/`](prototype/) to try the loop with Anthropic Messages. Stage 1 will package the loop as `wippen`, add context management, and run the same coding task through both API adapters from the command line with event logs and timing data. [Development plan (中文)](docs/plan.md#路线与里程碑)

The project is built alongside the [LLM Applications and Agents study notes](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents), with implementation choices informed by existing harnesses such as Codex, Claude Code, and OpenCode. The first hand-written loop is available at the [harness-note-01 snapshot](https://github.com/Sumire-no-kai/Wippen/tree/harness-note-01).

## The name

A wippen is the lever assembly in a piano action that passes the motion of a key to the hammer. A harness plays the same part between a person and a model: the model proposes a tool call, and the harness turns it into execution that stays within its rules. The logo is five piano keys forming a W, with the middle key pressed.

## Running the prototype

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # then add your ANTHROPIC_API_KEY
cd prototype
../.venv/bin/python agent.py "What is the average score in scores.csv?" --workdir workspace
```

`run_python` executes model-written code without a sandbox, so the prototype asks before each run unless `--yes` is given.

## Related project

[Tapedeck](https://github.com/Sumire-no-kai/Tapedeck) is a planned local proxy for testing agent harnesses with injected faults, recorded runs and profiling. Wippen is one of the harnesses it will test. The projects plan to share a task set and its graders.

## License

[Apache License 2.0](LICENSE).
