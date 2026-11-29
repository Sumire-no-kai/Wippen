<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/wippen-mark-dark.svg">
    <img src="docs/brand/wippen-mark-light.svg" width="128" height="128" alt="Wippen logo: five piano keys forming a W, the middle one pressed">
  </picture>
</p>

<h1 align="center">Wippen</h1>

<p align="center"><strong>A terminal coding agent you can replay and evaluate, step by step.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/status-planning-E0A93B?style=flat-square" alt="Status: planning">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-121110?style=flat-square" alt="License: Apache 2.0"></a>
  <img src="https://img.shields.io/badge/language-Python-121110?style=flat-square&amp;logo=python&amp;logoColor=F3EEE2" alt="Written in Python">
  <img src="https://img.shields.io/badge/models-Anthropic%20%7C%20OpenAI--compatible-121110?style=flat-square" alt="Models: Anthropic and OpenAI-compatible">
  <a href="https://github.com/Sumire-no-kai/LLM-Applications-and-Agents"><img src="https://img.shields.io/badge/built%20with-study%20notes-8A857B?style=flat-square" alt="Built alongside study notes"></a>
</p>

<p align="center">
  <code>wippen</code> · said <em>WIP-en</em> · <a href="docs/plan.md">Plan (中文)</a> · <a href="docs/brand/">Brand</a>
</p>

---

> **Status: planning.** The only code so far is [`prototype/`](prototype/), a hand-written agent loop that Wippen will grow from. The features below are the plan, not what it does today.

## The name

A wippen is the lever assembly in a piano action that passes the motion of a key to the hammer. A harness plays the same part between a person and a model: the model proposes a tool call, and the harness turns it into execution that stays within its rules. The logo is five piano keys forming a W, with the middle key pressed.

## What it is meant to be

| | |
|---|---|
| **Replayable** | Built on an append-only event log, so a session can be resumed, replayed or forked from any step, and measured. |
| **Not tied to one vendor** | Adapts by protocol, Anthropic Messages and OpenAI-compatible, so a platform that offers either should work once its address and key are set. |
| **Safe by code** | Permission rules, hooks, a sandbox, and a minimal taint check that blocks outbound tools once untrusted content has entered the context. Not prompts. |
| **Evaluated** | A fixed task set run several times, reported as pass@1 and pass^k with tokens and cost, and tested under injected faults with [Tapedeck](https://github.com/Sumire-no-kai/Tapedeck). |
| **A full harness** | Agent loop, context management, tools and MCP, skills and subagents, multiple working directories, attachments, memory, tracing. |

Each part is added as it is studied in the notes repository [LLM-Applications-and-Agents](https://github.com/Sumire-no-kai/LLM-Applications-and-Agents), and compared with how existing harnesses such as Codex, Claude Code and OpenCode do it. Every finished note is tagged here (for example `harness-note-01`), so a note always points at the code it describes.

## Running the prototype

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # then add your ANTHROPIC_API_KEY
cd prototype
../.venv/bin/python agent.py "What is the average score in scores.csv?" --workdir workspace
```

`run_python` executes model-written code without a sandbox, so the prototype asks before each run unless `--yes` is given.

## Related project

[Tapedeck](https://github.com/Sumire-no-kai/Tapedeck) is a planned local proxy for testing agent harnesses with injected faults, recorded runs and profiling. Wippen is one of the harnesses it will test. The two share a task set and its graders but no code.

## License

[Apache License 2.0](LICENSE).
