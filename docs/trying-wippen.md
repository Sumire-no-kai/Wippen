# Trying Wippen

This guide takes you from a fresh checkout to using Wippen every day in your own repositories. It covers 0.1.0b8. The [README](../README.md) explains each option in more detail.

## What you need

- Python 3.13 or newer. The macOS sandbox uses `os.waitid`, which CPython exposes on macOS from 3.13.
- macOS, Linux (including WSL), or native Windows. Native Windows needs `0.1.0b2` or later; `0.1.0b1` runs on Windows only inside WSL. Windows Terminal is recommended: with a Chinese font, the legacy console draws some symbols wider than their space.
- An API key for one of the supported services: Anthropic, OpenAI, Google Gemini, DeepSeek, Kimi (Moonshot), or another Chat Completions endpoint.

Windows uses `%APPDATA%\wippen` for user configuration and `%LOCALAPPDATA%\wippen` for logs and caches. Saved provider keys use Windows Credential Manager. macOS and Linux retain their XDG locations. An explicit absolute XDG directory or `--log-dir` can override the applicable default.

On native Windows, approved shell commands use Windows PowerShell with the signed-in user's permissions. The CLI announces this at startup, including when `shell_sandbox` is set. Native Windows has no shell sandbox or managed shell network broker, and child agents have no shell tool. Run inside WSL to use the Linux sandbox.

## Install

Install Wippen from a checkout into its own virtual environment:

```bash
git clone https://github.com/Sumire-no-kai/Wippen.git
cd Wippen
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/wippen --fake "hello"
```

The last command runs the offline smoke test and prints a fixed JSON answer. You can run the same CLI through the interpreter with `.venv/bin/python -m wippen --fake "hello"`. Install with `-e '.[test]'` instead if you also want to run the tests.

Put API keys in a `.env` file at the root of the Wippen checkout (copy `.env.example`), or export them in your shell. A variable already set in the environment wins over `.env`. Wippen reads `.env` only when it runs from an editable checkout like this one. You can instead save a key with `wippen setup`, or with `/settings` inside Wippen. Wippen saves it in macOS Keychain, Windows Credential Manager, or Linux Secret Service. It sends the saved key only to the provider's official endpoint. An environment variable wins over a saved key.

| Service | Select it with | Key variable |
|---|---|---|
| Anthropic Messages | `--provider anthropic` | `ANTHROPIC_API_KEY` |
| OpenAI Responses | `--provider openai` | `OPENAI_API_KEY` |
| Gemini Interactions | `--provider gemini` | `GEMINI_API_KEY` |
| DeepSeek | `--preset deepseek` | `DEEPSEEK_API_KEY` |
| Kimi | `--preset kimi` | `MOONSHOT_API_KEY` |
| Other Chat Completions endpoint | `--provider chat-completions --base-url URL` | `WIPPEN_CHAT_API_KEY` |

To run Wippen from any directory, add an alias to your shell profile. The examples below assume it.

```bash
alias wippen="$HOME/path/to/Wippen/.venv/bin/wippen"
```

## Start a session in another repository

```bash
wippen --provider anthropic --workdir ~/code/my-project
```

Without `--workdir`, Wippen works in the current directory. The default model is `claude-haiku-5-5` for `anthropic`, `gpt-6.2-sol` for `openai` and `gemini-3.8-flash` for `gemini`. Wippen uses the catalog's context and output limits. Provide `--context-window` for a model the catalog and offline table do not cover.

If the directory has an `AGENTS.md`, Wippen adds it to the system prompt. It must be at most 10,000 characters, or Wippen refuses to start. Wippen does not read other instruction files such as `CLAUDE.md`.

Gemini Interactions uses the full local history for each request. Its stateless mode has no native compaction.

A Chat Completions preset needs the model ID. `--provider chat-completions` needs `--base-url` as well. For a custom origin, specify its context window.

```bash
wippen --preset deepseek --model "$DEEPSEEK_MODEL" \
  --context-window "$DEEPSEEK_CONTEXT_WINDOW" --workdir ~/code/my-project
```

To run one task without opening a session, give it as the last argument, for example `wippen --provider anthropic "Explain src/cli.py"`. Text streams to stderr, and one JSON object with the answer, the stop reason and the log path goes to stdout. A one-shot run refuses edits, writes, commands and MCP calls unless you pass `--yes`.

### Continue later

```bash
wippen --provider anthropic --workdir ~/code/my-project --continue
wippen --provider anthropic --workdir ~/code/my-project --resume
wippen --provider anthropic --workdir ~/code/my-project --resume 3f2a
```

`--continue` opens the latest session for the same directory, protocol and model. `--resume` lists up to ten earlier sessions for the current directory, with each session's name, age, number of messages, cost and Git branch, and marks a session whose process stopped without closing it as interrupted. Sessions there that need another provider, preset or model are listed dimmed with the reason, and cannot be chosen. `--resume ID` finds the ID across directories in the selected log store and starts in the saved directory. Inside a session, `/resume` stays in the current directory. Wippen rebuilds the conversation from the log and keeps writing to that log. One-shot runs can be continued too.

In a terminal, type to filter all matches by name, first message or branch. Use ↑ and ↓ to move, Ctrl+P to toggle a preview of the latest exchange and Enter to open the selection. Enter on an untouched prompt cancels. Type a number to select a row, or prefix a numeric search with `/`. Ctrl+G switches between active and archived sessions. Selecting an archived row restores it before resuming. With piped input, enter a listed number as before.

An explicit ID restores its saved directory, provider, preset and model unless you supply an explicit route or model that differs, which produces an error. A matching prefix in the current directory wins if it identifies one session there. Resume restores the recorded system prompt and tool definitions. Use the original endpoint and log directory. At startup a refused resume opens a new session. A session that another Wippen process has open is not listed.

### Recover from tool failures

When Wippen stopped before an external tool returned, or an MCP request
timed out, lost its connection or failed in transport after it was sent, the
service may already have committed the action. The tool result says the
outcome is unknown. Use a read-only lookup with the original operation ID
when the service provides one. If the lookup cannot establish the result,
treat the outcome as unknown.

Wippen never sends such an MCP call again unattended. In the same session,
also after resume, a call with the same tool and arguments needs your
approval for that one call, even with `--yes`, an allow rule or
container-trusted mode. Where nobody can approve, as in a one-shot run, the
call is refused with an error that suggests a lookup. Wippen keeps no MCP
read-only annotations, so this applies to every MCP tool.

After three consecutive failures of the same tool name and arguments within
one message, Wippen stops or asks. A failure is a tool error: an unknown
tool, invalid arguments, a missing file, an error the tool raised or an MCP
server reported, a command timeout or a command that could not start. An
automatic refusal counts too: by a permission rule, by a hook, or because
no one could approve the call. Your own denial at a prompt does not count. A
shell command that exits with a nonzero status returns an ordinary result,
so polling with `curl` or `test -f` is never stopped. Any result that is not
a failure ends the count.

The interactive session asks below the results, showing the call with its
arguments and the last error, or who refused it. Stop is the default: Enter,
Esc and Ctrl+C stop and keep the partial reply. Continue starts a fresh count
for that message. A one-shot run keeps its results and exits with
`repeated_tool_failure` and status 1. A child session never asks, also inside
an interactive session: it ends with `repeated_tool_failure`, which its
parent receives as the child's tool error. Resuming uses the recorded tool
results and keeps the previous decision in the log.

Transient model failures before output can retry with bounded random delays.
A reply cut off while the model is still reasoning or writing a tool call is
retried once, unless a token or USD limit is set.
The wait respects the provider's `Retry-After`. The log records the elapsed wait.
[Session format](session-format.md#v1-events)

## What the model can do, and what asks first

| Tool | What it does | Asks first |
|---|---|---|
| `read_file` | Reads a file in pages of 10,000 characters, or a range of lines | No |
| `search_files` | Finds paths by glob or lines by regular expression, skipping ignored files and `.git`. Regex scans report limits and skipped oversized lines | No |
| `edit_file` | Replaces one match in a UTF-8 file up to 16 MiB while treating line endings as equivalent and preserving the BOM and macOS extended attributes | Yes |
| `write_file` | Creates or replaces a whole file. On macOS, the tool reports when the previous file's extended attributes cannot be read and copied | Yes |
| `run_command` | Runs a shell command, with a 30 s timeout by default and at most 120 s | Yes |
| `update_todos` | Keeps the session's task list | No |
| `run_subagent` | Delegates with requested read or write access. Write-capable children may request file edits and confined offline commands through the primary session | Approval applies to each child edit |
| `use_skill` | Loads a skill's instructions; present only when skills exist | No |
| `mcp__<server>__<tool>` | Calls a tool of an MCP server | Yes |
| `ask_user` | Asks up to three questions, each with two to six choices and a free-form answer | No |

Questions appear one at a time. Submit each answer before moving to the next. As at an approval prompt, text typed before the questions appear is discarded, and Escape or Ctrl+C stops the turn. The answers you already submitted reach the model with your next message, and the remaining questions are listed as unanswered. Multiple-choice selections become an answer only when you submit that question.

The table describes default mode. File tools can write under `--workdir`. Adding a folder with `--add-dir PATH`, `/add-dir PATH` or configuration grants read-only access. Use `--add-write-dir PATH` when you intend to edit a second checkout. Where additional folders overlap, the read-only restriction wins. A read-only folder that contains `--workdir` leaves `--workdir` writable. A resumed session retains its recorded history and requires a current write grant for an additional directory.

File tools protect credential paths from reading and writing, including when a parent folder is a symlink. On macOS, Linux and WSL these are the standard locations under `$HOME` and, if Wippen runs with `HOME` set elsewhere, under your account's home directory from the password database as well. The shell sandbox masks the same list. File tools do not write inside `.git`, and they also protect Wippen configuration and session state, Git hooks, configuration and the files that select a linked worktree's administrative directory from writes.

In a session, a tool that asks first shows what it is about to do and waits for one key:

```text
    ? Run a shell command?
      pytest -q
      runs in the sandbox, with separate approval for outbound HTTP(S)
      Text typed before this prompt was discarded.
      y allow once · s allow for this session · n deny · esc stop the turn
```

Wait until the choices appear before pressing an approval key. The prompt clears both decoded type-ahead and unread terminal input at the boundary. The referenced terminal input implementation also drains both sources before accepting protected input and checks for partial control sequences. [Pinned implementation](https://github.com/openai/codex/blob/258e04a50ad3a60f37d3c300fc12dc1a87256842/codex-rs/tui/src/tui/input_boundary.rs#L28-L67)

- `y` runs this call.
- `s` allows the same tool for the rest of the session in the current workspace scope. For `edit_file` and `write_file` the grant covers that file, whatever the new contents. Other tools need the same canonical arguments, so the same command in another working directory asks again. After `/new` or a successful `/resume`, Wippen asks again, even when returning to a session you used earlier.
- `n` denies it. You can type a reason for the model or press Enter to leave it blank. Wippen includes the reason in the tool error and the session log.
- `esc` or Ctrl+C stops the turn before the call runs.

`--yes` approves ordinary requests in interactive and one-shot runs. It cannot override a path boundary or a deny rule. Without an eligible approval a one-shot call returns an error to the model.

Approved commands use Seatbelt on macOS and bubblewrap on Linux by default. Set `"shell_sandbox": false` in your **user** configuration to use your account's shell permissions. `offline_shell` is a deprecated alias. An explicit `shell_sandbox` setting takes precedence. Project configuration cannot change the setting. It applies to `run_command` and local stdio MCP servers. Tools still ask according to the current permission policy. Wippen checks the backend at startup, including when the primary agent uses the host shell. An unavailable backend removes the shell tool from child agents and produces one startup notice. A primary agent still configured to use confinement receives a short error when it requests the shell. A registered linked checkout automatically gets its own Git administration directory and the common directory for commits. Its hooks and configuration remain protected. Commands get no standard input. For output longer than 10,000 bytes, Wippen keeps up to the first and last 5,000 bytes at UTF-8 character boundaries and reports the number of omitted bytes. The host shell filters environment variables ending in `API_KEY` or `API_TOKEN`. The confined environment starts with only `HOME`, `PATH`, `LANG`, `TMPDIR` and `XDG_CACHE_HOME`. Temporary and cache files use a fresh private directory per invocation.

In an interactive confined shell, HTTP and HTTPS clients also get a local proxy. For an eligible new destination, Wippen shows the working directory and exact host and port. You can deny, allow for this invocation, or remember that destination for the current session and workspace scope. Resuming asks again. Wippen pauses the command's timeout while the approval prompt is open. A client can still end its own connection. An answer after that point cannot restart the command. Ordinary `--yes` does not grant outbound access. For one-shot confined shells, set `"network_allow": ["pypi.org:443", "127.0.0.1:8000"]` in user configuration to approve exact destinations in advance. These entries also apply to interactive commands. An exact `localhost:PORT` or `service.localhost:PORT` entry allows only loopback addresses on that port. Other private addresses require their own literal entry (bracket an IPv6 address). A project can propose a list using the same key. An interactive session asks before using that list and remembers consent outside the project. A changed list requires fresh consent. In one-shot runs, only user entries and previously approved project lists can grant access. An HTTPS approval covers all traffic to that host and port while the connection is permitted. Choose HTTPS URLs for Git remotes used with confinement. SSH and other direct transports remain unavailable. Once per session, after a failed confined command that ran Git or an SSH client, or whose output shows a failed host lookup, a refused connection or an SSH or `git://` remote, Wippen adds a reminder of this to the result.

On Linux, a protected name that is missing under a writable grant can appear on the host as an empty file during a command. Tools that list the directory can see it. Cleanup waits until the last sandbox using that location exits and preserves files changed or replaced by the user. The command edits the live checkout, so the IDE sees changes immediately. A missing `commondir` in a writable Git administration directory receives a one-byte `.` placeholder. While the command runs, host `git rev-parse --git-common-dir` at the repository root prints an absolute path in place of `.git`. Likewise, `git config --show-origin` displays the local configuration's absolute path. The usual output returns after cleanup. An existing linked-worktree pointer retains its original contents. [Git qualification](stage-3-shell-qualification.md)

Before a Streamable HTTP MCP server can discover tools, approve its exact origin in the interactive prompt or on the command line, for example `wippen --allow-remote-mcp https://mcp.example.com:443`. The option is repeatable and accepts a scheme, hostname and port. Project-provided servers also require `--allow-project-mcp NAME`. Interactive origin approvals expire on `/new` and `/resume`. One-shot runs need the explicit command-line flag. An explicitly approved numeric address can name a private service. An approved `localhost` or `.localhost` name permits only loopback addresses. Other hostnames do not grant access to their private DNS answers. Wippen reuses an approved route for the active remote server and lets its event stream stay open. It closes that route and its connections before discovering a replacement after a workspace scope change. A remote service's own filesystem and outbound actions are governed by that service.

Remote MCP follows redirects permitted by its protocol only within the exact approved scheme, host and port. It accepts up to 32 MiB in a non-streaming response. Wippen requests identity encoding so that compressed bodies cannot expand before the limit is applied. The MCP SDK bounds individual server-sent events separately. Use smaller results or pagination when a response reaches the limit.

Use the host shell for commits and other writes inside a submodule. Both backends keep the common Git directory's `modules` subtree read-only, including slots for submodules that have yet to be initialized.

Linux discovers env files and existing nested Git controls under writable roots when each command starts. A confined shell can read an env file under a read-only reference root. Wippen's file tools still refuse env filenames, and the shell masks configured private paths and standard credential locations across all roots. After a confined Linux command ends, Wippen compares Git entry names with the launch snapshot and moves each new `.git` directory, gitfile or symlink to a unique sibling name. This covers ordinary exit, failure, timeout and cancellation. Without this check, a routine host `git status` in the main checkout can inspect the nested repository and run its configuration. An IDE can still discover a repository and invoke Git while the command is running. macOS refuses new `.git` names outside private temporary storage.

A host process that creates a repository under the same writable roots during the command can also see its `.git` moved. If you recognize and trust the repository, rename the reported entry back to `.git` in its original directory after the command ends. Restore it only if that name is vacant. If Wippen reports that a path could not be checked or moved, inspect it before running host Git in the workspace.

On macOS a child started with `posix_spawn` and `setsid=True` can continue running after the tool returns. It retains the Seatbelt restrictions and can still write in the granted workspace. Command completion therefore does not guarantee that every macOS descendant has exited.

### Container-trusted benchmark runs

Use `wippen --container-trusted "task"` or set `WIPPEN_CONTAINER_TRUSTED=1` only in a dedicated benchmark container. Wippen verifies a supported Linux runtime marker at startup. The container supplies shell and network isolation. Wippen grants tool requests automatically, including requests that ordinarily need human approval every time. Those grants and startup mode appear in the event and audit records.

Wippen still applies explicit deny rules, hook vetoes and its built-in file, configuration and state boundaries. A tool that needs an answer from the user returns an actionable error. Interactive sessions refuse this mode. Keep credentials and host mounts outside the container's task scope. [Runtime evidence](container-trusted.md) · [Harbor runbook](../bench/harbor/README.md)

## Everyday commands and keys

| Input | Effect |
|---|---|
| Enter | Send the message |
| Esc then Enter, or Ctrl+J | New line |
| `/` | Shows matching commands as you type; Tab moves through them |
| `@path` | Completes a workspace path and includes that file in the message |
| Ctrl+C | Stops the current turn; at the prompt, clears the line |
| Ctrl+C twice within a second at the prompt, Ctrl+D on an empty line, or `/exit` (also `/quit` or `/q`) | Quit. While a reply is running on an interactive macOS or Linux terminal, Ctrl+D on an empty line stops the reply instead. |
| `/help` | List commands and keys |
| `/new` | Start a new session with an empty conversation and a new log |
| `/resume [ID]` | Switch to an earlier session for this directory and model |
| `/resume -` | Return to the session you were in before the last `/resume` or `/new` |
| `/rename NAME` | Name this session in the resume list. Until then the first message labels it |
| `/rewind` | Restore the conversation, recorded file changes, or both to before an input |
| `/branch` | Start a new session from before an input |
| `/compact` | Summarize the conversation so far to free context |
| `/add-dir PATH` | Add a read-only directory to the session |
| `/todo` | Show the model's task list |
| `/tasks` | Show the input revision and pending messages, and the team tasks of a `--teams` session. At the idle prompt, `/tasks discard N` drops pending message N. |
| Enter while running | On an interactive macOS or Linux terminal, steer before the next model request. If the answer is already complete, the correction starts the next reply, before queued input and while unsent text stays in the editor. |
| Tab while running | On an interactive macOS or Linux terminal, send the text as a separate input after this answer. Running input is literal, so `@` references are neither completed nor expanded; Tab right after an unfinished one queues nothing and says so. While idle, Tab still completes. |
| `/rules` | List active personal rules and their remaining instruction space |
| `/usage` | Session tokens, cost by activity (including unpriced work), context use, the last reply's timings and the log path |
| `/<name> text` | Run a custom command |

`@` accepts `@src/app.py`, `@"notes with spaces.md"` and `@src/app.py#20-45` for a line range. A UTF-8 text file up to 256 KB is included in full, and a directory adds a one-level listing. Larger text files are passed by path only. PNG, JPEG, GIF, WebP and PDF references attach the file instead.

In the REPL, paste or drop a supported path from the workspace, or enter the path on its own. Add paths outside the primary workspace with `/add-dir` first. Press Ctrl+V or Alt+V to attach a clipboard image when the clipboard backend supports images. Windows Terminal keeps Ctrl+V for its own text paste by default, so use Alt+V there. On macOS, `/screenshot` starts the system's area or window selection. The status line shows the number attached. Add text or press Enter to send just the attachments. Ctrl+C clears a pending draft and its attachments.

Wippen checks the 20 MB per-attachment limit and applies known image limits during intake. Providers still validate PDF limits and the full request size. Both one-shot and REPL intake resize and recompress new still images when needed. These keys have no effect when the clipboard contains no image. Resize oversized animated images yourself to preserve their frames. If the provider rejects the first request and cannot identify the attachment, the REPL asks whether to return the input to the editor.

On a one-shot task, repeat `--image PATH` to send images in the given order. Paths resolve relative to `--workdir` and must be inside the workspace or an added directory. Use an `@` reference for PDFs. A failed `--image` prints the normal JSON result with `input_refused` and exits with status 1. The CLI saves the resized bytes it actually sends.

`/add-dir` takes a path relative to `--workdir` and keeps the directory in the current session. `/new` resets access to the startup folders, and a resumed session restores its own grants. `/add-dir` gives file access. To opt into another directory's instructions and configuration at startup, use `--add-dir PATH --load-dir-config`.

Use `workspace_dirs` in user or project configuration for fixed file-access folders, with relative paths resolved against the configuration file's directory. Project folders require terminal consent or `--allow-project-folder PATH` on the command line. The approval applies to the current invocation. Relative command-line paths resolve from the invocation directory, as with `--add-dir`. Missing configured folders are skipped with a warning.

The status line under the input shows the model, the context use (`ctx`), the session's total tokens, the last reply's duration and the todo progress. The duration and the timings that close each reply leave out time spent waiting for you to approve a tool call or answer the model's questions; that wait is shown on its own after them, as `waiting for you`. `ctx` appears once the provider has counted the input, which Chat Completions does not do.

A session at a terminal shows the headings and `**bold**` text of a reply in bold, without their marks, and indents fenced code under the name of its language. Lists, tables, links and inline code appear as the model wrote them. The session log and the output of a one-shot task keep the original text.

By default a task has no turn or token limit: the model works until it answers, you press Ctrl+C, or the context window runs out (automatic compaction helps with the last). `--max-turns` bounds each run. `--token-budget` and `--max-cost` bound a task, which its corrections, agent mail and automatic replies share; a prompt sent at idle or an item queued with Tab starts a new task. The matching configuration keys do the same. With a turn limit, the last turn has tools switched off and the model answers with what it has.

Read-only children also have no extra turn, token or session deadline by default. Configure them with `--child-max-turns`, `--child-token-budget` or `--child-timeout` (seconds), or the matching underscore-separated configuration keys. The remaining child time also caps provider HTTP socket operations, including when no response has arrived. Children always share a bounded parent's available token allowance.

## Drafts and restore points

When Wippen withdraws a rejected input, it puts your typed text back in the editor and keeps explicitly staged attachments. Sending it again rereads `@path` and uses the current custom command template. The draft survives reopening the session. If an older log has no recorded typed text, the editor stays empty and Wippen displays a notice. If it has the typed text but not which attachments you staged, Wippen restores the text without attachments and says so.

Run `/rewind`, pick a user input, and choose which state to restore. Check the conversation boundary and any file operations before confirming. Enter cancels the entire rewind. Both commands preview file changes and recheck each eligible path after confirmation. Declining the optional file restore in `/branch` keeps the new session. The list also shows inputs that an earlier conversation rewind left behind, marked `(abandoned)`. Choosing one returns to the history it was sent on. The `/branch` list marks them the same way.

- **Conversation** rebuilds the window from immediately before the selected input, including the compaction and output masks active at that point. It puts that input back as a draft. Files the agent read or changed after that input must be read again before the file tools change them. The session keeps its incurred usage and untrusted marker.
- **Files** uses the copy from before the first recorded write to each eligible file from that point onward. This includes linked children that started during that part of the session. A file changed since the last recorded write shows a diff or byte comparison and asks before overwriting. To undo a file restoration, open `/rewind` again and select its undo entry.
- **Files and conversation** applies both operations. If a particular file cannot be restored, Wippen reports the path and reason and still rewinds the conversation. If the file restore cannot run at all, for example without a private state directory, Wippen restores neither and says so. Choose **Conversation** to rewind only the conversation.

Run `/branch` and choose an input to open a new session with the conversation before that input and the input in the editor. Its model, protocol and recorded conversation rules carry over. Session approvals are requested again. The session picker names the source. Files stay as they are unless you accept the offer to restore them. As after a conversation rewind, files the agent read or changed after that input must be read again before the file tools change them. That offer reads the source's linked child history. After branching, children in the copied history still belong to the source session. [Event log and file storage](session-format.md#file-copy-storage)

## Personal rules

Use `/rules add` for instructions the model reads. Choose `chat` for this
conversation, `project` for your own sessions in this repository, or `all`
for every project. The default scope is `chat`. Project rules follow Git
worktrees, submodules and subdirectories. Outside Git they apply to the
session's start directory. They are stored by the repository's location, so
moving or renaming the repository leaves its project rules behind. A work
tree made with `git init --separate-git-dir`, or any other `.git` file naming
a Git directory that records no work tree, has project rules of its own
directory. Wippen refuses to start where a `.git` file names a missing Git
directory or one that links to another work tree, such as a removed or moved
worktree. Keep instructions shared with teammates in the project's
`AGENTS.md`.

```text
/rules add all Keep commit messages concise.
/rules add project Preserve the public API.
/rules add chat Use the fixture database for this task.
/rules deny edit_file migrations/ project
/rules ask run_command chat
/rules
/rules remove ITEM_ID
```

`/rules ask ACTION [PATH] [SCOPE]` and `/rules deny ACTION [PATH] [SCOPE]`
use the permission policy. ACTION is a tool name. Wippen refuses a name no
tool has, and keeps an MCP tool name that is not loaded yet with a warning.
They take effect immediately, and a deny overrides an allow. For the shell
the path is its working directory. Resolve relative paths from the session's
start directory and quote paths containing spaces or matching a scope name.
The default scope is `chat`. In the same way, `/rules add` reads a first word
that is a scope name as the scope: `/rules add all tests must pass` adds
"tests must pass" for all projects. Write
`/rules add chat all tests must pass` to keep that text in this conversation.

`/rules` shows each item's scope, ID, size and text. An instruction can have
up to 1,000 characters, and all active instructions together up to 10,000.
Wippen refuses a new instruction that would exceed either limit. Rules
already over a limit, for example after an `all` instruction added in another
project, still load in full. Each session then starts with a warning that
gives the totals, and new instructions are refused in every scope until
`/rules remove ID` brings them back within the limits. Restrictions do not
count toward the limits, so `/rules deny` and `/rules ask` keep working. Use
the listed ID to remove a rule. When you remove an
instruction, Wippen adds a notice for the model. Earlier copies can still
appear in the current session's history or system prompt. `/new` starts with
the current file rules. Conversation rules, and file rules added or removed
during the session, persist through compaction and resume, and new children
receive the parent's active items.

## Look up earlier details

`recall` is available by default in a new primary session. A resumed
session keeps its original tool declarations. Ask Wippen to use it when it needs a literal detail from earlier in
this session, such as an error message, a file path or a requirement. It
searches typed input, assistant text, recorded tool results, compaction notes
and summaries, and saved text outputs. Search is case-insensitive and
works inside text without spaces. Results include the record sequence or a
saved-output ID and byte offset. The model can read a record with `recall`
by sequence, in pages continued by offset, or page through archived text with
`read_saved_output`.

Past-session search is on by default across projects. Each hit identifies
its source project, session and record. Set `memory.read` or `memory.write`
independently in your user `config.json`. Each accepts `all`, `project` or
`off`. Writing controls proposals and consolidation when those features
are available.

```json
{
  "memory": {"read": "project", "write": "off"}
}
```

For the legacy `memory.recall_past_sessions` key, `true` sets reading and writing
to `all`, and `false` sets both to `off`. Each explicit `memory.read` or
`memory.write` setting overrides the legacy value for that setting.

Ask Wippen to use `recall` with `scope: "past"`. It searches user and
assistant text and summaries. Cross-project queries, even a single
character, use a local SQLite FTS5 character index. Each hit is checked
against the original log. The first search automatically replaces an
older trigram index and starts rebuilding it from your logs. The logs
stay intact. When you see `Some logs are not yet indexed.`, older
matches may still be missing. Another search continues the rebuild.

Each refresh has three seconds and 64 MiB of log reads. A single log
can use the entire byte budget. A log over 64 MiB, or with more than
8,388,608 characters of searchable text, is reported as too large to index. Logs the refresh
did not reach or finish are reported as not yet indexed, and a log that
ran out of time is tried after the others next time. Wippen uses a bounded
substring scan for project-only searches and when the index is busy
or FTS5 is unavailable. That scan may miss older matches too.
Matching excerpts become tool results in the current model request. A result
from a marked session carries the untrusted marker into the current session.

## Review saved memory

Run `/memory` to see pending candidates and approved items. Use
`/memory approve ID [all|project]` to approve a candidate and optionally
change its scope. `/memory edit ID TEXT` edits either kind of item.
`/memory reject ID` removes a candidate, and `/memory delete ID` removes
an approved item. Each entry shows its scope, with the project of a
project-scoped item, its size in characters, and the session and record
or dreaming run it came from. An approved item also shows whether new
sessions in this project load it, and the last line gives their totals
against the load caps. When more approved items apply than the caps
allow, a warning here and at the start of each new session says how many
did not load. The project is named from the source session's log
while that log is in the session directory. Approval and edits affect
future sessions. A resumed session keeps the system prompt that was
originally sent. With `memory.read: "project"`, global items and items
scoped to the current project apply. Children reuse the memory snapshot
their parent loaded. Memory proposals remain a primary-session tool.

At interactive startup, Wippen announces pending candidates without
opening a confirmation prompt. One-shot runs can load approved items and
never prompt for approval. Use `--temporary` to start without
cross-session memory. Its own log remains available for current-session
recall and replay.

At interactive startup, dreaming can consolidate closed sessions that
have been idle for at least 12 hours and whose conversation has changed
since it was last consolidated. Resuming a session without adding input
does not make it eligible again. Temporary sessions, child sessions,
sessions influenced by untrusted content and logs over 8 MiB are
excluded. A run takes up to four sessions. It removes recognizable
credentials before taking up to 20,000 characters per source, in
sections labelled "User inputs:", "Compaction summaries:" and
"Assistant replies:". The earliest typed inputs and compaction summaries
come first, and the newest summary is always included. The remaining
room holds the most recent assistant replies, oldest first. Dreaming is
unavailable while the approval list is nearly full. Before any request,
Wippen lists each session it
would send, with its first input, project and age, and an upper-bound
token and USD estimate. After you decline, it asks again only once the eligible sessions
change, and a connection change through `/settings` does not ask again. If you confirm, one bounded request runs in the background at
the lowest reasoning effort the model documents. Its candidates await
review like other proposals. A candidate that is malformed, names another
session or exceeds 1,000 characters after credentials are removed is
dropped on its own, and so is any beyond the first eight. `/usage` shows
the run, its log and the number dropped, and `/audit dream` shows the
recorded charge. The dream log keeps the excerpts it sent. Set
`memory.write` to `off` to disable proposals and dreaming.

If you quit or start a new chat through `/settings` while the request is
in flight, Wippen asks below the output whether to wait or abandon it. The
question closes by itself if the request ends meanwhile. Wait shows how long
it has waited, and Ctrl+C abandons the request while you wait. Abandon
leaves the charge unknown because the provider may still finish the
request. A reply that has already arrived is saved without asking, and
Ctrl+C does not interrupt that local save.

## Archive or delete a session

Use `/archive ID` to hide a closed session from the picker, recall and
dreaming while keeping its files. `/restore` lists archived sessions with
their first input, project and date, and `/restore ID` makes one
available again.
Neither command rewrites the log.

`/delete ID` shows the session's first input and date, and asks before
removing the session log, attachments, saved outputs, file copies and
pending candidates drawn from that session. The confirmation also lists
its child and descendant logs, their artifacts, and dreaming logs that
quoted any of these sessions. A shared dream log is removed as derived
data, even when it quoted other sessions. Independent branches are kept.
If the session contributed approved memory, choose whether to keep or
delete each item. The command
refuses an open session, even in another process. A partially deleted
session stays hidden and `/delete ID` can finish its cleanup.
After deletion, an empty ID marker prevents an older local copy from
reappearing.

## Configuration

Wippen reads two JSON files:

- user: `$XDG_CONFIG_HOME/wippen/config.json`, or `~/.config/wippen/config.json` when `XDG_CONFIG_HOME` is not an absolute path;
- project: `.wippen/config.json` in `--workdir`.

From lowest to highest precedence: built-in defaults, the user file, added directories (only with `--load-dir-config`, in `--add-dir` order), the project file, command-line flags.

The keys are `provider` or `preset` (one of the two per file), `model`, `base_url`, `max_turns`, `token_budget`, `child_max_turns`, `child_token_budget`, `child_timeout`, `max_cost`, `model_catalog_refresh`, `max_output_tokens`, `context_window`, `compact_after_turn`, `compact_at`, `clear_old_at`, `anthropic_prompt_cache` (true or false; unset caches on Anthropic's own endpoint only), `skill_dirs` and `command_dirs` (lists of paths), `workspace_dirs`, `permission_mode`, `permission_rules`, `private_paths`, `hooks`, `mcp_servers`, and user-only `memory` and `update_check`. An unknown or repeated key stops Wippen with an error.

From 0.1.0b8 on, an interactive session says when PyPI has a newer version. It checks in the background at most once a day, shows what it found from the next start on, and never installs anything itself: quit and run `wippen update`. A failed check shows nothing, and the next start tries again. Set `"update_check": false` in the user file to turn the check off.

Choose `default`, `auto-accept-edits`, or `plan` with `permission_mode` in the user file. Auto-accept applies to in-scope `edit_file` and `write_file`. Plan mode refuses side-effecting tools, including the host shell and MCP tools. It still permits the agent's session todo list.

A permission rule matches an exact tool name. For `read_file`, `edit_file`, `write_file` and `run_command`, an optional `resource` matches a canonical path and its descendants. For the shell this is its working directory. A shell allow rule there can run any command in that directory with the user's host permissions. Project rules may request approval or deny an action. User and project restrictions accumulate. A deny overrides an ask, which overrides an allow. A rule on one tool controls that tool only. To keep a sensitive file out of file reads **and** searches across the workspace, add it to `private_paths`. Configuration entries that name a path resolve relative paths from the declaring configuration directory.

For example, this project asks for approval for reading files in its fixtures directory and restricts access to its local credentials directory.

```json
{
  "permission_rules": [{"action": "read_file", "resource": "../fixtures", "effect": "ask"}],
  "private_paths": ["../local-credentials"]
}
```

A user file. With it, `wippen` alone opens an Anthropic session in the current directory:

```json
{
  "provider": "anthropic",
  "max_turns": 30,
  "token_budget": 300000
}
```

A project file:

```json
{
  "max_turns": 20,
  "mcp_servers": {
    "docs": {"transport": "stdio", "command": "python3", "args": ["tools/docs_server.py"]}
  }
}
```

Wippen trusts a project file less than your user file:

- Its MCP servers start only with `--allow-project-mcp NAME`, on every run. Wippen prints a notice for each server it leaves off.
- Wippen always prints the origin of a project `base_url`. If that origin is not the one Wippen would use otherwise (your user `base_url` for that provider, or else the provider's default), Wippen stops unless you pass `--allow-project-base-url` or give `--base-url`.
- The file, and the skill and command folders it names, must resolve inside `--workdir` and cannot be `.env` files.

### Skills and custom commands

By default Wippen looks in `skills/` and `commands/` next to each `config.json`, that is in `~/.config/wippen/` and in the project's `.wippen/`. Relative paths in `skill_dirs` and `command_dirs` start from the folder that holds that `config.json`. `--skill-dir` and `--command-dir` start from `--workdir`. A list in a higher layer replaces the lower lists, default folders included. When two folders have an item with the same name, the later folder wins, so the project wins over the user.

A skill is a folder such as `skills/check-style/` with a `SKILL.md` that starts with YAML frontmatter:

```markdown
---
name: check-style
description: How this repository formats Python code.
---
Run the formatter before you finish.
```

`name` uses lowercase letters, digits and hyphens, and must match the folder name. The model sees each name and description, calls `use_skill` to read the body, and reads other files in the folder with `read_file` on `skill:<name>/<path>`. Wippen reports invalid skills on stderr and skips them.

A custom command is a Markdown file such as `commands/review.md`. `/review src/app.py` sends the file's text with `$ARGUMENTS` replaced by `src/app.py`. It works in a session and as a one-shot task. A command with the name of a built-in command, such as `help`, is not available in a session.

### MCP servers

`mcp_servers` maps a name (letters, digits, `-` and `_`) to one of:

- `{"transport": "stdio", "command": "...", "args": ["..."]}`: a local process started in `--workdir`, in the shell sandbox by default on macOS, Linux and WSL;
- `{"transport": "streamable-http", "url": "http://localhost:8000/mcp"}`: a URL with no credentials, query or fragment.

Servers from the user file and from `--mcp-server NAME=JSON` start without a flag. Project servers need `--allow-project-mcp NAME`. Wippen connects before the first request. Confined local servers use the shell workspace and credential boundary and can connect only through their own broker. They restart when the REPL changes session or workspace scope. Native Windows and explicit host mode start local servers with the account's permissions and display that fact. A server that fails is reported on stderr, and the other tools still work. Every MCP call asks first, and a one-shot run needs `--yes` for it. MCP text and images can travel together. Wippen resizes eligible new images before recording the tool result. An unsupported or oversized image becomes paired tool error text when it cannot fit. An attributed first-send rejection replaces only the offending result part without rerunning the tool. On some models and endpoints, the model first sees a catalog of MCP tools and calls `load_tool` to get a tool's schema.

A confined server asks about a new destination as a confined command does, and the prompt says that allowing it once covers this call. Both that approval and a denial apply to the MCP tool call in progress. The next call asks again unless you remembered the destination for the session or approved it in advance, and connections opened under an approval for one call close when the call ends. Connection records in the log and in /audit carry the call's ID. Connections made during discovery or outside a call carry `mcp:NAME`. If a confined server fails to start, Wippen shows the last 2 KB of its stderr on the terminal, with the proxy credential removed. The session log records only the classified reason.

Prepare a local server before running it confined:

- Install the server first and point `command` at the installed program. Launchers such as `npx -y` and `uvx` install the server each time it starts. In a model-free trial on macOS at master `0c99b3e`, they wrote to caches outside the granted roots, such as `~/.npm`, and asked for the package registry on every start.
- Node.js uses the proxy only when asked to. Start a Node server with `node --use-env-proxy ...` or `/usr/bin/env NODE_USE_ENV_PROXY=1 node ...`. Without either, its connections fail and it stays offline. Checked on 2026-12-06 with Node.js 26.8.2 under the macOS shell sandbox, where a plain `fetch` failed with `EPERM` and both forms reached a preapproved destination through the broker. [Node.js command-line options](https://nodejs.org/api/cli.html)
- On macOS the sandbox refuses `setsid`, so Python code that starts a child with `subprocess.Popen(start_new_session=True)` fails with `PermissionError` (checked on 2026-12-06 with Python 3.13). In the same trial, `mcp-server-fetch` could not simplify HTML and its `raw=true` mode worked.
- The macOS limit described for the shell applies to servers too: a descendant started with `posix_spawn` and `setsid=True` can keep running after Wippen stops the server. It stays inside the sandbox.


Use /audit to show the last 25 security decisions in the current session, including after resume or compaction. Use /audit 50 for a longer view (maximum 100). Decisions made in child sessions appear where the parent linked each child, labelled with the first eight characters of the child's session ID. Command timeouts and exit failures stay in the log but are left out of this view, except a failed confined command whose output reported an OS permission error such as "Operation not permitted", "Permission denied" or "Read-only file system". That entry says the command failed with an OS permission error inside the sandbox, which is the likely cause, but it cannot name the rule. An entry identifies the call, tool or endpoint, decision source and outcome when those fields are recorded. The view omits command text, input and output bodies, and free-form denial reasons. Earlier logs show the fields that were available when they were written.


### Pre-tool hooks

Add `hooks` to your user configuration or to the primary workspace's `.wippen/config.json`.

```json
{
  "hooks": {
    "pre_tool": [
      {"name": "check-write", "tool": "write_file", "argv": ["/bin/sh", ".wippen/check-write.sh"]}
    ]
  }
}
```

The optional name is shown in /audit. Each entry matches one exact tool name or `*`. Commands run in list order, starting with user hooks, from the selected workspace. Use the argument vector to pass literal arguments. Keep project scripts in the protected `.wippen` directory and review them along with their commands. The interactive startup dialog shows the primary project's commands and asks whether to trust them for this launch. Skipping, running a one-shot task, and adding a reference directory do not activate that project's hooks. Restart after editing the configuration to review the new list.

A hook receives one JSON object on stdin with `event` (`PreToolUse`), `tool`, `call_id`, `arguments`, and `resource` when the tool has a canonical path or working directory. `arguments` is the JSON object the tool will be dispatched with, after a path is replaced by its canonical form, so a hook can refuse a particular command or file. It can include command text and file contents. Claude Code ([hook input](https://code.claude.com/docs/en/hooks), checked 2026-12-05) and Codex ([`PreToolUse` at badc482](https://github.com/openai/codex/blob/badc482b81637799e6e333d295c6fbfcb49e6407/codex-rs/hooks/src/events/pre_tool_use.rs)) also give pre-tool hooks the tool input. The object also carries the workspace path as workdir and, in a live tool batch, session_id. The session log records each hook's outcome but not its stdin or output. Exit zero to continue through normal permission checks. Any other exit or sandbox failure declines the call. Each hook has five seconds and runs offline in the shell sandbox, with private temporary space and read-only workspace access. The hook cannot rewrite the call or grant permission. This applies even if you opted out of confinement for the primary shell. A matching hook on a platform without the shell sandbox declines the call.

After an MCP tool returns, a shell command reaches an approved destination, or a marked child returns, the status line shows "untrusted context". The marker survives compaction and resume. In a marked session you approve each destination once for every command or MCP call that connects to it, and every remote or host-mode MCP call. Earlier grants and --yes do not settle it. The same rule applies to every host-mode shell command, including native PowerShell, because Wippen cannot confine its network access. MCP servers keep running when the session becomes marked, but their open connections close.

Plainly written forced removes, hard Git resets, forced Git clean and forced Git push need one-time human approval, which earlier grants and --yes do not settle. Wippen also finds them inside `if`, `for` and `while` bodies, `sh -c` scripts, trap actions, `xargs` and `find -exec`, and behind `sudo`, `env` and `command`. On native Windows this includes Remove-Item -Force, its common aliases and shortened spellings such as `-fo`, also inside script blocks. The prompt names the operation and quotes the part of the command that matched, and /audit records the operation without its operands. This is text matching, and it can be bypassed: a script file, a variable, an alias, a function or `eval` can hide the command. On macOS, Linux and WSL the shell sandbox is the guarantee, because it limits what any command can write or reach, whatever was approved. Native Windows has no shell sandbox, so there a command the matcher misses runs with your account's permissions once the ordinary approval rules allow it.

## Logs

Each session writes one JSONL file, named after its session ID, to `$XDG_STATE_HOME/wippen/` (by default `~/.local/state/wippen/`) or to `--log-dir`. All projects share this directory, and child sessions write their own files there. Each file is created readable only by you.

A session can own sibling `<session_id>.attachments/`, `<session_id>.outputs/`, and `<session_id>.file-copies/` directories. [`/delete ID`](#archive-or-delete-a-session) removes them together with the log and the pending memory candidates drawn from it. To delete by hand, close the session first, then delete the JSONL file followed by its archive directories. [Session format](session-format.md)

A log holds the system prompt with `AGENTS.md` and personal instructions, every message as sent (including the full text of `@` references), tool arguments and results (file contents and command output), and the model's replies, with usage and timings. Wippen does not write API keys to it. Treat a log like the repository it came from. `/usage` prints the current log's path, and a one-shot run returns it as `event_log` in its JSON.

Use `--child-depth` and `--child-concurrency`, or `child_depth` and `child_concurrency` in user configuration, to adjust the defaults of one level and six active descendants across the tree. By default, only the primary agent delegates. Set `--child-depth 2` to let children delegate too. In a single response, foreground writers run in order and independent read-only children can run together. Give independent reviewers distinct tasks. An exact duplicate within consecutive fresh foreground child reads is skipped. A child can only receive access its parent has. `run_subagent` returns the child session ID. A parent can pass that ID with another task to continue a finished child it started, including after resuming the parent. The primary agent and all children share one workspace writer. A busy lease returns a paired tool error, so the model can continue with reads or retry after the writer finishes.

Start with `--teams` to let the lead track who owns a piece of work. It is off by default, and without it requests are unchanged. Each tracked child reports its checks and files, and the lead accepts the work, hands it to a successor with that evidence or drops it. When a child may have changed something outside Wippen without a confirmed result, the task waits for you: `/tasks` shows it, and `/tasks resolve ID REV NUMBER applied|not-applied EVIDENCE` records your decision at the idle prompt. See [task ownership and handoff](stage-4-teams.md).

Set `--child-timeout 120` for a two-minute deadline before requesting
`run_subagent` with `background: true`. Without a finite deadline the launch
returns an error and foreground delegation stays available. A child gets
its own session ID. Use `send_message` with an exact ID for a live parent,
sibling or child. A receipt means queued. Use `wait_agents` to poll with
zero seconds or wait up to 60 seconds, and `interrupt_agent` to stop a
direct background child and its descendants. Continue a finished child in
the foreground with its ID. One-shot output waits for children to close
and includes their usage. It keeps the parent's answer.

During a running reply use `/tasks` for IDs, revisions, progress and
pending deliveries. `/tasks stop CHILD_ID` requests a cooperative stop.
Ctrl+C stops the whole run. At the idle prompt, Ctrl+C that clears unsent
text also pauses the work waiting behind it. Automatic delivery stays paused even if you
reopen the session. It also pauses when you reopen a session whose run was
cut off, for example by closing the terminal. At the idle prompt use
`/tasks resume` or submit a new request to release it. A late Enter correction goes to the running task
before a queued Tab task. If you have already started another task, check
`/tasks` for held corrections and use `/tasks discard NUMBER` to remove one.
Two consecutive mail-driven replies
exhaust the automatic allowance until another user input. See
[session messaging](messaging.md) for recovery and cost limits.

The [slot measurement script](../scripts/measure_child_slots.py) prints its proposed commands by default. Use one fixed read-heavy prompt, workspace, provider and budget for both settings. An approved `--execute` run alternates two and six slots, with three runs per setting by default. `--runs` changes that count, and the provider and `--max-cost` options after `--` apply to each run. It saves each run and medians for elapsed time, peak process memory, tokens, recorded cost, peak logged descendants and rate-limit retries. Peak logged descendants are computed from each child's start and finish records. The [first comparison](stage-3-child-slots.md) records the prompt, settings and results.

The status line and `/usage` show the estimated session cost in USD, including native compaction and child sessions. The one-shot JSON includes `cost.total_usd`. When a rate or usage is missing, this is `null`, and `cost.known_usd` gives the priced subtotal. The status line shows “cost unknown” or a subtotal followed by “+ unknown”.

Wippen reads [models.dev](https://models.dev/) prices for official Anthropic, OpenAI, Gemini, DeepSeek and Kimi endpoints. With no cache, it reports the bundled snapshot date. A cache older than 24 hours is refreshed in the background for the next invocation. Set `"model_catalog_refresh": false` in your configuration to use the cache or bundled data offline. If a refresh fails, the next start says why. To update the bundled snapshot itself, run `python -m wippen.providers.catalog YYYY-MM-DD` with that day's date.

Use `--max-cost USD` or `max_cost` to set a [cost limit per task](messaging.md#when-does-a-task-get-a-new-budget).
Wippen checks recorded charges before further generation, compaction or
dispatching another group of tools. A single in-flight request can cross
the limit because its exact usage arrives at completion. A larger output
allowance raises the possible overshoot. A USD limit requires a supported
model and origin. A finished answer keeps its own stop reason even if it
crosses the limit. Manual `/compact` between messages is accounted separately.

Unpriced usage stops a bounded run before another provider call. The
existing retry policy can retry a failed attempt before output within
that run. An unknown charge in the task prevents a later automatic wake
under a USD limit. The notification stays available in `/tasks`.

## Known limits

- A local handoff can replace retained images with text placeholders when the new window would still exceed the input budget after the summary. It starts with the oldest retained images and keeps the originals in the session archive.
- Chat Completions and Gemini use a same-model handoff for compaction. Their input estimates are approximate, and very large attachments can trigger provider limits that the local estimate cannot predict.
- A handoff can omit the middle of a very long transcript. The first-input
  reserve keeps up to 1,024 estimated tokens, and the remaining pinned budget
  favors newer inputs. Use `recall` for exact details that fell out of the
  window. [Context management](context-management.md)
- In default configurations old tool output stays in context until
  compaction, except on Anthropic with `--clear-old-at`. Local masking does
  not apply before compaction on any protocol.
  [Results](context-management-results.md#offline-measurements)
- Saved text output depends on a private state directory outside all workspace
  roots. Archives keep up to 2 MiB per output and 64 MiB per session. Once a
  limit is reached, only the captured prefix is available for lookup.
- A `recall` query holds up to 1,000 characters and 20 lines, and a result
  up to 10,000 bytes. Past-session search covers user text, assistant text
  and summaries. The cross-project index refreshes within a budget of three
  seconds and 64 MiB of log reads, and leaves out logs over 64 MiB or with
  more than 8,388,608 characters of searchable text. The bounded scan, used
  when reading is limited to this project or the index is busy or
  unavailable, stops after one second or 8 MiB of reads from the logs it
  covers. It skips and counts a log larger than the bytes that remain. Linked child logs stay separate. Long child
  answers can be searched in the parent's saved outputs.
- File restoration covers built-in writes with confirmed checkpoints. Shell-only changes, missing older copies, files above 16 MiB, write-only files Wippen could not read and copies omitted by the provisional 64 MiB session cap cannot be restored. A current file that cannot be copied for undo is left in place. The shell drift estimate covers only later observations. It cannot tell whether the shell, a user or another program made the change.
- Branch creation and file restoration require a private state directory outside the workspace. Branches share the same on-disk checkout unless you restore its files.
- File edits and overwrites check whether a previously read or written file has changed. Read the file again to continue after a stale-version error. If it was deleted, a read that reports it missing lets a later write recreate it.
- For WSL projects on Windows drives such as `/mnt/c`, NTFS mounts are case-insensitive by default. The `case=dir` option uses each directory's setting. File observations use filesystem lookup, so existing aliases exposed by the mount share a version. Native Windows 8.3 short names and trailing dots or spaces are documented separately from DrvFs lookup. These variants were not tested on WSL. [WSL case sensitivity](https://learn.microsoft.com/en-us/windows/wsl/case-sensitivity) · [Windows file naming](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file) (checked 2026-12-05).
- Native Windows file tools use local drive paths, resolve existing case and 8.3 aliases, and refuse UNC or device namespaces, alternate data streams, reserved device names, trailing dots or spaces, and links, junctions and other reparse points that stand for another name. Reparse points that keep the file in place, such as OneDrive placeholders and compressed files, are read through their filters. Reads and atomic writes use paths anchored to open directory handles. [Windows file naming](https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file) · [Rename by handle](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_rename_info) (checked 2026-12-05).
- Tool admission, file permissions and shell confinement are active by default. Earlier offline shell qualification is tracked in [#175](https://github.com/Sumire-no-kai/Wippen/issues/175).
