<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Sumire-no-kai/Wippen/master/docs/brand/wippen-mark-dark.svg">
    <img src="https://raw.githubusercontent.com/Sumire-no-kai/Wippen/master/docs/brand/wippen-mark-light.svg" width="128" height="128" alt="Wippen logo: five piano keys forming a W, the middle one pressed">
  </picture>
</p>

<h1 align="center">Wippen</h1>

<p align="center"><strong>A terminal coding agent you can replay and evaluate, step by step.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/status-in%20development-E0A93B?style=flat-square" alt="Status: in development">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-121110?style=flat-square" alt="License: Apache 2.0"></a>
  <img src="https://img.shields.io/badge/language-Python-121110?style=flat-square&amp;logo=python&amp;logoColor=F3EEE2" alt="Written in Python">
</p>

<p align="center">
  <code>wippen</code> · said <em>WIP-en</em> · <a href="https://wippen.sumirenokai.com/">Website</a> · <a href="docs/plan.md">Plan</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/brand/">Brand</a> · <a href="CONTRIBUTING.md">Contributing</a>
</p>

---

## About Wippen

Wippen is an open-source coding agent for daily software development. It is written in Python and runs locally from the terminal. It sends the task and available tool definitions to a language model, runs the tools the model requests, and feeds their results back into the conversation. The project aims to make each step inspectable, so you can see what the agent tried, resume a session, replay a run, and measure what happened.

The core uses an append-only JSONL event log to record model and tool calls, tool results, stop reasons, token usage, and timings. It connects to model providers through separate adapters for Anthropic Messages, OpenAI Responses, compatible Chat Completions endpoints and Gemini Interactions. The planned evaluation runs Terminal-Bench 4.1 tasks and compares success, token use and cost with published runs of other harnesses on the same model.

**In development · Stage 4.** The reliability milestone, M4, was reached on 2026-12-18. With scripted models and injected faults, Wippen resumes after an interruption, stops retrying within its limits, and keeps a failed team member from affecting the rest of the work. [M4 evidence](docs/m4-acceptance.md) The safety milestone, M3, was reached on 2026-12-06. [M3 evidence](docs/m3-acceptance.md)

The `wippen` package runs tasks through four protocols. By default it asks before edits and shell commands. On macOS and Linux, approved commands run in a sandbox by default and reach the network only through approved destinations. It stores a unified conversation in a versioned event log. Anthropic Messages and OpenAI Responses also support native compaction. [Development plan](https://github.com/Sumire-no-kai/Wippen/blob/master/docs/plan.md#stages-and-milestones)

Wippen 0.1.0b7 also includes the following features.

- Personal rules, cross-project recall, approved memory inherited by children and confirmed background dreaming.
- Archive, restore and confirmed deletion of closed sessions and their derived logs.
- Resumable tool results, repeated-failure stops and bounded model retry delays. [Error recovery](docs/trying-wippen.md#recover-from-tool-failures)
- Typed draft recovery, file checkpoints and interactive `/rewind` and `/branch`.
- Steering and queueing while a reply runs on macOS and Linux terminals, a private session inbox, and background children with completion notices. [Session messaging](docs/messaging.md)
- Container-trusted one-shot runs and an installed Harbor agent for Terminal-Bench 4.1.

These changes are new in 0.1.0b7.

- Ctrl+C stops a reply while the model is still silent. In an interactive 0.1.0b6 session it took effect only when the next data arrived.
- The session picker filters as you type, previews the latest exchange and also opens on native Windows.
- `/rewind` and `/branch` preview file changes before you confirm, and `/usage` shows cost by activity. `/rewind` also restores the right version of a file that a background child wrote.
- A session stays usable after the model writes half a Unicode character.
- Alt+V attaches a clipboard image, as Ctrl+V does. Windows Terminal keeps Ctrl+V for its own text paste.
- With `--teams`, off by default, the lead agent tracks who owns each piece of work and hands it over with its evidence. [Task ownership and handoff](docs/stage-4-teams.md)

These changes are on `master` and will be in the next release.

- An interactive session says when PyPI has a newer version. It installs nothing by itself.
- Fixed: on macOS and Linux, 0.1.0b6 and 0.1.0b7 lose parts of a reply from the screen while it arrives. The session log has the whole text.
- A reply shows headings and `**bold**` in bold and indents code blocks. An empty line separates its text from the tool steps.
- Fixed: the results of tool calls that ran in parallel appear on the lines of their own steps.

[User guide](docs/trying-wippen.md) · [Benchmark runbook](bench/harbor/README.md)

## The name

A wippen is the lever assembly in a piano action that passes the motion of a key to the hammer. A harness plays the same part between a person and a model: the model proposes a tool call, and the harness turns it into execution that stays within its rules. The logo is five piano keys forming a W, with the middle key pressed.

## Install the PyPI beta

One command installs Wippen with uv and a managed Python 3.13, so Python does not need to be installed first.

**macOS, Linux and WSL**

```bash
curl -fsSL https://raw.githubusercontent.com/Sumire-no-kai/Wippen/v0.1.0b7/install.sh | sh
```

**Native Windows PowerShell**

```powershell
& ([scriptblock]::Create((Invoke-RestMethod 'https://raw.githubusercontent.com/Sumire-no-kai/Wippen/v0.1.0b7/install.ps1')))
```

Run `wippen` afterward. Open a new terminal first if the executable directory was just added to `PATH`. Run the same installer again to upgrade, or set `WIPPEN_VERSION` to install an exact version. Linux and WSL need the distribution's `bubblewrap` package for the confined shell. The scripts print its install command when it is missing.

`0.1.0b1` installed with pip cannot start on native Windows, so its own `wippen update` cannot run there either. Remove it with `python -m pip uninstall wippen`, then run the PowerShell installer.

To install manually in a Python 3.13 or newer virtual environment, use pip. With an existing uv installation, use `uv tool install --managed-python --python 3.13 wippen` instead. uv takes a pre-release only while no stable release exists. Native Windows needs `0.1.0b2` or later.

```bash
python -m pip install wippen
wippen --version
wippen
```

Wippen has only beta releases so far, so pip installs the newest beta. After the first stable release, `python -m pip install --pre wippen` selects a beta. To install one exact release, name its version, for example `wippen==0.1.0b1`.

On first launch, Wippen opens a separate API settings screen. Choose the company that
issued your key and paste the key into the hidden field. Wippen then asks the provider's
official endpoint which models the key can use. This checks the key before anything is
saved. A key left blank is checked only if Wippen saved it; a key from the environment is
never sent for the check, because it may belong to a custom endpoint. Choose one of the listed models; the suggested one comes first. The list shows only
models whose context limit Wippen knows, and says how many it left out. Press Esc to
cancel; on first launch this exits Wippen. During a conversation, open the same screen
with `/settings` in the status bar. `wippen setup` opens it directly from the shell. Use
either entry point to add another provider, replace a key or change the model, and choose
whether to set a new default.

Wippen saves keys in macOS Keychain, Windows Credential Manager, or Linux Secret Service.
If the system store is unavailable, the in-app settings can use the key until Wippen exits. An environment key
takes precedence. Saved keys are sent only to each provider's official API endpoint, so a
custom base URL needs its key in the environment. After you save, Wippen can open a new
conversation with the provider and model you chose. The earlier session keeps its original
provider and model. [Provider key names](https://github.com/Sumire-no-kai/Wippen/blob/master/docs/trying-wippen.md#what-you-need)

Run `wippen update` to upgrade an installation made by the Wippen scripts or by pip. A pip installation outside a virtual environment is updated in that shared Python, which can also change Wippen's dependencies, such as `anthropic` and `openai`, for other programs that use it. On native Windows the update waits for Wippen to exit before replacing its launcher and saves the result to `update.log` in Wippen's state directory. An exact version chosen with `WIPPEN_VERSION` stays pinned until you rerun the installer without it. For pipx, manual uv installs and source checkouts, the command reports the applicable update method. To pass a literal task named
`setup` or `update`, use `wippen -- setup` or `wippen -- update`.

After 0.1.0b7, an interactive session at a terminal also shows when a newer version is available. At most once a day it requests PyPI's public page for `wippen` in the background and shows the result from the next start on. The request says nothing about you, your project or your installed version. One-shot runs, source checkouts and pinned installations never check. Set `"update_check": false` in your user configuration to turn it off.

On macOS, Linux and WSL, approved shell commands use confinement by default. Native Windows uses PowerShell with your account's permissions and gives child agents no shell tool. Wippen describes the available backend at startup. See the [shell qualification](docs/stage-3-shell-qualification.md) for the tested platforms and known limits.

## Running the offline CLI

To use Wippen every day in your own repositories, start with [Trying Wippen](https://github.com/Sumire-no-kai/Wippen/blob/master/docs/trying-wippen.md).

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/wippen --fake "Read scores.csv"
.venv/bin/python -m unittest discover -s tests
```

The smoke test returns a fixed JSON answer. An editable checkout loads its root
`.env` if present and gives existing environment variables precedence.

## Running a read-only task

Set `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in the environment or in the checkout's `.env`, then run the corresponding command:

```bash
.venv/bin/wippen --provider anthropic --workdir prototype/workspace \
  "Read scores.csv with read_file and report the average score."
.venv/bin/wippen --provider openai --workdir prototype/workspace \
  "Read scores.csv with read_file and report the average score."
```

The CLI streams text to stderr and writes one final JSON object to stdout.
If an attachment fails validation before a one-shot session starts, the command exits with status 1. The final JSON has `stop_reason: "input_refused"` and both `session_id` and `event_log` are `null`.
The result includes the stop reason and log path. Use `--log-dir` to select
where the JSONL records are saved. They include the prompt and text
read from files. Use `--base-url`, `ANTHROPIC_BASE_URL`, or `OPENAI_BASE_URL` to select an endpoint
and `--max-turns` or `--token-budget` to bound the run; by default neither is
set. The token budget is checked after each response, so the last call can
exceed it.

Before generation with Anthropic Messages or OpenAI Responses, Wippen asks the provider to count the prepared input.
`--max-output-tokens` can reduce the model's default output allowance. Wippen
uses the catalog cap when it fits and reserves a smaller allowance for a
reduced context window or a model with no usable published cap. `--context-window`
can lower a known model's window or specify it for a custom model. The
`context.checked` event records the decision and timing. Proxies need to
forward the corresponding token-count endpoint. A large `read_file` result
includes an offset for the next page, measured in decoded characters.
The workspace's `AGENTS.md` must fit within 10,000 characters to load in full.
Repeat `--add-dir /path/to/directory` to grant file access to additional
directories. Relative paths still start at `--workdir`. Use absolute paths to
select files in an additional directory. Use `--load-dir-config` to load their
`AGENTS.md`, project configuration, skills, and commands at session startup.
Use `--yes` to explicitly authorize registered tools with side effects in a
non-interactive run. Tool approvals are recorded in the event log.

### Running a task with edits

```bash
.venv/bin/wippen --provider anthropic --workdir /path/to/project --yes \
  "Find the tests for the selected module, make the requested edit, and run its tests."
```

The built-ins can search by glob or regular expression, read a file by line
range, replace a unique match in a recently read file, and write a whole file
atomically. Search follows nested `.gitignore` files and excludes Git metadata
and private environment files. The final JSON includes the session's `todos`.

In a task, use `@path/to/file.py`, `@"a file with spaces.txt"`, or
`@path/to/file.py#20-45` to supply workspace text. Directories contribute a
one-level listing. UTF-8 files up to 256 KB are included. Larger and media
files remain path references.

On macOS and Linux, an approved shell command runs in a sandbox by default.
It writes only to granted directories and reaches the network only through
approved destinations. On native Windows, approved commands run with the
current user's permissions. Commands have a timeout and their output is bounded,
and provider API key environment variables are removed from the child
environment.

Automatic compaction starts at 90% of usable input by default. Use
`--compact-at 50000` for an absolute threshold or
`--compact-after-turn 1 --max-turns 3` after the first tool batch of an input.
Wippen estimates input growth and calls the provider's counter near the limit.
Anthropic also
supports `--clear-old-at 50000` for server-side tool-result clearing.
Automatic prefix caching is on by default on Anthropic's own endpoint; use
`--no-anthropic-prompt-cache` to turn it off, or `--anthropic-prompt-cache`
to turn it on for another Messages endpoint. OpenAI uses its
automatic cache and its native compaction window to retire older history.

Wippen pins earlier user input during compaction, reserves space for the
first request, and keeps a bounded archive of tool output in private state.
The model can use `recall` to find exact details in the current session
or saved sessions across projects. Interactive `/rules` commands manage
personal instructions and enforced permission restrictions. `/memory`
reviews candidates before they can load in a new session. Read and write
scopes are independently configurable. [Memory and session controls](docs/trying-wippen.md#review-saved-memory)
These layers are designed to keep more of a long session recoverable. The
planned paid comparison measures what the model can still answer after
compaction and the tokens used. Task success needs a separate coding
evaluation.
[Context management](docs/context-management.md) · [User guide](docs/trying-wippen.md)

### Gemini Interactions

Set `GEMINI_API_KEY` and run the native Gemini Developer API in stateless mode:

```bash
.venv/bin/wippen --provider gemini --workdir prototype/workspace \
  "Use read_file to read scores.csv and report the average."
```

The default model is `gemini-3.8-flash`, with a documented input limit of 1,048,576 tokens and an output limit of 65,536. To use a proxy, give its API root, including the version path, with `--base-url`. Every generation sends the full local history with `store: false`. Wippen supports text and tool exchanges and keeps the provider's thought signatures for resume. The endpoint enforces its context limit. Model limits checked on 2026-12-01. [Gemini model reference](https://aistudio.google.com/docs/models/gemini-3.8-flash)

### Chat Completions endpoints

Set `DEEPSEEK_API_KEY` for `--preset deepseek` or `MOONSHOT_API_KEY` for
`--preset kimi`. For another compatible endpoint, use
`--provider chat-completions --base-url URL` with `WIPPEN_CHAT_API_KEY`.
Pass the model ID and context window for the selected endpoint. For example,
set `DEEPSEEK_MODEL` and `DEEPSEEK_CONTEXT_WINDOW` in your shell and run:

```bash
.venv/bin/wippen --preset deepseek --model "$DEEPSEEK_MODEL" \
  --context-window "$DEEPSEEK_CONTEXT_WINDOW" --workdir prototype/workspace \
  "Read scores.csv with read_file and report the average score."
```

This adapter estimates input size locally. Compatible endpoints need streaming function calls,
streamed token usage, and `tool_choice: "none"`. Wippen stops before dispatching
tools if the response cannot be accounted against the token budget. Anthropic
Messages and OpenAI Responses have native compaction. Other adapters use the
same model to write a summary when compaction is needed.

The log breaks down each turn into model, tool, context API, and local harness time.
Context API time includes counting, recounting, and standalone compaction.
Model time is elapsed time at the client excluding terminal writes. Time to first output
measures the first text, reasoning, or tool output observed in the stream.

The model IDs and streaming behavior were checked against the official docs on 2026-11-30.
[Anthropic model list](https://platform.claude.com/docs/en/models/overview) ·
[Anthropic streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) ·
[OpenAI model](https://developers.openai.com/api/docs/models/gpt-6.2-sol) ·
[OpenAI Responses reasoning](https://developers.openai.com/api/docs/guides/reasoning)

[Core code walkthrough and context measurements](https://github.com/Sumire-no-kai/Wippen/blob/master/docs/core-walkthrough.md) ·
[Unified messages and event log](https://github.com/Sumire-no-kai/Wippen/blob/master/docs/session-format.md)

## Running an interactive session

Start `wippen` without a task to open a line-based session in the terminal:

```bash
.venv/bin/wippen --provider anthropic --workdir prototype/workspace
```

Each message continues the same conversation and event log. Replies, tool
calls and per-reply timings print into the terminal's scrollback; only the
input line and the status line below it are redrawn. Press Enter to send,
Esc then Enter or Ctrl+J for a new line, Ctrl+C to stop the current turn,
and Ctrl+C twice, Ctrl+D or `/exit` (also `/quit` or `/q`) to quit. `/help`
lists the commands. Turn, token and USD limits are unset by default.
`--max-turns` applies to each run. Starting in 0.1.0b6, a task shares any
`--token-budget` or `--max-cost` limit with its children, corrections and
automatic replies. A new prompt at idle or a separate task queued with Tab
starts a fresh allowance. See [task budgets](docs/messaging.md#when-does-a-task-get-a-new-budget).

The session has the same tools as a one-shot run: reading, searching,
editing and writing files, running commands, a todo list, read and write child
sessions, skills and allowed MCP servers. Edits, writes and commands ask
before they run, unless you pass `--yes`. Type `@` to complete a workspace
path and include that file in the message, `/add-dir PATH` to give the model
another directory, `/todo` to see the model's task list, and `/compact` to
summarize the conversation so far. Custom commands
from your command directories appear as slash commands.

To pick up where you left off, `--continue` opens the latest session for the
same directory and model, `--resume` lists earlier sessions to choose from, and
`/resume` switches sessions from inside the REPL. Use `/rename NAME` to give
the current session a name in the list and `/resume -` to return to the
previous session. Wippen rebuilds the conversation from the session's event
log and appends new events to the same log. Use `/rewind` to restore the
conversation or recorded file changes, and `/branch` to start a session
from before a selected input. [Drafts and restore points](docs/trying-wippen.md#drafts-and-restore-points)

## Layered configuration

Wippen applies explicit flags, project settings, user settings, and built-in defaults in that order. Put user settings in `$XDG_CONFIG_HOME/wippen/config.json` (default `~/.config/wippen/config.json`) and project settings in `.wippen/config.json` under the selected `--workdir`. For example:

```json
{
  "provider": "anthropic",
  "max_turns": 6,
  "token_budget": 20000,
  "skill_dirs": ["skills"],
  "command_dirs": ["commands"],
  "mcp_servers": {
    "local-docs": {"transport": "streamable-http", "url": "http://localhost:8000/mcp"}
  }
}
```

The scalar keys are `provider` or `preset`, `model`, `base_url`, `max_turns`, `token_budget`, `child_max_turns`, `child_token_budget`, `child_timeout`, `child_depth`, `child_concurrency`, `max_cost`, `model_catalog_refresh`, `max_output_tokens`, `context_window`, `compact_after_turn`, `compact_at`, `clear_old_at`, and `anthropic_prompt_cache`. Set `child_depth` and `child_concurrency` in user settings, not project settings. The [user guide](docs/trying-wippen.md) covers permission, sandbox, network, hook and memory settings. An MCP entry uses either `transport: "stdio"` with `command` and optional `args`, or `transport: "streamable-http"` with `url`. Repeating `--mcp-server NAME=JSON` overrides named entries. The highest layer that supplies a directory list replaces that list. File-relative directory paths start at the directory containing `config.json`. CLI overrides `--skill-dir` and `--command-dir` are relative to `--workdir`. Omitted lists use `skills` and `commands` under both the user and project configuration directories. The project settings file and project-defined extension directories must resolve inside the selected workspace.

With `--load-dir-config`, settings and named MCP definitions from added directories override user settings in `--add-dir` order. The primary project and explicit CLI flags have higher precedence. Each added directory contributes its own skill and command folders before those of the primary project. An explicit CLI directory list replaces discovery for that extension type. Project configuration and discovery folders resolve within the project directory that supplied them.

Use `workspace_dirs` to add file-access directories relative to the configuration file. A project-declared folder requires per-invocation consent through `--allow-project-folder PATH` or the interactive prompt. Missing directories are skipped with a warning.

Give each project MCP server startup consent for the current run with `--allow-project-mcp NAME`. Project-provided API endpoints are announced on stderr. If the project endpoint changes the API origin, pass `--allow-project-base-url` after reviewing it or supply an explicit `--base-url`. A user-level base URL applies to its configured provider or preset. If the user settings omit that choice, select it explicitly on the command line to use the user-level URL. Put API keys in the environment, the development checkout's `.env`, or the saved settings from `wippen setup` and `/settings`. Saved keys apply only to the provider's official endpoint. The event log records the effective run options and redacts endpoint paths, queries, and MCP command arguments.

Wippen discovers the tools of eligible MCP servers before the first model request. Tool names use the server namespace, such as `mcp__local-docs__lookup`. Every MCP tool call requires `--yes` in non-interactive mode, independently of startup consent. A failed server does not prevent built-in tools and other servers from running. Use stdio servers you trust because they run as local processes. Server results can carry text and images. Images follow the selected endpoint’s tool-result capabilities and input limits.

## Skills and custom commands

Place a skill in `skills/<name>/SKILL.md` under a configuration directory. Provide `name` and `description` in YAML frontmatter. The model sees those fields at startup and can call `use_skill` for the instructions, then use `read_file` with `skill:<name>/<path>` for related files.

Place a command such as `review.md` in a `commands` directory. `wippen '/review notes.md' --provider anthropic` sends that template with `$ARGUMENTS` replaced by `notes.md`. Command parameters are plain text.

When the same name is found in multiple enabled directories, the later directory wins. The default order puts the primary project's extensions last. Use user configuration or explicit directory flags for folders outside a project.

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

[Apache License 2.0](https://github.com/Sumire-no-kai/Wippen/blob/master/LICENSE).
