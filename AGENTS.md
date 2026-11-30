# Repository guidance

- Wippen is a coding agent harness written in Python. The plan, features, design principles, milestones and decision record are in `docs/plan.md` (Chinese); keep it accurate as decisions change, and add new decisions as rows of its decision record.
- It is built alongside the study notes in `../LLM-Applications-and-Agents`. Each part is added after its note; tag the commit `harness-note-NN` when a note is finished so the note can cite a fixed version. The notes keep their own small experiments; this repository holds the growing project.
- The author writes the code to learn it. Prefer an outline, a skeleton with TODOs, and review over writing whole features unasked.
- Keep the core provider-neutral: one adapter per protocol (Anthropic Messages, OpenAI-compatible). Do not guess model IDs or API behaviour; check the provider's models endpoint or official documentation and say when.
- Keep the interfaces Tapedeck (`../Tapedeck`) relies on: a configurable model base URL, a non-interactive command-line mode that evaluations run as a command (never by importing Python functions), and plain JSON for transcripts. Wippen's transcript and Tapedeck's recordings are separate formats; do not merge them.
- Enforce safety in code (permissions, hooks, sandbox), not in prompts.
- Record every model call as one event in the append-only event log, with its `stop_reason` and full `usage`. Timing and cost reports are built from these events.
- When the turn limit is reached, send the last request with `tool_choice: {"type": "none"}`, keeping `tools` as they are, so the model gives a partial answer; record the stop as `max_turns`. Never run tool calls whose results the model will not get to see.
- Never change what has already been sent to the model. The top-level system prompt, the tool list and earlier messages stay byte-for-byte the same for the whole conversation; add anything new mid-conversation (reminders, permission changes) as appended messages. On models with preserved thinking, such as Claude Haiku 5.5, an edited prefix makes the API reject the earlier thinking blocks with a 400, and any edit loses the prompt cache. Changing the tool set and compacting history must use the provider's documented ways of doing so without editing the prefix; check the documentation when building them.
- All visual design (the website, the CLI's colours and symbols, README images, icons) follows `docs/brand/README.md` and uses the logo files beside it. Change the guide first, then the design, and record the change in `docs/plan.md`.
- Do not state numbers that were not measured. Say how and when a measurement was made.
- Never commit `.env` or print its contents; scripts load it from the repository root themselves.
